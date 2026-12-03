// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { LightboxImage } from "@/components/lightbox-image";
import {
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

describe("computeZoomPanAtPoint", () => {
  it("keeps the exact image point under the cursor pinned across chained zooms", () => {
    const baseCenterX = 500;
    const baseCenterY = 400;
    const baseWidth = 400;
    const baseHeight = 600;
    const cursorX = 620;
    const cursorY = 280;

    // Local coordinate relative to image center before zoom (scale = 1, x = 0, y = 0).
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

    // Zoom again at a different cursor point on the already-zoomed image.
    const cursor2X = 430;
    const cursor2Y = 510;
    const local2U = (cursor2X - (baseCenterX + state1.x)) / state1.scale;
    const local2V = (cursor2Y - (baseCenterY + state1.y)) / state1.scale;

    const rect2 = {
      left: baseCenterX + state1.x - (baseWidth * state1.scale) / 2,
      top: baseCenterY + state1.y - (baseHeight * state1.scale) / 2,
      width: baseWidth * state1.scale,
      height: baseHeight * state1.scale,
    };
    const state2 = computeZoomPanAtPoint(
      state1,
      3.5,
      cursor2X,
      cursor2Y,
      rect2,
    );

    expect(state2.scale).toBe(3.5);
    expect(baseCenterX + state2.x + state2.scale * local2U).toBeCloseTo(
      cursor2X,
      5,
    );
    expect(baseCenterY + state2.y + state2.scale * local2V).toBeCloseTo(
      cursor2Y,
      5,
    );
  });

  it("clamps to maxScale and resets translation to origin when zooming back to minScale", () => {
    const rect = { left: 300, top: 200, width: 400, height: 400 };
    const clampedHigh = computeZoomPanAtPoint(
      { scale: 4, x: -50, y: 30 },
      20,
      600,
      300,
      rect,
    );
    expect(clampedHigh.scale).toBe(8);

    const resetLow = computeZoomPanAtPoint(
      clampedHigh,
      0.5,
      600,
      300,
      rect,
    );
    expect(resetLow).toEqual({ scale: 1, x: 0, y: 0 });
  });
});

describe("LightboxImage zoom & pan interactions", () => {
  it("zooms around cursor on mouse wheel, pans on left-drag without closing backdrop, and resets cleanly", () => {
    render(<LightboxImage src="/static/portrait.png" alt="林晚" />);

    fireEvent.click(screen.getByRole("button"));
    const downloadLink = screen.getByRole("link", { name: "Download image" });
    expect(downloadLink).toHaveAttribute("href", "/static/portrait.png");

    // Locate the full-size image inside the portal overlay.
    const images = screen.getAllByAltText("林晚");
    const previewImg = images[images.length - 1] as HTMLImageElement;
    const overlay = previewImg.parentElement as HTMLDivElement;

    // Mock image geometry centered at (500, 400), size 400x600.
    vi.spyOn(previewImg, "getBoundingClientRect").mockReturnValue({
      left: 300,
      top: 100,
      right: 700,
      bottom: 700,
      width: 400,
      height: 600,
      x: 300,
      y: 100,
      toJSON: () => ({}),
    });

    // Wheel up (deltaY < 0) at bottom-right quadrant (620, 520).
    // Because cursor is (+120, +120) from center, zooming in must shift image by negative (x, y).
    const wheelEvent = new WheelEvent("wheel", {
      deltaY: -120,
      clientX: 620,
      clientY: 520,
      bubbles: true,
      cancelable: true,
    });
    fireEvent(overlay, wheelEvent);
    expect(wheelEvent.defaultPrevented).toBe(true);

    const afterZoom = parseTransform(previewImg.style.transform);
    expect(afterZoom.scale).toBeGreaterThan(1.1);
    expect(afterZoom.x).toBeLessThan(0);
    expect(afterZoom.y).toBeLessThan(0);

    // Zoom percentage reset button appears while zoomed.
    const resetPill = screen.getByRole("button", {
      name: `${Math.round(afterZoom.scale * 100)}%`,
    });
    expect(resetPill).toBeInTheDocument();

    // Right-button pointer down should NOT drag.
    fireEvent.pointerDown(previewImg, {
      button: 2,
      pointerId: 1,
      clientX: 500,
      clientY: 400,
    });
    fireEvent.pointerMove(previewImg, {
      pointerId: 1,
      clientX: 560,
      clientY: 440,
    });
    expect(parseTransform(previewImg.style.transform)).toEqual(afterZoom);

    // Left-button drag pans by (+45, -30) and must not close the overlay on release click.
    fireEvent.pointerDown(previewImg, {
      button: 0,
      pointerId: 2,
      clientX: 500,
      clientY: 400,
    });
    fireEvent.pointerMove(previewImg, {
      pointerId: 2,
      clientX: 545,
      clientY: 370,
    });
    fireEvent.pointerUp(previewImg, {
      pointerId: 2,
      clientX: 545,
      clientY: 370,
    });

    const afterPan = parseTransform(previewImg.style.transform);
    expect(afterPan.scale).toBeCloseTo(afterZoom.scale, 5);
    expect(afterPan.x).toBeCloseTo(afterZoom.x + 45, 5);
    expect(afterPan.y).toBeCloseTo(afterZoom.y - 30, 5);

    // Simulated backdrop click right after pointerup is suppressed by drag guard.
    fireEvent.click(overlay);
    expect(
      screen.getByRole("link", { name: "Download image" }),
    ).toBeInTheDocument();

    // Clicking the zoom pill resets back to 100% and hides the pill.
    fireEvent.click(resetPill);
    expect(parseTransform(previewImg.style.transform)).toEqual({
      scale: 1,
      x: 0,
      y: 0,
    });
    expect(
      screen.queryByRole("button", {
        name: `${Math.round(afterZoom.scale * 100)}%`,
      }),
    ).not.toBeInTheDocument();

    // Double-click zooms in to 2.5x anchored at cursor, and second double-click resets.
    fireEvent.doubleClick(previewImg, { clientX: 600, clientY: 300 });
    const afterDblClick = parseTransform(previewImg.style.transform);
    expect(afterDblClick.scale).toBeCloseTo(2.5, 5);
    expect(afterDblClick.x).toBeCloseTo(-150, 5);
    expect(afterDblClick.y).toBeCloseTo(150, 5);

    fireEvent.doubleClick(previewImg, { clientX: 600, clientY: 300 });
    expect(parseTransform(previewImg.style.transform)).toEqual({
      scale: 1,
      x: 0,
      y: 0,
    });

    // Clicking the backdrop now closes the lightbox.
    fireEvent.click(overlay);
    expect(
      screen.queryByRole("link", { name: "Download image" }),
    ).not.toBeInTheDocument();
  });
});
