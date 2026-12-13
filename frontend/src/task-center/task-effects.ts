// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import type { QueryClient, QueryKey } from "@tanstack/react-query";

const seenByQueryClient = new WeakMap<QueryClient, Set<string>>();

export function runTaskEffectOnce(
  client: QueryClient,
  project: string,
  taskId: string | undefined,
  effect: readonly unknown[],
  run: () => void,
): void {
  if (!taskId) {
    run();
    return;
  }
  const key = JSON.stringify([project, taskId, effect]);
  let seen = seenByQueryClient.get(client);
  if (!seen) seenByQueryClient.set(client, seen = new Set());
  if (seen.has(key)) return;
  seen.add(key);
  if (seen.size > 8_000) {
    const oldest = seen.values().next().value;
    if (oldest) seen.delete(oldest);
  }
  run();
}

export function invalidateTaskResult(
  client: QueryClient,
  project: string,
  taskId: string | undefined,
  queryKey: QueryKey,
): void {
  runTaskEffectOnce(client, project, taskId, ["invalidate", queryKey], () => {
    void client.invalidateQueries({ queryKey });
  });
}
