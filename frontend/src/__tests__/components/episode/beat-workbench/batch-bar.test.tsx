// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nextProvider, initReactI18next } from "react-i18next";
import i18next from "i18next";
import type { ReactNode } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { BatchBar } from "@/components/episode/beat-workbench/batch-bar";
import {
  BatchVideoCapacityLimitedError,
  classifyBatchVideoSubmission,
  useBatchGenerateEpisodeVideos,
} from "@/lib/queries/autopilot";
import { loadRuntimeConfig } from "@/lib/runtime-config";
import { api } from "@/lib/api";

const toastSpies = vi.hoisted(() => ({
  info: vi.fn(),
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}));

const batchVideosMutateAsync = vi.hoisted(() => vi.fn());

vi.mock("sonner", () => ({
  toast: toastSpies,
}));

const i18n = i18next.createInstance();

beforeAll(async () => {
  await i18n.use(initReactI18next).init({
    lng: "zh",
    fallbackLng: "zh",
    interpolation: { escapeValue: false },
    resources: {
      zh: {
        translation: {
          common: {
            cancel: "取消",
            confirmExecute: "确认执行",
            error: "错误",
            ok: "OK",
            billingRuleNotConfiguredShort: "需配置",
          },
          episode: {
            compose: {
              missingItemSeparator: "、",
            },
            workbench: {
              batch: {
                toolbar: "批量操作",
                genAudio: "生成音频",
                genAudioTitle: "生成音频？",
                genAudioDesc: "确认生成音频？",
                videoModel: "视频模型",
                genMissingVideos: "批量生成缺失视频 ({{count}})",
                genMissingVideosFailed: "批量生成视频失败",
                genMissingVideosParallelTitle: "批量并发生成 {{count}} 个缺失视频",
                genMissingVideosParallelDesc: "确认批量入队 {{count}} 个缺失视频？",
                allVideosReady: "本集所有分镜均已有视频",
                feedbackAllReady: "所选 {{count}} 个分镜均已就绪",
                bucketSeparator: "；",
                bucketReady: "已就绪 {{count}} 个",
                bucketEnqueued: "已排队 {{count}} 个",
                bucketDeferred: "{{count}} 个因队列上限延后，需稍后重新提交",
                bucketFailed: "失败 {{count}} 个",
                bucketInvalid: "无效 {{count}} 个",
                feedbackPartialTitle: "部分分镜提交失败",
                issueItemFailed: "分镜 #{{beat}} 失败：{{reason}}",
                issueItemInvalid: "分镜 #{{beat}} 无效：{{reason}}",
                invalidReasonDefault: "分镜不可提交",
                retryFailedCount: "仅重试失败项 ({{count}})",
                capacityLimitedTitle: "并发队列已达上限",
                capacityLimitedFallback: "当前视频生成队列已满，暂无法提交，请稍后重试。",
                capacityLimitedBeats: "未入队分镜：{{beats}}",
                submissionUnconfirmed: "提交结果未确认，请查看任务状态后再重试",
              },
              video: {
                ratio: "画幅",
              },
            },
          },
        },
      },
    },
  });
});

const audioBillingQuoteSpy = vi.fn((..._args: unknown[]) => ({
  data: {
    ok: true,
    data: {
      beat_numbers: [1, 2, 3],
      quantity: 3,
      unit_cost: 6,
      cost: 18,
      display: "18",
      prereq_errors: [],
    },
  },
  error: null,
}));

vi.mock("@/lib/queries/audio", () => ({
  useAudioBillingQuote: (...args: unknown[]) => audioBillingQuoteSpy(...args),
  useGenerateAudio: () => ({
    mutateAsync: vi.fn(),
    isPending: false,
  }),
}));

const autopilotHookState = vi.hoisted(() => ({ useRealHook: false }));
vi.mock("@/lib/queries/autopilot", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/queries/autopilot")>();
  return {
    ...actual,
    useBatchGenerateEpisodeVideos: (
      ...args: Parameters<typeof actual.useBatchGenerateEpisodeVideos>
    ) =>
      autopilotHookState.useRealHook
        ? actual.useBatchGenerateEpisodeVideos(...args)
        : ({
            mutateAsync: batchVideosMutateAsync,
            isPending: false,
          } as unknown as ReturnType<typeof actual.useBatchGenerateEpisodeVideos>),
  };
});

