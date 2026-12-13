// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { api } from "@/lib/api";
import { supportsApiContractV2 } from "@/lib/runtime-config";
import { taskVersion } from "./task-feed";
import type { TaskState } from "./types";

export class TaskAccessError extends Error {
  constructor(public readonly status: number) {
    super(`Task access denied (${status})`);
  }
}

export async function readTaskState(path: string, filters: URLSearchParams, signal?: AbortSignal, versioned = false) {
  const searchParams = new URLSearchParams(filters);
  if (versioned) searchParams.set("contract", "2");
  const response = await api.get(path, { signal, searchParams, cache: "no-store", retry: 0, throwHttpErrors: false });
  if (response.status === 401 || response.status === 403) throw new TaskAccessError(response.status);
  if (!response.ok) throw new Error(`Task read failed (${response.status})`);
  const body = await response.json() as { ok: boolean; data?: TaskState | null; reason?: string; snapshot_version?: string | number };
  if (body?.ok !== true || body.data === undefined) throw new Error("Invalid task response");
  return body;
}

export async function readProjectTaskSnapshot(project: string, signal?: AbortSignal) {
  const versioned = supportsApiContractV2("tasks");
  const response = await api.get(`api/v1/projects/${encodeURIComponent(project)}/tasks`, {
    signal,
    cache: "no-store",
    retry: 0,
    throwHttpErrors: false,
    ...(versioned ? { searchParams: { contract: 2 } } : {}),
  });
  if (response.status === 401 || response.status === 403) throw new TaskAccessError(response.status);
  if (!response.ok) throw new Error(`Task snapshot failed (${response.status})`);
  const json = await response.json() as { ok: boolean; data: TaskState[]; snapshot_version?: string | number };
  if (json?.ok !== true || !Array.isArray(json.data) ||
      (versioned && (taskVersion(json.snapshot_version) === null || json.data.some((task) =>
        !task?.task_key || !task.task_id || task.project_id !== project || taskVersion(task.version) === null)))) {
    throw new Error("Invalid task snapshot");
  }
  return { ok: true as const, data: json.data, snapshot_version: json.snapshot_version };
}

type TaskList = Awaited<ReturnType<typeof readProjectTaskSnapshot>>;
const projectReaders = new Map<string, () => Promise<TaskList>>();

export function registerProjectTaskReader(project: string, refresh: () => Promise<TaskList>) {
  projectReaders.set(project, refresh);
  return () => {
    if (projectReaders.get(project) === refresh) projectReaders.delete(project);
  };
}

export function refreshManagedProjectTasks(project: string): Promise<TaskList> | undefined {
  return projectReaders.get(project)?.();
}

export function hasManagedProjectTaskReader(project: string): boolean {
  return projectReaders.has(project);
}
