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

export const DEFAULT_MIN_ZOOM_SCALE = 1;
export const DEFAULT_MAX_ZOOM_SCALE = 8;
const DOUBLE_CLICK_ZOOM_SCALE = 2.5;
const DRAG_THRESHOLD_PX = 3;
const WHEEL_ZOOM_SENSITIVITY = 0.0018;
const MAX_WHEEL_DELTA_PX = 180;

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
  options?: { minScale?: number; maxScale?: number },
): ImageZoomPanState {
  const minScale = options?.minScale ?? DEFAULT_MIN_ZOOM_SCALE;
  const maxScale = options?.maxScale ?? DEFAULT_MAX_ZOOM_SCALE;
  const nextScale = clamp(nextScaleRaw, minScale, maxScale);

  if (nextScale <= minScale + 1e-4) {
    return { scale: minScale, x: 0, y: 0 };
  }
  if (Math.abs(nextScale - current.scale) < 1e-6) {
    return current;
  }

  const renderedCenterX = imageRect.left + imageRect.width / 2;
  const renderedCenterY = imageRect.top + imageRect.height / 2;
  const dx = clientX - renderedCenterX;
  const dy = clientY - renderedCenterY;
  const ratio = nextScale / current.scale;

  return {
    scale: nextScale,
    x: current.x + dx * (1 - ratio),
    y: current.y + dy * (1 - ratio),
  };
}

export interface UseImageZoomPanOptions {
  active: boolean;
  resetKey?: string | number;
  minScale?: number;
  maxScale?: number;
}

export function useImageZoomPan({
  active,
  resetKey,
  minScale = DEFAULT_MIN_ZOOM_SCALE,
  maxScale = DEFAULT_MAX_ZOOM_SCALE,
}: UseImageZoomPanOptions) {
  const [transform, setTransform] = useState<ImageZoomPanState>(INITIAL_STATE);
  const [isDragging, setIsDragging] = useState(false);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const imageRef = useRef<HTMLImageElement | null>(null);
  const transformRef = useRef<ImageZoomPanState>(INITIAL_STATE);
  transformRef.current = transform;
  const committedTransformRef = useRef<ImageZoomPanState>(INITIAL_STATE);

  useLayoutEffect(() => {
    committedTransformRef.current = transform;
  }, [transform]);

  const dragSessionRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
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

  const reset = useCallback(() => {
    dragSessionRef.current = null;
    clearDragSuppression();
    setIsDragging(false);
    setTransform(INITIAL_STATE);
  }, [clearDragSuppression]);

  useEffect(() => {
    reset();
  }, [active, resetKey, reset]);

  useEffect(() => () => clearDragSuppression(), [clearDragSuppression]);

  const zoomAtPoint = useCallback(
    (nextScaleRaw: number, clientX: number, clientY: number) => {
      const imageEl = imageRef.current;
      if (!imageEl) return;
      const rect = imageEl.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const committed = committedTransformRef.current;
      const baseCenterX = rect.left + rect.width / 2 - committed.x;
      const baseCenterY = rect.top + rect.height / 2 - committed.y;
      setTransform((prev) =>
        computeZoomPanAtPoint(
          prev,
          nextScaleRaw,
          clientX,
          clientY,
          {
            left: baseCenterX + prev.x - rect.width / 2,
            top: baseCenterY + prev.y - rect.height / 2,
            width: rect.width,
            height: rect.height,
          },
          {
            minScale,
            maxScale,
          },
        ),
      );
    },
    [minScale, maxScale],
  );

  useEffect(() => {
    if (!active) return;
    const target = containerRef.current ?? imageRef.current;
    if (!target) return;

    const handleWheel = (event: WheelEvent) => {
      const imageEl = imageRef.current;
      if (!imageEl) return;
      const rect = imageEl.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;

      event.preventDefault();
      event.stopPropagation();

      const rawDelta = normalizeWheelDeltaY(event.deltaY, event.deltaMode);
      if (rawDelta === 0) return;
      const clampedDelta = clamp(rawDelta, -MAX_WHEEL_DELTA_PX, MAX_WHEEL_DELTA_PX);
      const factor = Math.exp(-clampedDelta * WHEEL_ZOOM_SENSITIVITY);
      const committed = committedTransformRef.current;
      const baseCenterX = rect.left + rect.width / 2 - committed.x;
      const baseCenterY = rect.top + rect.height / 2 - committed.y;

      setTransform((prev) =>
        computeZoomPanAtPoint(
          prev,
          prev.scale * factor,
          event.clientX,
          event.clientY,
          {
            left: baseCenterX + prev.x - rect.width / 2,
            top: baseCenterY + prev.y - rect.height / 2,
            width: rect.width,
            height: rect.height,
          },
          { minScale, maxScale },
        ),
      );
    };

    target.addEventListener("wheel", handleWheel, { passive: false });
    return () => {
      target.removeEventListener("wheel", handleWheel);
    };
  }, [active, minScale, maxScale]);

  const handlePointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (event.button !== 0) return;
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
      const session = dragSessionRef.current;
      if (!session || session.pointerId !== event.pointerId) return;
      const dx = event.clientX - session.startX;
      const dy = event.clientY - session.startY;
      if (!session.moved && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
        session.moved = true;
      }
      setTransform((prev) => ({
        ...prev,
        x: session.originX + dx,
        y: session.originY + dy,
      }));
    },
    [],
  );

  const finishDrag = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    const session = dragSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;
    if (session.moved) {
      suppressNextClickRef.current = true;
      if (clearSuppressionTimerRef.current !== null) {
        window.clearTimeout(clearSuppressionTimerRef.current);
      }
      clearSuppressionTimerRef.current = window.setTimeout(() => {
        suppressNextClickRef.current = false;
        clearSuppressionTimerRef.current = null;
      }, 0);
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
  }, []);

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
    reset,
  };
}
