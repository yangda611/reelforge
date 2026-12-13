// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useCallback, useEffect, useRef, useState } from "react";

import { uploadFreezoneVideo } from "@/api/ops";
import { isVideoFile } from "@/features/canvas/application/videoFileTypes";
import { ensureWebSafeVideo } from "@/features/canvas/application/videoTranscode";
import type { VideoNodeData } from "@/features/canvas/domain/canvasNodes";
import { readUrl } from "@/lib/url-params";
import { useCanvasStore } from "@/stores/canvasStore";

export interface VideoUploadOwnership {
  projectId: string;
  canvasId: string | null;
  nodeId: string;
  requestSeq: number;
}

interface UseVideoNodeUploadOptions {
  nodeId: string;
  updateNodeData: (id: string, patch: Partial<VideoNodeData>) => void;
}

export function useVideoNodeUpload({
  nodeId,
  updateNodeData,
}: UseVideoNodeUploadOptions) {
  const mountedRef = useRef(true);
  const uploadSequenceRef = useRef(0);
  const uploadAbortRef = useRef<AbortController | null>(null);
  const transientUrlRef = useRef<string | null>(null);
  const liveBlobUrlsRef = useRef<Set<string>>(new Set());
  const [transientPreviewUrl, setTransientPreviewUrl] = useState<string | null>(null);

  const createTrackedBlobUrl = useCallback((blob: Blob): string => {
    const url = URL.createObjectURL(blob);
    liveBlobUrlsRef.current.add(url);
    return url;
  }, []);

  const revokeTrackedBlobUrl = useCallback((url: string | null) => {
    if (!url) return;
    if (transientUrlRef.current === url) {
      transientUrlRef.current = null;
      if (mountedRef.current) {
        setTransientPreviewUrl((current) => (current === url ? null : current));
      }
    }
    if (liveBlobUrlsRef.current.delete(url)) {
      URL.revokeObjectURL(url);
    }
  }, []);

  const clearTransientPreview = useCallback(() => {
    const current = transientUrlRef.current;
    transientUrlRef.current = null;
    if (current && liveBlobUrlsRef.current.delete(current)) {
      URL.revokeObjectURL(current);
    }
    if (mountedRef.current) {
      setTransientPreviewUrl(null);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      uploadSequenceRef.current += 1;
      uploadAbortRef.current?.abort();
      uploadAbortRef.current = null;
      transientUrlRef.current = null;
      for (const url of liveBlobUrlsRef.current) {
        URL.revokeObjectURL(url);
      }
      liveBlobUrlsRef.current.clear();
    };
  }, [nodeId]);

  const processFile = useCallback(
    async (file: File) => {
      if (!isVideoFile(file)) return;
      const startUrl = readUrl();
      const projectId = startUrl.project;
      if (!projectId) {
        console.error("[video-node] no project in URL");
        return;
      }

      const canvasId = startUrl.canvas ?? null;
      const nodeExistedAtStart = useCanvasStore
        .getState()
        .nodes.some((node) => node.id === nodeId);

      // Abort any prior in-flight upload on this node before advancing sequence.
      uploadAbortRef.current?.abort();
      const controller = new AbortController();
      uploadAbortRef.current = controller;

      const requestSeq = uploadSequenceRef.current + 1;
      uploadSequenceRef.current = requestSeq;

      const owner: VideoUploadOwnership = {
        projectId,
        canvasId,
        nodeId,
        requestSeq,
      };

      const isOwnerCurrent = (): boolean => {
        if (!mountedRef.current || controller.signal.aborted) return false;
        if (uploadSequenceRef.current !== owner.requestSeq) return false;
        const liveUrl = readUrl();
        if (
          liveUrl.project !== owner.projectId ||
          (liveUrl.canvas ?? null) !== owner.canvasId
        ) {
          return false;
        }
        if (
          nodeExistedAtStart &&
          !useCanvasStore.getState().nodes.some((node) => node.id === owner.nodeId)
        ) {
          return false;
        }
        return true;
      };

      clearTransientPreview();
      let requestBlobUrl: string | null = createTrackedBlobUrl(file);
      transientUrlRef.current = requestBlobUrl;
      setTransientPreviewUrl(requestBlobUrl);

      const releaseRequestBlob = () => {
        if (!requestBlobUrl) return;
        const toRevoke = requestBlobUrl;
        requestBlobUrl = null;
        revokeTrackedBlobUrl(toRevoke);
      };

      updateNodeData(nodeId, { sourceFileName: file.name, isUploading: true });

      try {
        // HEVC（飞书录屏/iPhone）等 Web 不兼容编码先在浏览器内转成 H.264 再上传，
        // 否则 Edge 等无对应解码器的浏览器只有声音没画面。见 videoTranscode.ts。
        // 转码期间 UI 统一走「上传中」loading，不单独显示转码进度。
        const prepared = await ensureWebSafeVideo(file);
        if (!isOwnerCurrent()) {
          releaseRequestBlob();
          return;
        }

        if (prepared.transcoded) {
          // 源编码在本浏览器可能根本解不了（Edge+HEVC），本地预览也换成转码产物。
          releaseRequestBlob();
          const preparedUrl = createTrackedBlobUrl(prepared.file);
          if (!isOwnerCurrent()) {
            revokeTrackedBlobUrl(preparedUrl);
            return;
          }
          requestBlobUrl = preparedUrl;
          transientUrlRef.current = preparedUrl;
          setTransientPreviewUrl(preparedUrl);
        }

        const uploaded = await uploadFreezoneVideo(
          projectId,
          prepared.file,
          prepared.file.name,
          { signal: controller.signal },
        );

        if (!isOwnerCurrent()) {
          releaseRequestBlob();
          return;
        }

        updateNodeData(nodeId, {
          videoUrl: uploaded.url,
          previewImageUrl: null,
          sourceFileName: file.name,
          isUploading: false,
        });
        releaseRequestBlob();
      } catch (error) {
        releaseRequestBlob();
        if (!isOwnerCurrent()) {
          return;
        }
        console.error("[video-node] upload failed", error);
        updateNodeData(nodeId, { isUploading: false });
      } finally {
        if (uploadAbortRef.current === controller) {
          uploadAbortRef.current = null;
        }
      }
    },
    [
      clearTransientPreview,
      createTrackedBlobUrl,
      nodeId,
      revokeTrackedBlobUrl,
      updateNodeData,
    ],
  );

  return {
    transientPreviewUrl,
    clearTransientPreview,
    processFile,
  };
}
