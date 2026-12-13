// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";

export interface ImageZoomPanState {
  scale: number;
  x: number;
  y: number;
}

export interface RectLike {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface SizeLike {
  width: number;
  height: number;
}

export const DEFAULT_MIN_ZOOM_SCALE = 1;
export const DEFAULT_MAX_ZOOM_SCALE = 8;
export const ZOOM_STEP_FACTOR = 1.25;
export const DOUBLE_CLICK_ZOOM_SCALE = 2.5;
export const KEYBOARD_PAN_STEP_PX = 40;
const DRAG_THRESHOLD_PX = 3;

const INITIAL_STATE: ImageZoomPanState = { scale: 1, x: 0, y: 0 };

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function normalizeWheelDeltaY(deltaY: number, deltaMode: number): number {
  if (deltaMode === 1) return deltaY * 24;
  if (deltaMode === 2) return deltaY * 240;
  return deltaY;
}

/**
 * Clamp translation `(x, y)` relative to center so the scaled image `(W, H)`
 * never drifts outside the content viewport `(Vw, Vh)`.
 */
export function clampZoomPanState(
  state: ImageZoomPanState,
  baseImageSize: SizeLike | null | undefined,
  viewportSize: SizeLike | null | undefined,
  options?: { minScale?: number; maxScale?: number },
): ImageZoomPanState {
  const minScale = options?.minScale ?? DEFAULT_MIN_ZOOM_SCALE;
  const maxScale = options?.maxScale ?? DEFAULT_MAX_ZOOM_SCALE;
  const scale = clamp(state.scale, minScale, maxScale);

  if (scale <= minScale + 1e-4) {
    return { scale: minScale, x: 0, y: 0 };
  }

  if (
    !baseImageSize ||
    !viewportSize ||
    baseImageSize.width <= 0 ||
    baseImageSize.height <= 0 ||
    viewportSize.width <= 0 ||
    viewportSize.height <= 0
  ) {
    return { scale, x: state.x, y: state.y };
  }

  const scaledWidth = baseImageSize.width * scale;
  const scaledHeight = baseImageSize.height * scale;
  const maxX = Math.max(0, (scaledWidth - viewportSize.width) / 2);
  const maxY = Math.max(0, (scaledHeight - viewportSize.height) / 2);

  const clampedX = clamp(state.x, -maxX, maxX);
  const clampedY = clamp(state.y, -maxY, maxY);

  return {
    scale,
    x: clampedX === 0 ? 0 : clampedX,
    y: clampedY === 0 ? 0 : clampedY,
  };
}

/**
 * Compute the next zoom/pan transform so the image pixel currently beneath
 * ``(clientX, clientY)`` stays anchored at that exact screen coordinate.
 *
 * Assumes ``transform: translate3d(x px, y px, 0) scale(scale)`` with
 * ``transform-origin: center center``.
 */
export function computeZoomPanAtPoint(
  current: ImageZoomPanState,
  nextScaleRaw: number,
  clientX: number,
  clientY: number,
  imageRect: RectLike,
  options?: {
    minScale?: number;
    maxScale?: number;
    baseImageSize?: SizeLike | null;
    viewportSize?: SizeLike | null;
  },
): ImageZoomPanState {
  const minScale = options?.minScale ?? DEFAULT_MIN_ZOOM_SCALE;
  const maxScale = options?.maxScale ?? DEFAULT_MAX_ZOOM_SCALE;
  const nextScale = clamp(nextScaleRaw, minScale, maxScale);

  if (nextScale <= minScale + 1e-4) {
    return { scale: minScale, x: 0, y: 0 };
  }
  if (Math.abs(nextScale - current.scale) < 1e-6) {
    return clampZoomPanState(current, options?.baseImageSize, options?.viewportSize, {
      minScale,
      maxScale,
    });
  }

  const renderedCenterX = imageRect.left + imageRect.width / 2;
  const renderedCenterY = imageRect.top + imageRect.height / 2;
  const dx = clientX - renderedCenterX;
  const dy = clientY - renderedCenterY;
  const ratio = nextScale / current.scale;

  const nextState: ImageZoomPanState = {
    scale: nextScale,
    x: current.x + dx * (1 - ratio),
    y: current.y + dy * (1 - ratio),
  };

  return clampZoomPanState(nextState, options?.baseImageSize, options?.viewportSize, {
    minScale,
    maxScale,
  });
}

export interface UseImageZoomPanOptions {
  active: boolean;
  resetKey?: string | number;
  minScale?: number;
  maxScale?: number;
}

interface BaseGeometry {
  centerX: number;
  centerY: number;
  width: number;
  height: number;
}

export function useImageZoomPan({
  active,
  resetKey,
  minScale = DEFAULT_MIN_ZOOM_SCALE,
  maxScale = DEFAULT_MAX_ZOOM_SCALE,
}: UseImageZoomPanOptions) {
  const [transform, setTransform] = useState<ImageZoomPanState>(INITIAL_STATE);
  const [isDragging, setIsDragging] = useState(false);

  const containerNodeRef = useRef<HTMLDivElement | null>(null);
  const [containerEl, setContainerEl] = useState<HTMLDivElement | null>(null);
  const containerRef = useCallback((node: HTMLDivElement | null) => {
    containerNodeRef.current = node;
    setContainerEl(node);
  }, []);
  const imageRef = useRef<HTMLImageElement | null>(null);
  const transformRef = useRef<ImageZoomPanState>(INITIAL_STATE);
  transformRef.current = transform;
  const committedTransformRef = useRef<ImageZoomPanState>(INITIAL_STATE);
  const cachedBaseGeometryRef = useRef<BaseGeometry | null>(null);

  useLayoutEffect(() => {
    committedTransformRef.current = transform;
  }, [transform]);

  const activePointersRef = useRef<Map<number, { x: number; y: number }>>(new Map());
  const dragSessionRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
    moved: boolean;
  } | null>(null);
  const pinchSessionRef = useRef<{
    startDistance: number;
    startScale: number;
    lastMidX: number;
    lastMidY: number;
    moved: boolean;
  } | null>(null);
  const suppressNextClickRef = useRef(false);
  const clearSuppressionTimerRef = useRef<number | null>(null);