vi.mock("@/lib/queries/video", () => ({
  useVideoBackends: () => ({
    data: {
      ok: true,
      data: [
        {
          value: "seedance",
          label: "Seedance 1.0",
          is_default: true,
          is_seedance2: false,
          dialogue_only: false,
        },
        {
          value: "huimeng_seedance-2.0-fast",
          label: "Seedance 2.0 Fast",
          is_default: false,
          is_seedance2: true,
          dialogue_only: false,
        },
      ],
    },
  }),
}));

vi.mock("@/hooks/use-task-controller", () => ({
  useTaskController: () => ({
    started: false,
    stopping: false,
    stream: { status: "idle" },
    start: vi.fn(),
    stop: vi.fn(),
  }),
}));

const BEATS = [
  {
    beat_number: 1,
    narration_segment: "n1",
    visual_description: "v1",
    scene_ref: { scene_id: "store" },
    is_manual_shot: true,
  },
  {
    beat_number: 2,
    narration_segment: "n2",
    visual_description: "v2",
    scene_ref: { scene_id: "store" },
    audio_type: "narration",
    is_manual_shot: false,
  },
];

function renderBar(props: Partial<Parameters<typeof BatchBar>[0]> = {}) {
  return render(
    <I18nextProvider i18n={i18n}>
      <BatchBar
        project="demo"
        episode={1}
        beats={BEATS}
        videoBackend="seedance"
        aspectRatio="2:3"
        onAspectRatioChange={vi.fn()}
        {...props}
      />
    </I18nextProvider>,
  );
}

async function triggerBatchMissingSubmit() {
  fireEvent.click(screen.getByRole("button", { name: /批量生成缺失视频/ }));
  fireEvent.click(screen.getByRole("button", { name: "确认执行" }));
}

