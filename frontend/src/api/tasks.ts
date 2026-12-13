// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
// SuperTale project-scoped task endpoints — read task state, subscribe to SSE.
//
// We use native EventSource because SuperTale auth is cookie-based and
// HttpOnly cookies are sent on the EventSource handshake automatically
// (no header needed). If the cookie is missing/expired, the stream returns
// a 401 immediately and we surface that to the caller.

import { apiCall } from "./client";
import { SESSION_EXPIRED_EVENT } from "@/lib/session-expiry";
import { readUrl } from "@/lib/url-params";
import { supportsApiContractV2 } from "@/lib/runtime-config";
import { acceptsTaskUpdate, TaskFeed, taskVersion, type TaskDeletion } from "@/task-center/task-feed";
import { readProjectTaskSnapshot, readTaskState, TaskAccessError } from "@/task-center/task-transport";
import { createStreamClient } from "@/task-center/stream-client";

export type TaskStatus =
  | "submitting"
  | "queued"
  | "pending"
  | "starting"
  | "running"
  | "completed"
  | "failed"
  | "cancelled";

export interface TaskState {
  task_type: string;
  task_key: string;
  task_id?: string;
  version?: string | number;
  project_id?: string;
  username: string;
  project: string;
  episode: number;
  beat_num?: number | null;
  scope?: string | null;
  status: TaskStatus;
  progress?: number | null;
  current_task?: string | null;
  result?: Record<string, unknown> | null;
  error?: string | null;
  logs?: string[];
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
}

export type ProjectTaskQueueKind = "default" | "video" | "world" | "ffmpeg";

export interface ProjectTaskLaneLimits {
  limit: number | null;
  active: number;
  remaining: number | null;
  user_limit: number | null;
  user_active: number;
  user_remaining: number | null;
}

export type ProjectTaskLimits = Record<ProjectTaskQueueKind, ProjectTaskLaneLimits>;

export class TaskCompletionError extends Error {
  constructor(
    message: string,
    public readonly status: TaskStatus,
    public readonly taskKey: string,
  ) {
    super(message);
    this.name = "TaskCompletionError";
  }
}

/** 用户主动终止的任务不是错误 —— 用于跳过错误弹窗/错误横幅。 */
export function isTaskCancelledError(error: unknown): boolean {
  return error instanceof TaskCompletionError && error.status === "cancelled";
}

/**
 * The third settle state, alongside completed and failed: the front-end
 * *detached*. It does NOT mean the task failed — it means the server stopped
 * confirming the task is alive (record gone, or the task list unreachable) for
 * a whole idle budget, so this page can no longer follow it.
 *
 * A job the server still reports as submitting/queued/running never lands here,
 * no matter how long it takes (see {@link awaitTaskCompletion}). Callers must
 * therefore treat it as "stopped watching": keep the persisted task handle and
 * `isGenerating`, never write a generation error, never clear the handle — the
 * handle is the only way back to a result the backend may still produce.
 */
export class TaskPollTimeoutError extends Error {
  constructor(
    public readonly taskKey: string,
    /** Total time from the await call to the detach. */
    public readonly waitedMs: number,
    /** How long the server said nothing about this task before we detached. */
    public readonly idleMs: number = waitedMs,
    /** Last non-terminal status seen, or null if the task was never observed. */
    public readonly lastStatus: TaskStatus | null = null,
  ) {
    super("task polling detached: no server activity");
    this.name = "TaskPollTimeoutError";
  }
}

export function isTaskPollTimeoutError(error: unknown): error is TaskPollTimeoutError {
  return error instanceof TaskPollTimeoutError;
}

function resolveTaskProjectId(projectId?: string): string {
  const resolved = (projectId ?? readUrl().project ?? "").trim();
  if (!resolved) {
    throw new Error("project_id is required for task monitoring");
  }
  return resolved;
}

export async function listTasks(projectId?: string, signal?: AbortSignal): Promise<TaskState[]> {
  const resolved = resolveTaskProjectId(projectId);
  if (supportsApiContractV2("tasks")) return (await readProjectTaskSnapshot(resolved, signal)).data as TaskState[];
  return await apiCall<TaskState[]>(
    `projects/${encodeURIComponent(resolved)}/tasks`,
    { signal, cache: "no-store", retry: 0 },
  );
}

