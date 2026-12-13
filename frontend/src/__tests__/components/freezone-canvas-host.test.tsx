// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { render, screen, waitFor } from "@testing-library/react";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { describe, expect, it, vi } from "vitest";

import { FreezoneCanvasHost } from "@/features/freezone/FreezoneCanvasHost";

vi.mock("@/features/freezone/FreezoneCanvasRoot", () => ({
  default: ({ active, project, canvasParam, composeParam }: {
    active: boolean;
    project: string;
    canvasParam: string | null;
    composeParam: string | null;
  }) => (
    <div data-testid="canvas-root" data-active={String(active)} data-project={project} data-canvas={canvasParam} data-compose={composeParam} />
  ),
}));

function renderAt(pathname: string) {
  const rootRoute = createRootRoute({
    component: () => (
      <>
        <Outlet />
        <FreezoneCanvasHost />
      </>
    ),
  });
  const freezoneRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: "/projects/$project/freezone",
    component: () => <div>freezone</div>,
  });
  const ingestRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: "/projects/$project/ingest",
    component: () => <div>ingest</div>,
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([freezoneRoute, ingestRoute]),
    history: createMemoryHistory({ initialEntries: [pathname] }),
  });
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const result = render(<RouterProvider router={router as any} />);
  return { router, ...result };
}

const hostContainer = () =>
  screen.getByTestId("canvas-root").closest("div[aria-hidden]") as HTMLElement;

describe("FreezoneCanvasHost", () => {
  it("keeps the canvas visible and active on the freezone route", async () => {
    renderAt("/projects/p1/freezone");
    await waitFor(() => expect(screen.getByTestId("canvas-root")).toBeTruthy());
    expect(screen.getByTestId("canvas-root").dataset.active).toBe("true");
    expect(hostContainer().className).not.toContain("invisible");
  });

  it("hides and deactivates the canvas after navigating to a 虾集 sub-page", async () => {
    const { router } = renderAt("/projects/p1/freezone");
    await waitFor(() => expect(screen.getByTestId("canvas-root")).toBeTruthy());

    await router.navigate({ to: "/projects/$project/ingest", params: { project: "p1" } });

    await waitFor(() =>
      expect(screen.getByTestId("canvas-root").dataset.active).toBe("false"),
    );
    const container = hostContainer();
    expect(container.className).toContain("invisible");
    expect(container.className).toContain("pointer-events-none");
    expect(container.getAttribute("aria-hidden")).toBe("true");
  });

  it("does not mount the canvas for a project that never opened 虾画", async () => {
    renderAt("/projects/p1/ingest");
    await waitFor(() => expect(screen.getByText("ingest")).toBeTruthy());
    expect(screen.queryByTestId("canvas-root")).toBeNull();
  });

  it("retains the same-project canvas and replaces the complete scope on a project switch", async () => {
    const { router } = renderAt("/projects/p1/freezone?canvas=one&compose=clip-a");
    const a = await screen.findByTestId("canvas-root");
    expect(a.dataset).toMatchObject({ project: "p1", canvas: "one", compose: "clip-a" });
    await router.navigate({ href: "/projects/p1/ingest?canvas=ignored&compose=ignored" });
    await waitFor(() => expect(screen.getByTestId("canvas-root")).toBe(a));
    expect(a.dataset).toMatchObject({ active: "false", canvas: "one" });
    expect(a.dataset.compose).toBeUndefined();

    await router.navigate({ href: "/projects/p2/freezone?canvas=two&compose=clip-b" });
    await waitFor(() => expect(screen.getByTestId("canvas-root").dataset).toMatchObject({
      project: "p2", canvas: "two", compose: "clip-b", active: "true",
    }));
    expect(a.isConnected).toBe(false);

    await router.navigate({ href: "/projects/p3/ingest" });
    await waitFor(() => expect(screen.queryByTestId("canvas-root")).toBeNull());
  });
});
