// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { createLazyFileRoute, useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import {
  AlertTriangle,
  ArrowUpRight,
  Download,
  FileText,
  Film,
  Loader2,
  RotateCcw,
  Subtitles,
} from "lucide-react";

import {
  ComposeMissingClipsError,
  useComposeEpisode,
  useFinalVideo,
  type ComposeEffectiveOptions,
  type ComposeSubtitleStatus,
} from "@/lib/queries/video";
import { useEpisodeBeats, useEpisodeDetail } from "@/lib/queries/episodes";
import { useProject, useUpdateProject } from "@/lib/queries/projects";
import { useTaskController } from "@/hooks/use-task-controller";
import { useBeatStates } from "@/hooks/use-beat-states";
import { queryKeys } from "@/lib/query-keys";
import { api } from "@/lib/api";
import {
  BackendStatusError,
  backendErrorToastMessage,
} from "@/lib/api-errors";
import { p } from "@/lib/api-path";
import { type StageId } from "@/lib/episode-stage-registry";
import {
  orientationForAspectRatio,
  type Orientation,
} from "@/lib/aspect-ratio";
import { EpisodeEmptyState } from "@/components/episode/episode-empty-state";
import { StageProgressPanel } from "@/components/stage-progress-panel";
import { Button } from "@/components/ui/button";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { cn } from "@/lib/utils";

type Resolution = "720x1280" | "1080x1920" | "1280x720" | "1920x1080";
type ResolutionTier = "720" | "1080";
type TFn = ReturnType<typeof useTranslation>["t"];
type BlockerStage = Exclude<StageId, "compose">;

