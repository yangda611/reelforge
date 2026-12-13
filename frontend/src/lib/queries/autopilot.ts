// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import {
  BackendStatusError,
  errorFromBackendBody,
  jsonWithBackendError,
} from "@/lib/api-errors";
import { p } from "@/lib/api-path";
import { queryKeys } from "@/lib/query-keys";
import { supportsApiContractV2 } from "@/lib/runtime-config";
import type { ErrorResponse, OkResponse } from "@/types/api";

export type AutopilotStatus =
  | "phase1_running"
  | "awaiting_asset_review"
  | "phase2_running"
  | "paused"
  | "completed"
  | "failed"
  | "cancelled";

export interface AutopilotOptions {
  mode: "two_stage" | "full_auto";
  video_backend?: string | null;
  resolution?: string | null;
  ratio?: string | null;
  max_segment_seconds: number;
  max_retries: number;
  max_concurrent_videos: number;
  max_concurrent_assets: number;
  add_subtitles: boolean;
  add_bgm: boolean;
  use_director_render: boolean;
  force_regenerate_videos: boolean;
  target_beat_numbers?: number[];
  skip_compose?: boolean;
}

export interface AutopilotAssetCount {
  ready: number;
  total: number;
}

export interface AutopilotAssetSummary {
  portraits: AutopilotAssetCount;
  identities: AutopilotAssetCount;
  scenes: AutopilotAssetCount;
  props: AutopilotAssetCount;
  failed_count: number;
}

export interface AutopilotFailedItem {
  kind: string;
  name?: string;
  label?: string;
  beat_number?: number;
  error: string;
  category?: string;
  retryable?: boolean;
}

export interface AutopilotProgress {
  message?: string;
  asset_summary?: AutopilotAssetSummary;
  failed_items?: AutopilotFailedItem[];
  video_progress?: {
    completed: number;
    total: number;
    failed: number;
  };
  final_video_path?: string;
}

export interface AutopilotRun {
  run_id: string;
  project_id: string;
  episode: number;
  status: AutopilotStatus;
  phase: "phase1" | "review" | "phase2" | "done";
  current_step: string;
  mode: "two_stage" | "full_auto";
  options: AutopilotOptions;
  progress: AutopilotProgress;
  last_error: string;
  created_at: string;
  updated_at: string;
}

export interface AutopilotRunsPayload {
  project: string;
  runs: AutopilotRun[];
  summary: {
    total: number;
    running: number;
    awaiting_asset_review: number;
    paused: number;
    completed: number;
  };
}

export interface AutopilotStartPayload {
  mode?: "two_stage" | "full_auto";
  start_phase?: "phase1" | "phase2";
  video_backend?: string;
  resolution?: string;
  ratio?: string;
  max_segment_seconds?: number;
  max_retries?: number;
  max_concurrent_videos?: number;
  add_subtitles?: boolean;
  add_bgm?: boolean;
}

export interface AutopilotContinuePayload {
  mode?: "two_stage" | "full_auto";
  video_backend?: string;
  resolution?: string;
  ratio?: string;
  max_segment_seconds?: number;
  add_subtitles?: boolean;
  add_bgm?: boolean;
}

export interface BatchEpisodeVideoPayload {
  beat_numbers?: number[];
  only_missing?: boolean;
  resolution?: string;
  ratio?: string;
  video_backend?: string;
  use_director_render?: boolean;
}

export interface BatchVideoResultItem {
  beat_number: number;
  status: string;
  task_id?: string;
  task_key?: string;
  code?: string;
  reason?: string;
  error?: string;
  retryable?: boolean;
}

export interface BatchEpisodeVideoData {
  episode: number;
  autopilot_run?: AutopilotRun;
  target_beats?: number[];
  results?: BatchVideoResultItem[];
  enqueued?: Array<{ beat_number: number; task_id?: string; task_key?: string }>;
  skipped_beats?: number[];
  deferred_beats?: number[];
  errors?: Array<{
    beat_number: number;
    error: string;
    code?: string;
    reason?: string;
    retryable?: boolean;
  }>;
  invalid_beats?: Array<
    | number
    | { beat_number: number; reason?: string; error?: string; code?: string }
  >;
}

