// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Download, X } from "lucide-react";
import { useState } from "react";
import { createPortal } from "react-dom";

import { useEscapeToClose } from "@/hooks/use-escape-to-close";
import { useImageZoomPan } from "@/hooks/use-image-zoom-pan";
import { cn } from "@/lib/utils";
import { ViewportLazyImage } from "@/components/viewport-lazy-image";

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
  useEscapeToClose(open, onClose);
  const zoomPan = useImageZoomPan({ active: open, resetKey: src });

  if (!open || !src) return null;

  const resolvedDownloadName =
    downloadName ??
    (`${alt || "image"}.jpg`.replace(/[\\/:*?"<>|]+/g, "-").trim() ||
      "image.jpg");

  const overlay = (
    <div
      ref={zoomPan.containerRef}
      className={cn(
        "fixed inset-0 flex select-none items-center justify-center overflow-hidden bg-black/80 p-6",
        zIndexClassName,
      )}
      onClick={() => {
        if (zoomPan.consumeDragSuppression()) return;
        onClose();
      }}
    >
      <button
        type="button"
        title={closeTitle}
        aria-label={closeTitle ?? "Close image preview"}
        onClick={(e) => {
          e.stopPropagation();
          onClose();
        }}
        className="absolute right-4 top-4 z-20 rounded-full bg-background/80 p-2 text-foreground/80 transition duration-150 hover:scale-105 hover:bg-background hover:text-foreground"
      >
        <X className="size-5" />
      </button>
      {showDownload && (
        <a
          href={src}
          download={resolvedDownloadName}
          aria-label="Download image"
          className="absolute right-14 top-4 z-20 rounded-full bg-background/80 p-2 text-foreground/80 transition duration-150 hover:scale-105 hover:bg-background hover:text-foreground"
          onClick={(e) => e.stopPropagation()}
        >
          <Download className="size-5" />
        </a>
      )}
      <img
        ref={zoomPan.imageRef}
        src={src}
        alt={alt}
        decoding="async"
        draggable={false}
        style={zoomPan.imageStyle}
        className={cn(
          "h-auto max-h-[70vh] w-auto max-w-[min(68vw,1040px)] select-none rounded-[12px] object-contain shadow-2xl shadow-black/60",
          imageClassName,
        )}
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
      {zoomPan.isZoomed && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            zoomPan.reset();
          }}
          className="absolute bottom-5 left-1/2 z-20 -translate-x-1/2 rounded-full border border-white/10 bg-[#101118]/85 px-3 py-1 text-[11px] font-medium tabular-nums text-[#e8eaf0] backdrop-blur-sm transition duration-150 hover:bg-[#191d29]"
        >
          {Math.round(zoomPan.scale * 100)}%
        </button>
      )}
    </div>
  );

  return typeof document !== "undefined"
    ? createPortal(overlay, document.body)
    : overlay;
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
