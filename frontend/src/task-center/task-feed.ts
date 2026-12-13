// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import type { TaskState, TaskStatus } from "./types";

type TaskObservation = {
  task_id?: string;
  status: TaskStatus;
  version?: string | number;
  created_at?: string;
  updated_at?: string;
};

export function taskVersion(value: unknown): bigint | null {
  if (typeof value === "string" && /^\d+$/.test(value)) return BigInt(value);
  if (typeof value === "number" && Number.isSafeInteger(value) && value >= 0) return BigInt(value);
  return null;
}

export function isTerminalStatus(status: TaskStatus): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export function acceptsTaskUpdate(previous: TaskObservation | undefined, next: TaskObservation): boolean {
  if (!previous) return true;
  const sameRun = !previous.task_id || !next.task_id || previous.task_id === next.task_id;
  if (sameRun && isTerminalStatus(previous.status) && !isTerminalStatus(next.status)) return false;
  const oldVersion = taskVersion(previous.version);
  const nextVersion = taskVersion(next.version);
  if (oldVersion !== null) return nextVersion !== null && nextVersion > oldVersion;
  if (nextVersion !== null) return true;
  const createdDelta = Date.parse(next.created_at ?? "") - Date.parse(previous.created_at ?? "");
  if (!sameRun && createdDelta) return createdDelta > 0;
  const updatedDelta = Date.parse(next.updated_at ?? "") - Date.parse(previous.updated_at ?? "");
  return !(updatedDelta < 0);
}

export interface TaskDeletion {
  task_key: string;
  task_id?: string;
  project_id?: string;
  version?: string | number;
  reason?: "cleared" | "expired";
}

export interface TaskSnapshot {
  tasks: TaskState[];
  snapshot_version?: string | number;
}

export class TaskFeed {
  readonly rows = new Map<string, TaskState>();
  private sequence = 0;
  private snapshotWatermark: bigint | null = null;
  private recentChanges = new Map<string, number>();
  private deletedRuns = new Map<string, bigint>();

  constructor(private project: string, private versioned: boolean) {}

  beginSnapshot(): number {
    return this.sequence;
  }

  reset(): void {
    this.rows.clear();
    this.recentChanges.clear();
    this.deletedRuns.clear();
    this.snapshotWatermark = null;
  }

  accept(task: TaskState, watermark?: bigint) {
    if (!task?.task_key || (task.project_id && task.project_id !== this.project)) return;
    const version = taskVersion(task.version);
    if (this.versioned && (!task.project_id || !task.task_id || version === null)) return;
    const previous = this.rows.get(task.task_key);
    if (version !== null) {
      const deleted = this.deletedRuns.get(JSON.stringify([task.task_key, task.task_id]));
      if ((deleted !== undefined && version <= deleted) ||
          (watermark !== undefined && version > watermark) ||
          (this.snapshotWatermark !== null && version <= this.snapshotWatermark &&
            (watermark === undefined || !previous))) return;
    }
    if (!acceptsTaskUpdate(previous, task)) return;
    this.rows.set(task.task_key, task);
    this.recentChanges.set(task.task_key, ++this.sequence);
    return { task, previous: previous ?? null };
  }

  delete(event: TaskDeletion): boolean {
    const { task_key: key, task_id: id } = event;
    if (!key || (event.project_id && event.project_id !== this.project)) return false;
    const version = taskVersion(event.version);
    if (!id || version === null || (this.snapshotWatermark !== null && version <= this.snapshotWatermark)) return false;
    const run = JSON.stringify([key, id]);
    const previousDelete = this.deletedRuns.get(run);
    if (previousDelete !== undefined && previousDelete >= version) return false;
    this.deletedRuns.set(run, version);
    const current = this.rows.get(key);
    if (!current || current.task_id !== id || (taskVersion(current.version) ?? 0n) >= version) return false;
    this.recentChanges.set(key, ++this.sequence);
    return this.rows.delete(key);
  }

  reconcile(snapshot: TaskSnapshot, requestedAt: number) {
    const watermark = taskVersion(snapshot.snapshot_version);
    if ((this.versioned && watermark === null) ||
        (watermark !== null && this.snapshotWatermark !== null && watermark < this.snapshotWatermark)) return null;
    const updates: Array<NonNullable<ReturnType<TaskFeed["accept"]>>> = [];
    const removed: string[] = [];
    const included = new Set<string>();
    for (const row of snapshot.tasks) {
      if (!row?.task_key || (row.project_id && row.project_id !== this.project)) continue;
      included.add(row.task_key);
      if (watermark === null && (this.recentChanges.get(row.task_key) ?? 0) > requestedAt) continue;
      const change = this.accept(row, watermark ?? undefined);
      if (change) updates.push(change);
    }
    for (const [key, row] of this.rows) {
      if (included.has(key)) continue;
      const afterSnapshot = watermark !== null
        ? (taskVersion(row.version) ?? 0n) > watermark
        : (this.recentChanges.get(key) ?? 0) > requestedAt;
      if (!afterSnapshot) {
        this.rows.delete(key);
        this.recentChanges.delete(key);
        removed.push(key);
      }
    }
    if (watermark !== null) {
      this.snapshotWatermark = watermark;
      for (const [run, version] of this.deletedRuns) {
        if (version <= watermark) this.deletedRuns.delete(run);
      }
    }
    return { updates, removed };
  }
}