  const clearDragSuppression = useCallback(() => {
    suppressNextClickRef.current = false;
    if (clearSuppressionTimerRef.current !== null) {
      window.clearTimeout(clearSuppressionTimerRef.current);
      clearSuppressionTimerRef.current = null;
    }
  }, []);

  const armDragSuppression = useCallback(() => {
    suppressNextClickRef.current = true;
    if (clearSuppressionTimerRef.current !== null) {
      window.clearTimeout(clearSuppressionTimerRef.current);
    }
    clearSuppressionTimerRef.current = window.setTimeout(() => {
      suppressNextClickRef.current = false;
      clearSuppressionTimerRef.current = null;
    }, 0);
  }, []);

  const measureViewport = useCallback((): SizeLike | null => {
    const container = containerNodeRef.current;
    if (container) {
      const rect = container.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        return { width: rect.width, height: rect.height };
      }
      if (container.clientWidth > 0 && container.clientHeight > 0) {
        return { width: container.clientWidth, height: container.clientHeight };
      }
    }
    return null;
  }, []);

  const measureBaseGeometry = useCallback((): BaseGeometry | null => {
    const imageEl = imageRef.current;
    if (!imageEl) return null;
    const rect = imageEl.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;

    const committed = committedTransformRef.current;

    // Real browsers expose exact untransformed layout size on offsetWidth/Height.
    if (imageEl.offsetWidth > 0 && imageEl.offsetHeight > 0) {
      const geom: BaseGeometry = {
        centerX: rect.left + rect.width / 2 - committed.x,
        centerY: rect.top + rect.height / 2 - committed.y,
        width: imageEl.offsetWidth,
        height: imageEl.offsetHeight,
      };
      cachedBaseGeometryRef.current = geom;
      return geom;
    }

    // In jsdom offsetWidth/Height are 0 and mocked getBoundingClientRect may be
    // either static (100% layout box) or dynamically transformed.
    if (committed.scale <= minScale + 1e-4) {
      const geom: BaseGeometry = {
        centerX: rect.left + rect.width / 2,
        centerY: rect.top + rect.height / 2,
        width: rect.width,
        height: rect.height,
      };
      cachedBaseGeometryRef.current = geom;
      return geom;
    }

    const cached = cachedBaseGeometryRef.current;
    if (cached) {
      const staticDiff = Math.abs(rect.width - cached.width);
      const scaledDiff = Math.abs(rect.width - cached.width * committed.scale);
      if (staticDiff <= scaledDiff) {
        return cached;
      }
    }

    const safeScale = committed.scale > 0 ? committed.scale : 1;
    const geom: BaseGeometry = {
      centerX: rect.left + rect.width / 2 - committed.x,
      centerY: rect.top + rect.height / 2 - committed.y,
      width: rect.width / safeScale,
      height: rect.height / safeScale,
    };
    cachedBaseGeometryRef.current = geom;
    return geom;
  }, [minScale]);

  const renderedRectFor = (base: BaseGeometry, state: ImageZoomPanState): RectLike => {
    const w = base.width * state.scale;
    const h = base.height * state.scale;
    return {
      left: base.centerX + state.x - w / 2,
      top: base.centerY + state.y - h / 2,
      width: w,
      height: h,
    };
  };

  const reclamp = useCallback(() => {
    const base = measureBaseGeometry();
    const viewport = measureViewport();
    setTransform((prev) =>
      clampZoomPanState(prev, base, viewport, { minScale, maxScale }),
    );
  }, [maxScale, measureBaseGeometry, measureViewport, minScale]);

  const reset = useCallback(() => {
    activePointersRef.current.clear();
    dragSessionRef.current = null;
    pinchSessionRef.current = null;
    cachedBaseGeometryRef.current = null;
    clearDragSuppression();
    setIsDragging(false);
    setTransform(INITIAL_STATE);
  }, [clearDragSuppression]);

  useEffect(() => {
    reset();
  }, [active, resetKey, reset]);

  useEffect(() => () => clearDragSuppression(), [clearDragSuppression]);

  useEffect(() => {
    if (!active) return;
    const onResize = () => reclamp();
    window.addEventListener("resize", onResize);
    let observer: ResizeObserver | null = null;
    if (containerEl && typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(() => reclamp());
      observer.observe(containerEl);
    }
    return () => {
      window.removeEventListener("resize", onResize);
      observer?.disconnect();
    };
  }, [active, containerEl, reclamp]);

  const zoomAtPoint = useCallback(
    (nextScaleRaw: number, clientX: number, clientY: number) => {
      const base = measureBaseGeometry();
      if (!base) return;
      const viewport = measureViewport();
      setTransform((prev) =>
        computeZoomPanAtPoint(
          prev,
          nextScaleRaw,
          clientX,
          clientY,
          renderedRectFor(base, prev),
          {
            minScale,
            maxScale,
            baseImageSize: base,
            viewportSize: viewport,
          },
        ),
      );
    },
    [maxScale, measureBaseGeometry, measureViewport, minScale],
  );

  const zoomByFactorAtViewportCenter = useCallback(
    (factor: number) => {
      const base = measureBaseGeometry();
      const viewport = measureViewport();
      const containerRect = containerNodeRef.current?.getBoundingClientRect();
      const anchorX =
        containerRect && containerRect.width > 0
          ? containerRect.left + containerRect.width / 2
          : base?.centerX ?? 0;
      const anchorY =
        containerRect && containerRect.height > 0
          ? containerRect.top + containerRect.height / 2
          : base?.centerY ?? 0;

      setTransform((prev) => {
        const rawNext = prev.scale * factor;
        const snappedNext =
          Math.abs(rawNext - minScale) < 1e-3 ? minScale : rawNext;
        if (!base) {
          return clampZoomPanState(
            { ...prev, scale: snappedNext },
            null,
            viewport,
            { minScale, maxScale },
          );
        }
        return computeZoomPanAtPoint(
          prev,
          snappedNext,
          anchorX,
          anchorY,
          renderedRectFor(base, prev),
          {
            minScale,
            maxScale,
            baseImageSize: base,
            viewportSize: viewport,
          },
        );
      });
    },
    [maxScale, measureBaseGeometry, measureViewport, minScale],
  );

  const zoomIn = useCallback(() => {
    zoomByFactorAtViewportCenter(ZOOM_STEP_FACTOR);
  }, [zoomByFactorAtViewportCenter]);

  const zoomOut = useCallback(() => {
    zoomByFactorAtViewportCenter(1 / ZOOM_STEP_FACTOR);
  }, [zoomByFactorAtViewportCenter]);

  const panBy = useCallback(
    (dx: number, dy: number) => {
      const base = measureBaseGeometry();
      const viewport = measureViewport();
      setTransform((prev) => {
        if (prev.scale <= minScale + 1e-4) return prev;
        return clampZoomPanState(
          { scale: prev.scale, x: prev.x + dx, y: prev.y + dy },
          base,
          viewport,
          { minScale, maxScale },
        );
      });
    },
    [maxScale, measureBaseGeometry, measureViewport, minScale],
  );

  useEffect(() => {
    if (!active) return;
    const target = containerEl ?? imageRef.current;
    if (!target) return;

    const handleWheel = (event: WheelEvent) => {
      // Ctrl/Cmd + wheel stays with browser zoom.
      if (event.ctrlKey || event.metaKey) return;

      const base = measureBaseGeometry();
      if (!base) return;
      const viewport = measureViewport();

      const rawDelta = normalizeWheelDeltaY(event.deltaY, event.deltaMode);
      if (rawDelta === 0) return;

      event.preventDefault();
      event.stopPropagation();

      const factor = rawDelta < 0 ? ZOOM_STEP_FACTOR : 1 / ZOOM_STEP_FACTOR;

      setTransform((prev) => {
        const rawNext = prev.scale * factor;
        const snappedNext =
          Math.abs(rawNext - minScale) < 1e-3 ? minScale : rawNext;
        return computeZoomPanAtPoint(
          prev,
          snappedNext,
          event.clientX,
          event.clientY,
          renderedRectFor(base, prev),
          {
            minScale,
            maxScale,
            baseImageSize: base,
            viewportSize: viewport,
          },
        );
      });
    };

    target.addEventListener("wheel", handleWheel, { passive: false });
    return () => {
      target.removeEventListener("wheel", handleWheel);
    };
  }, [active, containerEl, maxScale, measureBaseGeometry, measureViewport, minScale]);

  const handlePointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      const isTouch = event.pointerType === "touch";
      if (!isTouch && event.button !== 0) return;

      activePointersRef.current.set(event.pointerId, {
        x: event.clientX,
        y: event.clientY,
      });

      if (activePointersRef.current.size === 2) {
        const [p1, p2] = Array.from(activePointersRef.current.values());
        const startDistance = Math.hypot(p2.x - p1.x, p2.y - p1.y);
        if (startDistance > 0) {
          event.preventDefault();
          event.stopPropagation();
          dragSessionRef.current = null;
          pinchSessionRef.current = {
            startDistance,
            startScale: transformRef.current.scale,
            lastMidX: (p1.x + p2.x) / 2,
            lastMidY: (p1.y + p2.y) / 2,
            moved: true,
          };
          setIsDragging(true);
        }
        return;
      }

      const current = transformRef.current;
      if (current.scale <= minScale + 1e-4) return;
      event.preventDefault();
      event.stopPropagation();
      dragSessionRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        originX: current.x,
        originY: current.y,
        moved: false,
      };
      setIsDragging(true);
      if (typeof event.currentTarget.setPointerCapture === "function") {
        try {
          event.currentTarget.setPointerCapture(event.pointerId);
        } catch {
          // Synthetic/jsdom events may not have an active pointer id to capture.
        }
      }
    },
    [minScale],
  );

  const handlePointerMove = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (activePointersRef.current.has(event.pointerId)) {
        activePointersRef.current.set(event.pointerId, {
          x: event.clientX,
          y: event.clientY,
        });
      }

      const pinch = pinchSessionRef.current;
      if (pinch && activePointersRef.current.size >= 2) {
        const [p1, p2] = Array.from(activePointersRef.current.values());
        const dist = Math.hypot(p2.x - p1.x, p2.y - p1.y);
        const midX = (p1.x + p2.x) / 2;
        const midY = (p1.y + p2.y) / 2;
        if (dist > 0 && pinch.startDistance > 0) {
          const base = measureBaseGeometry();
          const viewport = measureViewport();
          const targetScale = pinch.startScale * (dist / pinch.startDistance);
          const panDx = midX - pinch.lastMidX;
          const panDy = midY - pinch.lastMidY;
          pinch.lastMidX = midX;
          pinch.lastMidY = midY;
          setTransform((prev) => {
            if (!base) {
              return clampZoomPanState(
                { scale: targetScale, x: prev.x + panDx, y: prev.y + panDy },
                null,
                viewport,
                { minScale, maxScale },
              );
            }
            const zoomed = computeZoomPanAtPoint(
              prev,
              targetScale,
              midX,
              midY,
              renderedRectFor(base, prev),
              {
                minScale,
                maxScale,
                baseImageSize: base,
                viewportSize: viewport,
              },
            );
            return clampZoomPanState(
              { scale: zoomed.scale, x: zoomed.x + panDx, y: zoomed.y + panDy },
              base,
              viewport,
              { minScale, maxScale },
            );
          });
        }
        return;
      }

      const session = dragSessionRef.current;
      if (!session || session.pointerId !== event.pointerId) return;
      const dx = event.clientX - session.startX;
      const dy = event.clientY - session.startY;
      if (!session.moved && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
        session.moved = true;
      }
      const base = measureBaseGeometry();
      const viewport = measureViewport();
      setTransform((prev) =>
        clampZoomPanState(
          {
            scale: prev.scale,
            x: session.originX + dx,
            y: session.originY + dy,
          },
          base,
          viewport,
          { minScale, maxScale },
        ),
      );
    },
    [maxScale, measureBaseGeometry, measureViewport, minScale],
  );

  const finishDrag = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      activePointersRef.current.delete(event.pointerId);

      if (pinchSessionRef.current) {
        if (activePointersRef.current.size < 2) {
          if (pinchSessionRef.current.moved) {
            armDragSuppression();
          }
          pinchSessionRef.current = null;
          if (activePointersRef.current.size === 1) {
            const [[remainingId, point]] = Array.from(
              activePointersRef.current.entries(),
            );
            const current = transformRef.current;
            if (current.scale > minScale + 1e-4) {
              dragSessionRef.current = {
                pointerId: remainingId,
                startX: point.x,
                startY: point.y,
                originX: current.x,
                originY: current.y,
                moved: true,
              };
            } else {
              setIsDragging(false);
            }
          } else {
            setIsDragging(false);
          }
        }
      }

      const session = dragSessionRef.current;
      if (!session || session.pointerId !== event.pointerId) return;
      if (session.moved) {
        armDragSuppression();
      }
      dragSessionRef.current = null;
      setIsDragging(false);
      if (typeof event.currentTarget.releasePointerCapture === "function") {
        try {
          event.currentTarget.releasePointerCapture(event.pointerId);
        } catch {
          // Ignore if capture was not acquired.
        }
      }
    },
    [armDragSuppression, minScale],
  );

  const handleDoubleClick = useCallback(
    (event: ReactMouseEvent<HTMLElement>) => {
      event.stopPropagation();
      const current = transformRef.current;
      if (current.scale > minScale + 1e-4) {
        reset();
      } else {
        zoomAtPoint(DOUBLE_CLICK_ZOOM_SCALE, event.clientX, event.clientY);
      }
    },
    [minScale, reset, zoomAtPoint],
  );

  const consumeDragSuppression = useCallback((): boolean => {
    if (!suppressNextClickRef.current) return false;
    clearDragSuppression();
    return true;
  }, [clearDragSuppression]);

  const isZoomed = transform.scale > minScale + 1e-4;
  const canZoomOut = transform.scale > minScale + 1e-4;
  const canZoomIn = transform.scale < maxScale - 1e-4;
  const imageStyle: CSSProperties = {
    transform: `translate3d(${transform.x}px, ${transform.y}px, 0) scale(${transform.scale})`,
    transformOrigin: "center center",
    touchAction: "none",
    willChange: isZoomed || isDragging ? "transform" : undefined,
    cursor: isZoomed ? (isDragging ? "grabbing" : "grab") : "zoom-in",
  };

  return {
    scale: transform.scale,
    x: transform.x,
    y: transform.y,
    isZoomed,
    canZoomIn,
    canZoomOut,
    isDragging,
    containerRef,
    imageRef,
    imageStyle,
    handlePointerDown,
    handlePointerMove,
    handlePointerUp: finishDrag,
    handlePointerCancel: finishDrag,
    handleDoubleClick,
    consumeDragSuppression,
    zoomIn,
    zoomOut,
    panBy,
    reclamp,
    reset,
  };
}
