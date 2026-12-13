// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";

import { Route } from "@/routes/_app/projects.$project/episodes.$episode/compose.lazy";
import { ComposeMissingClipsError, useComposeEpisode } from "@/lib/queries/video";
import { loadRuntimeConfig } from "@/lib/runtime-config";
import { api } from "@/lib/api";

const mocks = vi.hoisted(() => ({
  project: "p1",
  episode: "1",
  projectConfig: {
    aspect_ratio: "9:16",
    video_resolution: "720x1280",
    add_subtitles: true,
  } as Record<string, unknown>,
  refetchProject: vi.fn(),
  updateProjectMutateAsync: vi.fn(),
  composeMutateAsync: vi.fn(),
  taskStart: vi.fn(),
  onComplete: null as ((result: unknown) => void) | null,
  finalVideo: {
    exists: true,
    filename: "ep001_final.mp4",
    video_url: "/static/old-final.mp4",
  } as { exists: boolean; filename: string; video_url?: string },
  toastError: vi.fn(),
  useRealComposeHook: false,
}));

vi.mock("@tanstack/react-router", () => ({
  createLazyFileRoute: () => (options: unknown) => ({
    options,
    useParams: () => ({ project: mocks.project, episode: mocks.episode }),
  }),
  useNavigate: () => vi.fn(),
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}));

vi.mock("sonner", () => ({
  toast: {
    error: (...args: unknown[]) => mocks.toastError(...args),
    info: vi.fn(),
    warning: vi.fn(),
    success: vi.fn(),
  },
}));

vi.mock("@/lib/queries/video", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/queries/video")>();
  return {
    ...actual,
    useComposeEpisode: (...args: Parameters<typeof actual.useComposeEpisode>) =>
      mocks.useRealComposeHook
        ? actual.useComposeEpisode(...args)
        : ({ isPending: false, mutateAsync: mocks.composeMutateAsync } as unknown as ReturnType<
            typeof actual.useComposeEpisode
          >),
    useFinalVideo: () => ({ data: { data: mocks.finalVideo } }),
  };
});

vi.mock("@/lib/queries/episodes", () => ({
  useEpisodeBeats: () => ({ data: { data: [{ estimated_duration: 12 }] }, isLoading: false }),
  useEpisodeDetail: () => ({ data: { data: { title: "Episode 1" } } }),
}));

vi.mock("@/lib/queries/projects", () => ({
  useProject: () => ({
    data: { data: mocks.projectConfig },
    refetch: mocks.refetchProject,
  }),
  useUpdateProject: () => ({
    mutateAsync: mocks.updateProjectMutateAsync,
  }),
}));

vi.mock("@/hooks/use-beat-states", () => ({
  useBeatStates: () => ({
    counts: { compose: { ready: true, missing: [] }, video: { total: 3 } },
  }),
}));

