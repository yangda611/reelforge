// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useRef, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { RotateCcw, ZoomIn, ZoomOut } from "lucide-react";
import { useTranslation } from "react-i18next";

import { KEYBOARD_PAN_STEP_PX } from "@/hooks/use-image-zoom-pan";
import { cn } from "@/lib/utils";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

function getVisibleFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => {
      if (el.hasAttribute("disabled")) return false;
      if (el.getAttribute("aria-hidden") === "true") return false;
      if (el.hasAttribute("data-base-ui-focus-guard")) return false;
      if (el.closest('[aria-hidden="true"]')) return false;
      return true;
    },
  );
}

/**
 * Deterministic Tab / Shift+Tab focus lock inside the top-level modal dialog,
 * ensuring focus cannot escape in real browsers or jsdom.
 */
export function trapDialogTabKey(
  event: ReactKeyboardEvent<HTMLElement>,
  container: HTMLElement | null,
): boolean {
  if (event.key !== "Tab" || !container) return false;
  const focusables = getVisibleFocusableElements(container);
  if (focusables.length === 0) return false;

  const active = document.activeElement as HTMLElement | null;
  const currentIndex = active ? focusables.indexOf(active) : -1;

  event.preventDefault();
  event.stopPropagation();

  if (event.shiftKey) {
    const prevIndex =
      currentIndex <= 0 ? focusables.length - 1 : currentIndex - 1;
    focusables[prevIndex]?.focus();
  } else {
    const nextIndex =
      currentIndex === -1 || currentIndex >= focusables.length - 1
        ? 0
        : currentIndex + 1;
    focusables[nextIndex]?.focus();
  }
  return true;
}

/**
 * Capture the focused trigger element before a controlled dialog opens and
 * restore focus to it on close if still connected to the DOM.
 */
export function useRestoreFocusOnClose(open: boolean) {
  const triggerRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);

  if (open && !wasOpenRef.current && typeof document !== "undefined") {
    const active = document.activeElement;
    if (active instanceof HTMLElement && active !== document.body) {
      triggerRef.current = active;
    }
  }

  useEffect(() => {
    if (open) {
      wasOpenRef.current = true;
      return;
    }
    if (wasOpenRef.current) {
      wasOpenRef.current = false;
      const trigger = triggerRef.current;
      triggerRef.current = null;
      if (trigger && trigger.isConnected) {
        trigger.focus();
      }
    }
  }, [open]);

  return triggerRef;
}

export function handleZoomKeyboardEvent(
  event: ReactKeyboardEvent<HTMLElement>,
  controls: {
    isZoomed: boolean;
    canZoomIn: boolean;
    canZoomOut: boolean;
    zoomIn: () => void;
    zoomOut: () => void;
    panBy: (dx: number, dy: number) => void;
    reset: () => void;
  },
  options?: { allowArrowPanWhenUnzoomed?: boolean },
): boolean {
  const target = event.target as HTMLElement | null;
  if (
    target &&
    (target.tagName === "INPUT" ||
      target.tagName === "TEXTAREA" ||
      target.isContentEditable)
  ) {
    return false;
  }

  const canArrowPan =
    controls.isZoomed || Boolean(options?.allowArrowPanWhenUnzoomed);

  if (canArrowPan) {
    switch (event.key) {
      case "ArrowLeft":
        event.preventDefault();
        event.stopPropagation();
        controls.panBy(KEYBOARD_PAN_STEP_PX, 0);
        return true;
      case "ArrowRight":
        event.preventDefault();
        event.stopPropagation();
        controls.panBy(-KEYBOARD_PAN_STEP_PX, 0);
        return true;
      case "ArrowUp":
        event.preventDefault();
        event.stopPropagation();
        controls.panBy(0, KEYBOARD_PAN_STEP_PX);
        return true;
      case "ArrowDown":
        event.preventDefault();
        event.stopPropagation();
        controls.panBy(0, -KEYBOARD_PAN_STEP_PX);
        return true;
      default:
        break;
    }
  }

  if (event.key === "+" || event.key === "=") {
    event.preventDefault();
    event.stopPropagation();
    if (controls.canZoomIn) controls.zoomIn();
    return true;
  }
  if (event.key === "-" || event.key === "_") {
    event.preventDefault();
    event.stopPropagation();
    if (controls.canZoomOut) controls.zoomOut();
    return true;
  }
  if (event.key === "0") {
    event.preventDefault();
    event.stopPropagation();
    controls.reset();
    return true;
  }

  return false;
}

export interface ImageZoomToolbarProps {
  scale: number;
  canZoomIn: boolean;
  canZoomOut: boolean;
  disabled?: boolean;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onReset: () => void;
  className?: string;
}

const TOOLBAR_BUTTON_CLASS =
  "inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded-full px-3 text-[12px] font-medium text-[rgb(var(--text-rgb))] transition-colors duration-[150ms] hover:bg-white/[0.08] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgb(var(--accent-rgb))] disabled:cursor-not-allowed disabled:opacity-40";

export function ImageZoomToolbar({
  scale,
  canZoomIn,
  canZoomOut,
  disabled = false,
  onZoomIn,
  onZoomOut,
  onReset,
  className,
}: ImageZoomToolbarProps) {
  const { t } = useTranslation();
  const percent = Math.round(scale * 100);

  return (
    <div
      role="toolbar"
      aria-label={t("viewer.zoomToolbar")}
      onClick={(event) => event.stopPropagation()}
      className={cn(
        "inline-flex items-center gap-1 rounded-full border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-panel-rgb)/0.92)] px-2 py-1 text-[rgb(var(--text-rgb))] shadow-[var(--ui-shadow-panel)]",
        className,
      )}
    >
      <button
        type="button"
        onClick={onZoomOut}
        disabled={disabled || !canZoomOut}
        aria-label={t("viewer.zoomOut")}
        title={t("viewer.zoomOut")}
        className={TOOLBAR_BUTTON_CLASS}
      >
        <ZoomOut className="size-4" aria-hidden="true" />
      </button>

      <span
        role="status"
        tabIndex={0}
        aria-live="polite"
        aria-label={t("viewer.zoomPercentLabel", { percent })}
        className="inline-flex min-h-[44px] min-w-[56px] select-none items-center justify-center rounded-full px-2 text-[12px] font-medium tabular-nums text-[rgb(var(--text-rgb))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgb(var(--accent-rgb))]"
      >
        {percent}%
      </span>

      <button
        type="button"
        onClick={onZoomIn}
        disabled={disabled || !canZoomIn}
        aria-label={t("viewer.zoomIn")}
        title={t("viewer.zoomIn")}
        className={TOOLBAR_BUTTON_CLASS}
      >
        <ZoomIn className="size-4" aria-hidden="true" />
      </button>

      <button
        type="button"
        onClick={onReset}
        aria-label={t("viewer.resetView")}
        title={t("viewer.resetView")}
        className={cn(TOOLBAR_BUTTON_CLASS, "gap-1.5 px-3")}
      >
        <RotateCcw className="size-4" aria-hidden="true" />
        <span>{t("viewer.resetView")}</span>
      </button>
    </div>
  );
}
