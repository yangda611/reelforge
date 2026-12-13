// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import i18next from 'i18next';
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useReactFlow, type Viewport } from "@xyflow/react";
import { useTranslation } from "react-i18next";
import { useAuthStore } from "@/stores/auth-store";
import {
  useCanvasStore,
  type CanvasEdge,
  type CanvasHistorySnapshot,
  type CanvasHistoryState,
  type CanvasNode,
} from "@/stores/canvasStore";
import { CANVAS_NODE_TYPES } from "@/features/canvas/domain/canvasNodes";
import { prewarmFreezoneThumbnails } from "@/api/ops";
import { syncStoryVideoReferencePrompt } from "@/features/canvas/application/videoContinuity";
import {
  applyForeignMediaRepairToNodes,
  publishForeignMediaRefs,
  repairForeignMediaRefs,
} from "@/features/canvas/application/canvasMediaScope";
import {
  createCanvasFromPreset,
  generateClientSaveId,
  getFreezoneCanvas,
  patchFreezoneCanvas,
  putFreezoneCanvas,
  type CanvasBackupStatus,
  type FreezoneCanvasPayload,
  type FreezoneCanvasSaveResult,
  type FreezonePresetCanvasRequest,
} from "@/api/canvas";
import { ApiError } from "@/api/client";
import type { TFn } from "@/lib/i18n-types";
import {
  buildIncrementalPatch,
  buildSavePayload,
  checkPayloadLimits,
  classifySaveError,
  decideSaveAction,
  describePayloadViolation,
  MAX_BODY_BYTES,
  type SaveDecision,
  type SaveResponseOutcome,
} from "./canvasSyncCore";
import {
  EMPTY_SHOT_METADATA,
  useShotMetadataStore,
  type ShotMetadata,
} from "./shotMetadataStore";
import { setFreezoneCanvasMetadata } from "./canvasMetadataContext";
import {
  isCanvasAutosaveHeld,
  subscribeCanvasAutosaveRelease,
} from "./canvasAutosaveHold";
import {
  applyRemoteFreezoneCanvas,
  consumeQueuedLocalFreezoneProjections,
  registerFreezoneCanvasRuntime,
} from "./canvasSyncRuntime";
import {
  mergeProjectedCanvasWithLocalCanvas,
  mergeProjectionMetadata,
  removeProjectionFromLocalCanvas,
  removeProjectionMetadata,
} from "./projections";
import {
  createCanvasSaveSession,
  type CanvasSaveSession,
} from "./canvasSaveCoordinator";
import {
  canvasDraftSignature,
  clearCanvasDraft,
  clearCanvasDraftAsync,
  pruneOldCanvasDrafts,
  readCanvasDraft,
  readCanvasDraftAsync,
  writeCanvasDraft,
  writeCanvasDraftAsync,
  type StoredCanvasDraft,
} from "./canvasDraftStorage";
import {
  deleteIdbHistory,
  hasIndexedDbSupport,
  readIdbHistory,
  writeIdbHistory,
} from "./canvasIndexedDb";
import { safeLocalStorageSet } from "@/lib/localStorageQuota";
import { clearCanvasSelection } from "@/features/canvas/application/nodeSelection";
import {
  beginCanvasHydrateBurst,
  notifyCanvasHydrateViewport,
} from "@/features/canvas/application/canvasLod";

const DEBOUNCE_MS = 800;
const DRAFT_DEBOUNCE_MS = 300;

function syncHydratedStoryReferencePrompts(): void {
  for (const node of useCanvasStore.getState().nodes) {
    if (node.type === CANVAS_NODE_TYPES.video && node.data.storySegmentId) {
      syncStoryVideoReferencePrompt(node.id);
    }
  }
}

/** Extra app-level retry attempts when ky surfaces a 503 canvas_lock_busy. */
const LOCK_BUSY_MAX_RETRIES = 1;
export const FREEZONE_HYDRATE_RELEASE_GRACE_MS = 50;
/**
 * 已结算的 hydrate 结果保留多久可复用。顶栏在「虾画 / 虾集」之间来回切时会整体
 * 卸载再挂载画布，复用能省掉一趟往返的全量拉取。仅在期间没有任何本地编辑
 * （userEditsSinceHydrate === 0）时复用。
 *
 * 窗口刻意压得很短：复用的 payload 连同它的 revision 一起被当成最新的，期间别的
 * 标签页或协作者改了同一张画布，我们既画的是旧内容，之后保存还会撞 409。10 秒够
 * 覆盖「切过去又立刻切回来」，再长就是拿正确性换手感了。
 */
export const FREEZONE_HYDRATE_SETTLED_REUSE_MS = 10_000;

/**
 * store 里当前装着哪张画布的内容。跨组件挂载保留（FreezoneShell 没有 key，切画布
 * 是同一个实例重跑 effect），用来区分两种情况：
 *   - 换画布：旧内容必须在发请求之前就卸掉，否则卸载与挂载会并进同一次提交；
 *   - 同一张画布重进（顶栏虾画/虾集来回切）：store 里就是要的内容，清空只会白闪。
 */
let storeCanvasKey: string | null = null;

/**
 * 谁拥有某张画布的 undo 镜像。读完即弃的清理挪进 scheduleIdle 之后，回调可能在
 * 切走之后才跑；这期间用户完全可能已经切回来并编辑过，盘上那份镜像属于新的一次
 * hydrate，旧回调再清就是把人家刚写的 undo 栈删了。
 */
/**
 * 没存过相机时的落点。与 canvasStore 的 currentViewport 初值、ReactFlow 的默认
 * 视口一致 —— 也就是「重挂一个全新 ReactFlow」原本会给到的位置。
 */
const DEFAULT_HYDRATE_VIEWPORT: Viewport = { x: 0, y: 0, zoom: 1 };

let hydrateSeq = 0;
const latestHydrateSeq = new Map<string, number>();

function claimHydrate(key: string): number {
  const seq = ++hydrateSeq;
  latestHydrateSeq.set(key, seq);
  return seq;
}

function ownsHydrate(key: string, seq: number): boolean {
  return latestHydrateSeq.get(key) === seq;
}

function storeKeyOf(project: string, canvasId: string): string {
  // 分隔符写成转义形式：源码里真放一个 0x00 会让 GitHub 把整个 .ts 认成 binary，
  // PR diff、代码搜索和一部分扫描工具都会直接跳过这个文件。
  return `${project}\u0000${canvasId}`;
}

/**
 * 把一段与「把画布画出来」无关的工作挪出关键路径。timeout 兜底保证再忙也会跑到。
 */
function scheduleIdle(run: () => void, timeout = 2_000): void {
  if (typeof window.requestIdleCallback === "function") {
    window.requestIdleCallback(run, { timeout });
    return;
  }
  window.setTimeout(run, 200);
}

let prunePending = false;

/** 整页生命周期内只调度一次旧草稿清理，且一旦排上队就让它跑完。 */
function schedulePruneOnce(): void {
  if (prunePending) return;
  prunePending = true;
  const run = () => {
    pruneOldCanvasDrafts();
  };
  if (typeof window.requestIdleCallback === "function") {
    window.requestIdleCallback(run, { timeout: 2_000 });
    return;
  }
  window.setTimeout(run, 300);
}

type HydrateFlight = {
  controller: AbortController;
  promise: Promise<FreezoneCanvasPayload>;
  consumers: number;
  settled: boolean;
  settledAt: number | null;
  releaseTimer: ReturnType<typeof globalThis.setTimeout> | null;
};

const hydrateFlights = new Map<string, HydrateFlight>();

function hydrateFlightKey(
  project: string,
  canvasId: string,
  reloadKey: number,
): string {
  return `${project}\u0000${canvasId}\u0000${reloadKey}`;
}

function acquireHydrateFlight(
  project: string,
  canvasId: string,
  reloadKey: number,
  storageScope: string,
): { promise: Promise<FreezoneCanvasPayload>; release: () => void } {
  const key = hydrateFlightKey(storageScope, canvasId, reloadKey);
  let flight = hydrateFlights.get(key);
  if (flight?.settled) {
    const canReuseJustSettledFlight =
      flight.consumers === 0 &&
      flight.releaseTimer != null &&
      flight.settledAt != null &&
      Date.now() - flight.settledAt <= FREEZONE_HYDRATE_SETTLED_REUSE_MS &&
      useCanvasStore.getState().userEditsSinceHydrate === 0;
    if (!canReuseJustSettledFlight) {
      if (flight.releaseTimer != null) {
        globalThis.clearTimeout(flight.releaseTimer);
      }
      hydrateFlights.delete(key);
      flight = undefined;
    }
  }
  if (!flight) {
    const controller = new AbortController();
    const createdFlight: HydrateFlight = {
      controller,
      promise: getFreezoneCanvas(project, canvasId, {
        signal: controller.signal,
      }),
      consumers: 0,
      settled: false,
      settledAt: null,
      releaseTimer: null,
    };
    void createdFlight.promise.then(
      () => {
        createdFlight.settled = true;
        createdFlight.settledAt = Date.now();
      },
      () => {
        createdFlight.settled = true;
        createdFlight.settledAt = Date.now();
      },
    );
    hydrateFlights.set(key, createdFlight);
    flight = createdFlight;
  }
  if (flight.releaseTimer != null) {
    globalThis.clearTimeout(flight.releaseTimer);
    flight.releaseTimer = null;
  }
  flight.consumers += 1;
  let released = false;
  return {
    promise: flight.promise,
    release: () => {
      if (released) return;
      released = true;
      flight.consumers = Math.max(0, flight.consumers - 1);
      if (flight.consumers > 0) return;
      flight.releaseTimer = globalThis.setTimeout(() => {
        if (flight.consumers > 0) return;
        if (hydrateFlights.get(key) !== flight) return;
        if (
          flight.settled &&
          flight.settledAt != null &&
          useCanvasStore.getState().userEditsSinceHydrate === 0
        ) {
          const remaining =
            FREEZONE_HYDRATE_SETTLED_REUSE_MS - (Date.now() - flight.settledAt);
          if (remaining > 0) {
            flight.releaseTimer = globalThis.setTimeout(() => {
              if (flight.consumers === 0 && hydrateFlights.get(key) === flight) {
                hydrateFlights.delete(key);
              }
            }, remaining);
            return;
          }
        }
        if (!flight.settled) {
          flight.controller.abort();
        }
        hydrateFlights.delete(key);
      }, FREEZONE_HYDRATE_RELEASE_GRACE_MS);
    },
  };
}

export function shouldAbortBestEffortPresetRefresh(
  bestEffort: boolean | undefined,
  flushed: boolean,
): boolean {
  return Boolean(bestEffort) && !flushed;
}

export function shouldFlushBeforePresetRefresh(
  bestEffort: boolean | undefined,
  userEditsSinceHydrate: number,
): boolean {
  return !bestEffort || userEditsSinceHydrate > 0;
}

export function shouldDeferPresetRefreshUntilReady(
  bestEffort: boolean | undefined,
  revision: number | null,
  hydratedCanvasId: string | null,
  canvasId: string,
): boolean {
  return Boolean(bestEffort) && (revision == null || hydratedCanvasId !== canvasId);
}

export function saveErrorStatusAndBody(err: unknown): {
  status: number | null;
  body: Parameters<typeof classifySaveError>[1] | undefined;
} {
  if (err instanceof ApiError) {
    return {
      status: err.status,
      body: err.body as Parameters<typeof classifySaveError>[1] | undefined,
    };
  }
  if (typeof err !== "object" || err === null) return { status: null, body: undefined };
  const status = (err as { status?: unknown }).status;
  const body = (err as { body?: unknown }).body;
  return {
    status: typeof status === "number" ? status : null,
    body: body as Parameters<typeof classifySaveError>[1] | undefined,
  };
}

function statusFromError(err: unknown): number | null {
  return saveErrorStatusAndBody(err).status;
}

/**
 * A stable string fingerprint of the *persisted* canvas shape — the business
 * data the backend stores (`nodes` / `edges`). It deliberately omits the
 * ephemeral fields ReactFlow stamps onto nodes for the current view:
 *
 *   - `selected`  — selecting / deselecting a node
 *   - `dragging`  — mid-drag transient flag
 *   - `measured`  — auto-measured render size, updated on every layout pass
 *
 * Save only when this fingerprint changes. Pure view-state changes (zoom, pan,
 * viewport resize, selection, hover, focus, tool dialogs, image preview) never
 * touch it, so they no longer trigger a full PUT.
 */
/**
 * 逐节点/逐边的指纹缓存。store 的更新是不可变的：一次选中、一次拖拽只会替换受影响的
 * 那几个节点对象，其余节点对象的引用不变。按对象身份缓存分片后，签名的代价就从
 * 「每次变更都 stringify 整张图」降到「只 stringify 真正变了的那几个节点」——画布里
 * 有几十个图片/视频节点时，这是切页那一帧卡死的主要来源。
 */
