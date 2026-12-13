// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import ky from "ky";
import { describe, expect, it, vi } from "vitest";
import { server } from "@/__mocks__/msw/server";
import { QueryLoadError } from "@/components/query-load-error";
import { useEpisodes, usePipelineStatus } from "@/lib/queries/episodes";
import { useAllProjectSummaries } from "@/lib/queries/projects";

vi.mock("@/lib/api", () => ({ api: ky.create({ baseUrl: "http://localhost:3000/", retry: 0 }) }));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const wrapper = ({ children }: { children: React.ReactNode }) => {
  // The client instance is supplied per test to keep the no-cache and stale
  // cases independent.
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
};
let client: QueryClient;

function Summaries() {
  const query = useAllProjectSummaries();
  return <>
    {query.error && <QueryLoadError cached={query.data !== undefined} fetching={query.isFetching} retry={query.refetch} />}
    {query.data?.length === 0 && <p>empty</p>}
    {query.data?.map((item) => <p key={item.id}>{item.name}</p>)}
  </>;
}

describe("project and episode query states", () => {
  it("separates a first 503, a refresh 503 with cached rows and a successful empty response", async () => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let body: unknown;
    server.use(http.get("*/api/v1/projects/summaries", () => body
      ? HttpResponse.json(body)
      : HttpResponse.json({ ok: false }, { status: 503 })));
    render(<Summaries />, { wrapper });
    expect(await screen.findByRole("alert")).toHaveTextContent("common.queryLoadFailed");
    expect(screen.queryByText("empty")).not.toBeInTheDocument();
    body = { ok: true, data: [{ project_id: "p", name: "Existing project", status: "active" }] };
    fireEvent.click(screen.getByRole("button", { name: "common.retry" }));
    expect(await screen.findByText("Existing project")).toBeInTheDocument();

    body = undefined;
    void client.invalidateQueries();
    expect(await screen.findByRole("status")).toHaveTextContent("common.queryRefreshFailed");
    expect(screen.getByText("Existing project")).toBeInTheDocument();

    body = { ok: true, data: [] };
    fireEvent.click(screen.getByRole("button", { name: "common.retry" }));
    expect(await screen.findByText("empty")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("rejects a failed episode envelope and a malformed pipeline instead of returning empty data", async () => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    server.use(
      http.get("*/api/v1/projects/demo/episodes", () => HttpResponse.json({ ok: false, data: [] })),
      http.get("*/api/v1/projects/demo/pipeline/status", () => HttpResponse.json({ ok: true, data: {} })),
    );
    const { result } = renderHook(() => ({ episodes: useEpisodes("demo"), pipeline: usePipelineStatus("demo") }), { wrapper });
    await waitFor(() => expect(result.current.episodes.error).toBeInstanceOf(Error));
    await waitFor(() => expect(result.current.pipeline.error).toBeInstanceOf(Error));
    expect(result.current.episodes.data).toBeUndefined();
    expect(result.current.pipeline.data).toBeUndefined();
  });
});