describe("BatchBar & FE-10 mutually exclusive video submission buckets", () => {
  beforeEach(() => {
    autopilotHookState.useRealHook = false;
    batchVideosMutateAsync.mockReset();
    toastSpies.info.mockReset();
    toastSpies.success.mockReset();
    toastSpies.warning.mockReset();
    toastSpies.error.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("shows the project aspect ratio select in the toolbar", () => {
    renderBar({ aspectRatio: "16:9" });

    const select = screen.getByRole("combobox", { name: "画幅" });
    expect(select).toHaveTextContent("16:9");
  });

  it("keeps the video model out of the top batch toolbar", () => {
    renderBar();

    expect(screen.queryByText("视频模型")).not.toBeInTheDocument();
  });

  it.each([
    ["narrated" as const, "seedance"],
    ["narrated" as const, "huimeng_seedance-2.0-fast"],
    ["drama" as const, "seedance"],
  ])(
    "hides whole-episode audio from the batch toolbar and disables billing quote (%s / %s)",
    (spineTemplate, videoBackend) => {
      audioBillingQuoteSpy.mockClear();
      renderBar({ spineTemplate, videoBackend });

      expect(screen.queryByRole("button", { name: "生成音频" })).not.toBeInTheDocument();
      expect(audioBillingQuoteSpy).toHaveBeenCalledWith(
        "demo",
        1,
        { mode: "sync_changed" },
        "",
        false,
      );
    },
  );

  it("never misreports allVideosReady when only deferred_beats are returned", async () => {
    batchVideosMutateAsync.mockResolvedValueOnce({
      ok: true,
      data: {
        episode: 1,
        enqueued: [],
        skipped_beats: [],
        deferred_beats: [1, 2],
        errors: [],
      },
    });

    renderBar();
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(toastSpies.info).toHaveBeenCalledTimes(1);
    });
    expect(toastSpies.info).toHaveBeenCalledWith(
      "2 个因队列上限延后，需稍后重新提交",
    );
    expect(toastSpies.info).not.toHaveBeenCalledWith(expect.stringContaining("均已就绪"));
    expect(toastSpies.success).not.toHaveBeenCalled();
  });

  it("shows neutral R=N message when all selected beats are already ready", async () => {
    batchVideosMutateAsync.mockResolvedValueOnce({
      ok: true,
      data: {
        episode: 1,
        results: [
          { beat_number: 1, status: "ready" },
          { beat_number: 2, status: "skipped" },
        ],
      },
    });

    renderBar();
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(toastSpies.info).toHaveBeenCalledWith("所选 2 个分镜均已就绪");
    });
  });

  it("shows warning state on partial failure and retries ONLY retryable failed beats (never invalid)", async () => {
    batchVideosMutateAsync
      .mockResolvedValueOnce({
        ok: true,
        data: {
          episode: 1,
          results: [
            { beat_number: 1, status: "ready" },
            { beat_number: 2, status: "enqueued", task_id: "t-2" },
            { beat_number: 3, status: "deferred" },
            { beat_number: 4, status: "failed", error: "provider timeout", retryable: true },
            { beat_number: 5, status: "invalid", reason: "missing prompt" },
          ],
        },
      })
      .mockResolvedValueOnce({
        ok: true,
        data: {
          episode: 1,
          results: [{ beat_number: 4, status: "enqueued", task_id: "t-4" }],
        },
      });

    renderBar();
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(toastSpies.warning).toHaveBeenCalledTimes(1);
    });
    expect(toastSpies.warning.mock.calls[0][0]).toContain("已就绪 1 个");
    expect(toastSpies.warning.mock.calls[0][0]).toContain("已排队 1 个");
    expect(toastSpies.warning.mock.calls[0][0]).toContain("1 个因队列上限延后");
    expect(toastSpies.warning.mock.calls[0][0]).toContain("失败 1 个");
    expect(toastSpies.warning.mock.calls[0][0]).toContain("无效 1 个");

    // Dialog shows retry button ONLY for the 1 retryable failed beat (#4).
    const retryBtn = await screen.findByRole("button", { name: "仅重试失败项 (1)" });
    await act(async () => {
      fireEvent.click(retryBtn);
    });

    await waitFor(() => {
      expect(batchVideosMutateAsync).toHaveBeenCalledTimes(2);
    });
    expect(batchVideosMutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({
        beat_numbers: [4],
      }),
    );
  });

  it("shows error state on all-invalid (F+V=N) without retry button and handles 429 capacity limit", async () => {
    batchVideosMutateAsync.mockResolvedValueOnce({
      ok: true,
      data: {
        episode: 1,
        results: [
          { beat_number: 1, status: "invalid", reason: "no image" },
          { beat_number: 2, status: "invalid", reason: "out of range" },
        ],
      },
    });

    renderBar();
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(toastSpies.error).toHaveBeenCalledWith("无效 2 个");
    });
    expect(screen.queryByRole("button", { name: /仅重试失败项/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "OK" }));

    // 429 batch_video_capacity_limited
    batchVideosMutateAsync.mockRejectedValueOnce(
      new BatchVideoCapacityLimitedError("Queue full", {
        deferred_beats: [1, 2],
      }),
    );
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(screen.getByText("并发队列已达上限")).toBeInTheDocument();
    });
    expect(screen.getByText(/未入队分镜：#1、#2/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /仅重试失败项/ })).not.toBeInTheDocument();
  });

  it("shows unconfirmed submission warning on timeout without claiming success", async () => {
    const timeoutErr = new Error("Request timed out");
    timeoutErr.name = "TimeoutError";
    batchVideosMutateAsync.mockRejectedValueOnce(timeoutErr);

    renderBar();
    await triggerBatchMissingSubmit();

    await waitFor(() => {
      expect(toastSpies.warning).toHaveBeenCalledWith(
        "提交结果未确认，请查看任务状态后再重试",
      );
    });
    expect(toastSpies.success).not.toHaveBeenCalled();
    expect(toastSpies.info).not.toHaveBeenCalled();
  });

  it("uses data.results authoritatively in contract=2 and attaches ?contract=2 based on /config", async () => {
    // Authoritative results test: even if legacy arrays disagree, results wins.
    const classified = classifyBatchVideoSubmission({
      episode: 1,
      results: [
        { beat_number: 1, status: "deferred" },
        { beat_number: 2, status: "failed", error: "err", retryable: true },
      ],
      skipped_beats: [1, 2],
    });
    expect(classified.ready).toEqual([]);
    expect(classified.deferred).toEqual([1]);
    expect(classified.failed.map((f) => f.beatNumber)).toEqual([2]);

    // Hook contract=2 + 429 capacity limited error test
    autopilotHookState.useRealHook = true;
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
              api_contracts: { batch_video: 2 },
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
          code: "batch_video_capacity_limited",
          error: "Too many queued video tasks",
          data: { deferred_beats: [1, 2] },
        }),
        { status: 429, headers: { "content-type": "application/json" } },
      ) as never,
    );

    const { result } = renderHook(() => useBatchGenerateEpisodeVideos("demo", 1), {
      wrapper,
    });
    await expect(result.current.mutateAsync({ only_missing: true })).rejects.toBeInstanceOf(
      BatchVideoCapacityLimitedError,
    );
    expect(postSpy).toHaveBeenCalledWith(
      "api/v1/projects/demo/episodes/1/videos/batch-generate",
      expect.objectContaining({
        searchParams: { contract: 2 },
      }),
    );
  });
});
