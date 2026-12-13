// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { ConflictSnapshot } from "./useCanvasSync";

export function downloadCanvasSnapshot(snapshot: ConflictSnapshot): void {
  const blob = new Blob([JSON.stringify(snapshot, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  const stamp = (snapshot.timestamp || new Date().toISOString()).replace(/[:.]/g, "-");
  anchor.download = `freezone-${snapshot.canvas_id}-backup-${stamp}.json`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 2_000);
}

export function CanvasSaveRecovery({
  conflict,
  busy,
  persisted,
  error,
  onRetrySave,
  onDiscardAndReload,
  onSaveCopy,
  readConflictSnapshot,
  readLegacySnapshot,
}: {
  conflict: boolean;
  busy: boolean;
  persisted: boolean;
  error: string | null;
  onRetrySave: () => Promise<boolean>;
  onDiscardAndReload: () => Promise<void>;
  onSaveCopy: () => Promise<void>;
  readConflictSnapshot: () => ConflictSnapshot | null;
  readLegacySnapshot: () => Promise<ConflictSnapshot | null>;
}) {
  const { t } = useTranslation();
  const [confirmation, setConfirmation] = useState(false);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const [editing, setEditing] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const snapshot = readConflictSnapshot();

  const handleDownload = (snapshotToDownload: ConflictSnapshot | null) => {
    if (!snapshotToDownload) {
      setCopyError(t("freezone.canvases.noConflictSnapshot"));
      return;
    }
    setCopyError(null);
    downloadCanvasSnapshot(snapshotToDownload);
  };

  return (
    <div className={editing ? "absolute bottom-4 left-4 z-50" : "absolute inset-0 z-50 bg-bg-dark/60 flex items-center justify-center"}>
      <div role="alert" className="px-4 py-3 rounded-lg bg-surface border border-amber-400/50 text-sm text-amber-100 max-w-md flex flex-col gap-3">
        <div className="font-medium">{conflict ? t("freezone.shell.conflict.title") : t("freezone.shell.conflict.saveFailedTitle")}</div>
        <div className="text-text-muted">
          {error ?? t("freezone.shell.conflict.detail")}
        </div>
        {persisted && !editing && (
          <div className="text-[11px] text-text-muted/80">
            {t("freezone.shell.conflict.snapshotHint")}
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            disabled={busy || !snapshot}
            onClick={() => {
              setCopyError(null);
              onSaveCopy()
                .catch((err) => {
                  setCopyError(err instanceof Error ? err.message : String(err));
                });
            }}
            className="px-3 py-1 rounded-md border border-cyan-300/45 bg-cyan-400/18 text-cyan-50 shadow-[0_0_18px_rgba(34,211,238,0.12)] transition-colors hover:border-cyan-200/70 hover:bg-cyan-400/28 disabled:border-white/10 disabled:bg-white/[0.04] disabled:text-white/30 disabled:shadow-none"
            title={snapshot ? undefined : t("freezone.canvases.noConflictSnapshot")}
          >
            {t("freezone.shell.conflict.saveCopy")}
          </button>
          {snapshot && (
            <button
              type="button"
              onClick={() => handleDownload(readConflictSnapshot())}
              className="px-3 py-1 rounded-md border border-[var(--ui-border-soft)] text-text hover:bg-bg-dark/50 transition-colors"
              title={t("freezone.shell.conflict.downloadTitle", { nodes: snapshot.nodes.length, edges: snapshot.edges.length })}
            >
              {t("freezone.shell.conflict.download")}
            </button>
          )}
          {conflict ? (
            <Button type="button" variant="outline" disabled={busy} onClick={() => setConfirmation(true)}>
              {t("freezone.shell.conflict.discardAndReload")}
            </Button>
          ) : (
            <>
              <Button type="button" variant="outline" disabled={busy} onClick={() => void onRetrySave()}>
                {t("freezone.shell.conflict.retrySave")}
              </Button>
              {!editing && <Button type="button" variant="ghost" onClick={() => setEditing(true)}>
                {t("freezone.shell.conflict.keepEditing")}
              </Button>}
            </>
          )}
          {!editing && <Button type="button" variant="ghost" onClick={() => void readLegacySnapshot().then(handleDownload)}>
            {t("freezone.shell.conflict.exportLegacy")}
          </Button>}
        </div>
        {copyError && (
          <div className="text-[11px] text-red-300">
            {copyError}
          </div>
        )}
      </div>
      <AlertDialog open={confirmation} onOpenChange={setConfirmation}>
        <AlertDialogContent initialFocus={cancelRef}>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("freezone.shell.conflict.discardAndReload")}</AlertDialogTitle>
            <AlertDialogDescription>{t("freezone.shell.conflict.confirmDiscard")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel ref={cancelRef}>{t("common.cancel")}</AlertDialogCancel>
            <AlertDialogAction disabled={busy} onClick={() => void onDiscardAndReload()}>
              {t("freezone.shell.conflict.discardAndReload")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