vi.mock("@/hooks/use-task-controller", () => ({
  useTaskController: (options: { onComplete: (result: unknown) => void }) => {
    mocks.onComplete = options.onComplete;
    return { started: false, stopping: false, stream: {}, logs: [], start: mocks.taskStart };
  },
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("FE-09 compose preferences rollback & contract=2", () => {
  beforeEach(() => {
    mocks.useRealComposeHook = false;
    mocks.projectConfig = {
      aspect_ratio: "9:16",
      video_resolution: "720x1280",
      add_subtitles: true,
    };
    mocks.finalVideo = {
      exists: true,
      filename: "ep001_final.mp4",
      video_url: "/static/old-final.mp4",
    };
    mocks.refetchProject.mockReset();
    mocks.updateProjectMutateAsync.mockReset();
    mocks.composeMutateAsync.mockReset();
    mocks.taskStart.mockReset();
    mocks.toastError.mockReset();
    mocks.onComplete = null;
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("disables subtitle toggle with saving label, rolls back immediately on failure, and supports retry", async () => {
    const firstSave = deferred<{ ok: true; data: Record<string, unknown> }>();
    const retrySave = deferred<{ ok: true; data: Record<string, unknown> }>();
    mocks.updateProjectMutateAsync
      .mockReturnValueOnce(firstSave.promise)
      .mockReturnValueOnce(retrySave.promise);

    const Compose = Route.options.component!;
    render(<Compose />);

    const toggle = screen.getByRole("checkbox");
    expect(toggle).toBeChecked();
    expect(toggle).not.toBeDisabled();

    fireEvent.click(toggle);
    expect(toggle).toBeDisabled();
    expect(screen.getByText("episode.compose.prefSaving")).toBeInTheDocument();

    await act(async () => {
      firstSave.reject(new Error("HTTP 500"));
      await Promise.resolve();
    });

    // Rolled back to server-confirmed true, alert + retry button visible.
    expect(toggle).toBeChecked();
    expect(toggle).not.toBeDisabled();
    expect(screen.getByText("episode.compose.prefSaveRollback")).toBeInTheDocument();
    expect(mocks.toastError).toHaveBeenCalledWith("episode.compose.prefSaveRollback");

    // Click Retry -> persists false and clears rollback alert.
    fireEvent.click(screen.getByRole("button", { name: "episode.compose.prefSaveRetry" }));
    expect(mocks.updateProjectMutateAsync).toHaveBeenLastCalledWith({ add_subtitles: false });

    await act(async () => {
      retrySave.resolve({ ok: true, data: { add_subtitles: false } });
      await Promise.resolve();
    });

    expect(toggle).not.toBeChecked();
    expect(screen.queryByText("episode.compose.prefSaveRollback")).not.toBeInTheDocument();
  });

  it("re-reads project config on timeout before deciding confirm vs rollback", async () => {
    const timeoutErr = new Error("Request timed out");
    timeoutErr.name = "TimeoutError";
    mocks.updateProjectMutateAsync.mockRejectedValueOnce(timeoutErr);
    // Server actually committed add_subtitles: false before timeout.
    mocks.refetchProject.mockResolvedValueOnce({
      data: {
        data: {
          aspect_ratio: "9:16",
          video_resolution: "720x1280",
          add_subtitles: false,
        },
      },
    });

    const Compose = Route.options.component!;
    render(<Compose />);

    const toggle = screen.getByRole("checkbox");
    fireEvent.click(toggle);

    await waitFor(() => {
      expect(mocks.refetchProject).toHaveBeenCalledTimes(1);
    });
    await waitFor(() => {
      expect(toggle).not.toBeDisabled();
    });
    expect(toggle).not.toBeChecked();
    expect(mocks.toastError).not.toHaveBeenCalled();
    expect(screen.queryByText("episode.compose.prefSaveRollback")).not.toBeInTheDocument();
  });

  it("handles 409 compose_missing_clips by listing missing beat numbers and preserving old final video", async () => {
    mocks.composeMutateAsync.mockRejectedValueOnce(
      new ComposeMissingClipsError("missing clips", [2, 5]),
    );

    const Compose = Route.options.component!;
    const view = render(<Compose />);
    expect(view.container.querySelector("video")?.getAttribute("src")).toBe("/static/old-final.mp4");

    fireEvent.click(screen.getByRole("button", { name: "episode.compose.recomposeEpisode" }));
    fireEvent.click(screen.getByRole("button", { name: "episode.compose.composeConfirm" }));

    await waitFor(() => {
      expect(mocks.composeMutateAsync).toHaveBeenCalledTimes(1);
    });

    // Old final video stays rendered, task was NOT started, missing beat numbers shown.
    expect(view.container.querySelector("video")?.getAttribute("src")).toBe("/static/old-final.mp4");
    expect(mocks.taskStart).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("#2");
    expect(screen.getByRole("alert")).toHaveTextContent("#5");
    expect(screen.getByText("episode.compose.previousFinalPreserved")).toBeInTheDocument();
  });

  it("consumes effective_options and reports truthful subtitle_status (applied / no_cues / disabled)", async () => {
    mocks.composeMutateAsync.mockResolvedValueOnce({
      ok: true,
      task_type: "compose_episode",
      task_id: "task-v2",
      scope: "ep-1",
      message: "queued",
      effective_options: {
        add_subtitles: true,
        add_bgm: false,
        resolution: "1080x1920",
      },
    });

    const Compose = Route.options.component!;
    render(<Compose />);

    fireEvent.click(screen.getByRole("button", { name: "episode.compose.recomposeEpisode" }));
    fireEvent.click(screen.getByRole("button", { name: "episode.compose.composeConfirm" }));

    await waitFor(() => {
      expect(mocks.taskStart).toHaveBeenCalledWith({ taskId: "task-v2", scope: "ep-1" });
    });

    // Complete with no_cues -> shows truthful no_cues status + effective resolution 1080p.
    act(() => {
      mocks.onComplete?.({
        video_url: "/static/new-final.mp4",
        subtitles_applied: false,
        subtitle_status: "no_cues",
      });
    });

    expect(screen.getByText("1080p")).toBeInTheDocument();
    expect(screen.getByText("episode.compose.subtitleStatusNoCues")).toBeInTheDocument();
    expect(screen.getByText("episode.compose.subtitleStatusNoCuesNotice")).toBeInTheDocument();

    // Complete with applied -> shows applied label and clears no_cues notice.
    act(() => {
      mocks.onComplete?.({
        video_url: "/static/new-final-2.mp4",
        subtitles_applied: true,
        subtitle_status: "applied",
      });
    });
    expect(screen.getByText("episode.compose.subtitleStatusApplied")).toBeInTheDocument();
    expect(
      screen.queryByText("episode.compose.subtitleStatusNoCuesNotice"),
    ).not.toBeInTheDocument();
  });

  it("sends ?contract=2 only when /config advertises api_contracts.episode_compose === 2 and parses 409", async () => {
    mocks.useRealComposeHook = true;
    const qc = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            ok: true,
            data: {
              edition: "ce",
              auth_required: false,
              api_contracts: { episode_compose: 2 },
            },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      ),
    );
    await loadRuntimeConfig();

    const postSpy = vi.spyOn(api, "post").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          ok: false,
          code: "compose_missing_clips",
          error: "Missing clips",
          data: { missing_beat_numbers: [3, 1] },
        }),
        { status: 409, headers: { "content-type": "application/json" } },
      ) as never,
    );

    const { result } = renderHook(() => useComposeEpisode("proj-1", 2), { wrapper });
    await expect(
      result.current.mutateAsync({ add_subtitles: true, add_bgm: false, resolution: "720x1280" }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ComposeMissingClipsError &&
        JSON.stringify(err.missingBeatNumbers) === JSON.stringify([1, 3]),
    );
    expect(postSpy).toHaveBeenCalledWith(
      "api/v1/projects/proj-1/episodes/2/videos/compose",
      expect.objectContaining({
        searchParams: { contract: 2 },
      }),
    );
  });
});