const nodeSignatureCache = new WeakMap<object, string>();
const edgeSignatureCache = new WeakMap<object, string>();

function nodeSignature(node: CanvasNode): string {
  const cached = nodeSignatureCache.get(node);
  if (cached !== undefined) return cached;
  const signature = JSON.stringify({
    id: node.id,
    type: node.type,
    position: node.position,
    width: node.width,
    height: node.height,
    style: node.style,
    parentId: node.parentId,
    extent: node.extent,
    data: node.data,
  });
  nodeSignatureCache.set(node, signature);
  return signature;
}

function edgeSignature(edge: CanvasEdge): string {
  const cached = edgeSignatureCache.get(edge);
  if (cached !== undefined) return cached;
  const signature = JSON.stringify({
    id: edge.id,
    source: edge.source,
    target: edge.target,
    sourceHandle: edge.sourceHandle,
    targetHandle: edge.targetHandle,
    type: edge.type,
    data: edge.data,
  });
  edgeSignatureCache.set(edge, signature);
  return signature;
}

function canvasContentSignature(
  nodes: CanvasNode[],
  edges: CanvasEdge[],
): string {
  return `${nodes.map(nodeSignature).join("")}${edges
    .map(edgeSignature)
    .join("")}`;
}

type HydrateDraftDecision =
  | { kind: "remote" }
  | { kind: "draft"; draft: StoredCanvasDraft }
  | { kind: "conflict"; draft: StoredCanvasDraft; message: string };

function jsonContainsSubset(
  superset: unknown,
  subset: unknown,
): boolean {
  if (subset === undefined) return true;
  if (subset === null || typeof subset !== "object") {
    return Object.is(superset, subset);
  }
  if (Array.isArray(subset)) {
    if (!Array.isArray(superset) || superset.length < subset.length) {
      return false;
    }
    return subset.every((item, index) => jsonContainsSubset(superset[index], item));
  }
  if (!superset || typeof superset !== "object" || Array.isArray(superset)) {
    return false;
  }
  const supersetRecord = superset as Record<string, unknown>;
  const subsetRecord = subset as Record<string, unknown>;
  return Object.keys(subsetRecord).every((key) =>
    jsonContainsSubset(supersetRecord[key], subsetRecord[key]),
  );
}

function decideHydrateDraft(
  draft: StoredCanvasDraft | null,
  remoteRevision: number | null,
  remoteSignature: string,
  remoteNodes: CanvasNode[],
  remoteEdges: CanvasEdge[],
  remoteMetadata: Record<string, unknown> | null,
  t: TFn,
): HydrateDraftDecision {
  if (!draft) return { kind: "remote" };
  if (draft.signature === remoteSignature) {
    return { kind: "remote" };
  }
  const draftContentAlreadySaved =
    canvasContentSignature(draft.nodes, draft.edges) ===
      canvasContentSignature(remoteNodes, remoteEdges) &&
    jsonContainsSubset(remoteMetadata ?? null, draft.metadata ?? null);
  if (draftContentAlreadySaved) {
    return { kind: "remote" };
  }
  if (
    typeof draft.baseRevision === "number" &&
    typeof remoteRevision === "number" &&
    draft.baseRevision === remoteRevision
  ) {
    return { kind: "draft", draft };
  }
  return {
    kind: "conflict",
    draft,
    message: t("freezone.canvasSync.localDraftStale"),
  };
}

/** Narrow an opaque persisted value to a ReactFlow `{x, y, zoom}` viewport. */
function isViewport(value: unknown): value is Viewport {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Partial<Viewport>;
  return (
    typeof v.x === "number" &&
    typeof v.y === "number" &&
    typeof v.zoom === "number"
  );
}

function viewportsEqual(a: Viewport, b: Viewport): boolean {
  return a.x === b.x && a.y === b.y && a.zoom === b.zoom;
}

// Camera position is persisted client-side (localStorage), keyed per
// project+canvas. This makes "refresh restores my position" work without any
// backend change: localStorage writes are synchronous so they survive an
// immediate refresh, unlike a debounced network save. The viewport is still
// included in the canvas PUT too (harmless, forward-compatible) so cross-device
// restore works for free once the backend persists it.
function viewportStorageKey(project: string, canvasId: string): string {
  return `freezone:canvas-viewport:${project}:${canvasId}`;
}

