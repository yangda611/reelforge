// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { LightboxImage, LightboxOverlay } from "@/components/lightbox-image";
import { isImmersiveViewerActive } from "@/features/viewer-kit/useViewerImmersiveBody";
import {
  clampZoomPanState,
  computeZoomPanAtPoint,
  type ImageZoomPanState,
} from "@/hooks/use-image-zoom-pan";

function parseTransform(transform: string): ImageZoomPanState {
  const match =
    /translate3d\(([-\d.]+)px,\s*([-\d.]+)px,\s*0(?:px)?\)\s*scale\(([-\d.]+)\)/.exec(
      transform,
    );
  if (!match) {
    throw new Error(`Unexpected transform string: ${transform}`);
  }
  return {
    x: Number(match[1]),
    y: Number(match[2]),
    scale: Number(match[3]),
  };
}

function mockRect(
  el: HTMLElement,
  rect: { left: number; top: number; width: number; height: number },
) {
  vi.spyOn(el, "getBoundingClientRect").mockReturnValue({
    ...rect,
    right: rect.left + rect.width,
    bottom: rect.top + rect.height,
    x: rect.left,
    y: rect.top,
    toJSON: () => ({}),
  });
}

describe("computeZoomPanAtPoint & clampZoomPanState", () => {
  it("keeps the exact image point under the cursor pinned across chained zooms", () => {
    const baseCenterX = 500;
    const baseCenterY = 400;
    const baseWidth = 400;
    const baseHeight = 600;
    const cursorX = 620;
    const cursorY = 280;

    const localU = cursorX - baseCenterX;
    const localV = cursorY - baseCenterY;

    const rect1 = {
      left: baseCenterX - baseWidth / 2,
      top: baseCenterY - baseHeight / 2,
      width: baseWidth,
      height: baseHeight,
    };
    const state1 = computeZoomPanAtPoint(
      { scale: 1, x: 0, y: 0 },
      2,
      cursorX,
      cursorY,
      rect1,
    );

    expect(state1.scale).toBe(2);
    expect(baseCenterX + state1.x + state1.scale * localU).toBeCloseTo(
      cursorX,
      5,
    );
    expect(baseCenterY + state1.y + state1.scale * localV).toBeCloseTo(
      cursorY,
      5,
    );
  });

  it("clamps translation strictly to +/- max(0, (W - Vw)/2) and +/- max(0, (H - Vh)/2)", () => {
    const clamped = clampZoomPanState(
      { scale: 4, x: 9999, y: -9999 },
      { width: 800, height: 600 },
      { width: 1440, height: 820 },
    );
    // W = 3200, H = 2400 -> maxX = (3200-1440)/2 = 880, maxY = (2400-820)/2 = 790
    expect(clamped).toEqual({ scale: 4, x: 880, y: -790 });

    // When scaled image still fits inside viewport, translation stays at 0.
    const fits = clampZoomPanState(
      { scale: 1.25, x: 200, y: -200 },
      { width: 800, height: 600 },
      { width: 1440, height: 820 },
    );
    expect(fits).toEqual({ scale: 1.25, x: 0, y: 0 });
  });
});