export async function getProjectTaskLimits(projectId: string): Promise<ProjectTaskLimits> {
  const resolved = resolveTaskProjectId(projectId);
  return await apiCall<ProjectTaskLimits>(
    `projects/${encodeURIComponent(resolved)}/tasks/limits`,
  );
}

export async function getTaskByKey(
  task_type: string,
  projectId: string,
  episode: number = 0,
  options?: { taskId?: string; scope?: string; beatNum?: number; signal?: AbortSignal },
): Promise<TaskState | null> {
  // SuperTale's per-task GET is keyed by (task_type, project_id, episode);
  // for freezone we keep episode=0 and scope-search via the SSE stream
  // for the specific job_id.
  try {
    const path = `projects/${encodeURIComponent(projectId)}/tasks/${encodeURIComponent(task_type)}/${episode}`;
    const filters = new URLSearchParams();
    if (options?.scope) filters.set("scope", options.scope);
    if (options?.beatNum !== undefined) filters.set("beat_num", String(options.beatNum));
    if (supportsApiContractV2("tasks")) {
      if (options?.taskId) filters.set("task_id", options.taskId);
      const result = await readTaskState(`api/v1/${path}`, filters, options?.signal, true);
      return result.data as TaskState | null;
    }
    return await apiCall<TaskState | null>(
      path, { searchParams: filters, signal: options?.signal, cache: "no-store" },
    );
  } catch {
    return null;
  }
}

export interface SseHandle {
  close(): void;
}

export interface TaskStreamHandler {
  onTask: (task: TaskState) => void;
  onError?: (err: Event) => void;
  onAuthRevoked?: () => void;
  projectId?: string;
}

/**
 * Open a project SSE stream that fans every `task_updated` event out to the
 * registered handler. Reconnects with exponential backoff on transient errors.
 */
export function openTaskStream(handler: TaskStreamHandler): SseHandle {
  const projectId = resolveTaskProjectId(handler.projectId);
  const versioned = supportsApiContractV2("tasks");
  const feed = new TaskFeed(projectId, versioned);
  let closed = false;
  let request: AbortController | null = null;
  let cursor: string | undefined;
  const refresh = async () => {
    if (closed) return;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const startedAt = feed.beginSnapshot();
    try {
      const result = await readProjectTaskSnapshot(projectId, controller.signal);
      if (closed || controller.signal.aborted) return;
      const changes = feed.reconcile({ tasks: result.data, snapshot_version: result.snapshot_version }, startedAt);
      if (!changes) return;
      if (result.snapshot_version != null) cursor = String(result.snapshot_version);
      for (const { task } of changes.updates) handler.onTask(task as TaskState);
    } catch (error) {
      if (closed || controller.signal.aborted) return;
      if (error instanceof TaskAccessError) {
        close();
        handler.onAuthRevoked?.();
      } else {
        handler.onError?.(new Event("error"));
      }
    }
  };
  const client = createStreamClient({
    streamPath: "/api/v1/projects/" + encodeURIComponent(projectId) + "/tasks/stream",
    contractV2: versioned,
    snapshotQueryParam: true,
    after: () => cursor,
    onEvent: (task) => {
      if (feed.accept(task)) handler.onTask(task as TaskState);
    },
    onSnapshot: (snapshot, resetCursor) => {
      if (resetCursor) {
        request?.abort();
        feed.reset();
        cursor = String(snapshot.snapshot_version);
      }
      const changes = feed.reconcile(snapshot, feed.beginSnapshot());
      for (const { task } of changes?.updates ?? []) handler.onTask(task as TaskState);
    },
    onDelete: (_key, event) => {
      if (event) feed.delete(event);
      else void refresh();
    },
    onOpened: () => void refresh(),
    onHealth: (health) => {
      if (health === "reconnecting") handler.onError?.(new Event("error"));
    },
    onAuthRevoked: () => {
      close();
      handler.onAuthRevoked?.();
    },
  });
  function close() {
    closed = true;
    request?.abort();
    client.close();
    window.removeEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
  }
  function onSessionExpired() {
    close();
    handler.onAuthRevoked?.();
  }
  window.addEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
  if (versioned) {
    void refresh().then(() => { if (!closed) client.start(); });
  } else {
    client.start();
  }
  return { close };
}