function readStoredViewport(project: string, canvasId: string): Viewport | null {
  try {
    const raw = localStorage.getItem(viewportStorageKey(project, canvasId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    return isViewport(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function writeStoredViewport(
  project: string,
  canvasId: string,
  viewport: Viewport,
): void {
  safeLocalStorageSet(
    viewportStorageKey(project, canvasId),
    JSON.stringify(viewport),
  );
}

// The in-memory undo/redo stacks die on refresh; mirror them to localStorage
// (per canvas) so undo survives a reload. `signature` pins the history to the
// canvas content it belongs to — on hydrate we only restore when the loaded
// content still matches, so we never undo into a state edited elsewhere.
const HISTORY_STORAGE_MAX_BYTES = 1_500_000;
// The persisted mirror only needs to bridge a single refresh, so cap it to the
// most recent N undo/redo steps instead of the full in-memory stack (up to 50
// full-canvas snapshots). This keeps each per-canvas blob small on top of the
// byte budget below.
export const HISTORY_PERSIST_MAX_STEPS = 10;

interface StoredCanvasHistory {
  signature: string;
  past: CanvasHistorySnapshot[];
  future: CanvasHistorySnapshot[];
  // Freshness stamp so `pruneFreezoneCanvasStorage` can TTL-expire orphans
  // (a canvas edited then never reopened). Absent on legacy blobs → pruned.
  updatedAt: number;
}

function historyStorageKey(project: string, canvasId: string): string {
  return `freezone:canvas-history:${project}:${canvasId}`;
}

/** Keep only the most recent N steps of each stack for cross-refresh restore. */
export function trimHistoryForStorage(
  history: CanvasHistoryState,
  maxSteps = HISTORY_PERSIST_MAX_STEPS,
): { past: CanvasHistorySnapshot[]; future: CanvasHistorySnapshot[] } {
  return {
    past: history.past.slice(-maxSteps),
    future: history.future.slice(0, maxSteps),
  };
}

function readStoredHistory(
  project: string,
  canvasId: string,
): StoredCanvasHistory | null {
  try {
    const raw = localStorage.getItem(historyStorageKey(project, canvasId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object") return null;
    const value = parsed as Partial<StoredCanvasHistory>;
    if (
      typeof value.signature !== "string" ||
      !Array.isArray(value.past) ||
      !Array.isArray(value.future)
    ) {
      return null;
    }
    return {
      signature: value.signature,
      past: value.past,
      future: value.future,
      updatedAt: typeof value.updatedAt === "number" ? value.updatedAt : 0,
    };
  } catch {
    return null;
  }
}

function writeStoredHistory(
  project: string,
  canvasId: string,
  signature: string,
  history: CanvasHistoryState,
  now = Date.now(),
): void {
  try {
    const key = historyStorageKey(project, canvasId);
    const trimmed = trimHistoryForStorage(history);
    let past = trimmed.past;
    const future = trimmed.future;
    const serialize = () => JSON.stringify({ signature, past, future, updatedAt: now });
    let serialized = serialize();
    // Each step is a full canvas snapshot; after the step cap, still drop the
    // oldest undo steps until the blob fits the per-canvas byte budget rather
    // than blowing the storage quota.
    while (serialized.length > HISTORY_STORAGE_MAX_BYTES && past.length > 0) {
      past = past.slice(1);
      serialized = serialize();
    }
    if (serialized.length > HISTORY_STORAGE_MAX_BYTES) {
      localStorage.removeItem(key);
      return;
    }
    safeLocalStorageSet(key, serialized);
  } catch {
    // Quota / unavailable storage — cross-refresh undo is best-effort.
  }
}

// The mirror exists only to bridge a refresh; drop it once consumed/stale so
// per-canvas history can't accumulate. See the hydrate path for the read-once
// clear and the write effect for the edit-gated re-persist.
function clearStoredHistory(project: string, canvasId: string): void {
  try {
    localStorage.removeItem(historyStorageKey(project, canvasId));
  } catch {
    // Best-effort cleanup.
  }
  if (hasIndexedDbSupport()) {
    void deleteIdbHistory(project, canvasId);
  }
}

async function readStoredHistoryAsync(
  project: string,
  canvasId: string,
): Promise<StoredCanvasHistory | null> {
  if (hasIndexedDbSupport()) {
    const idbValue = await readIdbHistory<Partial<StoredCanvasHistory>>(project, canvasId);
    if (
      idbValue &&
      typeof idbValue.signature === "string" &&
      Array.isArray(idbValue.past) &&
      Array.isArray(idbValue.future)
    ) {
      return {
        signature: idbValue.signature,
        past: idbValue.past,
        future: idbValue.future,
        updatedAt: typeof idbValue.updatedAt === "number" ? idbValue.updatedAt : 0,
      };
    }
  }
  return readStoredHistory(project, canvasId);
}

async function writeStoredHistoryAsync(
  project: string,
  canvasId: string,
  signature: string,
  history: CanvasHistoryState,
  now = Date.now(),
): Promise<void> {
  if (hasIndexedDbSupport()) {
    const trimmed = trimHistoryForStorage(history, 25);
    const ok = await writeIdbHistory(project, canvasId, {
      signature,
      past: trimmed.past,
      future: trimmed.future,
      updatedAt: now,
    });
    if (ok) {
      try {
        localStorage.removeItem(historyStorageKey(project, canvasId));
      } catch {
        // Ignore cleanup error.
      }
      return;
    }
  }
  writeStoredHistory(project, canvasId, signature, history, now);
}

// "conflict" is from the revision-aware save path (HEAD); kept across merge.
export type CanvasSyncStatus = "loading" | "ready" | "saving" | "error" | "save-error" | "conflict";

/**
 * Shape of the locally-stashed payload written to `localStorage` on a 409.
 * Lets the user grab a JSON dump of their unsaved work even after the
 * overlay forces a refresh.
 */
export interface ConflictSnapshot {
  canvas_id: string;
  nodes: unknown[];
  edges: unknown[];
  viewport: unknown;
  metadata: Record<string, unknown> | null;
  timestamp: string;
  requiresResolution?: boolean;
  minimumRevision?: number;
}

function conflictStorageKey(scope: string, canvasId: string): string {
  return `freezone:conflict:${encodeURIComponent(scope)}:${encodeURIComponent(canvasId)}`;
}

function readConflictSnapshot(key: string, canvasId: string): ConflictSnapshot | null {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<ConflictSnapshot> | null;
    if (
      !parsed ||
      parsed.canvas_id !== canvasId ||
      !Array.isArray(parsed.nodes) ||
      !Array.isArray(parsed.edges)
    ) {
      return null;
    }
    return {
      canvas_id: parsed.canvas_id,
      nodes: parsed.nodes,
      edges: parsed.edges,
      viewport: parsed.viewport ?? null,
      metadata: (parsed.metadata as Record<string, unknown> | null) ?? null,
      timestamp: typeof parsed.timestamp === "string" ? parsed.timestamp : "",
      requiresResolution: parsed.requiresResolution === true,
      minimumRevision: Number.isInteger(parsed.minimumRevision) ? parsed.minimumRevision : undefined,
    };
  } catch {
    return null;
  }
}

function writeConflictSnapshot(key: string, snapshot: ConflictSnapshot): boolean {
  return safeLocalStorageSet(
    key,
    JSON.stringify(snapshot),
  );
}

function clearConflictSnapshot(key: string): void {
  try {
    localStorage.removeItem(key);
  } catch {
    // Best-effort cleanup.
  }
}

function matchesRemoteCanvas(remote: FreezoneCanvasPayload, project: string, canvasId: string): boolean {
  return remote != null && Array.isArray(remote.nodes) && Array.isArray(remote.edges) &&
    remote.nodes.every((node) => node != null && typeof (node as { id?: unknown }).id === "string") &&
    remote.edges.every((edge) => edge != null && typeof (edge as { id?: unknown }).id === "string") &&
    (remote.metadata == null || (typeof remote.metadata === "object" && !Array.isArray(remote.metadata))) &&
    (remote.revision == null || Number.isInteger(remote.revision)) &&
    (remote.canvas_id == null || remote.canvas_id === canvasId) &&
    (remote.project_id == null || remote.project_id === project);
}

export function buildConflictCopyCanvasId(
  sourceCanvasId: string,
  now = Date.now(),
  random = Math.random().toString(36).slice(2, 8),
): string {
  const safeSource = sourceCanvasId
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 32) || "canvas";
  const safeRandom = random.replace(/[^a-z0-9]+/g, "").slice(0, 8) || "copy";
  return `copy_${now}_${safeRandom}_${safeSource}`.slice(0, 64).replace(/_+$/g, "");
}

export function buildConflictCopyMetadata({
  sourceCanvasId,
  metadata,
}: {
  sourceCanvasId: string;
  metadata: Record<string, unknown> | null | undefined;
}): Record<string, unknown> {
  return {
    ...(metadata ?? {}),
    canvas_origin: "conflict_copy",
    source_canvas_id: sourceCanvasId,
  };
}

interface CanvasSyncResult {
  status: CanvasSyncStatus;
  error: string | null;
  metadata: Record<string, unknown> | null;
  revision: number | null;
  hydratedCanvasId: string | null;
  /** 与 `hydratedCanvasId` 同时更新的项目 id；跨项目同名画布只能靠它区分。 */
  hydratedProject: string | null;
  /**
   * Reported by the backend on the last save. `null` means we have not
   * observed any backup info yet (fresh mount). `synced` / `disabled` are
   * silent in the UI; `pending` / `failed` light up the indicator.
   */
  backupStatus: CanvasBackupStatus | null;
  /** Force a save now (e.g. before navigating away). Returns false if saving was blocked. */
  flush: () => Promise<boolean>;
  /** Re-run the initial hydrate after a load error, without a full reload. */
  retry: () => void;
  retrySave: () => Promise<boolean>;
  discardAndReload: () => Promise<void>;
  recoveryBusy: boolean;
  snapshotPersisted: boolean;
  readLegacySnapshot: () => Promise<ConflictSnapshot | null>;
  /** Save current local edits to a new canvas id after a revision conflict. */
  saveCopy: () => Promise<string | null>;
  /** Rebuild the current mainline preset canvas from the latest project facts. */
  restoreMainlineDefault: (options?: { bestEffort?: boolean }) => Promise<string>;
  /**
   * Read the conflict snapshot stashed by the 409 path. Returns `null` if no
   * snapshot exists for the current canvas. Used by the overlay's "下载本地
   * JSON" button.
   */
  readConflictSnapshot: () => ConflictSnapshot | null;
  /** Drop the conflict snapshot once the user has recovered / discarded it. */
  clearConflictSnapshot: () => void;
}

/**
 * Bind a ReelForge freezone canvas (project, canvasId) to the local
 * `useCanvasStore`. On mount the canvas is fetched and pushed into the
 * store; subsequent edits are debounced + PUT back. F4's freezoneAiGateway
 * generates new images that flow into the store the same way upstream did.
 */
export function useCanvasSync(
  project: string,
  canvasId: string,
): CanvasSyncResult {
  const { t } = useTranslation();
  const username = useAuthStore((state) => state.username);
  const draftProject = username ? JSON.stringify([username, project]) : project;
  const snapshotKey = conflictStorageKey(draftProject, canvasId);
  const recoveryRef = useRef<symbol | null>(null);
  const [recoveryBusy, setRecoveryBusy] = useState(false);
  const [snapshotPersisted, setSnapshotPersisted] = useState(false);
  const snapshotRef = useRef<ConflictSnapshot | null>(null);
  const retrySubmissionRef = useRef<(() => Promise<boolean>) | null>(null);
  const replayNextSaveRef = useRef(false);
  const [status, setStatus] = useState<CanvasSyncStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [metadata, setMetadata] = useState<Record<string, unknown> | null>(null);
  const [revision, setRevision] = useState<number | null>(null);
  const [hydratedCanvasId, setHydratedCanvasId] = useState<string | null>(null);
  // 与 hydratedCanvasId 成对更新，永远在同一个事件里 set，所以两者不会撕裂。
  // 个人画布的 id 由用户名推出（personalCanvasIdForUsername），跨项目是同一个 id，
  // 光看 canvasId 分不出「换了项目」，必须连项目一起报出去。
  const [hydratedProject, setHydratedProject] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  // Surfaced backup status from the most recent save. The hook always
  // overwrites this on success; on legacy responses without the field, we
  // store `null` (treated as "no signal" by the UI).
  const [backupStatus, setBackupStatus] = useState<CanvasBackupStatus | null>(
    null,
  );
  // Fingerprint of the canvas content we last observed. A store change only
  // schedules a save when the new content fingerprint differs from this, which
  // is how we ignore pure view-state churn. Seeded on hydrate so the initial
  // measure/select pass after load doesn't fire a redundant save.
  const lastSignatureRef = useRef<string | null>(null);
  // All save scheduling for the currently-loaded canvas. Replaced (and the old
  // one disposed) on every hydrate and every remote refresh, so queued work can
  // never survive into a canvas it was not written for. See
  // `canvasSaveCoordinator`.
  const sessionRef = useRef<CanvasSaveSession | null>(null);
  // Incremented alongside every new session. Outgoing requests are stamped with
  // it so a late response can be recognised as belonging to a canvas load we
  // have already moved past.
  const canvasGenerationRef = useRef(0);
  const debounceTimerRef = useRef<number | null>(null);
  const draftTimerRef = useRef<number | null>(null);
  const suppressNextCanvasAutosaveRef = useRef(false);
  const revisionRef = useRef<number | null>(null);
  const lastPersistedDraftSignatureRef = useRef<string | null>(null);
  const statusRef = useRef<CanvasSyncStatus>("loading");
  const metadataRef = useRef<Record<string, unknown> | null>(null);
  const canvasEnvelopeRef = useRef<Partial<FreezoneCanvasPayload>>({});
  // The idempotency token for the currently pending save attempt. We keep it
  // stable across in-flight retries (network blip, 503 canvas_lock_busy) so the
  // backend can dedupe. A new value is minted when fresh local content needs to
  // be sent (next debounce after a successful save / new edits after failure).
  const pendingClientSaveIdRef = useRef<string | null>(null);
  const pendingClientSaveIdSignatureRef = useRef<string | null>(null);
  // True only after the initial GET hydrate has populated the store. Until
  // then, every store mutation we observe is part of the hydrate, not a user
  // edit, and must not produce a PUT.
  const hydratedRef = useRef(false);
  // True between "canvasId / project changed" and "next hydrate completes".
  // Blocks autosave the same way `!hydrated` does, but is set synchronously
  // at the start of the hydrate effect so saves cannot leak through during
  // the cleanup window of the previous canvas.
  const switchingRef = useRef(false);
  // Node count of the last server-known state. Used by `decideSaveAction` to
  // detect the "remote had nodes, local is suddenly empty" pattern that
  // signals a Zustand reset / HMR accident.
  const lastRemoteNodeCountRef = useRef(0);
  const lastRemoteNodesRef = useRef<unknown[]>([]);
  const lastRemoteEdgesRef = useRef<unknown[]>([]);
  const lastRemoteMetadataRef = useRef<Record<string, unknown> | null>(null);
  const patchUnsupportedRef = useRef(false);
  // Last viewport we persisted. Pan/zoom alone never triggers a full PUT (that
  // would re-send the entire canvas blob on every gesture), so we track it here
  // and flush it on tab close, which is enough to restore position on refresh.
  const lastSavedViewportRef = useRef<Viewport | null>(null);
  const setCanvasData = useCanvasStore((s) => s.setCanvasData);
  const applyCanvasDataEdit = useCanvasStore((s) => s.applyCanvasDataEdit);
  const hydrateCanvasDraft = useCanvasStore((s) => s.hydrateCanvasDraft);
  const restoreHistory = useCanvasStore((s) => s.restoreHistory);
  const setViewportState = useCanvasStore((s) => s.setViewportState);
  const reactFlow = useReactFlow();

  const setSyncStatus = (next: CanvasSyncStatus) => {
    statusRef.current = next;
    setStatus(next);
  };

  const buildDraftInput = () => {
    const canvasState = useCanvasStore.getState();
    const shot = useShotMetadataStore.getState().shot;
    return {
      baseRevision: revisionRef.current,
      nodes: canvasState.nodes,
      edges: canvasState.edges,
      viewport: canvasState.currentViewport,
      metadata: buildPersistMetadata(shot),
      history: canvasState.history,
      mutation: {
        userEditsSinceHydrate: canvasState.userEditsSinceHydrate,
        lastMutationSource: canvasState.lastMutationSource,
        pendingClearIntent: canvasState.pendingClearIntent,
      },
      updatedAt: Date.now(),
    };
  };
  const writeDraftNow = () => {
    if (!hydratedRef.current || switchingRef.current) {
      return false;
    }
    return writeCanvasDraft(draftProject, canvasId, buildDraftInput());
  };
  const writeDraftAsyncNow = () => {
    if (!hydratedRef.current || switchingRef.current) {
      return;
    }
    void writeCanvasDraftAsync(draftProject, canvasId, buildDraftInput());
  };
  // Single source of truth for the persisted metadata blob so every save site
  // (draft write, debounced PUT, flush, beforeunload) carries shotMetadata AND
  // viewportBookmarks. Omitting bookmarks at any PUT site would overwrite the
  // backend copy with nothing — hence: route ALL save sites through here.
  const buildPersistMetadata = (shot: ShotMetadata) => ({
    ...(metadataRef.current ?? {}),
    shotMetadata: shot,
    viewportBookmarks: useCanvasStore.getState().viewportBookmarks,
  });
  const currentDraftSignature = () => {
    const canvasState = useCanvasStore.getState();
    const shot = useShotMetadataStore.getState().shot;
    return canvasDraftSignature(
      canvasState.nodes,
      canvasState.edges,
      buildPersistMetadata(shot),
    );
  };
  const scheduleDraftWrite = () => {
    if (draftTimerRef.current != null) {
      window.clearTimeout(draftTimerRef.current);
    }
    draftTimerRef.current = window.setTimeout(() => {
      draftTimerRef.current = null;
      writeDraftAsyncNow();
    }, DRAFT_DEBOUNCE_MS);
  };
  const clearDraftTimerAndDraft = () => {
    if (draftTimerRef.current != null) {
      window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = null;
    }
    if (hasIndexedDbSupport()) {
      void clearCanvasDraftAsync(draftProject, canvasId);
    } else {
      clearCanvasDraft(draftProject, canvasId);
    }
  };

  // Stash local edits to localStorage so the user can grab them via the
  // conflict overlay's "下载本地 JSON" button even after they refresh.
  const captureSnapshot = (): ConflictSnapshot => {
    const draft = buildDraftInput();
    return {
      canvas_id: canvasId,
      nodes: draft.nodes,
      edges: draft.edges,
      viewport: draft.viewport ?? null,
      metadata: draft.metadata,
      timestamp: new Date().toISOString(),
    };
  };
  const stashSnapshot = (snapshot: ConflictSnapshot) => {
    snapshotRef.current = snapshot;
    setSnapshotPersisted(writeConflictSnapshot(snapshotKey, snapshot));
  };
  const clearRecovery = () => {
    snapshotRef.current = null;
    setSnapshotPersisted(false);
    clearConflictSnapshot(snapshotKey);
    clearDraftTimerAndDraft();
  };
  // Publish the backend's `backup_status` to React state so FreezoneShell
  // can render the pending / failed indicator.
  const publishBackupStatus = (next: CanvasBackupStatus | null) => {
    setBackupStatus(next);
  };

  // One place that describes a save. The session pump calls it immediately
  // before the request goes out, which is what makes a coalesced save carry the
  // newest content instead of the snapshot whichever caller scheduled it held.
  const buildSaveArgs = (
    session: CanvasSaveSession,
    version: number,
  ): SaveArgs => {
    const canvasState = useCanvasStore.getState();
    const shot = useShotMetadataStore.getState().shot;
    const metadata = buildPersistMetadata(shot);
    // What this request actually carries. Compared against the live store when
    // the response comes back, to decide whether the draft is now redundant.
    const sentSignature = canvasDraftSignature(
      canvasState.nodes,
      canvasState.edges,
      metadata,
    );
    return {
      project,
      t,
      canvasId,
      nodes: canvasState.nodes,
      edges: canvasState.edges,
      viewport: canvasState.currentViewport,
      metadata,
      revisionRef,
      statusRef,
      canvasGenerationRef,
      canvasEnvelopeRef,
      pendingClientSaveIdRef,
      pendingClientSaveIdSignatureRef,
      hydratedRef,
      switchingRef,
      lastRemoteNodeCountRef,
      lastRemoteNodesRef,
      lastRemoteEdgesRef,
      lastRemoteMetadataRef,
      patchUnsupportedRef,
      setStatus: setSyncStatus,
      setError,
      snapshotConflict: (requiresResolution, minimumRevision) => {
        stashSnapshot({ ...captureSnapshot(), requiresResolution, minimumRevision });
      },
      setRetrySubmission: (retry) => { retrySubmissionRef.current = retry; },
      publishBackupStatus,
      publishRevision: setRevision,
      clearDraftAfterSave: () => {
        // This save landing does not make the draft redundant. The user may
        // have kept editing while it was on the wire, and that newer content
        // exists nowhere but localStorage until the queued save lands too.
        if (session.hasUnsavedContentBeyond(version)) return;
        // The autosave debounce is a second blind spot the session can't see:
        // an edit made in the last DEBOUNCE_MS has already been written to the
        // draft, but has not called `requestSave` yet, so no version exists for
        // it. Compare what we sent against what the store holds now — if they
        // differ, the draft is still the only copy of the difference.
        if (sentSignature !== currentDraftSignature()) return;
        clearRecovery();
      },
      markDraftPersisted: (signature) => {
        lastPersistedDraftSignatureRef.current = signature;
      },
    };
  };

  // Retire the session for the canvas we are leaving and open one for the
  // canvas we are entering. Bumping the generation in lock-step is what lets a
  // response arriving after this point be recognised as stale.
  const startSaveSession = (): CanvasSaveSession => {
    sessionRef.current?.dispose();
    retrySubmissionRef.current = null;
    replayNextSaveRef.current = false;
    canvasGenerationRef.current += 1;
    const session = createCanvasSaveSession({
      canvasKey: `${project}:${canvasId}`,
      generation: canvasGenerationRef.current,
      runSave: (version, self) => {
        if (replayNextSaveRef.current) {
          replayNextSaveRef.current = false;
          const replay = retrySubmissionRef.current;
          if (replay) return replay();
        }
        return scheduleSave(buildSaveArgs(self, version));
      },
    });
    sessionRef.current = session;
    return session;
  };

  const requestSave = (): Promise<boolean> =>
    sessionRef.current?.requestSave() ?? Promise.resolve(false);

  // ---- 0a. Retire the last session on unmount ---- //
  // `startSaveSession` only ever disposes its *predecessor*, so without this the
  // final session outlives the hook: its queued follow-up would still fire, and
  // (because it reads the live stores at send time) would PUT the *next*
  // canvas's nodes to the unmounted canvas's id. Bumping the generation matters
  // just as much as disposing — a request already on the wire must also be
  // barred from writing back into revision/status/draft state that now belongs
  // to whoever mounted next.
  useLayoutEffect(() => {
    return () => {
      canvasGenerationRef.current += 1;
      const session = sessionRef.current;
      sessionRef.current = null;
      session?.dispose();
    };
    // Mount-scoped on purpose: canvas switches are handled by startSaveSession.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ---- 0. External-trigger remote canvas refresh ---- //
  // canvasSyncRuntime lets other features (beat-context preset refresh,
  // mainline rebuild) hand us a fresh server payload to apply in place.
  // We mirror the hydrate path: stop any pending debounce, re-anchor the
  // signature/revision/envelope so the next local edit doesn't immediately
  // re-PUT with stale baseline, then push the new content into the store.
  useEffect(() => {
    const saveProjectionEditNow = () => {
      window.setTimeout(() => {
        if (!hydratedRef.current || switchingRef.current) return;
        writeDraftNow();
        if (statusRef.current === "conflict" || statusRef.current === "error" || statusRef.current === "save-error") {
          return;
        }
        lastSavedViewportRef.current =
          useCanvasStore.getState().currentViewport;
        void requestSave();
      }, 0);
    };

    return registerFreezoneCanvasRuntime(project, canvasId, (remote, merge, options) => {
      if (!options?.discardUnsavedLocalEdits &&
          (statusRef.current === "conflict" || statusRef.current === "save-error" || recoveryRef.current)) {
        return false;
      }
      const local = useCanvasStore.getState();
      if (options?.protectUnsavedLocalEdits) {
        const shot = useShotMetadataStore.getState().shot;
        const localSignature = canvasDraftSignature(
          local.nodes,
          local.edges,
          buildPersistMetadata(shot),
        );
        if (
          lastPersistedDraftSignatureRef.current == null ||
          localSignature !== lastPersistedDraftSignatureRef.current
        ) {
          // An unchanged remote snapshot does not compete with local work.
          // Keep that work and its pending autosave instead of replacing it.
          if (revisionRef.current != null && remote.revision === revisionRef.current) {
            return false;
          }
          if (debounceTimerRef.current != null) {
            window.clearTimeout(debounceTimerRef.current);
            debounceTimerRef.current = null;
          }
          if (draftTimerRef.current != null) {
            window.clearTimeout(draftTimerRef.current);
            draftTimerRef.current = null;
          }
          // The Agent has already committed a newer remote revision. Sending
          // this local snapshot with the old base revision can only create a
          // synthetic 409, and adopting the remote payload would discard the
          // user's unsaved work. Fence pending saves and surface the existing
          // recovery flow only for this genuine overlap.
          startSaveSession();
          stashSnapshot({ ...captureSnapshot(), requiresResolution: true, minimumRevision: remote.revision ?? undefined });
          setError(
            options.conflictMessage ??
              i18next.t('canvas.story.messages.refreshConflict'),
          );
          setSyncStatus("conflict");
          return false;
        }
      }
      if (debounceTimerRef.current != null) {
        window.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      // Treat this as a brief "switching" window — the same guard the hydrate
      // path uses to suppress in-flight save callbacks from clobbering the
      // freshly-applied remote content.
      switchingRef.current = true;
      // Fence off every save dispatched before this refresh. We are about to
      // overwrite revisionRef with the remote revision; a PUT already on the
      // wire would otherwise come back with an older revision and roll it
      // backwards, and the next save would 409 against it. A save still queued
      // Queued work is stale for the same reason — the merged content is
      // rescheduled explicitly below when there is local work worth keeping.
      startSaveSession();
      const remoteNodes = (remote.nodes ?? []) as CanvasNode[];
      const remoteEdges = (remote.edges ?? []) as CanvasEdge[];
      const next = merge
        ? merge(remoteNodes, remoteEdges, local.nodes, local.edges)
        : { nodes: remoteNodes, edges: remoteEdges };
      const remoteSignature = canvasContentSignature(remoteNodes, remoteEdges);
      const nextSignature = canvasContentSignature(next.nodes, next.edges);
      const mergedLocalWork = Boolean(merge) && nextSignature !== remoteSignature;
      const remoteRevision =
        typeof remote.revision === "number" ? remote.revision : null;
      revisionRef.current = remoteRevision;
      setRevision(remoteRevision);
      canvasEnvelopeRef.current = canvasEnvelopeFromRemote(remote);
      // 读取期诊断:后端报的历史外项目引用交给节点遮罩显示 + 一键修复。整表替换,
      // 上一张画布的诊断绝不能留到这一张(干净画布不带这个字段 = 全清)。
      publishForeignMediaRefs(project, canvasId, remote.foreign_media ?? []);
      lastSignatureRef.current = nextSignature;
      lastRemoteNodeCountRef.current = remoteNodes.length;
      lastRemoteNodesRef.current = remoteNodes;
      lastRemoteEdgesRef.current = remoteEdges;
      pendingClientSaveIdRef.current = null;
      pendingClientSaveIdSignatureRef.current = null;
      if (options?.discardUnsavedLocalEdits) {
        const viewport = isViewport(remote.viewport) ? remote.viewport : DEFAULT_HYDRATE_VIEWPORT;
        lastSavedViewportRef.current = viewport;
        setViewportState(viewport);
        void reactFlow.setViewport(viewport, { duration: 0 });
        writeStoredViewport(project, canvasId, viewport);
      }
      const meta = (remote.metadata ?? null) as
        | (Record<string, unknown> & { shotMetadata?: ShotMetadata })
        | null;
      lastRemoteMetadataRef.current = meta;
      metadataRef.current = meta;
      setMetadata(meta);
      setFreezoneCanvasMetadata(meta);
      useCanvasStore.getState().hydrateViewportBookmarks(meta?.viewportBookmarks);
      useShotMetadataStore
        .getState()
        .hydrate(meta?.shotMetadata ?? EMPTY_SHOT_METADATA);
      setCanvasData(next.nodes, next.edges);
      if (options?.discardUnsavedLocalEdits) clearRecovery();
      else clearDraftTimerAndDraft();
      // A plain remote replacement is persisted in the normalized shape now
      // held by the store. Keep merged local work dirty until its scheduled
      // save lands; treating that merged shape as persisted would weaken the
      // unsaved-edit guard.
      lastPersistedDraftSignatureRef.current = mergedLocalWork
        ? canvasDraftSignature(
            remoteNodes,
            remoteEdges,
            buildPersistMetadata(useShotMetadataStore.getState().shot),
          )
        : currentDraftSignature();
      setSyncStatus("ready");
      setError(null);
      hydratedRef.current = true;
      switchingRef.current = false;
      setHydratedCanvasId(canvasId);
      setHydratedProject(project);
      syncHydratedStoryReferencePrompts();
      if (mergedLocalWork) {
        window.setTimeout(() => {
          if (!hydratedRef.current || switchingRef.current) return;
          lastSavedViewportRef.current =
            useCanvasStore.getState().currentViewport;
          void requestSave();
        }, 0);
      }
      return true;
    }, flush, (projection) => {
      if (!hydratedRef.current || switchingRef.current) {
        return false;
      }
      const local = useCanvasStore.getState();
      const next = mergeProjectedCanvasWithLocalCanvas(
        projection.nodes,
        projection.edges,
        local.nodes,
        local.edges,
        projection.projectionKey,
      );
      metadataRef.current = mergeProjectionMetadata(
        metadataRef.current,
        projection.metadata,
        projection.projectionKey,
      );
      setMetadata(metadataRef.current);
      setFreezoneCanvasMetadata(metadataRef.current);
      suppressNextCanvasAutosaveRef.current = true;
      applyCanvasDataEdit(next.nodes, next.edges);
      saveProjectionEditNow();
      return true;
    }, (projectionKey) => {
      if (!hydratedRef.current || switchingRef.current) {
        return false;
      }
      const local = useCanvasStore.getState();
      const next = removeProjectionFromLocalCanvas(
        local.nodes,
        local.edges,
        projectionKey,
      );
      metadataRef.current = removeProjectionMetadata(metadataRef.current, projectionKey);
      setMetadata(metadataRef.current);
      setFreezoneCanvasMetadata(metadataRef.current);
      suppressNextCanvasAutosaveRef.current = true;
      applyCanvasDataEdit(next.nodes, next.edges);
      saveProjectionEditNow();
      return true;
    }, () => revisionRef.current);
  }, [applyCanvasDataEdit, project, canvasId, draftProject, setCanvasData]);

  // ---- 1. Hydrate ---- //
  useLayoutEffect(() => {
    // 缓存画布会在重新进入时立即渲染，首帧绘制前先清理旧选中态。
    clearCanvasSelection();
  }, [project, canvasId]);

  useEffect(() => {
    let cancelled = false;
    // 清理旧草稿要遍历并解析整个 localStorage（草稿动辄几 MB），放在挂载的关键路径上
    // 会直接卡住切页那一帧；挪到空闲期做，它跟本次 hydrate 没有先后依赖。整页只跑一次，
    // 且不随卸载取消 —— 否则「进画布不到两秒就切走」这种最常见的路径永远清理不到。
    schedulePruneOnce();
    const hydrateFlight = acquireHydrateFlight(project, canvasId, reloadKey, draftProject);
    snapshotRef.current = readConflictSnapshot(snapshotKey, canvasId);
    setSnapshotPersisted(snapshotRef.current !== null);
    recoveryRef.current = null;
    setRecoveryBusy(false);
    setSyncStatus("loading");
    setError(null);
    lastSignatureRef.current = null;
    revisionRef.current = null;
    metadataRef.current = null;
    setRevision(null);
    setHydratedCanvasId(null);
    setHydratedProject(null);
    canvasEnvelopeRef.current = {};
    lastPersistedDraftSignatureRef.current = null;
    hydratedRef.current = false;
    switchingRef.current = true;
    const hydrateKey = storeKeyOf(draftProject, canvasId);
    const hydrateToken = claimHydrate(hydrateKey);
    // Everything queued for the previous canvas is dropped here: the new
    // session owns save scheduling from now on, and the old one can no longer
    // write to anything this canvas reads.
    startSaveSession();
    // 换画布时先把旧内容卸掉，别等 hydrate 回来。
    //
    // FreezoneShell 没有 key，切画布走的是「同一个组件重跑 effect」，所以在这里不
    // 清空的话，旧画布的几百个节点会一直挂着，直到 setCanvasData 把新内容换上去
    // ——React 会把「卸载 N 个旧的」和「挂载 M 个新的」并进同一次同步提交，实测
    // 350 节点一次冻 ~1.4s。提前清空把它拆成两次：本次提交只卸载（随后画面是
    // FreezoneShell 的全屏 loading），等请求回来再单独挂载。
    //
    // 只在确实换了画布时清：同一张画布重进（顶栏虾画/虾集来回切）store 里就是要
    // 的内容，清掉只会白闪一下。写盘与自动保存全部被 switchingRef 挡住（见
    // decideSaveAction 的 switching 分支），空 store 不会外泄成一次覆盖保存。
    if (
      storeCanvasKey !== hydrateKey &&
      useCanvasStore.getState().nodes.length > 0
    ) {
      storeCanvasKey = null;
      setCanvasData([], []);
    }
    lastRemoteNodeCountRef.current = 0;
    lastRemoteNodesRef.current = [];
    lastRemoteEdgesRef.current = [];
    lastRemoteMetadataRef.current = null;
    patchUnsupportedRef.current = false;
    pendingClientSaveIdRef.current = null;
    pendingClientSaveIdSignatureRef.current = null;
    setBackupStatus(null);

    (async () => {
      try {
        const remote = await hydrateFlight.promise;
        if (cancelled) return;
        if (!matchesRemoteCanvas(remote, project, canvasId)) throw new Error(t("freezone.shell.conflict.loadFailedTitle"));
        const remoteRevision =
          typeof remote.revision === "number" ? remote.revision : null;
        revisionRef.current = remoteRevision;
        setRevision(remoteRevision);
        canvasEnvelopeRef.current = canvasEnvelopeFromRemote(remote);
        // 读取期诊断:后端报的历史外项目引用交给节点遮罩显示 + 一键修复。整表替换,
        // 上一张画布的诊断绝不能留到这一张(干净画布不带这个字段 = 全清)。
        publishForeignMediaRefs(project, canvasId, remote.foreign_media ?? []);
        const nodes = (remote.nodes ?? []) as Parameters<typeof setCanvasData>[0];
        const edges = (remote.edges ?? []) as Parameters<typeof setCanvasData>[1];
        const meta = (remote.metadata ?? null) as
          | (Record<string, unknown> & { shotMetadata?: ShotMetadata })
          | null;
        const remoteSignature = canvasDraftSignature(nodes, edges, meta);
        lastPersistedDraftSignatureRef.current = remoteSignature;
        const draft = hasIndexedDbSupport()
          ? await readCanvasDraftAsync(draftProject, canvasId)
          : readCanvasDraft(draftProject, canvasId);
        if (cancelled) return;
        const draftDecision = decideHydrateDraft(
          draft,
          remoteRevision,
          remoteSignature,
          nodes,
          edges,
          meta,
          t,
        );
        lastRemoteNodeCountRef.current = nodes.length;
        lastRemoteNodesRef.current = nodes;
        lastRemoteEdgesRef.current = edges;
        lastRemoteMetadataRef.current = meta;
        const unresolvedConflict = snapshotRef.current?.requiresResolution === true;
        if (draftDecision.kind === "draft" && !unresolvedConflict) {
          const draftMeta = draftDecision.draft.metadata as
            | (Record<string, unknown> & { shotMetadata?: ShotMetadata })
            | null;
          metadataRef.current = draftMeta;
          setMetadata(draftMeta);
          setFreezoneCanvasMetadata(draftMeta);
          useShotMetadataStore
            .getState()
            .hydrate(draftMeta?.shotMetadata ?? EMPTY_SHOT_METADATA);
          // Seed from the remote state so the atomic draft hydrate is observed
          // as dirty local content and flows through the normal debounced save.
          lastSignatureRef.current = canvasContentSignature(nodes, edges);
          hydratedRef.current = true;
          switchingRef.current = false;
          // 与远端分支同理：相机先落位（此刻 store 是空的，代价接近零），节点再
          // 按最终的缩放档一次挂上，并且先出 shell 分批补齐。
          const draftViewport = isViewport(draftDecision.draft.viewport)
            ? draftDecision.draft.viewport
            : readStoredViewport(project, canvasId) ??
              (isViewport(remote.viewport) ? remote.viewport : null);
          const draftHydrateViewport = draftViewport ?? DEFAULT_HYDRATE_VIEWPORT;
          lastSavedViewportRef.current = draftHydrateViewport;
          setViewportState(draftHydrateViewport);
          reactFlow.setViewport(draftHydrateViewport, { duration: 0 });
          notifyCanvasHydrateViewport(draftHydrateViewport.zoom);
          beginCanvasHydrateBurst();
          hydrateCanvasDraft({
            nodes: draftDecision.draft.nodes,
            edges: draftDecision.draft.edges,
            history: draftDecision.draft.history,
            mutation: draftDecision.draft.mutation,
          });
          clearCanvasSelection();
          storeCanvasKey = hydrateKey;
          useCanvasStore
            .getState()
            .hydrateViewportBookmarks(draftMeta?.viewportBookmarks);
          // The draft carries its own undo history (hydrateCanvasDraft above),
          // so the separate mirror is redundant here — drop it read-once like
          // the remote branch. The edit-gated write effect re-creates it.
          clearStoredHistory(draftProject, canvasId);
          setHydratedCanvasId(canvasId);
          setHydratedProject(project);
          setSyncStatus("ready");
          return;
        }

        if (draftDecision.kind === "conflict" && (!unresolvedConflict ||
            Date.parse(snapshotRef.current?.timestamp ?? "") < draftDecision.draft.updatedAt)) {
          stashSnapshot({
            canvas_id: canvasId,
            nodes: draftDecision.draft.nodes,
            edges: draftDecision.draft.edges,
            viewport: draftDecision.draft.viewport ?? null,
            metadata: draftDecision.draft.metadata ?? null,
            timestamp: new Date(draftDecision.draft.updatedAt).toISOString(),
            requiresResolution: true,
            minimumRevision: snapshotRef.current?.minimumRevision,
          });
        } else if (draft && !unresolvedConflict) {
          clearDraftTimerAndDraft();
        }

        // Restore the saved camera position so a refresh lands where the user
        // left off. Prefer the client-side localStorage copy: it's updated on
        // every pan/zoom (debounced + a synchronous beforeunload write), so it
        // always reflects the *last* position. The backend `viewport` only
        // rides along with content (nodes/edges) PUTs, so after a pure pan/zoom
        // it's stale — using it first would yank the camera back to wherever it
        // was during the last content edit. Fall back to the backend value only
        // when there's no local copy (fresh browser / cross-device).
        //
        // 相机必须先于节点落位。原来这里在 setCanvasData 之后再用一个 rAF 把视口
        // 推给 ReactFlow，于是新画布的节点是「按上一张画布的相机」挂载的：视口裁剪
        // 算的是错的一批，一帧后相机跳到正确位置又要重算；缩放跨过
        // LOW_DETAIL_ZOOM_THRESHOLD 时连 onlyRenderVisibleElements 的开关也跟着翻，
        // 一次切换要挂两三波。此刻 store 已被上面清空，设视口没有任何节点要重排，
        // 代价接近零；等下面挂节点时缩放档与裁剪窗口都已是最终值，只挂一次。
        const savedViewport =
          readStoredViewport(project, canvasId) ??
          (isViewport(remote.viewport) ? remote.viewport : null);
        // 没存过相机也必须显式落位：新建画布明确存的是 viewport: null，老数据也
        // 可能没有。Canvas 现在跨项目常驻，不再靠重挂拿到一个全新的 ReactFlow
        // 实例，这里不复位就会继续用上一张画布的坐标和缩放 —— 节点可能整个落在
        // 屏幕外，lowDetail 档也是上一张画布的。
        const hydrateViewport = savedViewport ?? DEFAULT_HYDRATE_VIEWPORT;
        lastSavedViewportRef.current = hydrateViewport;
        setViewportState(hydrateViewport);
        reactFlow.setViewport(hydrateViewport, { duration: 0 });
        // 裁剪开关要跟着相机一起走，否则节点会按上一张画布的缩放档挂一整波。
        notifyCanvasHydrateViewport(hydrateViewport.zoom);
        // 这一次挂载的节点先出 shell，再由升级队列每帧 3 个补成完整组件。
        beginCanvasHydrateBurst();
        setCanvasData(nodes, edges);
        clearCanvasSelection();
        storeCanvasKey = hydrateKey;
        // Seed the fingerprint from the normalized store state so the first
        // post-hydrate emission (measure/select) is recognized as a no-op.
        const hydrated = useCanvasStore.getState();
        lastSignatureRef.current = canvasContentSignature(
          hydrated.nodes,
          hydrated.edges,
        );
        // Restore the cross-refresh undo/redo stacks, but only when the loaded
        // canvas still matches the content the history was captured against —
        // otherwise (edited on another device, backend newer) we'd let the user
        // undo into a state that never existed here.
        //
        // 放到空闲期做：readStoredHistory 是一次同步的 JSON.parse（草稿动辄几 MB），
        // restoreHistory 还要把最多 100 个快照逐个跑 normalizeCanvasData（每个快照
        // 几百个节点、每个节点一次 createDefaultData）。这一整块和「把画布画出来」
        // 没有先后依赖——画布刚出现的那一刻用户不可能已经按下 undo——留在关键路径上
        // 只是白白拉长切换那一帧。
        const hydratedSignature = lastSignatureRef.current;
        scheduleIdle(() => {
          if (!ownsHydrate(hydrateKey, hydrateToken)) return;
          if (cancelled) {
            clearStoredHistory(draftProject, canvasId);
            return;
          }
          const applyStoredHistory = (storedHistory: StoredCanvasHistory | null) => {
            if (!ownsHydrate(hydrateKey, hydrateToken)) return;
            if (
              storedHistory &&
              storedHistory.signature === hydratedSignature &&
              useCanvasStore.getState().userEditsSinceHydrate === 0
            ) {
              restoreHistory({ past: storedHistory.past, future: storedHistory.future });
            }
            if (useCanvasStore.getState().userEditsSinceHydrate === 0) {
              clearStoredHistory(draftProject, canvasId);
            }
          };
          if (hasIndexedDbSupport()) {
            void readStoredHistoryAsync(draftProject, canvasId).then(applyStoredHistory);
          } else {
            applyStoredHistory(readStoredHistory(draftProject, canvasId));
          }
          const prewarmUrls: string[] = [];
          for (const node of hydrated.nodes) {
            const nodeData = node.data as { imageUrl?: unknown; previewImageUrl?: unknown } | undefined;
            if (typeof nodeData?.imageUrl === "string" && nodeData.imageUrl.trim()) {
              prewarmUrls.push(nodeData.imageUrl.trim());
            }
            if (typeof nodeData?.previewImageUrl === "string" && nodeData.previewImageUrl.trim()) {
              prewarmUrls.push(nodeData.previewImageUrl.trim());
            }
          }
          if (prewarmUrls.length > 0) {
            void prewarmFreezoneThumbnails(project, prewarmUrls).catch(() => {});
          }
        });
        // Hydrate freezone-specific sidecar metadata.
        metadataRef.current = meta;
        setMetadata(meta);
        setFreezoneCanvasMetadata(meta);
        useCanvasStore.getState().hydrateViewportBookmarks(meta?.viewportBookmarks);
        const hydrate = useShotMetadataStore.getState().hydrate;
        hydrate(meta?.shotMetadata ?? EMPTY_SHOT_METADATA);
        // Keep the server baseline in the same normalized shape used by live
        // saves (including default shot metadata and bookmark slots). Without
        // this, a clean canvas hydrated from legacy metadata can look dirty to
        // a later Agent refresh.
        lastPersistedDraftSignatureRef.current = currentDraftSignature();
        // Order matters: only flip `hydrated → true` after the store is fully
        // seeded, then drop the `switching` gate. Inverting these would let
        // the first signature-change subscription fire while the dangerous-
        // empty guard still thought we were mid-switch.
        hydratedRef.current = true;
        switchingRef.current = false;
        setHydratedCanvasId(canvasId);
        setHydratedProject(project);
        if (draftDecision.kind === "conflict" || unresolvedConflict || (!draft && snapshotRef.current)) {
          setError(draftDecision.kind === "conflict" ? draftDecision.message : null);
          setSyncStatus("conflict");
        } else {
          setSyncStatus("ready");
          consumeQueuedLocalFreezoneProjections(project, canvasId);
          syncHydratedStoryReferencePrompts();
        }
      } catch (err) {
        if (cancelled) return;
        // Stay non-hydrated on failure so an autosave triggered by a stray
        // store mutation in the error overlay does not slip through.
        hydratedRef.current = false;
        switchingRef.current = false;
        setRevision(null);
        setHydratedCanvasId(null);
        setHydratedProject(null);
        setError(err instanceof Error ? err.message : String(err));
        setSyncStatus("error");
      }
    })();

    return () => {
      cancelled = true;
      hydrateFlight.release();
      setFreezoneCanvasMetadata(null);
    };
    // setCanvasData is a stable Zustand setter; project/canvasId (or a manual
    // retry bumping reloadKey) trigger a fresh hydrate.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project, canvasId, draftProject, reloadKey]);

  // ---- 1b. Mirror the undo/redo history to localStorage ---- //
  // The in-memory history stacks vanish on refresh; mirror them (per canvas)
  // on a short debounce plus a synchronous beforeunload write, the same as the
  // viewport. The hydrate effect above restores them when the loaded content
  // still matches. Only `history` changes are mirrored; writes are gated to
  // post-hydrate so a switch/hydrate never persists a half-loaded state, and
  // to `userEditsSinceHydrate > 0` so a pure hydrate-restore (which re-sets the
  // history) does not immediately re-persist the mirror we just cleared — only
  // a real edit since load re-creates it.
  useEffect(() => {
    let timer: number | null = null;
    const writeNow = () => {
      if (!hydratedRef.current || switchingRef.current) {
        return;
      }
      const state = useCanvasStore.getState();
      if (state.userEditsSinceHydrate <= 0) {
        return;
      }
      if (hasIndexedDbSupport()) {
        void writeStoredHistoryAsync(
          draftProject,
          canvasId,
          canvasContentSignature(state.nodes, state.edges),
          state.history,
        );
      } else {
        writeStoredHistory(
          draftProject,
          canvasId,
          canvasContentSignature(state.nodes, state.edges),
          state.history,
        );
      }
    };
    const unsubscribe = useCanvasStore.subscribe((state, prev) => {
      if (state.history === prev.history) {
        return;
      }
      if (timer != null) {
        window.clearTimeout(timer);
      }
      timer = window.setTimeout(() => {
        scheduleIdle(writeNow);
      }, 400);
    });
    const handleUnload = () => writeNow();
    window.addEventListener("beforeunload", handleUnload);
    return () => {
      unsubscribe();
      window.removeEventListener("beforeunload", handleUnload);
      if (timer != null) {
        window.clearTimeout(timer);
      }
    };
  }, [canvasId, draftProject]);

  // ---- 2. Debounced save on content changes ---- //
  // Save fires when the persisted canvas shape (nodes/edges) or the
  // shotMetadata changes — never on pure view-state churn.
  useEffect(() => {
    // 跨项目粘贴期间（canvasAutosaveHold）攒下的保存：草稿照写，PUT 等素材拷进本项目、
    // URL 改写完再发，源项目的 URL 就不会先落库一次。
    let saveDeferredByHold = false;
    const triggerSave = () => {
      if (!hydratedRef.current || switchingRef.current) return;
      scheduleDraftWrite();
      if (statusRef.current === "conflict" || statusRef.current === "error" || statusRef.current === "save-error") {
        return;
      }
      if (debounceTimerRef.current != null) {
        window.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      if (isCanvasAutosaveHeld(project)) {
        saveDeferredByHold = true;
        return;
      }
      debounceTimerRef.current = window.setTimeout(() => {
        lastSavedViewportRef.current =
          useCanvasStore.getState().currentViewport;
        void requestSave();
      }, DEBOUNCE_MS);
    };
    const unsubscribeHold = subscribeCanvasAutosaveRelease((released) => {
      if (released !== project || !saveDeferredByHold) return;
      saveDeferredByHold = false;
      triggerSave();
    });
    // Only react to changes that alter the persisted nodes/edges shape. View
    // state (viewport, selection, dialogs, image viewer) lives in the same
    // store but is filtered out by the content-signature comparison.
    const unsubscribeCanvas = useCanvasStore.subscribe((state, prev) => {
      if (state.viewportBookmarks !== prev.viewportBookmarks) {
        triggerSave();
      }
      // store 里还住着视口、选中、弹窗等纯视图状态，它们的变更不可能改到 nodes/edges。
      // 数组引用没变就直接放行，连签名都不用算 —— 切页时这里是热点。
      if (state.nodes === prev.nodes && state.edges === prev.edges) {
        // 抑制标志总是紧挨着 applyCanvasDataEdit 设的（同步，中间插不进别的变更），
        // 所以这里必须顺手消费掉：万一那次程序化改写产出的数组原样未变，标志留到
        // 下一次就会把用户真正的编辑连保存带草稿一起吞了。
        suppressNextCanvasAutosaveRef.current = false;
        return;
      }
      const nextSignature = canvasContentSignature(state.nodes, state.edges);
      if (suppressNextCanvasAutosaveRef.current) {
        suppressNextCanvasAutosaveRef.current = false;
        lastSignatureRef.current = nextSignature;
        return;
      }
      if (nextSignature === lastSignatureRef.current) return;
      lastSignatureRef.current = nextSignature;
      triggerSave();
    });
    // shotMetadataStore holds only persisted business metadata, so any change
    // there is save-worthy.
    const unsubscribeShot = useShotMetadataStore.subscribe(triggerSave);
    return () => {
      unsubscribeHold();
      unsubscribeCanvas();
      unsubscribeShot();
      if (draftTimerRef.current != null) {
        window.clearTimeout(draftTimerRef.current);
        draftTimerRef.current = null;
        writeDraftNow();
      }
      if (debounceTimerRef.current != null) {
        window.clearTimeout(debounceTimerRef.current);
      }
    };
  }, [project, canvasId, draftProject]);

  // ---- 2b. Persist the camera position (pan/zoom) to localStorage ---- //
  // Pan/zoom never triggers the content PUT above, so we mirror the live
  // viewport into localStorage (cheap, synchronous) on a short debounce. This
  // is the source of truth that survives a refresh, no backend required.
  useEffect(() => {
    if (status !== "ready") return;
    let timer: number | null = null;
    const unsubscribe = useCanvasStore.subscribe((state) => {
      const viewport = state.currentViewport;
      if (
        lastSavedViewportRef.current != null &&
        viewportsEqual(lastSavedViewportRef.current, viewport)
      ) {
        return;
      }
      if (timer != null) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        lastSavedViewportRef.current = viewport;
        writeStoredViewport(project, canvasId, viewport);
      }, 300);
    });
    return () => {
      unsubscribe();
      if (timer != null) window.clearTimeout(timer);
    };
  }, [project, canvasId, status]);

  const flush = async (): Promise<boolean> => {
    if (debounceTimerRef.current != null) {
      window.clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
    lastSavedViewportRef.current = useCanvasStore.getState().currentViewport;
    return await requestSave();
  };

  // Save once more on tab close — best effort, fire-and-forget. Fires when a
  // debounced content edit is still pending, OR when only the viewport moved
  // since the last save (pan/zoom doesn't trigger an in-session PUT, so this is
  // what makes a refresh land back at the last camera position).
  // `sendBeacon` can't be used here: it only issues POST, but the canvas
  // endpoint is PUT. A `keepalive` fetch lets the request outlive the page and
  // keeps the correct method + cookie auth.
  useEffect(() => {
    const handler = () => {
      const currentViewport = useCanvasStore.getState().currentViewport;
      // Final, synchronous guarantee for the refresh case: a pending debounced
      // localStorage write may not have fired yet, so persist the latest
      // position now (localStorage.setItem completes before the page unloads).
      writeStoredViewport(project, canvasId, currentViewport);
      lastSavedViewportRef.current = currentViewport;
      const hasUnsettledContentSave =
        draftTimerRef.current != null ||
        debounceTimerRef.current != null ||
        sessionRef.current?.isSaving() === true ||
        statusRef.current === "saving";
      if (
        !hasUnsettledContentSave ||
        currentDraftSignature() === lastPersistedDraftSignatureRef.current
      ) {
        return;
      }
      if (draftTimerRef.current != null) {
        window.clearTimeout(draftTimerRef.current);
        draftTimerRef.current = null;
      }
      writeDraftNow();
      // The network PUT below is only needed when a content edit is still
      // pending; pure pan/zoom is already covered by the localStorage write.
      if (debounceTimerRef.current == null) return;
      if (statusRef.current !== "ready" || retrySubmissionRef.current || sessionRef.current?.isSaving()) return;
      window.clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
      // Hydrate has not completed (no remote revision yet) → skip the unload
      // PUT. Sending an empty / partial payload at this point would either
      // get rejected by the dangerous-empty guard or, worse, overwrite the
      // server's state with a freshly-mounted, never-hydrated store.
      if (revisionRef.current == null || !hydratedRef.current) {
        return;
      }
      const canvasState = useCanvasStore.getState();
      const shot = useShotMetadataStore.getState().shot;
      const decision = decideSaveAction({
        hydrated: hydratedRef.current,
        switching: switchingRef.current,
        nodeCount: canvasState.nodes.length,
        edgeCount: canvasState.edges.length,
        lastRemoteNodeCount: lastRemoteNodeCountRef.current,
        userEditsSinceHydrate: canvasState.userEditsSinceHydrate,
        lastMutationSource: canvasState.lastMutationSource,
        pendingClearIntent: canvasState.pendingClearIntent,
      });
      if (decision.kind !== "send") {
        // `skip` or `block`: nothing safe to PUT at unload time.
        return;
      }
      // Reuse the pending idempotency token if a save was already in flight,
      // otherwise mint a fresh one so a hypothetical browser-issued retry
      // after the tab reopens still dedupes.
      const contentSignature = `${canvasContentSignature(
        canvasState.nodes,
        canvasState.edges,
      )}\u0000${JSON.stringify({
        viewport: currentViewport,
        metadata: buildPersistMetadata(shot),
      })}`;
      if (
        pendingClientSaveIdRef.current == null ||
        pendingClientSaveIdSignatureRef.current !== contentSignature
      ) {
        pendingClientSaveIdRef.current = generateClientSaveId();
        pendingClientSaveIdSignatureRef.current = contentSignature;
      }
      const clientSaveId = pendingClientSaveIdRef.current;
      const payload = buildSavePayload({
        canvasId,
        nodes: canvasState.nodes as unknown[],
        edges: canvasState.edges as unknown[],
        viewport: currentViewport,
        metadata: buildPersistMetadata(shot),
        baseRevision: revisionRef.current,
        clientSaveId,
        decision,
        envelope: canvasEnvelopeRef.current,
      });
      const url = `/api/v1/projects/${encodeURIComponent(project)}/freezone/canvases/${encodeURIComponent(canvasId)}`;
      void fetch(url, {
        method: "PUT",
        credentials: "include",
        keepalive: true,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }).catch(() => {
        // Best-effort; nothing actionable during unload.
      });
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [project, canvasId, metadata]);

  const retry = () => {
    if (statusRef.current === "error") setReloadKey((k) => k + 1);
  };
  const retrySave = async () => {
    if (statusRef.current !== "save-error" || recoveryRef.current) return false;
    const generation = canvasGenerationRef.current;
    const session = sessionRef.current;
    if (!session || session.isDisposed()) return false;
    replayNextSaveRef.current = retrySubmissionRef.current !== null;
    const retryVersion = session.contentVersion() + 1;
    setSyncStatus("saving");
    const saved = await session.requestSave();
    if (saved && generation === canvasGenerationRef.current && !session.hasUnsavedContentBeyond(retryVersion)) {
      if (currentDraftSignature() === lastPersistedDraftSignatureRef.current) {
        clearRecovery();
      } else if (!isCanvasAutosaveHeld(project)) {
        return await session.requestSave();
      }
    }
    return saved;
  };
  const getRecoverySnapshot = () => {
    if (statusRef.current !== "conflict" && statusRef.current !== "save-error") return null;
    if (hydratedRef.current && !switchingRef.current &&
        currentDraftSignature() !== lastPersistedDraftSignatureRef.current) {
      return captureSnapshot();
    }
    return snapshotRef.current ?? readConflictSnapshot(snapshotKey, canvasId);
  };
  const discardAndReload = async () => {
    if (recoveryRef.current || statusRef.current !== "conflict") return;
    const generation = canvasGenerationRef.current;
    const operation = Symbol();
    recoveryRef.current = operation;
    setRecoveryBusy(true);
    try {
      const remote = await getFreezoneCanvas(project, canvasId);
      if (generation !== canvasGenerationRef.current) return;
      const minimum = snapshotRef.current?.minimumRevision;
      if (!matchesRemoteCanvas(remote, project, canvasId) ||
          (minimum !== undefined && (remote.revision == null || remote.revision < minimum)) ||
          !applyRemoteFreezoneCanvas(project, canvasId, remote, undefined, { discardUnsavedLocalEdits: true })) {
        throw new Error(t("freezone.shell.conflict.reloadFailed"));
      }
    } catch {
      if (recoveryRef.current === operation) {
        switchingRef.current = false;
        setError(t("freezone.shell.conflict.reloadFailed"));
      }
    } finally {
      if (recoveryRef.current === operation) {
        recoveryRef.current = null;
        setRecoveryBusy(false);
      }
    }
  };
  const saveCopy = async () => {
    const snapshot = getRecoverySnapshot();
    if (!snapshot) {
      throw new Error(t("freezone.canvases.noConflictSnapshot"));
    }
    if (recoveryRef.current) return null;
    const generation = canvasGenerationRef.current;
    const operation = Symbol();
    recoveryRef.current = operation;
    setRecoveryBusy(true);
    try {
      const copyCanvasId = buildConflictCopyCanvasId(canvasId);
      const response = await putFreezoneCanvas(project, copyCanvasId, {
        ...canvasEnvelopeRef.current,
        canvas_id: copyCanvasId,
        revision: undefined,
        base_revision: undefined,
        nodes: snapshot.nodes,
        edges: snapshot.edges,
        viewport: snapshot.viewport,
        metadata: buildConflictCopyMetadata({ sourceCanvasId: canvasId, metadata: snapshot.metadata }),
        client_save_id: generateClientSaveId(),
        save_source: "manual_save",
        allow_empty_overwrite: snapshot.nodes.length === 0,
      });
      if (response?.saved !== true) throw new Error(t("common.saveStatus.error"));
      return generation === canvasGenerationRef.current ? copyCanvasId : null;
    } finally {
      if (generation === canvasGenerationRef.current && recoveryRef.current === operation) {
        recoveryRef.current = null;
        setRecoveryBusy(false);
      }
    }
  };

  // Free workflow copies are no longer a separate canvas mode. Keep the
  // metadata envelope pass-through, but do not read/write dedicated fields.

  const restoreMainlineDefault = async (options?: { bestEffort?: boolean }) => {
    if (statusRef.current === "conflict" || statusRef.current === "save-error" || recoveryRef.current) {
      if (options?.bestEffort) return canvasId;
      throw new Error(t("freezone.canvasSync.unsavedConflictBeforeSync"));
    }
    const preset = metadata?.preset as Record<string, unknown> | undefined;
    const request = presetRequestFromMetadata(preset);
    if (!request) {
      throw new Error(t("freezone.canvasSync.notRestorablePreset"));
    }
    if (
      shouldDeferPresetRefreshUntilReady(
        options?.bestEffort,
        revision,
        hydratedCanvasId,
        canvasId,
      )
    ) {
      return canvasId;
    }
    setSyncStatus("saving");
    setError(null);
    try {
      const userEditsSinceHydrate = useCanvasStore.getState().userEditsSinceHydrate;
      if (shouldFlushBeforePresetRefresh(options?.bestEffort, userEditsSinceHydrate)) {
        const flushed = await flush();
        if (!flushed) {
          if (shouldAbortBestEffortPresetRefresh(options?.bestEffort, flushed)) {
            setError(null);
            setSyncStatus("ready");
            return canvasId;
          }
          throw new Error(t("freezone.canvasSync.unsavedConflictBeforeSync"));
        }
      }
      await createCanvasFromPreset(project, {
        ...request,
        canvas_id: canvasId,
        overwrite_existing: true,
        base_revision: revisionRef.current ?? undefined,
      });
      setReloadKey((k) => k + 1);
      return canvasId;
    } catch (err) {
      const status = statusFromError(err);
      if (options?.bestEffort && (status === 409 || status === 503)) {
        setError(null);
        setSyncStatus("ready");
        return canvasId;
      }
      const message =
        status === 409
          ? t("freezone.canvasSync.mainlineUpdatedElsewhere")
          : err instanceof Error
            ? err.message
            : String(err);
      setError(message);
      setSyncStatus("error");
      throw new Error(message);
    }
  };

  return {
    status,
    error,
    metadata,
    revision,
    hydratedCanvasId,
    hydratedProject,
    backupStatus,
    flush,
    retry,
    retrySave,
    discardAndReload,
    recoveryBusy,
    snapshotPersisted,
    saveCopy,
    restoreMainlineDefault,
    readConflictSnapshot: getRecoverySnapshot,
    readLegacySnapshot: async () => {
      const conflict = readConflictSnapshot(`freezone:conflict:${canvasId}`, canvasId);
      if (conflict) return conflict;
      if (!username) return null;
      const legacy = await readCanvasDraftAsync(project, canvasId);
      return legacy && {
        canvas_id: canvasId,
        nodes: legacy.nodes,
        edges: legacy.edges,
        metadata: legacy.metadata,
        viewport: legacy.viewport,
        timestamp: new Date(legacy.updatedAt).toISOString(),
      };
    },
    clearConflictSnapshot: () => clearConflictSnapshot(snapshotKey),
  };
}

interface SaveArgs {
  project: string;
  /** 保存链路上的所有文案都要跟着界面语言走，由 hook 从 useTranslation 传下来。 */
  t: TFn;
  canvasId: string;
  nodes: unknown[];
  edges: unknown[];
  viewport?: Viewport;
  metadata?: Record<string, unknown> | null;
  /**
   * Optional explicit override. When omitted, `scheduleSave` builds the
   * snapshot from `useCanvasStore.getState()` + the refs and lets
   * `decideSaveAction` choose the source/allow-empty bits — the normal
   * autosave path. Explicit overrides are used by saveCopy / manual flows
   * that already know what they are.
   */
  forcedDecision?: Extract<SaveDecision, { kind: "send" }>;
  revisionRef: { current: number | null };
  statusRef: { current: CanvasSyncStatus };
  /**
   * Bumped every time a canvas is loaded into these refs (hydrate or remote
   * refresh). A request stamps itself with the value it saw and refuses to
   * apply its response if the stamp has moved on — `FreezoneShell` is mounted
   * without a key, so a canvas switch reuses the whole ref set.
   */
  canvasGenerationRef: { current: number };
  canvasEnvelopeRef: { current: Partial<FreezoneCanvasPayload> };
  pendingClientSaveIdRef: { current: string | null };
  pendingClientSaveIdSignatureRef: { current: string | null };
  hydratedRef: { current: boolean };
  switchingRef: { current: boolean };
  lastRemoteNodeCountRef: { current: number };
  lastRemoteNodesRef?: { current: unknown[] };
  lastRemoteEdgesRef?: { current: unknown[] };
  lastRemoteMetadataRef?: { current: Record<string, unknown> | null };
  patchUnsupportedRef?: { current: boolean };
  setStatus: (s: CanvasSyncStatus) => void;
  setError: (e: string | null) => void;
  /**
   * Persist a snapshot of the local edits to `localStorage` so the user can
   * recover them after a 409. Implementation lives in the hook so the keys
   * stay in one place; this is just a hook into the error handler.
   */
  snapshotConflict?: (requiresResolution: boolean, minimumRevision?: number) => void;
  setRetrySubmission?: (retry: (() => Promise<boolean>) | null) => void;
  /**
   * Surface the backend's `backup_status` to the UI when it is something
   * other than the default `"synced"` / `"disabled"`. Used by the
   * canvas_backup_pending branch and by `consumeSaveResponse`.
   */
  publishBackupStatus?: (status: CanvasBackupStatus | null) => void;
  publishRevision?: (revision: number | null) => void;
  clearDraftAfterSave?: () => void;
  markDraftPersisted?: (signature: string) => void;
}

async function scheduleSave(args: SaveArgs): Promise<boolean> {
  // Serialisation and coalescing live in `canvasSaveCoordinator` now. This
  // function is only ever entered from a session's pump, one call at a time,
  // with `args` read from the live stores a moment earlier. What is left here
  // is the per-attempt work: re-check the guards, run the decision gate, put
  // the payload on the wire.
  if (
    args.statusRef.current === "conflict" ||
    args.statusRef.current === "error" || args.statusRef.current === "save-error"
  ) {
    // A previous save failed terminally. Callers stop autosaving in this state;
    // a save already queued when that happened must not sneak a doomed PUT
    // past it, nor overwrite the conflict snapshot the overlay offers.
    return false;
  }

  // ---- Decision gate ---- //
  // Ask the pure state-machine whether this content state should produce a
  // PUT at all. `skip` means "the hook is mid-hydrate / mid-switch — wait
  // and try again later" (signature-based subscription will retrigger).
  // `block` means "local is empty but the server still has nodes and the
  // user did not ask for that" — surface as a soft conflict so the user can
  // refresh, without burning a real PUT to get a 400 back.
  const canvasState = useCanvasStore.getState();
  const decision: SaveDecision = args.forcedDecision ?? decideSaveAction({
    hydrated: args.hydratedRef.current,
    switching: args.switchingRef.current,
    nodeCount: canvasState.nodes.length,
    edgeCount: canvasState.edges.length,
    lastRemoteNodeCount: args.lastRemoteNodeCountRef.current,
    userEditsSinceHydrate: canvasState.userEditsSinceHydrate,
    lastMutationSource: canvasState.lastMutationSource,
    pendingClearIntent: canvasState.pendingClearIntent,
  });

  if (decision.kind === "skip") {
    return false;
  }
  if (decision.kind === "block") {
    args.pendingClientSaveIdRef.current = null;
    args.pendingClientSaveIdSignatureRef.current = null;
    args.snapshotConflict?.(true);
    args.setError(args.t("freezone.canvasSync.dangerousEmptyBlocked"));
    args.setStatus("conflict");
    return false;
  }

  // Identity for this save attempt. If the previous attempt failed with a
  // retryable code (503 canvas_lock_busy), the ref still holds the same id and
  // we reuse it so the backend can dedupe. If the content shape changed since
  // the last attempt, mint a fresh id instead.
  const contentSignature = `${canvasContentSignature(
    args.nodes as CanvasNode[],
    args.edges as CanvasEdge[],
  )}\u0000${JSON.stringify({
    viewport: args.viewport ?? null,
    metadata: args.metadata ?? null,
  })}`;
  if (
    args.pendingClientSaveIdRef.current == null ||
    args.pendingClientSaveIdSignatureRef.current !== contentSignature
  ) {
    args.pendingClientSaveIdRef.current = generateClientSaveId();
    args.pendingClientSaveIdSignatureRef.current = contentSignature;
  }
  const clientSaveId = args.pendingClientSaveIdRef.current;

  args.setStatus("saving");
  return await performSave(
    args,
    decision,
    clientSaveId,
    0,
    args.canvasGenerationRef.current,
  );
}

async function performSave(
  args: SaveArgs,
  decision: Extract<SaveDecision, { kind: "send" }>,
  clientSaveId: string,
  attempt: number,
  /**
   * The canvas generation this PUT was dispatched under. If the user switches
   * canvases while it is on the wire, the shared refs no longer describe the
   * canvas we saved, and publishing the response into them would corrupt the
   * new canvas's state.
   */
  dispatchGeneration: number,
  /** 已经为「外项目媒体引用」自愈过几轮。只允许一轮,见 handleSaveError。 */
  mediaScopeAttempt = 0,
  frozenSend?: () => Promise<FreezoneCanvasSaveResult>,
): Promise<boolean> {
  const payload = buildSavePayload({
    canvasId: args.canvasId,
    nodes: args.nodes,
    edges: args.edges,
    viewport: args.viewport,
    metadata: args.metadata,
    baseRevision: args.revisionRef.current,
    clientSaveId,
    decision,
    envelope: args.canvasEnvelopeRef.current,
  });

  // Pre-flight size check.
  //
  // Node/edge **counts** are hard caps: the backend's Pydantic validator
  // rejects them with 422, and the only realistic way to hit 50k+ nodes is
  // a runaway loop in client code — we want to stop autosave loudly when
  // that happens. So count violations block the PUT and surface as an
  // error overlay.
  //
  // The 5 MB **body** cap is advisory on the client. Real freezone
  // canvases routinely cross 5 MB once image preview data URLs and per-
  // node metadata pile up, and the backend middleware that would enforce
  // the limit is not deployed everywhere yet. Logging a console warning
  // gives operators a signal without blocking real edits; if the backend
  // actually rejects with 413 once it ships, `classifySaveError` already
  // routes that to a fatal-error overlay (see the `fatal` branch above).
  const countViolation = checkPayloadLimits(
    args.nodes.length,
    args.edges.length,
    null,
  );
  if (countViolation) {
    args.pendingClientSaveIdRef.current = null;
    args.pendingClientSaveIdSignatureRef.current = null;
    args.snapshotConflict?.(false);
    args.setError(describePayloadViolation(countViolation, args.t));
    args.setStatus("save-error");
    return false;
  }
  const bodySize = JSON.stringify(payload).length;
  if (bodySize > MAX_BODY_BYTES) {
    console.warn(
      `[freezone] canvas PUT body ~${Math.round(bodySize / 1024)} KB ` +
        `exceeds ${Math.round(MAX_BODY_BYTES / 1024)} KB advisory cap ` +
        "(canvas_id=" +
        args.canvasId +
        "); proceeding anyway, backend may reject with 413",
    );
  }

  let send = frozenSend;
  if (!send) {
    let incrementalPatch =
      !args.patchUnsupportedRef?.current &&
      typeof patchFreezoneCanvas === "function" &&
      args.lastRemoteNodesRef &&
      args.lastRemoteEdgesRef &&
      args.lastRemoteMetadataRef
        ? buildIncrementalPatch({
            baselineNodes: args.lastRemoteNodesRef.current,
            baselineEdges: args.lastRemoteEdgesRef.current,
            baselineMetadata: args.lastRemoteMetadataRef.current,
            currentNodes: args.nodes,
            currentEdges: args.edges,
            currentMetadata: args.metadata ?? null,
            viewport: args.viewport,
            baseRevision: args.revisionRef.current,
            clientSaveId,
            decision,
          })
        : null;
    // Freeze the wire bodies before the first attempt. An explicit retry
    // must replay the same method, baseline and idempotency token.
    incrementalPatch = incrementalPatch ? structuredClone(incrementalPatch) : null;
    const full = structuredClone(payload);
    send = async () => {
      if (incrementalPatch) {
        try {
          return await patchFreezoneCanvas(args.project, args.canvasId, incrementalPatch);
        } catch (patchErr) {
          const patchStatus = statusFromError(patchErr);
          if (patchStatus !== 405 && patchStatus !== 501) throw patchErr;
          if (args.canvasGenerationRef.current !== dispatchGeneration) throw patchErr;
          if (args.patchUnsupportedRef) args.patchUnsupportedRef.current = true;
          incrementalPatch = null;
        }
      }
      return await putFreezoneCanvas(args.project, args.canvasId, full);
    };
  }
  const replay = send;
  args.setRetrySubmission?.(() => performSave(args, decision, clientSaveId, 0, dispatchGeneration, mediaScopeAttempt, replay));

  try {
    const response = await replay();
    if (args.canvasGenerationRef.current !== dispatchGeneration) {
      // The user switched canvases while this PUT was on the wire. The save
      // itself succeeded server-side, but every ref the response would update
      // (revision, envelope, remote node count, draft signature) now belongs to
      // a different canvas — writing this canvas's revision into them would
      // make the new canvas's next save PUT a stale base_revision and 409.
      return true;
    }
    if (response?.saved !== true || !Number.isInteger(response.revision) ||
        (response.client_save_id != null && response.client_save_id !== clientSaveId) ||
        (args.revisionRef.current != null && response.revision < args.revisionRef.current)) {
      throw new Error(args.t("common.saveStatus.error"));
    }
    args.setRetrySubmission?.(null);
    consumeSaveResponse(args, response, decision);
    args.setStatus("ready");
    args.setError(null);
    return true;
  } catch (err) {
    if (args.canvasGenerationRef.current !== dispatchGeneration) {
      // Same reasoning: a failure that belongs to the canvas we left must not
      // flip the new canvas into a conflict/error state or hijack its retry.
      return false;
    }
    return await handleSaveError(
      args,
      err,
      decision,
      clientSaveId,
      attempt,
      dispatchGeneration,
      mediaScopeAttempt,
      replay,
    );
  }
}

function consumeSaveResponse(
  args: SaveArgs,
  response: FreezoneCanvasSaveResult,
  decision: Extract<SaveDecision, { kind: "send" }>,
): void {
  if (typeof response.revision === "number") {
    args.revisionRef.current = response.revision;
    args.publishRevision?.(response.revision);
    args.canvasEnvelopeRef.current = {
      ...args.canvasEnvelopeRef.current,
      revision: response.revision,
      ...(response.updated_at ? { updated_at: response.updated_at } : {}),
    };
  }
  // Record what the server now sees so the next dangerous-empty check has
  // an up-to-date baseline.
  args.lastRemoteNodeCountRef.current = args.nodes.length;
  if (args.lastRemoteNodesRef) args.lastRemoteNodesRef.current = args.nodes;
  if (args.lastRemoteEdgesRef) args.lastRemoteEdgesRef.current = args.edges;
  if (args.lastRemoteMetadataRef) args.lastRemoteMetadataRef.current = args.metadata ?? null;
  args.markDraftPersisted?.(
    canvasDraftSignature(
      args.nodes as CanvasNode[],
      args.edges as CanvasEdge[],
      args.metadata ?? null,
    ),
  );
  // Drop the pending idempotency token — next content change mints a new one.
  args.pendingClientSaveIdRef.current = null;
  args.pendingClientSaveIdSignatureRef.current = null;
  if (args.clearDraftAfterSave) {
    args.clearDraftAfterSave();
  } else {
    clearCanvasDraft(args.project, args.canvasId);
  }
  if (decision.saveSource === "manual_clear") {
    // One-shot intent has been honored by the server. Clear the flag so a
    // subsequent autosave with empty nodes does not auto-promote a second
    // time after the user immediately adds content back.
    useCanvasStore.getState().acknowledgePendingClear();
  }
  const backupStatus: CanvasBackupStatus | undefined = response.backup_status;
  // Always publish the latest server-reported backup_status so the UI can
  // surface or clear "备份中" / "备份失败" indicators in lock-step with the
  // wire response. Treat undefined as "no information" (legacy backend);
  // "synced" / "disabled" are silent in the UI.
  args.publishBackupStatus?.(backupStatus ?? null);
  if (backupStatus === "failed") {
    // Local save succeeded, but the async OSS backup failed. Surface a soft
    // warning without flipping into the hard error path — the user's edits
    // are durable on the server, just not yet replicated. The dedicated
    // backupStatus channel above also picks this up for the UI indicator.
    args.setError(args.t("freezone.canvasSync.backupFailed"));
  }
}

async function handleSaveError(
  args: SaveArgs,
  err: unknown,
  decision: Extract<SaveDecision, { kind: "send" }>,
  clientSaveId: string,
  attempt: number,
  dispatchGeneration: number,
  mediaScopeAttempt: number,
  replay: () => Promise<FreezoneCanvasSaveResult>,
): Promise<boolean> {
  const { status, body } = saveErrorStatusAndBody(err);
  const fallback = err instanceof Error ? err.message : String(err);
  const outcome: SaveResponseOutcome = classifySaveError(
    status,
    body,
    fallback,
    args.t,
  );

  // Local helpers — every "terminal" branch drops the pending idempotency
  // token so the next fresh content change mints a new one. Retry branches
  // (only 503 canvas_lock_busy today) keep the token alive.
  const dropPendingId = () => {
    args.pendingClientSaveIdRef.current = null;
    args.pendingClientSaveIdSignatureRef.current = null;
  };
  const reportSaveFailure = (message: string): false => {
    args.snapshotConflict?.(false);
    args.setError(message);
    args.setStatus("save-error");
    return false;
  };

  switch (outcome.kind) {
    case "conflict": {
      // Optimistic-lock conflict: stash the local edits to localStorage so
      // the user can recover them, then surface the overlay.
      dropPendingId();
      args.setRetrySubmission?.(null);
      const current = typeof body?.detail === "object" ? body.detail?.current_revision : undefined;
      args.snapshotConflict?.(true, typeof current === "number" && Number.isInteger(current) ? current : undefined);
      args.setError(outcome.message);
      args.setStatus("conflict");
      return false;
    }
    case "dangerous_empty": {
      // Backend rejected an empty overwrite. Treat as soft conflict so the
      // user refreshes; never auto-retry with an empty payload.
      dropPendingId();
      args.setRetrySubmission?.(null);
      args.snapshotConflict?.(true);
      args.setError(outcome.message);
      args.setStatus("conflict");
      return false;
    }
    case "retry": {
      // 503 canvas_lock_busy: another writer is mid-save. Keep the same
      // client_save_id so the backend's idempotency record dedupes.
      if (attempt < LOCK_BUSY_MAX_RETRIES) {
        await new Promise((resolve) =>
          setTimeout(resolve, outcome.afterMs),
        );
        if (args.canvasGenerationRef.current !== dispatchGeneration) {
          // Switched canvases during the backoff; the retry would PUT the new
          // canvas's content under the old canvas's id.
          return false;
        }
        return await performSave(
          args,
          decision,
          clientSaveId,
          attempt + 1,
          dispatchGeneration,
          mediaScopeAttempt,
          replay,
        );
      }
      // Retry budget exhausted — surface as a generic error so the user
      // knows the save did not stick.
      return reportSaveFailure(args.t("freezone.canvasSync.lockBusy"));
    }
    case "ok_with_warning": {
      // 503 canvas_backup_pending: backend persisted locally; OSS backup
      // is in flight. Treat as success; the backupStatus side-channel
      // exposes the "pending" state to the UI.
      return reportSaveFailure(args.t("common.saveStatus.error"));
    }
    case "media_scope": {
      // 后端拦下了本次新引入的外项目媒体引用(静态资源按 URL 里的项目 id 独立鉴权,
      // 存下去就是给其他成员一片 403)。可以自愈:把素材拷进本项目、改掉引用再重试。
      // 只自愈一轮——第二次还被拒说明拷贝或改写没生效,再转一圈就是死循环。
      if (mediaScopeAttempt > 0) {
        dropPendingId();
        return reportSaveFailure(args.t("freezone.canvasSync.mediaScopeMismatch"));
      }
      const repair = await repairForeignMediaRefs({
        refs: outcome.refs,
        targetProject: args.project,
        getLiveNodeData: (id) =>
          (useCanvasStore.getState().nodes.find((node) => node.id === id)?.data ??
            null) as never,
        updateNodeData: (id, patch) => {
          // 这是修复既有数据,不是用户操作:不进撤销栈。
          useCanvasStore
            .getState()
            .updateNodeData(id, patch, { recordHistory: false });
        },
      });
      if (args.canvasGenerationRef.current !== dispatchGeneration) {
        return false;
      }
      if (repair.retryable) {
        // 拷贝这一趟没走通(网络/5xx),不是"这些素材拷不了"。一个字段都没被改，
        // 原 URL 原样留着,报个错让用户重试就行——置空是不可逆的,不能拿它换一次抖动。
        dropPendingId();
        args.setError(args.t("freezone.canvasSync.mediaScopeRetryable"));
        args.setStatus("error");
        return false;
      }
      const repairedNodes = applyForeignMediaRepairToNodes(
        args.nodes as Array<{ id: string; data?: unknown }>,
        outcome.refs,
        repair,
      );
      if (repairedNodes === (args.nodes as unknown)) {
        // 一处都没改到(节点已删 / 字段被用户换过 / 路径对不上):重试也一样会被拒。
        dropPendingId();
        return reportSaveFailure(args.t("freezone.canvasSync.mediaScopeMismatch"));
      }
      // 载荷变了就必须换 client_save_id:沿用旧的会撞上后端的幂等记录,回 409。
      const retryClientSaveId = generateClientSaveId();
      args.pendingClientSaveIdRef.current = retryClientSaveId;
      args.pendingClientSaveIdSignatureRef.current = null;
      return await performSave(
        { ...args, nodes: repairedNodes },
        decision,
        retryClientSaveId,
        attempt,
        dispatchGeneration,
        mediaScopeAttempt + 1,
      );
    }
    case "fatal": {
      // 422 / 413 (payload too large), 500 (canvas_needs_migration /
      // canvas_backup_failed): the data on the server may be inconsistent.
      // Stop autosaving and surface a visible error so the user can take
      // action (delete nodes, contact admin, etc.).
      return reportSaveFailure(outcome.message);
    }
    case "ok": {
      dropPendingId();
      clearCanvasDraft(args.project, args.canvasId);
      args.publishBackupStatus?.(outcome.backupStatus ?? null);
      args.setError(null);
      args.setStatus("ready");
      return true;
    }
    case "error":
    default: {
      return reportSaveFailure(outcome.message);
    }
  }
}

function canvasEnvelopeFromRemote(
  remote: FreezoneCanvasPayload,
): Partial<FreezoneCanvasPayload> {
  return {
    schema_version: remote.schema_version,
    canvas_id: remote.canvas_id,
    project_id: remote.project_id,
    canvas_scope: remote.canvas_scope,
    owner_principal_type: remote.owner_principal_type,
    owner_principal_id: remote.owner_principal_id,
    access_model: remote.access_model,
    min_project_role: remote.min_project_role,
    episode: remote.episode,
    beat: remote.beat,
    asset_target: remote.asset_target,
    revision: remote.revision,
    created_by: remote.created_by,
    updated_by: remote.updated_by,
    created_at: remote.created_at,
    updated_at: remote.updated_at,
  };
}

function numberOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function presetRequestFromMetadata(
  preset: unknown,
): Omit<FreezonePresetCanvasRequest, "canvas_id" | "overwrite_existing"> | null {
  if (!preset || typeof preset !== "object") return null;
  const data = preset as Record<string, unknown>;
  const scope = typeof data.scope === "string" ? data.scope : "";
  if (scope !== "episode" && scope !== "beat" && scope !== "asset") return null;
  return {
    scope,
    episode: numberOrNull(data.episode),
    beat: numberOrNull(data.beat),
    primary_slot:
      typeof data.primary_slot === "string" ? data.primary_slot : "render",
    asset_kind: stringOrNull(data.asset_kind),
    character: stringOrNull(data.character),
    identity_id: stringOrNull(data.identity_id),
    asset_id: stringOrNull(data.asset_id),
  };
}
