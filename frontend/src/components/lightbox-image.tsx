// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Dialog } from "@base-ui/react/dialog";
import { AlertCircle, Download, ImageOff, Loader2, RotateCcw, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  handleZoomKeyboardEvent,
  ImageZoomToolbar,
  trapDialogTabKey,
  useRestoreFocusOnClose,
} from "@/components/image-zoom-toolbar";
import { ViewportLazyImage } from "@/components/viewport-lazy-image";
import { useViewerImmersiveBody } from "@/features/viewer-kit/useViewerImmersiveBody";
import { useImageZoomPan } from "@/hooks/use-image-zoom-pan";
import { cn } from "@/lib/utils";

export interface LightboxOverlayProps {
  open: boolean;
  src: string;
  alt: string;
  onClose: () => void;
  showDownload?: boolean;
  downloadName?: string;
  closeTitle?: string;
  zIndexClassName?: string;
  imageClassName?: string;
}

export function LightboxOverlay({
  open,
  src,
  alt,
  onClose,
  showDownload = true,
  downloadName,
  closeTitle,
  zIndexClassName = "z-50",
  imageClassName,
}: LightboxOverlayProps) {
  const { t } = useTranslation();
  const trimmedSrc = typeof src === "string" ? src.trim() : "";
  const hasValidMedia = trimmedSrc.length > 0;
  const [retryCount, setRetryCount] = useState(0);
  const [loadState, setLoadState] = useState<"loading" | "loaded" | "error">(
    "loading",
  );
  const closeRef = useRef<HTMLButtonElement>(null);
  const popupRef = useRef<HTMLDivElement>(null);

  useViewerImmersiveBody(open);
  const triggerRef = useRestoreFocusOnClose(open);
  const zoomPan = useImageZoomPan({
    active: open && hasValidMedia && loadState !== "error",
    resetKey: `${trimmedSrc}:${retryCount}`,
  });

  useEffect(() => {
    if (!open) return;
    setRetryCount(0);
    setLoadState(hasValidMedia ? "loading" : "error");
  }, [hasValidMedia, open, trimmedSrc]);

  const { imageRef, reclamp } = zoomPan;
  useEffect(() => {
    if (!open || !hasValidMedia) return;
    const img = imageRef.current;
    if (img && img.complete && img.naturalWidth > 0) {
      setLoadState("loaded");
      reclamp();
    }
  }, [hasValidMedia, imageRef, open, reclamp, retryCount, trimmedSrc]);

  const resolvedDownloadName =
    downloadName ??
    (`${alt || "image"}.jpg`.replace(/[\\/:*?"<>|]+/g, "-").trim() ||
      "image.jpg");
  const resolvedCloseLabel = closeTitle ?? t("common.close");
  const resolvedDownloadLabel = t("viewer.downloadImage", {
    defaultValue: "Download image",
  });
  const mediaAvailable = hasValidMedia && loadState !== "error";

  const handleBackdropDismiss = () => {
    if (zoomPan.consumeDragSuppression()) return;
    onClose();
  };

  return (
    <Dialog.Root
      open={open}
      modal
      onOpenChange={(nextOpen) => {
        if (!nextOpen) {
          onClose();
        }
      }}
    >
      <Dialog.Portal>
        <Dialog.Backdrop
          className={cn("fixed inset-0 bg-black/80", zIndexClassName)}
        />
        <Dialog.Popup
          ref={popupRef}
          initialFocus={closeRef}
          finalFocus={triggerRef}
          className={cn(
            "fixed inset-0 flex select-none flex-col overflow-hidden outline-none",
            zIndexClassName,
          )}
          onKeyDown={(event) => {
            if (trapDialogTabKey(event, popupRef.current)) return;
            if (event.key === "Escape") {
              event.stopPropagation();
              return;
            }
            if (mediaAvailable) {
              handleZoomKeyboardEvent(event, zoomPan, {
                allowArrowPanWhenUnzoomed: true,
              });
            }
          }}
        >
          <Dialog.Title className="sr-only">
            {alt || t("viewer.imageDetails")}
          </Dialog.Title>

          {/* Top-right floating actions (Close + optional Download) */}
          <div className="pointer-events-none absolute right-4 top-4 z-30 flex items-center gap-2">
            {showDownload && mediaAvailable && (
              <a
                href={trimmedSrc}
                download={resolvedDownloadName}
                aria-label={resolvedDownloadLabel}
                title={resolvedDownloadLabel}
                className="pointer-events-auto inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded-full border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-panel-rgb)/0.9)] text-[rgb(var(--text-rgb))] transition-colors duration-[150ms] hover:bg-[rgb(var(--surface-rgb))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgb(var(--accent-rgb))]"
                onClick={(e) => e.stopPropagation()}
              >
                <Download className="size-5" aria-hidden="true" />
              </a>
            )}
            <button
              ref={closeRef}
              type="button"
              title={resolvedCloseLabel}
              aria-label={resolvedCloseLabel}
              onClick={(e) => {
                e.stopPropagation();
                onClose();
              }}
              className="pointer-events-auto inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded-full border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-panel-rgb)/0.9)] text-[rgb(var(--text-rgb))] transition-colors duration-[150ms] hover:bg-[rgb(var(--surface-rgb))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgb(var(--accent-rgb))]"
            >
              <X className="size-5" aria-hidden="true" />
            </button>
          </div>

          {/* Content viewport excluding fixed bottom toolbar */}
          <div
            ref={zoomPan.containerRef}
            data-testid="lightbox-viewport"
            className="relative flex min-h-0 flex-1 items-center justify-center overflow-hidden p-6"
            onClick={(event) => {
              if (event.target === event.currentTarget) {
                handleBackdropDismiss();
              }
            }}
          >
            {!hasValidMedia ? (
              <div
                role="status"
                onClick={(e) => e.stopPropagation()}
                className="flex flex-col items-center gap-2 rounded-2xl border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-modal-rgb))] px-6 py-5 text-center text-[14px] text-[rgb(var(--text-muted-rgb))]"
              >
                <ImageOff className="size-6" aria-hidden="true" />
                <span>{t("viewer.noValidMedia")}</span>
              </div>
            ) : loadState === "error" ? (
              <div
                role="alert"
                onClick={(e) => e.stopPropagation()}
                className="flex flex-col items-center gap-3 rounded-2xl border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-modal-rgb))] px-6 py-5 text-center text-[14px] text-[rgb(var(--text-rgb))]"
              >
                <AlertCircle
                  className="size-6 text-destructive"
                  aria-hidden="true"
                />
                <span>{t("viewer.loadFailed")}</span>
                <button
                  type="button"
                  onClick={() => {
                    setRetryCount((count) => count + 1);
                    setLoadState("loading");
                  }}
                  className="inline-flex min-h-[44px] items-center gap-1.5 rounded-full border border-[var(--ui-border-strong)] bg-[rgb(var(--surface-panel-rgb))] px-4 text-[12px] font-medium text-[rgb(var(--text-rgb))] transition-colors duration-[150ms] hover:bg-white/[0.08] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgb(var(--accent-rgb))]"
                >
                  <RotateCcw className="size-4" aria-hidden="true" />
                  {t("viewer.retry")}
                </button>
              </div>
            ) : (
              <>
                {loadState === "loading" && (
                  <div
                    role="status"
                    aria-live="polite"
                    className="pointer-events-none absolute left-1/2 top-5 z-20 inline-flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-panel-rgb)/0.9)] px-3 py-1.5 text-[12px] text-[rgb(var(--text-rgb))]"
                  >
                    <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                    <span>{t("viewer.loadingMedia")}</span>
                  </div>
                )}
                <img
                  key={retryCount}
                  ref={zoomPan.imageRef}
                  src={trimmedSrc}
                  alt={alt}
                  decoding="async"
                  draggable={false}
                  style={zoomPan.imageStyle}
                  className={cn(
                    "max-h-full max-w-full select-none rounded-[12px] object-contain shadow-2xl shadow-black/60",
                    imageClassName,
                  )}
                  onLoad={() => {
                    setLoadState("loaded");
                    zoomPan.reclamp();
                  }}
                  onError={() => {
                    setLoadState("error");
                  }}
                  onPointerDown={zoomPan.handlePointerDown}
                  onPointerMove={zoomPan.handlePointerMove}
                  onPointerUp={zoomPan.handlePointerUp}
                  onPointerCancel={zoomPan.handlePointerCancel}
                  onDoubleClick={zoomPan.handleDoubleClick}
                  onClick={(e) => {
                    e.stopPropagation();
                    zoomPan.consumeDragSuppression();
                  }}
                />
              </>
            )}
          </div>

          {/* Fixed bottom-centered focusable zoom toolbar */}
          <div
            className="flex shrink-0 items-center justify-center px-4 pb-5 pt-2"
            onClick={(event) => {
              if (event.target === event.currentTarget) {
                handleBackdropDismiss();
              }
            }}
          >
            <ImageZoomToolbar
              scale={zoomPan.scale}
              canZoomIn={zoomPan.canZoomIn}
              canZoomOut={zoomPan.canZoomOut}
              disabled={!mediaAvailable}
              onZoomIn={zoomPan.zoomIn}
              onZoomOut={zoomPan.zoomOut}
              onReset={zoomPan.reset}
            />
          </div>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export function LightboxImage({
  src,
  alt,
  className,
  fluid = false,
  fit = "cover",
  blurBackdrop = true,
  onError,
}: {
  src: string;
  alt: string;
  className?: string;
  fluid?: boolean;
  fit?: "cover" | "contain";
  blurBackdrop?: boolean;
  onError?: React.ReactEventHandler<HTMLImageElement>;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className={cn(
          "relative block cursor-zoom-in overflow-hidden rounded-lg border border-border bg-black/20 p-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
          className ?? "size-36",
        )}
      >
        {!fluid && fit === "contain" && blurBackdrop && (
          <ViewportLazyImage
            src={src}
            alt=""
            aria-hidden="true"
            className="absolute inset-0 h-full w-full scale-110 object-cover opacity-20 blur-md"
          />
        )}
        <ViewportLazyImage
          src={src}
          alt={alt}
          onError={onError}
          className={cn(
            "relative z-10",
            fluid
              ? "block h-auto w-full"
              : cn(
                  "h-full w-full",
                  fit === "contain" ? "object-contain" : "object-cover",
                ),
          )}
        />
      </button>
      <LightboxOverlay
        open={open}
        src={src}
        alt={alt}
        onClose={() => setOpen(false)}
      />
    </>
  );
}