// ---------------------------------------------------------------------- //
// In-process job tracker: callers can `await` a freezone job by task_key
// and the underlying SSE stream resolves the promise on completion / failure.

interface PendingResolver {
  promise: Promise<TaskState>;
  resolve: (task: TaskState) => void;
  reject: (err: Error) => void;
  projectId: string;
  taskKey: string;
  expectedId?: string;
  lastObservation?: TaskStateEvent;
  startedAt: number;
  /** Idle budget: how long we tolerate hearing *nothing* about this task. */
  budgetMs: number;
  /**
   * Last moment the server confirmed the task exists in a non-terminal state.
   * The deadline hangs off this, not off submit time — a job that spends 10
   * minutes queued and then runs for 28 must not be abandoned at minute 35.
   */
  lastSeenAt: number;
  /** Latest non-terminal status the server reported, for the detach report. */
  lastStatus: TaskStatus | null;
}

type TaskStateEvent = Omit<TaskState, "result"> & {
  result?: unknown | null;
};

interface ProjectPoller {
  timer: number | null;
  request: AbortController | null;
}

const DEFAULT_POLL_INTERVAL_MS = 4000;
export const DEFAULT_MAX_POLL_MS = 20 * 60 * 1000;

/**
 * Idle budget for jobs whose backend ceiling is 2 hours (120 minutes) —
 * project tasks (`DEFAULT_PROJECT_TASK_TIMEOUT_SECONDS`), video generation
 * (`_run_video_subprocess(timeout=2 * 60 * 60)`), the ffmpeg renders behind
 * compose/erase/upscale (`freezone/jobs.py` `_run_cmd(timeout=7200)`),
 * `stage_asset_tasks` and image-to-3GS.
 *
 * This is how long the task may stay *unheard-of* before we detach, not a cap
 * on how long it may run: the clock restarts on every queued/running sighting.
 * Sized past the backend ceiling so that even a job whose only trace is its
 * start and end records is still being followed when the end record lands.
 */
export const LONG_JOB_MAX_POLL_MS = 125 * 60 * 1000;

/**
 * Task types whose backend ceiling comfortably fits the default budget: audio
 * speech / music (900s, `freezone/audio_node.py`), text translate and video
 * story analysis (300s) and reverse prompt (180s) in `freezone/vision_gateway.py`.
 * Everything else — known heavy types and any type added later — gets
 * {@link LONG_JOB_MAX_POLL_MS}: over-waiting merely delays a safety net, while
 * under-waiting reports a running job as failed.
 */
const SHORT_TASK_TYPES = new Set([
  "freezone_audio_speech",
  "freezone_audio_eleven_music",
  "freezone_text_generate",
  "freezone_text_translate",
  "freezone_analyze_video_story",
  "freezone_image_reverse_prompt",
]);

export function pollTimeoutForTaskType(taskType: string | null | undefined): number {
  if (taskType && SHORT_TASK_TYPES.has(taskType)) {
    return DEFAULT_MAX_POLL_MS;
  }
  return LONG_JOB_MAX_POLL_MS;
}
const pendingByTaskKey = new Map<string, PendingResolver>();
const pollersByProject = new Map<string, ProjectPoller>();

function closeAllTaskMonitoring(err?: Error): void {
  for (const [, poller] of pollersByProject) {
    poller.request?.abort();
    if (poller.timer != null) {
      window.clearTimeout(poller.timer);
    }
  }
  pollersByProject.clear();

  if (err) {
    for (const [, pending] of pendingByTaskKey) {
      pending.reject(err);
    }
    pendingByTaskKey.clear();
  }
}

export function rejectProjectTaskWaiters(projectId: string, error: Error): void {
  for (const [key, pending] of pendingByTaskKey) {
    if (pending.projectId !== projectId) continue;
    pending.reject(error);
    pendingByTaskKey.delete(key);
  }
  maybeStopProjectMonitoring(projectId);
}

if (typeof window !== "undefined") {
  const cancelMonitoring = () => closeAllTaskMonitoring(new Error("Task session closed"));
  window.addEventListener(SESSION_EXPIRED_EVENT, cancelMonitoring);
  window.addEventListener("region-switch", cancelMonitoring);
}

