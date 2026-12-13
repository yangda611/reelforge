// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { CANVAS_NODE_TYPES } from "@/features/canvas/domain/canvasNodes";
import i18next from "i18next";
import { useCanvasStore } from "@/stores/canvasStore";

/**
 * 空画布「从模板开始」（P1-6）与新内容自动适配（P2-6）的共享逻辑。
 *
 * 模板摆的是「剧本 → 脚本生成器」节点组：一个剧本节点 + 一个脚本生成器
 * （storyboardGen），连上线、包进组，落在当前视口中央，用户点进来就能
 * 直接写剧本、点生成分镜。空白画布不摆任何东西。
 */
export type CanvasTemplateKind = "novel" | "original" | "blank";

const TEMPLATE_SEED_KEYS: Record<
  Exclude<CanvasTemplateKind, "blank">,
  { displayNameKey: string; promptKey: string }
> = {
  novel: {
    displayNameKey: "canvas.templatePicker.novelNodeName",
    promptKey: "canvas.templatePicker.novelPrompt",
  },
  original: {
    displayNameKey: "canvas.templatePicker.originalNodeName",
    promptKey: "canvas.templatePicker.originalPrompt",
  },
};

export function templatePickerDismissedKey(
  canvasId: string | null | undefined,
): string {
  return `reelforge:template-picker-dismissed:${canvasId ?? "default"}`;
}

export function readTemplatePickerDismissed(
  canvasId: string | null | undefined,
): boolean {
  if (typeof window === "undefined") return false;
  try {
    return (
      window.localStorage.getItem(templatePickerDismissedKey(canvasId)) === "1"
    );
  } catch {
    return false;
  }
}

export function markTemplatePickerDismissed(
  canvasId: string | null | undefined,
): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(templatePickerDismissedKey(canvasId), "1");
  } catch {
    // ignore
  }
}

/** 在视口中央摆好模板节点组，返回新节点 id（空白模板返回空数组）。 */
export function applyCanvasTemplate(
  kind: CanvasTemplateKind,
  center: { x: number; y: number },
): string[] {
  if (kind === "blank") return [];
  const state = useCanvasStore.getState();
  const seed = TEMPLATE_SEED_KEYS[kind];
  const scriptId = state.addNode(
    CANVAS_NODE_TYPES.script,
    { x: center.x - 500, y: center.y - 150 },
    {
      displayName: i18next.t(seed.displayNameKey),
      prompt: i18next.t(seed.promptKey),
    },
  );
  const genId = state.addNode(
    CANVAS_NODE_TYPES.storyboardGen,
    { x: center.x + 40, y: center.y - 150 },
    { displayName: i18next.t("canvas.templatePicker.storyboardGenNodeName") },
  );
  state.addEdge(scriptId, genId);
  state.autoGroupSpawn(scriptId, [genId], {
    label: i18next.t("canvas.templatePicker.groupLabel"),
  });
  return [scriptId, genId];
}

/** 新节点/组落点后请画布适配（P2-6）：Canvas 监听此事件做实际 fit。 */
export const FIT_NEW_NODES_EVENT = "reelforge:fit-new-nodes";

export function requestFitToNewNodes(nodeIds: string[]): void {
  if (typeof window === "undefined" || nodeIds.length === 0) return;
  window.dispatchEvent(
    new CustomEvent(FIT_NEW_NODES_EVENT, { detail: { nodeIds } }),
  );
}
