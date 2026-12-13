// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { uploadFreezoneVideo } from "@/api/ops";
import { ensureWebSafeVideo } from "@/features/canvas/application/videoTranscode";
import { CANVAS_NODE_TYPES, type CanvasNode } from "@/features/canvas/domain/canvasNodes";
import { useVideoNodeUpload } from "@/features/canvas/nodes/shared/useVideoNodeUpload";
import { readUrl } from "@/lib/url-params";
import { useCanvasStore } from "@/stores/canvasStore";

vi.mock("@/api/ops", () => ({
  uploadFreezoneVideo: vi.fn(),
}));

vi.mock("@/features/canvas/application/videoTranscode", () => ({
  ensureWebSafeVideo: vi.fn(),
}));

vi.mock("@/lib/url-params", () => ({
  readUrl: vi.fn(),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeVideoFile(name: string): File {
  return new File(["video-bytes"], name, { type: "video/mp4" });
}

function seedNode(id = "vid-1") {
  const node: CanvasNode = {
    id,
    type: CANVAS_NODE_TYPES.video,
    position: { x: 0, y: 0 },
    data: {},
  } as CanvasNode;
  useCanvasStore.getState().setCanvasData([node], []);
}

describe("FE-08 useVideoNodeUpload ownership & Blob URL lifecycle", () => {
  let createdUrls: string[];
  let revokedUrls: string[];
  let blobSeq: number;

  beforeEach(() => {
    createdUrls = [];
    revokedUrls = [];
    blobSeq = 0;
    vi.spyOn(URL, "createObjectURL").mockImplementation(() => {
      blobSeq += 1;
      const url = `blob:video-test-${blobSeq}`;
      createdUrls.push(url);
      return url;
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation((url) => {
      revokedUrls.push(url);
    });
    vi.mocked(readUrl).mockReturnValue({
      project: "proj-1",
      canvas: "canvas-a",
      compose: null,
    });
    vi.mocked(ensureWebSafeVideo).mockReset();
    vi.mocked(uploadFreezoneVideo).mockReset();
    seedNode("vid-1");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("aborts drop A when drop B arrives, prevents stale result/error overwrite, and revokes every Blob URL once", async () => {
    const transcodeA = deferred<{ file: File; transcoded: boolean }>();
    const transcodeB = deferred<{ file: File; transcoded: boolean }>();
    const uploadA = deferred<{ url: string; filename: string; size: number }>();
    const uploadB = deferred<{ url: string; filename: string; size: number }>();

    const fileA = makeVideoFile("a.mov");
    const fileB = makeVideoFile("b.mov");
    const transcodedB = makeVideoFile("b.h264.mp4");

    vi.mocked(ensureWebSafeVideo).mockImplementation((file) =>
      file === fileA ? transcodeA.promise : transcodeB.promise,
    );

    const signals: AbortSignal[] = [];
    vi.mocked(uploadFreezoneVideo).mockImplementation((_proj, file, _name, opts) => {
      if (opts?.signal) signals.push(opts.signal);
      return file === fileA ? uploadA.promise : uploadB.promise;
    });

    const updateNodeData = vi.fn();
    const { result } = renderHook(() =>
      useVideoNodeUpload({ nodeId: "vid-1", updateNodeData }),
    );

    // Start drop A and finish its transcode so upload A is in-flight.
    let promiseA!: Promise<void>;
    act(() => {
      promiseA = result.current.processFile(fileA);
    });
    expect(result.current.transientPreviewUrl).toBe("blob:video-test-1");

    await act(async () => {
      transcodeA.resolve({ file: fileA, transcoded: false });
      await Promise.resolve();
    });
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);

    // Drop B interrupts drop A: A's AbortSignal fires and A's Blob URL is revoked.
    let promiseB!: Promise<void>;
    act(() => {
      promiseB = result.current.processFile(fileB);
    });
    expect(signals[0].aborted).toBe(true);
    expect(revokedUrls).toEqual(["blob:video-test-1"]);
    expect(result.current.transientPreviewUrl).toBe("blob:video-test-2");

    // Stale error from drop A must not clear B's preview or reset isUploading.
    const updatesBeforeStaleError = updateNodeData.mock.calls.length;
    await act(async () => {
      uploadA.reject(new Error("stale A network boom"));
      await promiseA;
    });
    expect(updateNodeData.mock.calls.length).toBe(updatesBeforeStaleError);
    expect(result.current.transientPreviewUrl).toBe("blob:video-test-2");

    // B transcodes -> original B blob revoked, transcoded B blob preview active.
    await act(async () => {
      transcodeB.resolve({ file: transcodedB, transcoded: true });
      await Promise.resolve();
    });
    expect(revokedUrls).toEqual(["blob:video-test-1", "blob:video-test-2"]);
    expect(result.current.transientPreviewUrl).toBe("blob:video-test-3");

    // B upload finishes -> commits B URL and revokes transcoded Blob URL.
    await act(async () => {
      uploadB.resolve({ url: "/static/b.mp4", filename: "b.h264.mp4", size: 20 });
      await promiseB;
    });
    expect(updateNodeData).toHaveBeenLastCalledWith("vid-1", {
      videoUrl: "/static/b.mp4",
      previewImageUrl: null,
      sourceFileName: "b.mov",
      isUploading: false,
    });
    expect(result.current.transientPreviewUrl).toBeNull();
    expect(revokedUrls).toEqual(createdUrls);
  });

  it("ignores stale transcode/upload when canvas switches or node is deleted, and revokes blobs", async () => {
    const transcodeDef = deferred<{ file: File; transcoded: boolean }>();
    const fileA = makeVideoFile("switch.mp4");
    vi.mocked(ensureWebSafeVideo).mockReturnValue(transcodeDef.promise);

    const updateNodeData = vi.fn();
    const { result } = renderHook(() =>
      useVideoNodeUpload({ nodeId: "vid-1", updateNodeData }),
    );

    let promise!: Promise<void>;
    act(() => {
      promise = result.current.processFile(fileA);
    });
    expect(updateNodeData).toHaveBeenCalledTimes(1);

    // Switch canvas before transcode finishes.
    vi.mocked(readUrl).mockReturnValue({
      project: "proj-1",
      canvas: "canvas-b",
      compose: null,
    });

    await act(async () => {
      transcodeDef.resolve({ file: makeVideoFile("switch.h264.mp4"), transcoded: true });
      await promise;
    });

    expect(uploadFreezoneVideo).not.toHaveBeenCalled();
    expect(updateNodeData).toHaveBeenCalledTimes(1);
    expect(result.current.transientPreviewUrl).toBeNull();
    expect(revokedUrls).toEqual(createdUrls);
  });

  it("aborts in-flight upload and revokes active Blob URL on node unmount", async () => {
    const uploadDef = deferred<{ url: string; filename: string; size: number }>();
    const file = makeVideoFile("unmount.mp4");
    let capturedSignal: AbortSignal | undefined;

    vi.mocked(ensureWebSafeVideo).mockResolvedValue({ file, transcoded: false });
    vi.mocked(uploadFreezoneVideo).mockImplementation((_p, _f, _n, opts) => {
      capturedSignal = opts?.signal;
      return uploadDef.promise;
    });

    const updateNodeData = vi.fn();
    const { result, unmount } = renderHook(() =>
      useVideoNodeUpload({ nodeId: "vid-1", updateNodeData }),
    );

    let promise!: Promise<void>;
    await act(async () => {
      promise = result.current.processFile(file);
      await Promise.resolve();
    });
    expect(capturedSignal?.aborted).toBe(false);

    unmount();
    expect(capturedSignal?.aborted).toBe(true);
    expect(revokedUrls).toEqual(createdUrls);

    // Resolving after unmount must be a complete no-op.
    const callsAtUnmount = updateNodeData.mock.calls.length;
    await act(async () => {
      uploadDef.resolve({ url: "/static/late.mp4", filename: "late.mp4", size: 10 });
      await promise;
    });
    expect(updateNodeData.mock.calls.length).toBe(callsAtUnmount);
    expect(revokedUrls).toEqual(createdUrls);
  });

  it("rejects stale completion when the node has been deleted from canvasStore", async () => {
    const uploadDef = deferred<{ url: string; filename: string; size: number }>();
    const file = makeVideoFile("deleted-node.mp4");
    vi.mocked(ensureWebSafeVideo).mockResolvedValue({ file, transcoded: false });
    vi.mocked(uploadFreezoneVideo).mockReturnValue(uploadDef.promise);

    const updateNodeData = vi.fn();
    const { result } = renderHook(() =>
      useVideoNodeUpload({ nodeId: "vid-1", updateNodeData }),
    );

    let promise!: Promise<void>;
    await act(async () => {
      promise = result.current.processFile(file);
      await Promise.resolve();
    });

    // Remove node from store before upload resolves.
    useCanvasStore.getState().setCanvasData([], []);

    await act(async () => {
      uploadDef.resolve({ url: "/static/ghost.mp4", filename: "ghost.mp4", size: 10 });
      await promise;
    });

    expect(updateNodeData).toHaveBeenCalledTimes(1);
    expect(revokedUrls).toEqual(createdUrls);
  });
});