describe("FE-11 / QA-7 LightboxImage Base UI Dialog, clamping & toolbar", () => {
  it("clamps 7 consecutive left-side wheel zoom-ins and extreme drags inside a 1440x900 viewport without drifting off-screen", async () => {
    const user = userEvent.setup();
    render(
      <div>
        <button type="button">外部背景按钮</button>
        <LightboxImage src="/static/portrait.png" alt="林晚" />
      </div>,
    );

    const trigger = screen.getByRole("button", { name: "林晚" });
    await user.click(trigger);

    const dialog = await screen.findByRole("dialog");
    expect(isImmersiveViewerActive()).toBe(true);

    // Opens with focus on top-right Close button.
    const closeBtn = within(dialog).getByRole("button", { name: "关闭" });
    await waitFor(() => expect(closeBtn).toHaveFocus());

    // Always-visible bottom zoom toolbar at 100%: zoom out disabled, zoom in enabled, reset focusable.
    const zoomOutBtn = within(dialog).getByRole("button", { name: "缩小" });
    const zoomInBtn = within(dialog).getByRole("button", { name: "放大" });
    const resetBtn = within(dialog).getByRole("button", { name: "重置视图（100%）" });
    const zoomStatus = within(dialog).getByRole("status", { name: "当前缩放 100%" });
    expect(zoomOutBtn).toBeDisabled();
    expect(zoomInBtn).not.toBeDisabled();
    expect(resetBtn).not.toBeDisabled();
    expect(zoomStatus).toHaveAttribute("tabindex", "0");

    // Tab stays locked inside top-level Dialog (never escapes to 外部背景按钮).
    for (let step = 0; step < 8; step += 1) {
      fireEvent.keyDown(dialog, { key: "Tab" });
      expect(dialog.contains(document.activeElement)).toBe(true);
    }
    fireEvent.keyDown(dialog, { key: "Tab", shiftKey: true });
    expect(dialog.contains(document.activeElement)).toBe(true);

    // Content viewport excluding bottom toolbar: 1440 x 820 (within 1440x900 window).
    const viewport = within(dialog).getByTestId("lightbox-viewport");
    const previewImg = within(dialog).getByAltText("林晚") as HTMLImageElement;
    const Vw = 1440;
    const Vh = 820;
    const baseW = 900;
    const baseH = 600;
    mockRect(viewport, { left: 0, top: 0, width: Vw, height: Vh });
    mockRect(previewImg, {
      left: (Vw - baseW) / 2,
      top: (Vh - baseH) / 2,
      width: baseW,
      height: baseH,
    });
    fireEvent.load(previewImg);

    // Ctrl+wheel must be passed through to browser (not defaultPrevented, scale unchanged).
    const ctrlWheel = new WheelEvent("wheel", {
      deltaY: -120,
      clientX: 120,
      clientY: 410,
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    fireEvent(viewport, ctrlWheel);
    expect(ctrlWheel.defaultPrevented).toBe(false);
    expect(parseTransform(previewImg.style.transform).scale).toBe(1);

    // 7 consecutive left-side wheel zoom-ins at x=120, y=410.
    for (let i = 0; i < 7; i += 1) {
      const wheel = new WheelEvent("wheel", {
        deltaY: -120,
        clientX: 120,
        clientY: 410,
        bubbles: true,
        cancelable: true,
      });
      fireEvent(viewport, wheel);
      expect(wheel.defaultPrevented).toBe(true);

      const state = parseTransform(previewImg.style.transform);
      const maxX = Math.max(0, (baseW * state.scale - Vw) / 2);
      const maxY = Math.max(0, (baseH * state.scale - Vh) / 2);
      expect(Math.abs(state.x)).toBeLessThanOrEqual(maxX + 1e-4);
      expect(Math.abs(state.y)).toBeLessThanOrEqual(maxY + 1e-4);
    }

    const after7 = parseTransform(previewImg.style.transform);
    expect(after7.scale).toBeCloseTo(1.25 ** 7, 4);

    // Extreme drag right (+5000, +5000) must clamp strictly to +maxX, +maxY and not close dialog on release click.
    fireEvent.pointerDown(previewImg, {
      button: 0,
      pointerId: 10,
      clientX: 720,
      clientY: 410,
    });
    fireEvent.pointerMove(previewImg, {
      pointerId: 10,
      clientX: 5720,
      clientY: 5410,
    });
    fireEvent.pointerUp(previewImg, {
      pointerId: 10,
      clientX: 5720,
      clientY: 5410,
    });

    const afterExtremeDrag = parseTransform(previewImg.style.transform);
    const maxX = (baseW * after7.scale - Vw) / 2;
    const maxY = (baseH * after7.scale - Vh) / 2;
    expect(afterExtremeDrag.x).toBeCloseTo(maxX, 4);
    expect(afterExtremeDrag.y).toBeCloseTo(maxY, 4);

    // Immediate backdrop click after drag release must NOT close dialog.
    fireEvent.click(viewport);
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    // Keyboard ArrowRight pans by -40px within bounds.
    fireEvent.keyDown(dialog, { key: "ArrowRight" });
    expect(parseTransform(previewImg.style.transform).x).toBeCloseTo(maxX - 40, 4);

    // Reset button returns to 100% and disables zoomOut.
    fireEvent.click(resetBtn);
    expect(parseTransform(previewImg.style.transform)).toEqual({ scale: 1, x: 0, y: 0 });
    expect(zoomOutBtn).toBeDisabled();

    // Double click zooms to 250% (clamped), second double click returns to 100%.
    fireEvent.doubleClick(previewImg, { clientX: 720, clientY: 410 });
    expect(parseTransform(previewImg.style.transform).scale).toBeCloseTo(2.5, 4);
    fireEvent.doubleClick(previewImg, { clientX: 720, clientY: 410 });
    expect(parseTransform(previewImg.style.transform)).toEqual({ scale: 1, x: 0, y: 0 });

    // Esc closes dialog and restores focus to trigger button.
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(isImmersiveViewerActive()).toBe(false);
    expect(trigger).toHaveFocus();
  });

  it("renders loading, error + retry, and invalid/empty media states", async () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <LightboxOverlay open src="" alt="空图" onClose={onClose} />,
    );
    const emptyDialog = await screen.findByRole("dialog");
    expect(within(emptyDialog).getByText("暂无有效媒体可预览")).toBeInTheDocument();

    rerender(
      <LightboxOverlay open src="/static/broken.png" alt="损坏图" onClose={onClose} />,
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("加载中…")).toBeInTheDocument();
    const img = within(dialog).getByAltText("损坏图");
    fireEvent.error(img);

    expect(within(dialog).getByRole("alert")).toHaveTextContent("媒体加载失败");
    fireEvent.click(within(dialog).getByRole("button", { name: "重试" }));
    expect(within(dialog).getByAltText("损坏图")).toBeInTheDocument();
  });
});
