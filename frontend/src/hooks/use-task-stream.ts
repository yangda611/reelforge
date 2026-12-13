// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useRef, useState, useCallback } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { useAuthStore } from "@/stores/auth-store";
import {
  backendErrorCodeToastMessage,
  backendErrorToastMessage,
  errorFromBackendBody,
  humanizeTaskError,
} from "@/lib/api-errors";
import { SESSION_EXPIRED_EVENT } from "@/lib/session-expiry";
import { p } from "@/lib/api-path";
import { handleSessionExpired } from "@/lib/api";
import { supportsApiContractV2 } from "@/lib/runtime-config";
import { currentTaskText, taskLogLinesOf } from "@/task-center/derivations";
import { acceptsTaskUpdate, isTerminalStatus, taskVersion } from "@/task-center/task-feed";
import { createStreamClient } from "@/task-center/stream-client";
import { readTaskState, TaskAccessError } from "@/task-center/task-transport";
import { invalidateTaskResult, runTaskEffectOnce } from "@/task-center/task-effects";
import { publishTaskState } from "@/api/tasks";
import type { TaskStatus, TaskStreamEvent } from "@/types/task";

interface UseTaskStreamOptions {
  taskType: string;
  /** Route project id. */
  project: string;
  episode: number;
  beatNum?: number;
  scope?: string;
  taskId?: string | null;
  previousTaskIds?: ReadonlySet<string | undefined>;
  enabled?: boolean;
  onComplete?: (result: unknown) => void;
  onError?: (error: string) => void;
  invalidateKeys?: QueryKey[];
  showCompleteToast?: boolean;
}

interface TaskStreamState {
  status: "idle" | TaskStatus;
  progress: number;
  currentTask: string;
  result: unknown | null;
  error: string | null;
  logs: string[];
}

const IDLE: TaskStreamState = { status: "idle", progress: 0, currentTask: "", result: null, error: null, logs: [] };