function pendingCountForProject(projectId: string): number {
  let count = 0;
  for (const pending of pendingByTaskKey.values()) {
    if (pending.projectId === projectId) count += 1;
  }
  return count;
}

function maybeStopProjectMonitoring(projectId: string): void {
  if (pendingCountForProject(projectId) > 0) return;

  const poller = pollersByProject.get(projectId);
  if (poller) {
    poller.request?.abort();
    if (poller.timer != null) {
      window.clearTimeout(poller.timer);
    }
    pollersByProject.delete(projectId);
  }

}

function settleTask(task: TaskStateEvent, projectId: string, fromPoll = false, exactOnly = false): void {
  if (!projectId || (task.project_id && task.project_id !== projectId)) return;
  for (const [key, pending] of pendingByTaskKey) {
    if (pending.projectId !== projectId || pending.taskKey !== task.task_key ||
        (exactOnly && !pending.expectedId) ||
        (pending.expectedId && pending.expectedId !== task.task_id)) continue;
    if (!acceptsTaskUpdate(pending.lastObservation, task)) {
      if (fromPoll && pending.lastObservation?.version === task.version && pending.lastStatus === task.status) {
        pending.lastSeenAt = Date.now();
      }
      continue;
    }
    pending.lastObservation = task;
    pending.expectedId ??= task.task_id;
    if (task.status === "completed") {
      pending.resolve(task as TaskState);
    } else if (task.status === "failed" || task.status === "cancelled") {
      pending.reject(new TaskCompletionError(task.error ?? `task ${task.status}`, task.status, task.task_key));
    } else {
      pending.lastSeenAt = Date.now();
      pending.lastStatus = task.status;
      continue;
    }
    pendingByTaskKey.delete(key);
  }
  maybeStopProjectMonitoring(projectId);
}

/**
 * Detach the jobs this project has heard nothing about for a whole idle budget
 * — the record vanished from the task list, or the list itself keeps failing.
 *
 * A task the server still reports as submitting/queued/running is never
 * detached here, however long it takes: that was the bug. A 10-minute queue
 * followed by a 28-minute render is a healthy job, and a wall clock started at
 * submission called it a timeout.
 */
function detachIdlePending(projectId: string): void {
  const now = Date.now();
  for (const [key, pending] of pendingByTaskKey) {
    if (pending.projectId !== projectId) continue;
    if (now - pending.lastSeenAt <= pending.budgetMs) continue;
    pending.reject(
      new TaskPollTimeoutError(
        pending.taskKey,
        now - pending.startedAt,
        now - pending.lastSeenAt,
        pending.lastStatus,
      ),
    );
    pendingByTaskKey.delete(key);
  }
}

/**
 * Feed the app-wide task-center state into node-level task waiters.
 *
 * TaskCenterProvider owns the only long-lived project SSE connection. Canvas
 * generation code consumes that same stream through this function and keeps
 * HTTP polling only as a reconnect/missed-event fallback.
 */
export function publishTaskState(task: TaskStateEvent, projectId = task.project_id ?? task.project, exactOnly = false): void {
  settleTask(task, projectId, false, exactOnly);
}

export function publishTaskSnapshot(tasks: TaskStateEvent[]): void {
  for (const task of tasks) publishTaskState(task);
}

export function publishTaskDeletion(projectId: string, deletion: TaskDeletion): void {
  const version = taskVersion(deletion.version);
  if (!deletion.task_id || version === null || (deletion.project_id && deletion.project_id !== projectId)) return;
  for (const [key, pending] of pendingByTaskKey) {
    if (pending.projectId !== projectId || pending.taskKey !== deletion.task_key ||
        pending.expectedId !== deletion.task_id || (taskVersion(pending.lastObservation?.version) ?? -1n) >= version) continue;
    const now = Date.now();
    pending.reject(new TaskPollTimeoutError(pending.taskKey, now - pending.startedAt, now - pending.lastSeenAt, pending.lastStatus));
    pendingByTaskKey.delete(key);
  }
  maybeStopProjectMonitoring(projectId);
}

/**
 * Shared HTTP polling fallback for {@link awaitTaskCompletion}. TaskCenter's
 * project SSE is the primary channel, but it can drop events during reconnect
 * windows. Keep one poller per project so concurrent jobs share one request.
 */
