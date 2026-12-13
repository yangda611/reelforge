// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route } from "@/routes/_app/projects.$project/episodes.$episode/script.lazy";

const mocks = vi.hoisted(() => ({
  persist: vi.fn(),
  generate: vi.fn(),
  start: vi.fn(),
  error: vi.fn(),
}));

vi.mock("@tanstack/react-router", () => ({
  createLazyFileRoute: () => (options: unknown) => ({ options, useParams: () => ({ project: "p", episode: "1" }) }),
  useBlocker: () => ({ status: "idle" }),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock("sonner", () => ({ toast: { error: mocks.error } }));
vi.mock("@/lib/queries/episodes", () => ({
  useEpisodeBeats: () => ({}),
  useEpisodeDetail: () => ({ data: { data: { number: 1, beat_source_text: "Baseline", identity_ids: ["one"] } } }),
  usePlanEpisodeProps: () => ({}),
  usePlanEpisodeScenes: () => ({}),
  usePlanIdentities: () => ({}),
  useUpdateEpisode: () => ({ mutateAsync: mocks.persist }),
}));
vi.mock("@/lib/queries/projects", () => ({ useProject: () => ({}) }));
vi.mock("@/lib/queries/characters", () => ({ useCharacters: () => ({}) }));
vi.mock("@/lib/queries/generation-credit-cost", () => ({ useGenerationCreditCost: () => ({}) }));
vi.mock("@/lib/queries/video", () => ({ useGenerateSeedance2Prompt: () => ({}) }));
vi.mock("@/lib/queries/scripts", () => ({
  useBatchGenerateSeedance2Prompts: () => ({}),
  useGenerateRewrite: () => ({}),
  useGenerateScript: () => ({ mutateAsync: mocks.generate }),
  useScript: () => ({}),
  useUpdateBeat: () => ({}),
}));
vi.mock("@/hooks/use-task-controller", () => ({ useTaskController: () => ({ stream: {}, start: mocks.start }) }));
vi.mock("@/task-center/use-task-activity", () => ({ useTaskActivity: () => ({}) }));
vi.mock("@/components/episode/health-bar", () => ({ EpisodeHealthSummary: () => null }));
vi.mock("@/components/episode/episode-asset-planning", () => ({ EpisodeAssetPlanning: () => null }));
vi.mock("@/components/episode/script-beat-preview", () => ({ ScriptBeatPreview: () => null }));
vi.mock("@/components/identity-picker-dialog", () => ({ IdentityPickerDialog: () => null }));
vi.mock("@/components/credit-cost-inline", () => ({ CreditCostInline: () => null }));

function editAndGenerate() {
  const Script = Route.options.component!;
  render(<QueryClientProvider client={new QueryClient()}><Script /></QueryClientProvider>);
  const source = screen.getByLabelText("episode.script.sourceTextLabelDrama");
  fireEvent.change(source, { target: { value: "Current unsaved text" } });
  fireEvent.click(screen.getByRole("button", { name: "episode.script.generateScript" }));
  return source;
}

describe("script generation uses saved source text", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.generate.mockResolvedValue({ ok: true, task_id: "script-run" });
  });

  it("starts generation only after the current draft receives a save receipt", async () => {
    let release!: (response: unknown) => void;
    mocks.persist.mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
    editAndGenerate();
    await waitFor(() => expect(mocks.persist).toHaveBeenCalledExactlyOnceWith({
      episodeNum: 1,
      data: { beat_source_text: "Current unsaved text" },
    }));
    expect(mocks.generate).not.toHaveBeenCalled();
    await act(async () => release({ ok: true, data: { number: 1, beat_source_text: "Current unsaved text" } }));
    await waitFor(() => expect(mocks.start).toHaveBeenCalledExactlyOnceWith({ taskId: "script-run", scope: undefined }));
  });

  it("keeps the draft and blocks generation after a rejected save", async () => {
    mocks.persist.mockRejectedValueOnce(new Error("save interrupted"));
    const source = editAndGenerate();
    await waitFor(() => expect(mocks.error).toHaveBeenCalled());
    expect(source).toHaveValue("Current unsaved text");
    expect(mocks.generate).not.toHaveBeenCalled();
  });
});
