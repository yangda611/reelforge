// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { QueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import { useAuthStore } from "@/stores/auth-store";
import { useAppStore } from "@/stores/app-store";
import { queryKeys } from "@/lib/query-keys";
import { api, handleSessionExpired } from "@/lib/api";
import { supportsApiContractV2 } from "@/lib/runtime-config";
import { SESSION_EXPIRED_EVENT } from "@/lib/session-expiry";
import { createEventBus } from "./event-bus";
import { EventBusContext } from "./event-bus-context";
import { createStreamClient } from "./stream-client";
import { useTaskCenterStore } from "./store";
import { TASK_TYPES } from "@/lib/task-types";
import { isTerminal, displayLabel } from "./derivations";
import { taskErrorMessage } from "./task-errors";
import type { TaskState } from "./types";
import { publishTaskDeletion, publishTaskState, rejectProjectTaskWaiters } from "@/api/tasks";
import { TaskFeed, taskVersion, type TaskSnapshot } from "./task-feed";
import { invalidateTaskResult, runTaskEffectOnce } from "./task-effects";
import { readProjectTaskSnapshot, registerProjectTaskReader, TaskAccessError } from "./task-transport";

const PRUNE_INTERVAL_MS = 5 * 60 * 1000;
const POLLING_FALLBACK_INTERVAL_MS = 5000;
// A terminal task whose completion is older than this is treated as a replay,
// not a fresh transition — no toast, no auto-expand. Covers the case where
// the user returns from a long idle / sleep and the stream replays or the
// hydrate returns an old-but-unseen terminal task.
const TOAST_FRESHNESS_MS = 2 * 60 * 1000;

function characterNameFromScope(scope: string | null | undefined): string | null {
  const parts = String(scope ?? "").split(":");
  if (parts[0] !== "character") return null;
  return parts[1] || null;
}

function isCharacterIdentitiesQuery(projectId: string, queryKey: readonly unknown[]): boolean {
  return (
    queryKey.length >= 5 &&
    queryKey[0] === "projects" &&
    queryKey[1] === projectId &&
    queryKey[2] === "characters" &&
    queryKey[4] === "identities"
  );
}

function invalidateCompletedAssetQueries(
  queryClient: QueryClient,
  projectId: string,
  task: TaskState,
): void {
  if (task.status !== "completed") return;
  const invalidate = (key: readonly unknown[]) => invalidateTaskResult(queryClient, projectId, task.task_id, key);

  if (
    task.task_type === TASK_TYPES.SCRIPT_WRITER ||
    task.task_type === TASK_TYPES.LITERAL_SCRIPT_WRITER
  ) {
    if (task.episode > 0) {
      invalidate(queryKeys.script(projectId, task.episode));
      invalidate(queryKeys.beats(projectId, task.episode));
      invalidate(queryKeys.episodeDetail(projectId, task.episode));
      invalidate(queryKeys.scenes(projectId));
      invalidate(queryKeys.props(projectId));
      // 拆镜是 beat_count 从 0 变成 N 的那一步，分集列表的镜头数角标读它。
      invalidate(queryKeys.episodes(projectId));
      // 拆镜整集重写 beats，身份/场景/道具的引用关系随之改变。资产索引挂在项目级
      // key 上，逐集失效 beats 够不着它；而 staleTime 只标记陈旧、不会自动重取，
      // 停在资产详情不动的用户会一直看着旧的使用位置。
      invalidate(queryKeys.assetReferences(projectId));
      invalidate(queryKeys.pipelineStatus(projectId));
    }
    return;
  }

  if (task.task_type === "build_characters") {
    invalidate(queryKeys.characters(projectId));
    return;
  }

  if (task.task_type === TASK_TYPES.IDENTITY_PLANNER) {
    invalidate(queryKeys.characters(projectId));
    queryClient.invalidateQueries({
      predicate: (query) => isCharacterIdentitiesQuery(projectId, query.queryKey),
    });
    invalidate(queryKeys.episodes(projectId));
    if (task.episode > 0) {
      invalidate(queryKeys.episodeDetail(projectId, task.episode));
    }
    return;
  }

  if (task.task_type === "character_portrait") {
    const characterName = characterNameFromScope(task.scope);
    if (characterName && task.scope?.includes(":identity_portrait:")) {
      invalidate(queryKeys.identities(projectId, characterName));
    } else {
      invalidate(queryKeys.characters(projectId));
    }
    return;
  }

  if (task.task_type === "identity_image") {
    const characterName = characterNameFromScope(task.scope);
    if (characterName) {
      invalidate(queryKeys.identities(projectId, characterName));
    }
    return;
  }

  if (
    task.task_type === "build_scenes" ||
    task.task_type === "scene_reference_asset" ||
    task.task_type === "stage_asset"
  ) {
    invalidate(queryKeys.scenes(projectId));
    return;
  }

  if (
    task.task_type === "build_props" ||
    task.task_type === "prop_reference_asset"
  ) {
    invalidate(queryKeys.props(projectId));
    return;
  }

  if (
    task.task_type !== "episode_scene_planner" &&
    task.task_type !== "episode_prop_planner"
  ) {
    return;
  }

  if (task.task_type === "episode_scene_planner") {
    invalidate(queryKeys.scenes(projectId));
    if (task.episode > 0) {
      invalidate(queryKeys.beats(projectId, task.episode));
      invalidate(queryKeys.script(projectId, task.episode));
      invalidate(queryKeys.assetReferences(projectId));
    }
  } else {
    invalidate(queryKeys.props(projectId));
  }
  invalidate(queryKeys.episodes(projectId));
  if (task.episode > 0) {
    invalidate(queryKeys.episodeDetail(projectId, task.episode));
  }
}