function ensureProjectPoller(projectId: string): void {
  if (pollersByProject.has(projectId)) return;

  const poller: ProjectPoller = { timer: null, request: null };
  pollersByProject.set(projectId, poller);

  const schedule = () => {
    if (pollersByProject.get(projectId) !== poller) return;
    poller.timer = window.setTimeout(run, DEFAULT_POLL_INTERVAL_MS);
  };

  const run = async () => {
    poller.timer = null;
    if (pendingCountForProject(projectId) === 0) {
      pollersByProject.delete(projectId);
      return;
    }
    const request = new AbortController();
    poller.request = request;
    const startedWith = new Map(Array.from(pendingByTaskKey, ([key, value]) => [key, value.lastObservation]));
    try {
      const tasks = await listTasks(projectId, request.signal);
      if (request.signal.aborted || pollersByProject.get(projectId) !== poller) return;
      for (const task of tasks) {
        if (task.version == null) {
          const conflict = Array.from(pendingByTaskKey).some(([key, pending]) =>
            pending.projectId === projectId && pending.taskKey === task.task_key &&
            (!startedWith.has(key) || startedWith.get(key) !== pending.lastObservation));
          if (conflict) continue;
        }
        settleTask(task, projectId, true);
      }
    } catch (error) {
      if (request.signal.aborted || pollersByProject.get(projectId) !== poller) return;
      const status = error instanceof TaskAccessError ? error.status : (error as { status?: unknown })?.status;
      if (status === 401 || status === 403) {
        rejectProjectTaskWaiters(projectId, new TaskAccessError(status));
        return;
      }
      // Transient list failure. Don't skip the sweep below: "the task list has
      // been unreachable for a whole budget" is exactly one of the two ways the
      // server goes quiet, and swallowing it here would leave the caller
      // awaiting a promise nothing can ever settle.
    } finally {
      poller.request = null;
    }

    detachIdlePending(projectId);

    if (pendingCountForProject(projectId) === 0) {
      pollersByProject.delete(projectId);
      return;
    }
    schedule();
  };

  schedule();
}

/**
 * Await a freezone job by task key.
 *
 * The budget is an **idle** budget, not a deadline: it only runs while the
 * server says nothing about the task. Every observation of submitting / queued
 * / running (via SSE or the shared poller) restarts it, so a job that queues
 * for 10 minutes and then renders for 28 is followed to the end. Pass the
 * submission's `task_type` to size the budget after that job's backend ceiling
 * ({@link pollTimeoutForTaskType}); `timeoutMs` overrides it outright.
 *
 * Rejects with {@link TaskPollTimeoutError} only when the task goes unheard-of
 * for a whole budget — a detach, not a failure.
 */
export function awaitTaskCompletion(
  taskKey: string,
  projectId: string,
  options?: { timeoutMs?: number; taskType?: string | null; taskId?: string },
): Promise<TaskState> {
  const resolved = resolveTaskProjectId(projectId);
  const pendingKey = JSON.stringify([resolved, taskKey, options?.taskId]);
  const existing = pendingByTaskKey.get(pendingKey);
  if (existing) {
    return existing.promise;
  }
  ensureProjectPoller(resolved);
  const startedAt = Date.now();
  const budgetMs =
    options?.timeoutMs ??
    (options && "taskType" in options
      ? pollTimeoutForTaskType(options.taskType)
      : DEFAULT_MAX_POLL_MS);
  let entry: PendingResolver;
  let resolveTask!: (task: TaskState) => void;
  let rejectTask!: (error: Error) => void;
  const pending = new Promise<TaskState>((resolve, reject) => {
    resolveTask = resolve;
    rejectTask = reject;
  });
  const promise = pending.finally(() => {
    if (pendingByTaskKey.get(pendingKey) === entry) {
      pendingByTaskKey.delete(pendingKey);
    }
    maybeStopProjectMonitoring(resolved);
  });
  entry = {
    promise,
    resolve: resolveTask,
    reject: rejectTask,
    projectId: resolved,
    taskKey,
    expectedId: options?.taskId,
    startedAt,
    budgetMs,
    lastSeenAt: startedAt,
    lastStatus: null,
  };
  pendingByTaskKey.set(pendingKey, entry);
  return promise;
}

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    closeAllTaskMonitoring(new Error("task monitor reloaded"));
  });
}
