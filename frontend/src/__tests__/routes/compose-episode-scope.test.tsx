// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Route } from "@/routes/_app/projects.$project/episodes.$episode/compose.lazy";

const state = vi.hoisted(() => ({
  project: "p1",
  episode: "1",
  complete: new Map<string, (result: unknown) => void>(),
}));

vi.mock("@tanstack/react-router", () => ({
  createLazyFileRoute: () => (options: unknown) => ({ options, useParams: () => state }),
  useNavigate: () => vi.fn(),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock("@/lib/queries/video", () => ({
  useComposeEpisode: () => ({ isPending: false, mutateAsync: vi.fn() }),
  useFinalVideo: (project: string, epNum: number) => ({ data: { data: {
    exists: epNum !== 2,
    video_url: `/final-${project}-${epNum}.mp4`,
  } } }),
}));
vi.mock("@/lib/queries/episodes", () => ({
  useEpisodeBeats: () => ({ data: { data: [{ estimated_duration: 12 }] } }),
  useEpisodeDetail: () => ({ data: { data: { title: "Episode" } } }),
}));
vi.mock("@/lib/queries/projects", () => ({
  useProject: () => ({}),
  useUpdateProject: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("@/hooks/use-beat-states", () => ({
  useBeatStates: () => ({ counts: { compose: { ready: true, missing: [] }, video: { total: 1 } } }),
}));
vi.mock("@/hooks/use-task-controller", () => ({
  useTaskController: (options: { key: { project: string; episode: number }; onComplete: (result: unknown) => void }) => {
    state.complete.set(`${options.key.project}:${options.key.episode}`, options.onComplete);
    return { started: false, stream: {}, logs: [], start: vi.fn() };
  },
}));

describe("episode compose scope", () => {
  it("does not show the prior episode video, measured duration, dialog or late completion", () => {
    const Compose = Route.options.component!;
    const view = render(<Compose />);
    const video = view.container.querySelector("video")!;
    expect(video.getAttribute("src")).toBe("/final-p1-1.mp4");
    Object.defineProperty(video, "duration", { value: 91 });
    fireEvent.loadedMetadata(video);
    expect(screen.getByText("1:31")).toBeInTheDocument();
    const open = screen.getByRole("button", { name: "episode.compose.recomposeEpisode" });
    fireEvent.click(open);
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();

    state.episode = "2";
    view.rerender(<Compose />);
    expect(view.container.querySelector("video")).toBeNull();
    expect(screen.queryByText("1:31")).not.toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    act(() => state.complete.get("p1:1")!({ video_url: "/late-episode-one.mp4" }));
    expect(view.container.querySelector("video")).toBeNull();

    state.project = "p2";
    state.episode = "1";
    view.rerender(<Compose />);
    expect(view.container.querySelector("video")?.getAttribute("src")).toBe("/final-p2-1.mp4");
  });
});
