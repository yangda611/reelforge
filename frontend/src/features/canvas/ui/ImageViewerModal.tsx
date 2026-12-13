// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useState, type ReactElement } from "react";
import { AlertCircle, ImageOff, Loader2, RotateCcw } from "lucide-react";
import { useTranslation } from "react-i18next";

import {
  handleZoomKeyboardEvent,
  ImageZoomToolbar,
} from "@/components/image-zoom-toolbar";
import { useImageZoomPan } from "@/hooks/use-image-zoom-pan";
import { MediaViewerShell } from "./MediaViewerShell";
import styles from "./media-viewer.module.css";

export interface ImageViewerModalProps {
  open: boolean;
  imageUrl: string;
  imageList: string[];
  currentIndex: number;
  onClose: () => void;
  onNavigate: (direction: "prev" | "next") => void;
  onSelect?: (index: number) => void;
}

export function ImageViewerModal({
  open,
  imageUrl,
  imageList,
  currentIndex,
  onClose,
  onNavigate,
  onSelect,
}: ImageViewerModalProps): ReactElement {
  const { t } = useTranslation();
  const trimmedUrl = typeof imageUrl === "string" ? imageUrl.trim() : "";
  const hasValidMedia = trimmedUrl.length > 0;
  const [imageSize, setImageSize] = useState({ url: "", ratio: 16 / 9 });
  const [retryCount, setRetryCount] = useState(0);
  const [loadState, setLoadState] = useState<"loading" | "loaded" | "error">(
    "loading",
  );
  const zoomPan = useImageZoomPan({
    active: open && hasValidMedia && loadState !== "error",
    resetKey: `${trimmedUrl}:${retryCount}`,
  });

  useEffect(() => {
    if (!open) return;
    setRetryCount(0);
    setLoadState(hasValidMedia ? "loading" : "error");
  }, [hasValidMedia, open, trimmedUrl]);

  const { imageRef, reclamp } = zoomPan;
  useEffect(() => {
    if (!open || !hasValidMedia) return;
    const img = imageRef.current;
    if (img && img.complete && img.naturalWidth > 0) {
      setLoadState("loaded");
      reclamp();
    }
  }, [hasValidMedia, imageRef, open, reclamp, retryCount, trimmedUrl]);

  const mediaAvailable = hasValidMedia && loadState !== "error";

  const handleBackdropClose = () => {
    if (zoomPan.consumeDragSuppression()) return;
    onClose();
  };

  return (
    <MediaViewerShell
      open={open}
      title={t("viewer.imageDetails")}
      mediaType="image"
      ratio={imageSize.url === trimmedUrl ? imageSize.ratio : 16 / 9}
      items={imageList}
      currentIndex={currentIndex}
      frameRef={zoomPan.containerRef}
      onClose={onClose}
      onBackdropClose={handleBackdropClose}
      onNavigate={onNavigate}
      onSelect={onSelect}
      disableArrowNavigation={zoomPan.isZoomed}
      onPopupKeyDown={(event) => {
        if (!mediaAvailable) return false;
        return handleZoomKeyboardEvent(event, zoomPan, {
          allowArrowPanWhenUnzoomed: imageList.length <= 1,
        });
      }}
      footer={
        <ImageZoomToolbar
          scale={zoomPan.scale}
          canZoomIn={zoomPan.canZoomIn}
          canZoomOut={zoomPan.canZoomOut}
          disabled={!mediaAvailable}
          onZoomIn={zoomPan.zoomIn}
          onZoomOut={zoomPan.zoomOut}
          onReset={zoomPan.reset}
        />
      }
    >
      {!hasValidMedia ? (
        <div
          role="status"
          onClick={(event) => event.stopPropagation()}
          className="flex flex-col items-center gap-2 rounded-2xl border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-modal-rgb))] px-6 py-5 text-center text-[14px] text-[rgb(var(--text-muted-rgb))]"
        >
          <ImageOff className="size-6" aria-hidden="true" />
          <span>{t("viewer.noValidMedia")}</span>
        </div>
      ) : loadState === "error" ? (
        <div
          role="alert"
          onClick={(event) => event.stopPropagation()}
          className="flex flex-col items-center gap-3 rounded-2xl border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-modal-rgb))] px-6 py-5 text-center text-[14px] text-[rgb(var(--text-rgb))]"
        >
          <AlertCircle className="size-6 text-destructive" aria-hidden="true" />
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
              className="pointer-events-none absolute left-1/2 top-4 z-20 inline-flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[var(--ui-border-soft)] bg-[rgb(var(--surface-panel-rgb)/0.9)] px-3 py-1.5 text-[12px] text-[rgb(var(--text-rgb))]"
            >
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
              <span>{t("viewer.loadingMedia")}</span>
            </div>
          )}
          <img
            key={retryCount}
            ref={zoomPan.imageRef}
            src={trimmedUrl}
            alt={t("viewer.imageAlt")}
            className={styles.media}
            draggable={false}
            style={zoomPan.imageStyle}
            onPointerDown={zoomPan.handlePointerDown}
            onPointerMove={zoomPan.handlePointerMove}
            onPointerUp={zoomPan.handlePointerUp}
            onPointerCancel={zoomPan.handlePointerCancel}
            onDoubleClick={zoomPan.handleDoubleClick}
            onClick={(event) => {
              event.stopPropagation();
              zoomPan.consumeDragSuppression();
            }}
            onLoad={(event) => {
              const image = event.currentTarget;
              setLoadState("loaded");
              if (image.naturalWidth > 0 && image.naturalHeight > 0) {
                setImageSize({
                  url: trimmedUrl,
                  ratio: image.naturalWidth / image.naturalHeight,
                });
              }
              zoomPan.reclamp();
            }}
            onError={() => {
              setLoadState("error");
            }}
          />
        </>
      )}
    </MediaViewerShell>
  );
}