export interface BatchVideoIssueItem {
  beatNumber: number;
  reason: string;
  code?: string;
  retryable: boolean;
}

export interface BatchVideoClassification {
  total: number;
  ready: number[];
  enqueued: number[];
  deferred: number[];
  failed: BatchVideoIssueItem[];
  invalid: BatchVideoIssueItem[];
  retryableFailedBeats: number[];
}

export class BatchVideoCapacityLimitedError extends BackendStatusError {
  constructor(
    message: string,
    public readonly data?: Partial<BatchEpisodeVideoData> | null,
    body?: unknown,
  ) {
    super(message, 429, body);
    this.name = "BatchVideoCapacityLimitedError";
  }
}

const READY_RESULT_STATUSES = new Set([
  "ready",
  "skipped",
  "already_ready",
  "already_exists",
]);
const ENQUEUED_RESULT_STATUSES = new Set([
  "enqueued",
  "queued",
  "submitted",
  "running",
]);
const DEFERRED_RESULT_STATUSES = new Set([
  "deferred",
  "capacity_limited",
  "rate_limited",
  "pending_resubmit",
]);
const INVALID_RESULT_STATUSES = new Set([
  "invalid",
  "not_found",
  "out_of_range",
  "invalid_beat",
  "missing_prerequisites",
  "unsupported",
]);

function normalizeBeatNum(value: unknown): number | null {
  const num = Number(value);
  return Number.isInteger(num) && num > 0 ? num : null;
}

function classifySingleResult(
  item: BatchVideoResultItem,
): "ready" | "enqueued" | "deferred" | "invalid" | "failed" {
  const status = String(item.status ?? "").trim().toLowerCase();
  if (READY_RESULT_STATUSES.has(status)) return "ready";
  if (ENQUEUED_RESULT_STATUSES.has(status)) return "enqueued";
  if (DEFERRED_RESULT_STATUSES.has(status)) return "deferred";
  if (INVALID_RESULT_STATUSES.has(status)) return "invalid";
  return "failed";
}

/**
 * Partition a batch video submission response into mutually exclusive buckets:
 * ready (R), queued/deferred (Q = enqueued + deferred), failed (F), invalid (V).
 * When contract=2 `data.results` is present, it is the authoritative source.
 */
export function classifyBatchVideoSubmission(
  data: Partial<BatchEpisodeVideoData> | null | undefined,
): BatchVideoClassification {
  const ready: number[] = [];
  const enqueued: number[] = [];
  const deferred: number[] = [];
  const failed: BatchVideoIssueItem[] = [];
  const invalid: BatchVideoIssueItem[] = [];
  const seen = new Set<number>();

  if (Array.isArray(data?.results) && data.results.length > 0) {
    for (const item of data.results) {
      const beatNumber = normalizeBeatNum(item.beat_number);
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      const bucket = classifySingleResult(item);
      if (bucket === "ready") {
        ready.push(beatNumber);
      } else if (bucket === "enqueued") {
        enqueued.push(beatNumber);
      } else if (bucket === "deferred") {
        deferred.push(beatNumber);
      } else if (bucket === "invalid") {
        invalid.push({
          beatNumber,
          reason: String(item.reason ?? item.error ?? item.code ?? "").trim(),
          code: item.code,
          retryable: false,
        });
      } else {
        failed.push({
          beatNumber,
          reason: String(item.error ?? item.reason ?? item.code ?? "").trim(),
          code: item.code,
          retryable: item.retryable !== false,
        });
      }
    }
  } else {
    for (const entry of data?.enqueued ?? []) {
      const beatNumber = normalizeBeatNum(entry?.beat_number);
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      enqueued.push(beatNumber);
    }
    for (const entry of data?.deferred_beats ?? []) {
      const beatNumber = normalizeBeatNum(entry);
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      deferred.push(beatNumber);
    }
    for (const entry of data?.invalid_beats ?? []) {
      const beatNumber = normalizeBeatNum(
        typeof entry === "number" ? entry : entry?.beat_number,
      );
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      const detail = typeof entry === "number" ? null : entry;
      invalid.push({
        beatNumber,
        reason: String(detail?.reason ?? detail?.error ?? detail?.code ?? "").trim(),
        code: detail?.code,
        retryable: false,
      });
    }
    for (const entry of data?.errors ?? []) {
      const beatNumber = normalizeBeatNum(entry?.beat_number);
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      const isInvalidCode =
        typeof entry.code === "string" &&
        INVALID_RESULT_STATUSES.has(entry.code.trim().toLowerCase());
      if (isInvalidCode) {
        invalid.push({
          beatNumber,
          reason: String(entry.reason ?? entry.error ?? entry.code ?? "").trim(),
          code: entry.code,
          retryable: false,
        });
      } else {
        failed.push({
          beatNumber,
          reason: String(entry.error ?? entry.reason ?? entry.code ?? "").trim(),
          code: entry.code,
          retryable: entry.retryable !== false,
        });
      }
    }
    for (const entry of data?.skipped_beats ?? []) {
      const beatNumber = normalizeBeatNum(entry);
      if (beatNumber === null || seen.has(beatNumber)) continue;
      seen.add(beatNumber);
      ready.push(beatNumber);
    }
  }

  return {
    total: ready.length + enqueued.length + deferred.length + failed.length + invalid.length,
    ready,
    enqueued,
    deferred,
    failed,
    invalid,
    retryableFailedBeats: failed
      .filter((item) => item.retryable)
      .map((item) => item.beatNumber),
  };
}

