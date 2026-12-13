// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { EpisodeSourceEditor } from "@/components/episode/episode-source-editor";
import { useEpisodeSourceDraft } from "@/hooks/use-episode-source-draft";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (_: string, options: { count: number }) => `${options.count} 段` }),
}));

const labels = {
  rawLabel: "原文",
  rawActionLabel: "点击查看原文",
  noRawText: "暂无原文",
  sourceLabel: "分镜源文本",
  sourceMeta: (count: number) => `编辑后的内容自动保存，当前共 ${count} 行`,
  sourcePlaceholder: "填写分镜源文本",
  linePreviewLabel: "行切分预览",
  lineCount: (count: number) => `${count} 行`,
  noLines: "暂无可生成行",
};

function Editor({ rawContent, sourceText, onSave }: {
  rawContent: string;
  sourceText: string;
  onSave: (value: string) => Promise<void>;
}) {
  const draft = useEpisodeSourceDraft(sourceText, rawContent, onSave);
  return <EpisodeSourceEditor rawContent={rawContent} draft={draft.value} labels={labels} onChange={draft.edit} onBlur={() => void draft.save()} />;
}

describe("EpisodeSourceEditor", () => {
  it("opens raw content in a dialog and saves edited beat source text on blur", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <Editor
        rawContent="第一章原文"
        sourceText="旧分镜源文本"
        onSave={onSave}
      />,
    );

    expect(screen.queryByText("第一章原文")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "点击查看原文" }));
    expect(screen.getByText("第一章原文")).toBeInTheDocument();

    const source = screen.getByLabelText("分镜源文本");
    expect(source).toHaveValue("旧分镜源文本");

    fireEvent.change(source, { target: { value: "新分镜源文本" } });
    fireEvent.blur(source);

    await waitFor(() => expect(onSave).toHaveBeenCalledWith("新分镜源文本"));
  });

  it("edits multiline story paragraphs in a unified textarea without forced line numbering", () => {
    render(
      <Editor
        rawContent=""
        sourceText={"第一段暴雨深夜。\r\n\r\n第二段推门而入。"}
        onSave={vi.fn()}
      />,
    );

    expect(screen.queryByLabelText("分镜源文本 1")).not.toBeInTheDocument();
    const source = screen.getByLabelText("分镜源文本");
    expect(source).toHaveValue("第一段暴雨深夜。\n\n第二段推门而入。");
    expect(screen.getByText(/2 段/)).toBeInTheDocument();
  });

  it("saves normalized multiline paragraphs on blur without splitting into separate inputs", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <Editor
        rawContent=""
        sourceText="第一段"
        onSave={onSave}
      />,
    );

    const source = screen.getByLabelText("分镜源文本");
    fireEvent.change(source, { target: { value: "改写第一段\r\n改写第二段" } });
    fireEvent.blur(source);

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("改写第一段\n改写第二段"),
    );
  });

  it("keeps newer input through stale refetches and drains saves in order before generation", async () => {
    let finishFirst!: () => void;
    const persist = vi.fn<(value: string) => Promise<void>>()
      .mockImplementationOnce(() => new Promise((resolve) => { finishFirst = resolve; }))
      .mockResolvedValueOnce(undefined);
    const { result, rerender } = renderHook(({ remote }) => useEpisodeSourceDraft(remote, "", persist), {
      initialProps: { remote: "server original" },
    });
    act(() => result.current.edit("first edit"));
    const first = result.current.save();
    await waitFor(() => expect(persist).toHaveBeenCalledExactlyOnceWith("first edit"));
    act(() => result.current.edit("latest edit"));
    rerender({ remote: "stale refresh" });
    expect(result.current.value).toBe("latest edit");
    expect(result.current.save(true)).toBe(first);
    await act(async () => { finishFirst(); await first; });
    expect(persist.mock.calls).toEqual([["first edit"], ["latest edit"]]);
    expect(await first).toBe("latest edit");
    expect(result.current.hasPendingChanges()).toBe(false);
  });

  it("rejects the save gate and keeps the unsaved draft when the write fails", async () => {
    const persist = vi.fn().mockRejectedValue(new Error("503"));
    const { result } = renderHook(() => useEpisodeSourceDraft("saved", "", persist));
    act(() => result.current.edit("unsaved"));
    await act(async () => { await expect(result.current.save(true)).rejects.toThrow("503"); });
    expect(result.current.value).toBe("unsaved");
    expect(result.current.hasPendingChanges()).toBe(true);
  });
});