function formatDuration(totalSeconds: number): string | null {
  if (!totalSeconds || totalSeconds <= 0) return null;
  const rounded = Math.round(totalSeconds);
  const m = Math.floor(rounded / 60);
  const s = rounded % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function resolutionLabel(resolution: Resolution): string {
  return resolutionTier(resolution) === "1080" ? "1080p" : "720p";
}

function resolutionTier(value: string | undefined | null): ResolutionTier {
  return value === "1080x1920" || value === "1920x1080" ? "1080" : "720";
}

function resolutionFor(tier: ResolutionTier, orientation: Orientation): Resolution {
  if (orientation === "landscape") {
    return tier === "1080" ? "1920x1080" : "1280x720";
  }
  return tier === "1080" ? "1080x1920" : "720x1280";
}

function resolutionOptions(orientation: Orientation): Resolution[] {
  return [resolutionFor("720", orientation), resolutionFor("1080", orientation)];
}

function MetaDot() {
  return <span className="text-muted-foreground/40">·</span>;
}

function isUnknownSaveOutcomeError(error: unknown): boolean {
  if (error instanceof BackendStatusError) {
    return error.status === 408 || error.status === 504;
  }
  if (error instanceof Error) {
    if (
      error.name === "TimeoutError" ||
      error.name === "AbortError" ||
      error instanceof TypeError
    ) {
      return true;
    }
    if (/\b(timeout|timed out|network|failed to fetch)\b/i.test(error.message)) {
      return true;
    }
  }
  return false;
}

function resolveSubtitleStatusFromResult(
  result: {
    subtitle_status?: unknown;
    subtitles_applied?: unknown;
  } | null,
  requestedSubtitles: boolean,
): ComposeSubtitleStatus | null {
  if (!result) return null;
  if (
    result.subtitle_status === "applied" ||
    result.subtitle_status === "no_cues" ||
    result.subtitle_status === "disabled"
  ) {
    return result.subtitle_status;
  }
  if (typeof result.subtitles_applied === "boolean") {
    if (result.subtitles_applied) return "applied";
    return requestedSubtitles ? "no_cues" : "disabled";
  }
  return null;
}

// ── InlineSwitch — lightweight toggle switch ────────────────────────

function InlineSwitch({
  checked,
  onChange,
  icon: Icon,
  label,
  disabled = false,
}: {
  checked: boolean;
  onChange: () => void;
  icon: React.ElementType;
  label: string;
  disabled?: boolean;
}) {
  return (
    <label
      className={cn(
        "inline-flex items-center gap-1.5",
        disabled ? "cursor-not-allowed opacity-50" : "cursor-pointer",
      )}
    >
      <span className="relative inline-flex h-4 w-7 shrink-0 items-center">
        <input
          type="checkbox"
          className="peer sr-only"
          checked={checked}
          disabled={disabled}
          onChange={onChange}
        />
        <span className="absolute inset-0 rounded-full bg-white/[0.1] transition-colors peer-checked:bg-primary/40" />
        <span className="absolute left-[2px] top-[2px] h-3 w-3 rounded-full bg-white/60 transition-all peer-checked:translate-x-3" />
      </span>
      <span className={cn(
        "flex items-center gap-1 text-[12px] transition-colors",
        checked ? "text-foreground" : "text-muted-foreground",
      )}>
        <Icon className="size-3" />
        {label}
      </span>
    </label>
  );
}

function ComposeTabContent() {
  const scope = Route.useParams();
  return <EpisodeCompose key={JSON.stringify([scope.project, scope.episode])} {...scope} />;
}

function EpisodeCompose({ project, episode }: { project: string; episode: string }) {
  const { t } = useTranslation();
  const epNum = parseInt(episode, 10);
  const composeEpisode = useComposeEpisode(project, epNum);
  const { counts } = useBeatStates(project, epNum);
  const beatsRes = useEpisodeBeats(project, epNum);
  const episodeRes = useEpisodeDetail(project, epNum);
  const projectConfigRes = useProject(project);
  const updateProject = useUpdateProject(project);
  const finalVideoRes = useFinalVideo(project, epNum);
  const canCompose = counts.compose.ready;
  const projectConfig = projectConfigRes.data?.data;
  const orientation = orientationForAspectRatio(projectConfig?.aspect_ratio) ?? "portrait";

  const initialResolution = resolutionFor(
    resolutionTier(projectConfig?.video_resolution),
    orientation,
  );
  const initialSubtitles = projectConfig?.add_subtitles ?? true;

  const [addSubtitles, setAddSubtitles] = useState(initialSubtitles);
  const [resolution, setResolution] = useState<Resolution>(initialResolution);
  const [savingResolution, setSavingResolution] = useState(false);
  const [savingSubtitles, setSavingSubtitles] = useState(false);
  const [prefSaveError, setPrefSaveError] = useState<{
    key: "video_resolution" | "add_subtitles";
    attemptedResolution?: Resolution;
    attemptedSubtitles?: boolean;
  } | null>(null);
  const [effectiveOptions, setEffectiveOptions] =
    useState<ComposeEffectiveOptions | null>(null);
  const [subtitleStatus, setSubtitleStatus] =
    useState<ComposeSubtitleStatus | null>(null);
  const [composeMissingBeats, setComposeMissingBeats] = useState<number[]>([]);
  const [resultUrl, setResultUrl] = useState<string | null>(null);
  const [measuredDuration, setMeasuredDuration] = useState<{ url: string; seconds: number } | null>(null);
  const [composeConfirm, setComposeConfirm] = useState(false);

  const mountedRef = useRef(true);
  const confirmedResolutionRef = useRef<Resolution>(initialResolution);
  const confirmedSubtitlesRef = useRef<boolean>(initialSubtitles);
  const resolutionSaveSeqRef = useRef(0);
  const subtitlesSaveSeqRef = useRef(0);
  const savingResolutionRef = useRef(false);
  const savingSubtitlesRef = useRef(false);
  const requestedSubtitlesRef = useRef(initialSubtitles);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const serverResolution = resolutionFor(
      resolutionTier(projectConfig?.video_resolution),
      orientation,
    );
    confirmedResolutionRef.current = serverResolution;
    if (!savingResolutionRef.current) {
      setResolution(serverResolution);
    }
  }, [orientation, projectConfig?.video_resolution]);

  useEffect(() => {
    const serverSubtitles = projectConfig?.add_subtitles ?? true;
    confirmedSubtitlesRef.current = serverSubtitles;
    if (!savingSubtitlesRef.current) {
      setAddSubtitles(serverSubtitles);
    }
  }, [projectConfig?.add_subtitles]);

  const saveResolutionPreference = useCallback(
    async (next: Resolution) => {
      const seq = resolutionSaveSeqRef.current + 1;
      resolutionSaveSeqRef.current = seq;
      savingResolutionRef.current = true;
      setSavingResolution(true);
      setResolution(next);
      setPrefSaveError((prev) => (prev?.key === "video_resolution" ? null : prev));

      try {
        const res = await updateProject.mutateAsync({ video_resolution: next });
        if (!mountedRef.current || resolutionSaveSeqRef.current !== seq) return;
        const confirmed = resolutionFor(
          resolutionTier(res?.data?.video_resolution ?? next),
          orientation,
        );
        confirmedResolutionRef.current = confirmed;
        setResolution(confirmed);
      } catch (error) {
        if (!mountedRef.current || resolutionSaveSeqRef.current !== seq) return;
        if (isUnknownSaveOutcomeError(error) && typeof projectConfigRes.refetch === "function") {
          try {
            const refetched = await projectConfigRes.refetch();
            if (!mountedRef.current || resolutionSaveSeqRef.current !== seq) return;
            const refetchedConfig = refetched?.data?.data;
            if (refetchedConfig) {
              const refetchedOrientation =
                orientationForAspectRatio(refetchedConfig.aspect_ratio) ?? orientation;
              const serverValue = resolutionFor(
                resolutionTier(refetchedConfig.video_resolution),
                refetchedOrientation,
              );
              confirmedResolutionRef.current = serverValue;
              setResolution(serverValue);
              if (serverValue === next) {
                return;
              }
              setPrefSaveError({ key: "video_resolution", attemptedResolution: next });
              toast.error(t("episode.compose.prefSaveRollback"));
              return;
            }
          } catch {
            // Fall through to rollback using last confirmed server value.
          }
          if (!mountedRef.current || resolutionSaveSeqRef.current !== seq) return;
        }
        setResolution(confirmedResolutionRef.current);
        setPrefSaveError({ key: "video_resolution", attemptedResolution: next });
        toast.error(t("episode.compose.prefSaveRollback"));
      } finally {
        if (mountedRef.current && resolutionSaveSeqRef.current === seq) {
          savingResolutionRef.current = false;
          setSavingResolution(false);
        }
      }
    },
    [orientation, projectConfigRes, t, updateProject],
  );

  const saveSubtitlesPreference = useCallback(
    async (next: boolean) => {
      const seq = subtitlesSaveSeqRef.current + 1;
      subtitlesSaveSeqRef.current = seq;
      savingSubtitlesRef.current = true;
      setSavingSubtitles(true);
      setAddSubtitles(next);
      setPrefSaveError((prev) => (prev?.key === "add_subtitles" ? null : prev));

      try {
        const res = await updateProject.mutateAsync({ add_subtitles: next });
        if (!mountedRef.current || subtitlesSaveSeqRef.current !== seq) return;
        const confirmed = res?.data?.add_subtitles ?? next;
        confirmedSubtitlesRef.current = confirmed;
        setAddSubtitles(confirmed);
      } catch (error) {
        if (!mountedRef.current || subtitlesSaveSeqRef.current !== seq) return;
        if (isUnknownSaveOutcomeError(error) && typeof projectConfigRes.refetch === "function") {
          try {
            const refetched = await projectConfigRes.refetch();
            if (!mountedRef.current || subtitlesSaveSeqRef.current !== seq) return;
            const refetchedConfig = refetched?.data?.data;
            if (refetchedConfig && typeof refetchedConfig.add_subtitles === "boolean") {
              const serverValue = refetchedConfig.add_subtitles;
              confirmedSubtitlesRef.current = serverValue;
              setAddSubtitles(serverValue);
              if (serverValue === next) {
                return;
              }
              setPrefSaveError({ key: "add_subtitles", attemptedSubtitles: next });
              toast.error(t("episode.compose.prefSaveRollback"));
              return;
            }
          } catch {
            // Fall through to rollback using last confirmed server value.
          }
          if (!mountedRef.current || subtitlesSaveSeqRef.current !== seq) return;
        }
        setAddSubtitles(confirmedSubtitlesRef.current);
        setPrefSaveError({ key: "add_subtitles", attemptedSubtitles: next });
        toast.error(t("episode.compose.prefSaveRollback"));
      } finally {
        if (mountedRef.current && subtitlesSaveSeqRef.current === seq) {
          savingSubtitlesRef.current = false;
          setSavingSubtitles(false);
        }
      }
    },
    [projectConfigRes, t, updateProject],
  );

  const handleResolutionChange = useCallback(
    (value: string | null) => {
      if (savingResolutionRef.current) return;
      const next = resolutionFor(resolutionTier(value), orientation);
      void saveResolutionPreference(next);
    },
    [orientation, saveResolutionPreference],
  );

  const handleAddSubtitlesChange = useCallback(() => {
    if (savingSubtitlesRef.current) return;
    const next = !addSubtitles;
    void saveSubtitlesPreference(next);
  }, [addSubtitles, saveSubtitlesPreference]);

  const handleRetryPrefSave = useCallback(() => {
    if (!prefSaveError) return;
    if (
      prefSaveError.key === "video_resolution" &&
      prefSaveError.attemptedResolution
    ) {
      void saveResolutionPreference(prefSaveError.attemptedResolution);
      return;
    }
    if (
      prefSaveError.key === "add_subtitles" &&
      typeof prefSaveError.attemptedSubtitles === "boolean"
    ) {
      void saveSubtitlesPreference(prefSaveError.attemptedSubtitles);
    }
  }, [prefSaveError, saveResolutionPreference, saveSubtitlesPreference]);

  // Mirrors the old NiceGUI filename convention (videos/episodes/ep{NNN}_final.mp4).
  // The backend writes to this fixed path — display-only.
  const outputFilename = `ep${String(epNum).padStart(3, "0")}_final.mp4`;

  // The compose gate requires audio + video per beat (matches BE actor
  // pre-flight). `counts.video.total` is the canonical total beat count.
  const totalBeats = counts.video.total;

  const beats = beatsRes.data?.data ?? [];
  const totalDurationSec = beats.reduce(
    (acc, b) => acc + (b.estimated_duration ?? 0),
    0,
  );
  const durationLabel = formatDuration(
    measuredDuration && measuredDuration.url === resultUrl ? measuredDuration.seconds : totalDurationSec,
  );

  // De-dup: trust the episode title when present, else fall back to the
  // "第 N 集" header. Previous layout rendered both, which produced the
  // "第 1 集 · 第1集" double-up when the title itself follows that pattern.
  const rawTitle = episodeRes.data?.data?.title?.trim();
  const displayTitle =
    rawTitle && rawTitle.length > 0
      ? rawTitle
      : t("episode.compose.episodeHeader", { n: epNum });

  const task = useTaskController({
    key: {
      // BE emits `compose_episode`, not `video_compose`.
      taskType: "compose_episode",
      project,
      episode: epNum,
    },
    invalidateKeys: [
      queryKeys.pipelineStatus(project),
      queryKeys.videoPool(project, epNum),
      queryKeys.beats(project, epNum),
      queryKeys.finalVideo(project, epNum),
    ],
    onComplete: (result) => {
      const r = result as {
        video_url?: string;
        url?: string;
        subtitle_status?: unknown;
        subtitles_applied?: unknown;
        effective_options?: ComposeEffectiveOptions;
      } | null;
      if (r?.effective_options) {
        setEffectiveOptions(r.effective_options);
      }
      const nextSubtitlesRequested =
        r?.effective_options?.add_subtitles ?? requestedSubtitlesRef.current;
      setSubtitleStatus(
        resolveSubtitleStatusFromResult(r, nextSubtitlesRequested),
      );
      const u = r?.video_url ?? r?.url;
      if (u) setResultUrl(u);
    },
  });

  const isComposing = task.started || composeEpisode.isPending;

  const beatsLoading = beatsRes.isLoading;
  const beatsEmpty = !beatsLoading && beats.length === 0;

  // Hydrate on mount / refetch: if a final video already exists on disk, show
  // the preview + download without waiting for an SSE. Skipped while compose
  // is running (the fresh render wins), and never clobbers a URL we just
  // received from `onComplete`.
  const hydratedUrl = finalVideoRes.data?.data?.exists
    ? finalVideoRes.data?.data?.video_url
    : null;
  useEffect(() => {
    if (isComposing) return;
    if (resultUrl) return;
    if (hydratedUrl) setResultUrl(hydratedUrl);
  }, [hydratedUrl, isComposing, resultUrl]);

  const effectiveResolution = effectiveOptions?.resolution
    ? resolutionFor(resolutionTier(effectiveOptions.resolution), orientation)
    : resolution;
  const effectiveAddSubtitles =
    typeof effectiveOptions?.add_subtitles === "boolean"
      ? effectiveOptions.add_subtitles
      : addSubtitles;
  const subtitleSummaryLabel =
    subtitleStatus === "applied"
      ? t("episode.compose.subtitleStatusApplied")
      : subtitleStatus === "no_cues"
        ? t("episode.compose.subtitleStatusNoCues")
        : subtitleStatus === "disabled"
          ? t("episode.compose.subtitleStatusDisabled")
          : effectiveAddSubtitles
            ? t("episode.compose.subtitlesOn")
            : t("episode.compose.subtitlesOff");

  const handleCompose = async () => {
    try {
      setComposeMissingBeats([]);
      requestedSubtitlesRef.current = addSubtitles;
      const receipt = await composeEpisode.mutateAsync({
        add_subtitles: addSubtitles,
        add_bgm: false,
        resolution,
      });
      if ("ok" in receipt && receipt.ok === false) {
        toast.error(receipt.error || t("common.error"));
        return;
      }
      const nextEffective =
        receipt.effective_options ?? receipt.data?.effective_options ?? null;
      if (nextEffective) {
        setEffectiveOptions(nextEffective);
        if (typeof nextEffective.add_subtitles === "boolean") {
          requestedSubtitlesRef.current = nextEffective.add_subtitles;
        }
      }
      setSubtitleStatus(null);
      setResultUrl(null);
      setMeasuredDuration(null);
      task.start({
        taskId: receipt.task_id ?? receipt.data?.task_id,
        scope: receipt.scope ?? receipt.data?.scope,
      });
    } catch (error) {
      if (error instanceof ComposeMissingClipsError) {
        setComposeMissingBeats(error.missingBeatNumbers);
        const beatsText = error.missingBeatNumbers
          .map((n) => `#${n}`)
          .join(t("episode.compose.missingItemSeparator"));
        toast.error(
          error.missingBeatNumbers.length > 0
            ? t("episode.compose.missingClipsError", { beats: beatsText })
            : error.message || t("episode.compose.missingClipsGeneric"),
        );
        return;
      }
      toast.error(backendErrorToastMessage(error, t));
    }
  };

  const handleDownloadVideo = async () => {
    try {
      const res = await api.get(
        p`api/v1/projects/${project}/episodes/${epNum}/export/video`,
      );
      const blob = await res.blob();
      const objectUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objectUrl;
      a.download = `${project}_${outputFilename}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 2_000);
    } catch {
      toast.error(t("common.error"));
    }
  };

  const handleExport = async (suffix: "srt" | "zip") => {
    try {
      const res =
        suffix === "zip"
          ? await api.post(
            p`api/v1/projects/${project}/episodes/${epNum}/export/zip`,
          )
          : await api.get(
            p`api/v1/projects/${project}/episodes/${epNum}/export/srt`,
          );
      const blob = await res.blob();
      const filename = `${project}_ep${epNum}.${suffix}`;
      const objectUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objectUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 2_000);
    } catch {
      toast.error(t("common.error"));
    }
  };

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {/* Compose confirm dialog */}
      <AlertDialog open={composeConfirm} onOpenChange={setComposeConfirm}>
        <AlertDialogContent className="max-w-[480px] rounded-2xl border-white/8 bg-background/80 p-6 shadow-none backdrop-blur-3xl">
          <AlertDialogHeader>
            <AlertDialogTitle className="text-center text-base font-semibold text-foreground">
              {t("episode.compose.composeTitle", { title: displayTitle })}
            </AlertDialogTitle>
            <AlertDialogDescription className="text-center text-sm text-muted-foreground">
              {t("episode.compose.composeDesc")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="grid grid-cols-2 gap-3 rounded-xl border border-white/[0.08] bg-white/[0.03] px-4 py-3">
            <div>
              <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
                {t("episode.compose.beats")}
              </div>
              <div className="mt-0.5 text-sm font-medium text-foreground">
                {totalBeats || "—"}
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
                {t("episode.compose.duration")}
              </div>
              <div className="mt-0.5 text-sm font-medium text-foreground">
                {durationLabel ?? "—"}
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
                {t("episode.compose.resolution")}
              </div>
              <div className="mt-0.5 text-sm font-medium text-foreground">
                {resolutionLabel(resolution)}
              </div>
            </div>
            <div>
              <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
                {t("episode.compose.options")}
              </div>
              <div className="mt-0.5 text-sm font-medium text-foreground">
                {addSubtitles ? t("episode.compose.subtitlesOn") : t("episode.compose.subtitlesOff")}
              </div>
            </div>
          </div>
          <AlertDialogFooter className="gap-2 pt-2">
            <AlertDialogCancel className="h-10 rounded-lg border-white/18 bg-white/[0.06] px-4 text-sm font-normal text-foreground/80 hover:border-white/28 hover:bg-white/[0.1] hover:text-foreground">
              {t("common.cancel")}
            </AlertDialogCancel>
            <AlertDialogAction
              className="h-10 gap-1.5 rounded-lg bg-primary px-4 text-sm font-normal text-primary-foreground shadow-lg shadow-primary/15 hover:bg-primary/90"
              onClick={() => {
                setComposeConfirm(false);
                handleCompose();
              }}
            >
              <Film className="size-4" />
              {t("episode.compose.composeConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Main area */}
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto flex h-full w-full max-w-5xl flex-col gap-6 p-6 sm:p-8">
          {/* Header: title + meta, actions on the right */}
          {!beatsEmpty && (
            <header className="flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0 flex-1">
                <h1 className="truncate text-xl font-semibold text-foreground sm:text-2xl">
                  {displayTitle}
                </h1>
                <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
                  <span className="font-mono">{outputFilename}</span>
                  {resultUrl ? (
                    <>
                      <MetaDot />
                      <span>{resolutionLabel(effectiveResolution)}</span>
                      <MetaDot />
                      <span>{subtitleSummaryLabel}</span>
                      {durationLabel ? (
                        <>
                          <MetaDot />
                          <span>{durationLabel}</span>
                        </>
                      ) : null}
                    </>
                  ) : durationLabel ? (
                    <>
                      <MetaDot />
                      <span>
                        {t("episode.compose.durationApprox", { value: durationLabel })}
                      </span>
                    </>
                  ) : null}
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-3">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => void handleExport("srt")}
                  className="gap-1.5"
                >
                  <FileText className="size-3.5" />
                  {t("episode.compose.exportSrt")}
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => void handleExport("zip")}
                  className="gap-1.5"
                >
                  <Download className="size-3.5" />
                  {t("episode.compose.exportZip")}
                </Button>
                {resultUrl ? (
                  <>
                    <Button
                      size="sm"
                      onClick={() => void handleDownloadVideo()}
                      className="gap-1.5"
                    >
                      <Download className="size-3.5" />
                      {t("episode.compose.downloadVideo")}
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => setComposeConfirm(true)}
                      disabled={!canCompose || isComposing}
                      className="gap-1.5"
                    >
                      {isComposing ? (
                        <Loader2 className="size-3.5 animate-spin" />
                      ) : (
                        <Film className="size-3.5" />
                      )}
                      {t("episode.compose.recomposeEpisode")}
                    </Button>
                  </>
                ) : (
                  <Button
                    size="sm"
                    onClick={() => setComposeConfirm(true)}
                    disabled={!canCompose || isComposing}
                    className="gap-1.5 bg-primary text-primary-foreground shadow-none hover:bg-primary/85 active:bg-primary/75"
                  >
                    {isComposing ? (
                      <Loader2 className="size-3.5 animate-spin" />
                    ) : (
                      <Film className="size-3.5" />
                    )}
                    {t("episode.compose.composeEpisode")}
                  </Button>
                )}
              </div>
            </header>
          )}

          {!beatsEmpty && <hr className="border-border/30" />}

          {/* Config row + warning: below divider */}
          {!beatsEmpty && !isComposing && (
            <div className="flex flex-col gap-3 pb-2 pt-1">
              <div className="flex flex-col gap-5 lg:flex-row lg:items-center lg:justify-between lg:gap-8">
                {!resultUrl ? (
                  <div className="min-w-0 space-y-1.5">
                    <h2 className="text-base font-semibold text-amber-400">
                      {t("episode.compose.blockerCount", { count: counts.compose.missing.length })}
                    </h2>
                    <p className="text-xs text-muted-foreground">
                      {t("episode.compose.blockerSubtitle")}
                    </p>
                  </div>
                ) : (
                  <div className="min-w-0" />
                )}
                <div className="flex shrink-0 flex-wrap items-center gap-6">
                  {/* Resolution */}
                  <div className="flex items-center gap-1.5">
                    <span className="text-[12px] text-muted-foreground">{t("episode.compose.resolution")}:</span>
                    <Select
                      value={resolution}
                      disabled={savingResolution}
                      onValueChange={handleResolutionChange}
                    >
                      <SelectTrigger
                        disabled={savingResolution}
                        className="!h-7 w-28 rounded-[6px] border border-white/10 bg-transparent py-0 text-[12px] font-medium text-foreground/85 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        <SelectValue>{() => resolutionLabel(resolution)}</SelectValue>
                      </SelectTrigger>
                      <SelectContent>
                        {resolutionOptions(orientation).map((value) => (
                          <SelectItem key={value} value={value}>
                            {resolutionLabel(value)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    {savingResolution && (
                      <span
                        role="status"
                        aria-live="polite"
                        className="inline-flex items-center gap-1 text-[11px] text-muted-foreground"
                      >
                        <Loader2 className="size-3 animate-spin" />
                        {t("episode.compose.prefSaving")}
                      </span>
                    )}
                  </div>

                  {/* Switches */}
                  <div className="flex items-center gap-1.5">
                    <InlineSwitch
                      checked={addSubtitles}
                      disabled={savingSubtitles}
                      onChange={handleAddSubtitlesChange}
                      icon={Subtitles}
                      label={t("video.addSubtitles")}
                    />
                    {savingSubtitles && (
                      <span
                        role="status"
                        aria-live="polite"
                        className="inline-flex items-center gap-1 text-[11px] text-muted-foreground"
                      >
                        <Loader2 className="size-3 animate-spin" />
                        {t("episode.compose.prefSaving")}
                      </span>
                    )}
                  </div>
                </div>
              </div>

              {prefSaveError && (
                <div
                  role="alert"
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-destructive/35 bg-destructive/10 px-3 py-2 text-xs text-foreground"
                >
                  <span className="flex items-center gap-1.5">
                    <AlertTriangle className="size-3.5 shrink-0 text-destructive" />
                    {t("episode.compose.prefSaveRollback")}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={handleRetryPrefSave}
                    disabled={savingResolution || savingSubtitles}
                    className="h-7 gap-1 px-2.5 text-xs"
                  >
                    <RotateCcw className="size-3" />
                    {t("episode.compose.prefSaveRetry")}
                  </Button>
                </div>
              )}

              {composeMissingBeats.length > 0 && (
                <div
                  role="alert"
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-xs text-foreground"
                >
                  <span className="flex items-center gap-1.5">
                    <AlertTriangle className="size-3.5 shrink-0 text-amber-400" />
                    {t("episode.compose.missingClipsError", {
                      beats: composeMissingBeats
                        .map((n) => `#${n}`)
                        .join(t("episode.compose.missingItemSeparator")),
                    })}
                  </span>
                  {resultUrl && (
                    <span className="text-[11px] text-muted-foreground">
                      {t("episode.compose.previousFinalPreserved")}
                    </span>
                  )}
                </div>
              )}

              {resultUrl && subtitleStatus === "no_cues" && (
                <div
                  role="status"
                  className="flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-foreground"
                >
                  <AlertTriangle className="size-3.5 shrink-0 text-amber-400" />
                  {t("episode.compose.subtitleStatusNoCuesNotice")}
                </div>
              )}
            </div>
          )}

          {/* Content below divider */}
          {resultUrl ? (
            // Vertical (9:16) drama clips are taller than they are wide.
            <div className="flex min-h-0 flex-1 items-center justify-center overflow-hidden">
              <video
                key={resultUrl}
                src={resultUrl}
                controls
                onLoadedMetadata={(e) => {
                  const dur = e.currentTarget.duration;
                  if (Number.isFinite(dur) && dur > 0) {
                    setMeasuredDuration({ url: resultUrl, seconds: dur });
                  }
                }}
                className="block max-h-full max-w-full rounded-lg"
              />
            </div>
          ) : beatsLoading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
              {t("episode.beats.loading")}
            </div>
          ) : beatsEmpty ? (
            <EpisodeEmptyState
              icon={Film}
              title={t("episode.compose.noClips")}
              description={t("episode.compose.noClipsHint")}
            />
          ) : isComposing ? (
            <StageProgressPanel
              title={t("episode.compose.composing")}
              currentTask={task.stream.currentTask}
              progress={task.stream.progress}
              logs={task.logs}
              onStop={task.stop}
              stopping={task.stopping}
            />
          ) : (
            <>
              {/* Beat grid — lightweight cards */}
              {counts.compose.missing.length > 0 && (
                <BeatBlockerGrid
                  project={project}
                  episode={epNum}
                  missing={counts.compose.missing}
                  t={t}
                />
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

// ─── BeatBlockerGrid — lightweight cards, no amber container ────────

function BeatBlockerGrid({
  project,
  episode,
  missing,
  t,
}: {
  project: string;
  episode: number;
  missing: { beatNum: number; stages: BlockerStage[] }[];
  t: TFn;
}) {
  const navigate = useNavigate();
  const jump = (beatNum: number) => {
    void navigate({
      to: "/projects/$project/episodes/$episode/beats",
      params: { project, episode: String(episode) },
      search: ((prev: Record<string, unknown>) => ({
        ...prev,
        focusBeat: beatNum,
      })) as never,
    });
  };

  return (
    <div className="grid grid-cols-2 gap-4 pb-8 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5">
      {missing.map(({ beatNum, stages }) => (
        <button
          key={beatNum}
          type="button"
          onClick={() => jump(beatNum)}
          className="group relative flex min-h-[92px] flex-col rounded-[8px] border border-white/10 bg-white/[0.03] px-6 py-3.5 text-left transition-all duration-[350ms] hover:scale-[1.015] hover:border-primary/30 hover:bg-primary/[0.06]"
        >
          <ArrowUpRight className="absolute right-3 top-3 size-3.5 text-muted-foreground opacity-0 transition-opacity duration-[350ms] group-hover:opacity-100" />
          <div className="space-y-2.5">
            <span className="block text-xs font-medium uppercase tracking-wide text-muted-foreground/60">
              {t("episode.compose.beatLabel")}
            </span>
            <span className="block text-2xl font-semibold tabular-nums leading-none text-foreground">
              {beatNum}
            </span>
          </div>
          <p className="mt-2.5 text-xs leading-4 text-muted-foreground">
            {t("episode.compose.missingItems", {
              items: stages
                .map((s) => t(`episode.stage.${s}`))
                .join(t("episode.compose.missingItemSeparator")),
            })}
          </p>
        </button>
      ))}
    </div>
  );
}

export const Route = createLazyFileRoute(
  "/_app/projects/$project/episodes/$episode/compose",
)({
  component: ComposeTabContent,
});