function extractCapacityLimitedError(
  body: unknown,
  fallbackMessage: string,
): BatchVideoCapacityLimitedError | null {
  if (!body || typeof body !== "object") return null;
  const record = body as Record<string, unknown>;
  const data =
    record.data && typeof record.data === "object"
      ? (record.data as Record<string, unknown>)
      : null;
  const detail =
    record.detail && typeof record.detail === "object"
      ? (record.detail as Record<string, unknown>)
      : null;
  const code =
    record.code ??
    record.error_code ??
    data?.code ??
    data?.error_code ??
    detail?.code ??
    detail?.error_code;
  if (code !== "batch_video_capacity_limited") return null;
  const message =
    (typeof record.error === "string" && record.error.trim()) ||
    (typeof detail?.message === "string" && detail.message.trim()) ||
    (typeof record.detail === "string" && record.detail.trim()) ||
    fallbackMessage;
  return new BatchVideoCapacityLimitedError(
    message,
    (data as Partial<BatchEpisodeVideoData> | null) ??
      (detail as Partial<BatchEpisodeVideoData> | null),
    body,
  );
}

export function isAutopilotActive(status?: AutopilotStatus | null): boolean {
  return status === "phase1_running" || status === "phase2_running";
}

export function useProjectAutopilotRuns(project: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.autopilotRuns(project),
    queryFn: ({ signal }) =>
      api
        .get(p`api/v1/projects/${project}/autopilot/runs`, { signal })
        .json<OkResponse<AutopilotRunsPayload>>(),
    enabled: !!project && enabled,
    refetchInterval: (query) => {
      const runs = query.state.data?.data?.runs ?? [];
      return runs.some((r) => isAutopilotActive(r.status)) ? 3000 : false;
    },
    refetchIntervalInBackground: false,
  });
}

export function useEpisodeAutopilot(project: string, episode: number, enabled = true) {
  const qc = useQueryClient();
  const prevStatusRef = useRef<AutopilotStatus | null>(null);

  const query = useQuery({
    queryKey: queryKeys.autopilotEpisode(project, episode),
    queryFn: ({ signal }) =>
      api
        .get(p`api/v1/projects/${project}/autopilot/episodes/${episode}`, { signal })
        .json<OkResponse<AutopilotRun | null>>(),
    enabled: !!project && episode > 0 && enabled,
    refetchInterval: (q) => {
      const status = q.state.data?.data?.status;
      return isAutopilotActive(status) ? 2500 : false;
    },
    refetchIntervalInBackground: false,
  });

  const currentStatus = query.data?.data?.status ?? null;
  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = currentStatus;
    if (!prev || prev === currentStatus) return;
    if (
      currentStatus === "awaiting_asset_review" ||
      currentStatus === "completed" ||
      currentStatus === "paused"
    ) {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.episodes(project) });
      qc.invalidateQueries({ queryKey: queryKeys.episodeDetail(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.characters(project) });
      qc.invalidateQueries({ queryKey: queryKeys.scenes(project) });
      qc.invalidateQueries({ queryKey: queryKeys.props(project) });
      qc.invalidateQueries({ queryKey: queryKeys.beats(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.script(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.finalVideo(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.pipelineStatus(project) });
    }
  }, [currentStatus, episode, project, qc]);

  return query;
}