function invalidateCreditQueries(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: queryKeys.creditSummary() });
  queryClient.invalidateQueries({ queryKey: ["credits", "transactions"] });
}

function isTypingInForm(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return false;
}

export function TaskCenterProvider({
  children,
  projectId,
}: {
  children: ReactNode;
  projectId: string | null;
}) {
  const { t } = useTranslation();
  // Gate on `username` instead of `apiKey`: the SPA is now cookie-backed and
  // no longer persists a raw credential. Presence of a username signals a
  // completed login; the HttpOnly cookie carries the real credential.
  const username = useAuthStore((s) => s.username);
  const queryClient = useQueryClient();
  const bus = useMemo(createEventBus, []);
  const pollIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const activeSessionRef = useRef<{ username: string; projectId: string } | null>(null);
  const terminalRunsRef = useRef(new Set<string>());
  const tRef = useRef(t);
  tRef.current = t;

  // Keyboard shortcut ⌘J / Ctrl+J
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "j")) return;
      if (isTypingInForm(e.target)) return;
      e.preventDefault();
      const current = useAppStore.getState().taskPanelOpen;
      useAppStore.getState().setTaskPanelOpen(!current);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Pruning tick
  useEffect(() => {
    const id = setInterval(() => useTaskCenterStore.getState().prune(), PRUNE_INTERVAL_MS);
    return () => clearInterval(id);
  }, []);

  // Main lifecycle: hydrate-first, then open stream with snapshot=false.
  // Deps exclude `t` so language change doesn't tear down the connection.
  useEffect(() => {
    if (!username || !projectId) {
      const previous = activeSessionRef.current;
      activeSessionRef.current = null;
      useTaskCenterStore.getState().reset();
      if (!username) terminalRunsRef.current.clear();
      queryClient.removeQueries({ queryKey: queryKeys.tasks() });
      if (previous) {
        queryClient.removeQueries({ queryKey: queryKeys.tasks(previous.projectId) });
      }
      return;
    }

    const previous = activeSessionRef.current;
    if (previous && previous.username !== username) {
      queryClient.removeQueries({ queryKey: queryKeys.tasks(previous.projectId) });
      terminalRunsRef.current.clear();
    }
    activeSessionRef.current = { username, projectId };
    useTaskCenterStore.getState().setProject(projectId);

    let cancelled = false;
    let denied = false;
    let haveSnapshot = false;
    let client: ReturnType<typeof createStreamClient> | null = null;
    let inFlight: AbortController | null = null;
    let cursor: bigint | null = null;
    const versioned = supportsApiContractV2("tasks");
    const feed = new TaskFeed(projectId, versioned);
    const cacheKey = queryKeys.tasks(projectId);
    const streamPath = "/api/v1/projects/" + encodeURIComponent(projectId) + "/tasks/stream";

    const response = () => ({
      ok: true as const,
      data: Array.from(feed.rows.values()),
      snapshot_version: cursor?.toString(),
    });

    const publishRows = () => {
      useTaskCenterStore.getState().replace(feed.rows.values());
      queryClient.setQueryData(cacheKey, response());
    };

    const publishUpdate = (task: TaskState, previous: TaskState | null, historical: boolean) => {
      publishTaskState(task, projectId);
      bus.emit({ type: "task_updated", task, previous });
      const sameRun = previous && (!task.task_id || !previous.task_id || previous.task_id === task.task_id);
      const sawRunning = sameRun && !isTerminal(previous);
      if (!isTerminal(task)) {
        if (!historical && !sameRun) invalidateCreditQueries(queryClient);
        return;
      }
      const run = JSON.stringify([projectId, task.task_id || task.task_key, task.task_id ? null : task.created_at]);
      const seen = terminalRunsRef.current;
      if (seen.has(run)) return;
      seen.add(run);
      if (seen.size > 2_000) {
        const oldest = seen.values().next().value;
        if (oldest) seen.delete(oldest);
      }
      if (historical) return;
      const completedAt = Date.parse(task.completed_at);
      const fresh = Number.isNaN(completedAt) || Date.now() - completedAt < TOAST_FRESHNESS_MS;
      if (!sawRunning && !fresh) return;
      invalidateCreditQueries(queryClient);
      invalidateCompletedAssetQueries(queryClient, projectId, task);
      if (!sawRunning || !fresh) return;
      if (task.status === "completed") {
        bus.emit({ type: "task_complete", task, previous });
        runTaskEffectOnce(queryClient, projectId, task.task_id, ["terminalToast"], () => {
          toast.success(tRef.current("taskCenter.toast.completed", { label: displayLabel(task, tRef.current) }));
        });
      } else if (task.status === "failed") {
        bus.emit({ type: "task_failed", task, previous });
        runTaskEffectOnce(queryClient, projectId, task.task_id, ["terminalToast"], () => {
          toast.error(tRef.current("taskCenter.toast.failed", {
            label: displayLabel(task, tRef.current),
            error: taskErrorMessage(task, tRef.current),
          }));
        });
      }
    };

    const reconcile = (snapshot: TaskSnapshot, requestedAt: number) => {
      const result = feed.reconcile(snapshot, requestedAt);
      if (!result) return;
      const version = taskVersion(snapshot.snapshot_version);
      if (version !== null && (cursor === null || version > cursor)) cursor = version;
      publishRows();
      for (const { task, previous } of result.updates) publishUpdate(task, previous, !haveSnapshot);
      for (const key of result.removed) bus.emit({ type: "task_removed", taskKey: key });
      haveSnapshot = true;
      useTaskCenterStore.getState().markHydrated();
    };

    const stopPolling = () => {
      if (pollIntervalRef.current) clearInterval(pollIntervalRef.current);
      pollIntervalRef.current = null;
    };

    const deny = (sessionLost: boolean) => {
      if (denied || cancelled) return;
      denied = true;
      inFlight?.abort();
      client?.close();
      stopPolling();
      feed.rows.clear();
      publishRows();
      useTaskCenterStore.getState().setHealth("failed");
      rejectProjectTaskWaiters(projectId, new TaskAccessError(sessionLost ? 401 : 403));
      if (sessionLost) void handleSessionExpired();
    };

    const hydrate = async () => {
      if (cancelled || denied) return response();
      inFlight?.abort();
      const request = new AbortController();
      inFlight = request;
      const requestedAt = feed.beginSnapshot();
      try {
        const result = await readProjectTaskSnapshot(projectId, request.signal);
        if (!cancelled && !denied && !request.signal.aborted && inFlight === request) {
          reconcile({ tasks: result.data, snapshot_version: result.snapshot_version }, requestedAt);
        }
        return response();
      } catch (error) {
        if (!cancelled && !request.signal.aborted && error instanceof TaskAccessError) deny(error.status === 401);
        if (!request.signal.aborted && !cancelled) throw error;
        return response();
      } finally {
        if (inFlight === request) inFlight = null;
      }
    };

    const refresh = () => void hydrate().catch(() => undefined);
    const sessionEnded = () => deny(false);
    window.addEventListener(SESSION_EXPIRED_EVENT, sessionEnded);
    window.addEventListener("region-switch", sessionEnded);
    const unregisterReader = registerProjectTaskReader(projectId, hydrate);
    const startPolling = () => {
      if (pollIntervalRef.current || denied) return;
      refresh();
      pollIntervalRef.current = setInterval(refresh, POLLING_FALLBACK_INTERVAL_MS);
    };

    void (async () => {
      await queryClient.cancelQueries({ queryKey: cacheKey, exact: true });
      if (cancelled) return;
      await hydrate().catch(() => undefined);
      if (cancelled || denied) return;

      client = createStreamClient({
        streamPath,
        snapshotQueryParam: true,
        contractV2: versioned,
        retryInitialFailures: true,
        after: () => cursor?.toString(),
        checkSession: async () => {
          try {
            const result = await api.get("api/v1/auth/me", {
              cache: "no-store",
              retry: 0,
              throwHttpErrors: false,
            });
            if (result.status === 401 || result.status === 403) {
              if (!cancelled) deny(true);
              return false;
            }
            return result.ok ? true : null;
          } catch {
            return null;
          }
        },
        onAuthRevoked: () => deny(true),
        onUnrecoverable: refresh,
        onOpened: refresh,
        onSnapshot: (snapshot, resetCursor) => {
          if (resetCursor) {
            inFlight?.abort();
            feed.reset();
            cursor = null;
            haveSnapshot = false;
          }
          reconcile(snapshot, feed.beginSnapshot());
        },
        onEvent: (task, source) => {
          const change = feed.accept(task);
          if (!change) {
            if (versioned && task.project_id === projectId && taskVersion(task.version) !== null && isTerminal(task)) {
              // A replay can complete a waiter for an older run while the
              // visible slot already belongs to the next run.
              publishTaskState(task, projectId, true);
            }
            return;
          }
          publishRows();
          publishUpdate(change.task, change.previous, !haveSnapshot || (!versioned && source === "snapshot" && !change.previous));
        },
        onDelete: (_key, deletion) => {
          if (!deletion) {
            // A legacy key alone cannot identify the deleted run.
            refresh();
          } else {
            if (feed.delete(deletion)) {
              publishRows();
              bus.emit({ type: "task_removed", taskKey: deletion.task_key });
            }
            publishTaskDeletion(projectId, deletion);
          }
        },
        onHealth: (health) => useTaskCenterStore.getState().setHealth(health),
        onPollingStart: startPolling,
        onPollingStop: stopPolling,
      });
      client.start();
    })();

    return () => {
      cancelled = true;
      window.removeEventListener(SESSION_EXPIRED_EVENT, sessionEnded);
      window.removeEventListener("region-switch", sessionEnded);
      inFlight?.abort();
      unregisterReader();
      client?.close();
      stopPolling();
      useTaskCenterStore.getState().reset();
    };
  }, [username, projectId, queryClient, bus]);

  return <EventBusContext.Provider value={bus}>{children}</EventBusContext.Provider>;
}