export function useTaskStream(options: UseTaskStreamOptions): TaskStreamState {
  const {
    taskType,
    project,
    episode,
    beatNum,
    scope,
    taskId,
    previousTaskIds,
    enabled = true,
    invalidateKeys,
    showCompleteToast = true,
  } = options;

  const { t } = useTranslation();
  const queryClient = useQueryClient();
  // Cookie-backed auth: the SPA does not persist a raw credential. Gate
  // on `username` (set once /auth/login succeeds) to know we're logged in;
  // the EventSource connection carries the HttpOnly cookie automatically
  // when opened with `withCredentials: true`.
  const username = useAuthStore((s) => s.username);
  const eventSourceRef = useRef<EventSource | null>(null);

  // Store callbacks in refs to avoid reconnection thrashing
  // when consumers pass inline arrow functions
  const onCompleteRef = useRef(options.onComplete);
  onCompleteRef.current = options.onComplete;
  const onErrorRef = useRef(options.onError);
  onErrorRef.current = options.onError;
  const invalidateKeysRef = useRef(invalidateKeys);
  invalidateKeysRef.current = invalidateKeys;

  const streamKey = JSON.stringify([project, taskType, episode, beatNum, scope, taskId]);
  const [observation, setObservation] = useState({ key: streamKey, value: IDLE });
  const state = observation.key === streamKey ? observation.value : IDLE;

  const cleanup = useCallback(() => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
    }
  }, []);

  const taskErrorMessage = useCallback(
    (data: Pick<TaskStreamEvent, "error" | "error_code">, fallback: string) => {
      const message = data.error || fallback;
      const localized = backendErrorCodeToastMessage(data.error_code, message, t);
      if (localized) return localized;
      const status = data.error_code === "INSUFFICIENT_CREDITS" ? 402 : 409;
      const parsed = data.error_code
        ? errorFromBackendBody(
            status,
            {
              ok: false,
              error: message,
              data: { error_code: data.error_code },
            },
            message,
          )
        : null;
      if (parsed) return backendErrorToastMessage(parsed, t);
      return humanizeTaskError(message, t);
    },
    [t],
  );
  const tRef = useRef(t);
  tRef.current = t;
  const taskErrorMessageRef = useRef(taskErrorMessage);
  taskErrorMessageRef.current = taskErrorMessage;

  useEffect(() => {
    if (!enabled || !username) {
      cleanup();
      return;
    }
    setObservation((old) =>
      old.key === streamKey && old.value === IDLE ? old : { key: streamKey, value: IDLE },
    );

    const setState = (update: TaskStreamState | ((old: TaskStreamState) => TaskStreamState)) => {
      setObservation((old) => ({
        key: streamKey,
        value: typeof update === "function" ? update(old.key === streamKey ? old.value : IDLE) : update,
      }));
    };

    const params = new URLSearchParams();
    if (beatNum !== undefined) params.set("beat_num", String(beatNum));
    if (scope) params.set("scope", scope);
    const base = p`/api/v1/projects/${project}/tasks/${taskType}/${episode}/stream`;
    const taskPath = base.slice(1, -"/stream".length);
    let disposed = false;
    let previous: TaskStreamEvent | undefined;
    let pinnedTaskId = taskId;
    let terminal = false;
    let request: AbortController | undefined;
    let poll: ReturnType<typeof setInterval> | undefined;
    let notFoundTimer: ReturnType<typeof setTimeout> | undefined;
    let missingSince: number | undefined;
    let cursor: string | undefined;
    let versionedClient: ReturnType<typeof createStreamClient> | undefined;
    const stop = () => {
      terminal = true;
      request?.abort();
      if (poll !== undefined) clearInterval(poll);
      if (notFoundTimer !== undefined) clearTimeout(notFoundTimer);
      versionedClient?.close();
      cleanup();
    };

    const applyTask = (data: TaskStreamEvent) => {
      if (disposed || terminal || (data.project_id && data.project_id !== project) ||
          (data.task_id && pinnedTaskId && data.task_id !== pinnedTaskId) ||
          (!pinnedTaskId && data.task_id && previousTaskIds?.has(data.task_id)) ||
          !acceptsTaskUpdate(previous, data)) return;
        previous = data;
        missingSince = undefined;
        if (notFoundTimer !== undefined) clearTimeout(notFoundTimer);
        pinnedTaskId ??= data.task_id;
        const version = taskVersion(data.version);
        if (version !== null && (cursor === undefined || version > BigInt(cursor))) cursor = version.toString();
        const currentTask = currentTaskText({ ...data, status: data.status }, tRef.current);
        setState({
          status: data.status,
          progress: data.progress ?? 0,
          currentTask,
          result: data.result ?? null,
          error: data.error ?? null,
          logs: taskLogLinesOf(data, tRef.current),
        });

        if (isTerminalStatus(data.status)) stop();
        if (data.status === "completed") {
          if (invalidateKeysRef.current) {
            invalidateKeysRef.current.forEach((key) =>
              invalidateTaskResult(queryClient, project, pinnedTaskId ?? undefined, key),
            );
          }
          if (showCompleteToast) {
            // 用本地化后的那份，不是 data.current_task —— run_core 收尾时固定写
            // current_task="完成"，直接回显就是英文界面里的一处中文。currentTaskText
            // 已经把这个终态哨兵换成了状态词条；它为空（后端没给文案）时也要走词条，
            // 硬编码的 "Task completed" 在中文界面同样是错的。
            runTaskEffectOnce(queryClient, project, pinnedTaskId ?? undefined, ["terminalToast"], () => {
              toast.success(currentTask || tRef.current("taskCenter.status.completed"));
            });
          }
          onCompleteRef.current?.(data.result);
        } else if (data.status === "failed") {
          const message = taskErrorMessageRef.current(data, "Task failed");
          runTaskEffectOnce(queryClient, project, pinnedTaskId ?? undefined, ["terminalToast"], () => toast.error(message));
          onErrorRef.current?.(message);
        } else if (data.status === "cancelled") {
          const message = taskErrorMessageRef.current(data, "Task cancelled");
          runTaskEffectOnce(queryClient, project, pinnedTaskId ?? undefined, ["terminalToast"], () => toast.error(message));
          onErrorRef.current?.(message);
        }
        return true;
    };

    if (supportsApiContractV2("tasks")) {
      if (taskId) params.set("task_id", taskId);
      const terminalMissing = () => {
        if (disposed || terminal) return;
        stop();
        const message = tRef.current("common.queryLoadFailed");
        setState((old) => ({ ...old, status: "failed", error: message }));
        onErrorRef.current?.(message);
      };
      const revoked = () => {
        terminalMissing();
        void handleSessionExpired();
      };
      const observe = (data: Parameters<typeof publishTaskState>[0] & TaskStreamEvent) => {
        if (data.project_id !== project || !data.task_id || !data.task_key || taskVersion(data.version) === null ||
            (pinnedTaskId && data.task_id !== pinnedTaskId)) return;
        if (applyTask(data)) publishTaskState(data, project);
      };
      const refresh = async () => {
        if (terminal || disposed) return;
        request?.abort();
        const controller = new AbortController();
        request = controller;
        const filters = new URLSearchParams(params);
        if (pinnedTaskId) filters.set("task_id", pinnedTaskId);
        try {
          const data = await readTaskState(taskPath, filters, controller.signal, true);
          if (controller.signal.aborted || disposed || terminal) return;
          if (data.data) observe(data.data);
          else if (data.reason === "deleted" || data.reason === "expired") terminalMissing();
          else if (data.reason === "not_found") {
            missingSince ??= Date.now();
            if (Date.now() - missingSince >= 10_000) terminalMissing();
            else {
              if (notFoundTimer !== undefined) clearTimeout(notFoundTimer);
              notFoundTimer = setTimeout(() => void refresh(), 2_000);
            }
          }
        } catch (error) {
          if (controller.signal.aborted || disposed) return;
          if (error instanceof TaskAccessError) {
            if (error.status === 401) revoked();
            else terminalMissing();
          }
        }
      };
      versionedClient = createStreamClient({
        streamPath: base,
        contractV2: true,
        retryInitialFailures: true,
        searchParams: params,
        after: () => cursor,
        onOpened: () => void refresh(),
        onEvent: observe,
        onSnapshot: (snapshot, resetCursor) => {
          if (resetCursor) previous = undefined;
          for (const item of snapshot.tasks) observe(item);
          if (!terminal) cursor = taskVersion(snapshot.snapshot_version)?.toString() ?? cursor;
          if (resetCursor) void refresh();
        },
        onDelete: (_key, event) => {
          if (event?.task_id && event.task_id === pinnedTaskId &&
              (taskVersion(event.version) ?? -1n) > (taskVersion(previous?.version) ?? -1n)) terminalMissing();
        },
        onHealth: () => undefined,
        onAuthRevoked: revoked,
        onPollingStart: () => {
          void refresh();
          poll = setInterval(() => void refresh(), 5_000);
        },
        onPollingStop: () => {
          if (poll !== undefined) clearInterval(poll);
          poll = undefined;
        },
      });
      window.addEventListener(SESSION_EXPIRED_EVENT, stop);
      window.addEventListener("region-switch", stop);
      void refresh().finally(() => { if (!terminal && !disposed) versionedClient?.start(); });
      return () => {
        disposed = true;
        window.removeEventListener(SESSION_EXPIRED_EVENT, stop);
        window.removeEventListener("region-switch", stop);
        stop();
      };
    }

    const qs = params.toString();
    const url = qs ? `${base}?${qs}` : base;
    const es = new EventSource(url, { withCredentials: true });
    eventSourceRef.current = es;
    const handleEvent = (e: MessageEvent) => {
      if (eventSourceRef.current !== es) return;
      try {
        applyTask(JSON.parse(e.data));
      } catch {
        // Ignore parse errors.
      }
    };

    es.addEventListener("submitting", handleEvent);
    es.addEventListener("queued", handleEvent);
    es.addEventListener("pending", handleEvent);
    es.addEventListener("starting", handleEvent);
    es.addEventListener("running", handleEvent);
    es.addEventListener("completed", handleEvent);
    es.addEventListener("failed", handleEvent);
    es.addEventListener("cancelled", handleEvent);

    // Backend emits a named `error` event with `{error: "Task not found"}`
    // when the stream's (type, project, episode, beat_num, scope) lookup
    // can't find a matching row. Previously this was unhandled, so the
    // EventSource would silently auto-reconnect in a tight loop against
    // a missing task — callers' `invalidateKeys` would never fire.
    // Treat it as a terminal failure so the UI unsticks.
    es.addEventListener("error", (e: MessageEvent) => {
      if (eventSourceRef.current !== es) return;
      try {
        const data = JSON.parse(e.data);
        const msg = data?.error || "Task not found";
        setState((prev) => ({ ...prev, status: "failed", error: msg }));
        stop();
        const message = taskErrorMessage(
          { error: msg, error_code: data?.error_code },
          "Task not found",
        );
        toast.error(message);
        onErrorRef.current?.(message);
      } catch {
        // Not a structured error event — likely just a plain network
        // error. Leave the default auto-reconnect behavior.
      }
    });
    es.addEventListener("auth_revoked", () => {
      if (eventSourceRef.current !== es) return;
      stop();
      void handleSessionExpired();
    });

    es.onerror = () => {
      if (eventSourceRef.current !== es || terminal || disposed) return;
      request?.abort();
      const controller = new AbortController();
      request = controller;
      const before = previous;
      // Legacy EventSource reconnects itself. A fresh GET distinguishes a
      // rejected request from a transient disconnect and catches terminal runs.
      void readTaskState(taskPath, params, controller.signal).then((response) => {
        if (!controller.signal.aborted && previous === before && response.data) applyTask(response.data);
      }, (error: unknown) => {
        if (controller.signal.aborted || !(error instanceof TaskAccessError)) return;
        stop();
        if (error.status === 401) void handleSessionExpired();
        const message = t("common.queryLoadFailed");
        setState((old) => ({ ...old, status: "failed", error: message }));
        onErrorRef.current?.(message);
      });
    };

    return () => {
      disposed = true;
      stop();
    };
  }, [
    enabled,
    username,
    taskType,
    project,
    episode,
    beatNum,
    scope,
    taskId,
    previousTaskIds,
    cleanup,
    queryClient,
    showCompleteToast,
    streamKey,
  ]);

  // Browser lifecycle teardown: fetch abort controllers do not affect
  // EventSource, so close the stream explicitly before region changes and as
  // soon as any HTTP client confirms that the session has expired.
  useEffect(() => {
    const handler = () => {
      if (eventSourceRef.current) {
        eventSourceRef.current.close();
        eventSourceRef.current = null;
      }
    };
    window.addEventListener("region-switch", handler);
    window.addEventListener(SESSION_EXPIRED_EVENT, handler);
    return () => {
      window.removeEventListener("region-switch", handler);
      window.removeEventListener(SESSION_EXPIRED_EVENT, handler);
    };
  }, []);

  return state;
}