export function useStartEpisodeAutopilot(project: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      episode,
      body,
    }: {
      episode: number;
      body?: AutopilotStartPayload;
    }) =>
      jsonWithBackendError<OkResponse<AutopilotRun> | ErrorResponse>(
        api.post(p`api/v1/projects/${project}/autopilot/episodes/${episode}/start`, {
          json: body ?? { mode: "two_stage" },
          throwHttpErrors: false,
        }),
      ),
    onSuccess: (_res, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, vars.episode) });
    },
  });
}

export function useBatchStartAutopilot(project: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: AutopilotStartPayload & { episodes: number[] }) =>
      jsonWithBackendError<
        OkResponse<{ runs: AutopilotRun[]; count: number }> | ErrorResponse
      >(
        api.post(p`api/v1/projects/${project}/autopilot/batch-start`, {
          json: body,
          throwHttpErrors: false,
        }),
      ),
    onSuccess: (_res, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      for (const ep of vars.episodes) {
        qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, ep) });
      }
    },
  });
}

export function useContinueEpisodeAutopilot(project: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      episode,
      body,
    }: {
      episode: number;
      body?: AutopilotContinuePayload;
    }) =>
      jsonWithBackendError<OkResponse<AutopilotRun> | ErrorResponse>(
        api.post(p`api/v1/projects/${project}/autopilot/episodes/${episode}/continue`, {
          json: body ?? {},
          throwHttpErrors: false,
        }),
      ),
    onSuccess: (_res, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, vars.episode) });
    },
  });
}

export function usePauseEpisodeAutopilot(project: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (episode: number) =>
      jsonWithBackendError<OkResponse<AutopilotRun> | ErrorResponse>(
        api.post(p`api/v1/projects/${project}/autopilot/episodes/${episode}/pause`, {
          throwHttpErrors: false,
        }),
      ),
    onSuccess: (_res, episode) => {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, episode) });
    },
  });
}

export function useCancelEpisodeAutopilot(project: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      episode,
      cancelEpisodeTasks = true,
    }: {
      episode: number;
      cancelEpisodeTasks?: boolean;
    }) =>
      jsonWithBackendError<OkResponse<AutopilotRun> | ErrorResponse>(
        api.post(p`api/v1/projects/${project}/autopilot/episodes/${episode}/cancel`, {
          json: { cancel_episode_tasks: cancelEpisodeTasks },
          throwHttpErrors: false,
        }),
      ),
    onSuccess: (_res, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, vars.episode) });
    },
  });
}

export function useBatchGenerateEpisodeVideos(project: string, episode: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (
      body: BatchEpisodeVideoPayload,
    ): Promise<OkResponse<BatchEpisodeVideoData> | ErrorResponse> => {
      const response = await api.post(
        p`api/v1/projects/${project}/episodes/${episode}/videos/batch-generate`,
        {
          json: body,
          ...(supportsApiContractV2("batch_video")
            ? { searchParams: { contract: 2 } }
            : {}),
          throwHttpErrors: false,
        },
      );
      const parsedBody = await response.json().catch(() => null);
      if (!response.ok) {
        if (response.status === 429) {
          const capErr = extractCapacityLimitedError(
            parsedBody,
            response.statusText,
          );
          if (capErr) throw capErr;
        }
        const parsedError = errorFromBackendBody(
          response.status,
          parsedBody,
          response.statusText,
        );
        if (parsedError) throw parsedError;
        throw new BackendStatusError(
          response.statusText || `HTTP ${response.status}`,
          response.status,
          parsedBody,
        );
      }
      return parsedBody as OkResponse<BatchEpisodeVideoData> | ErrorResponse;
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.beats(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotRuns(project) });
      qc.invalidateQueries({ queryKey: queryKeys.autopilotEpisode(project, episode) });
      qc.invalidateQueries({ queryKey: queryKeys.pipelineStatus(project) });
    },
  });
}
