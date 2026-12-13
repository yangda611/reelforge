// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useState } from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { isImmersiveViewerActive } from "@/features/viewer-kit/useViewerImmersiveBody";
import { ImageViewerModal } from "@/features/canvas/ui/ImageViewerModal";

const images = ["/static/current.png", "/static/history.png"];

function Viewer({ onClose = () => {} }: { onClose?: () => void }) {
  const [open, setOpen] = useState(false);
  const [index, setIndex] = useState(0);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        打开图片
      </button>
      <ImageViewerModal
        open={open}
        imageUrl={images[index]}
        imageList={images}
        currentIndex={index}
        onClose={() => {
          setOpen(false);
          onClose();
        }}
        onSelect={setIndex}
        onNavigate={(direction) =>
          setIndex((value) =>
            Math.max(
              0,
              Math.min(images.length - 1, value + (direction === "next" ? 1 : -1)),
            ),
          )
        }
      />
    </>
  );
}

it("browses history with thumbnails and arrow keys, focuses close on open, and restores trigger focus on Escape", async () => {
  const user = userEvent.setup();
  const onClose = vi.fn();
  render(<Viewer onClose={onClose} />);
  const trigger = screen.getByRole("button", { name: "打开图片" });
  await user.click(trigger);

  const dialog = await screen.findByRole("dialog", { name: "查看图片详情" });
  expect(isImmersiveViewerActive()).toBe(true);
  const close = within(dialog).getByRole("button", { name: "关闭" });
  await waitFor(() => expect(close).toHaveFocus());

  const image = within(dialog).getByAltText("图片");
  await user.click(within(dialog).getByRole("button", { name: "查看第 2 张图片" }));
  expect(image).toHaveAttribute("src", images[1]);
  expect(onClose).not.toHaveBeenCalled();

  await user.keyboard("{ArrowLeft}");
  expect(image).toHaveAttribute("src", images[0]);

  fireEvent.click(image);
  expect(onClose).not.toHaveBeenCalled();

  await user.keyboard("{Escape}");
  expect(onClose).toHaveBeenCalledOnce();
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(isImmersiveViewerActive()).toBe(false);
  expect(trigger).toHaveFocus();
});

it("exposes always-visible bottom zoom toolbar with 100%-800% bounds, focus lock, and error retry", async () => {
  const user = userEvent.setup();
  render(<Viewer />);
  await user.click(screen.getByRole("button", { name: "打开图片" }));

  const dialog = await screen.findByRole("dialog");
  const zoomOut = within(dialog).getByRole("button", { name: "缩小" });
  const zoomIn = within(dialog).getByRole("button", { name: "放大" });
  const reset = within(dialog).getByRole("button", { name: "重置视图（100%）" });
  const percent = within(dialog).getByRole("status", { name: "当前缩放 100%" });

  expect(zoomOut).toBeDisabled();
  expect(zoomIn).not.toBeDisabled();
  expect(reset).not.toBeDisabled();
  expect(percent).toHaveAttribute("tabindex", "0");

  // Zoom all the way to 800% (1.25^10 > 8 -> clamped at 800%, zoomIn disabled).
  for (let i = 0; i < 10; i += 1) {
    fireEvent.click(zoomIn);
  }
  expect(within(dialog).getByRole("status", { name: "当前缩放 800%" })).toBeInTheDocument();
  expect(zoomIn).toBeDisabled();
  expect(zoomOut).not.toBeDisabled();

  // Reset restores 100% cleanly.
  fireEvent.click(reset);
  expect(within(dialog).getByRole("status", { name: "当前缩放 100%" })).toBeInTheDocument();
  expect(zoomOut).toBeDisabled();

  // Image error shows alert and retry restores image.
  const img = within(dialog).getByAltText("图片");
  fireEvent.error(img);
  expect(within(dialog).getByRole("alert")).toHaveTextContent("媒体加载失败");
  fireEvent.click(within(dialog).getByRole("button", { name: "重试" }));
  expect(within(dialog).getByAltText("图片")).toBeInTheDocument();

  await user.click(within(dialog).getByRole("button", { name: "关闭" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(isImmersiveViewerActive()).toBe(false);
});
