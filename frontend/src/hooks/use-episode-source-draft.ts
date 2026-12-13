// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useLayoutEffect, useRef, useState } from "react";

export function normalizeEpisodeSource(value: string): string {
  return value.replace(/\r\n?/g, "\n");
}

/** Mount one instance per project and episode. */
export function useEpisodeSourceDraft(
  source: string | undefined,
  raw: string,
  persist: (value: string) => Promise<void>,
) {
  const remote = normalizeEpisodeSource(source ?? "").trim();
  const fallback = normalizeEpisodeSource(raw).trim();
  const [value, setValue] = useState(remote || fallback);
  const [saving, setSaving] = useState(false);
  const draft = useRef(value);
  const baseline = useRef(value);
  const confirmed = useRef(remote);
  const waitingForEcho = useRef<string | null>(null);
  const inFlight = useRef<Promise<string> | null>(null);
  const dirty = () => draft.current.trim() !== baseline.current;

  const edit = (next: string) => {
    draft.current = normalizeEpisodeSource(next);
    setValue(draft.current);
  };

  useLayoutEffect(() => {
    if (source === undefined) return;
    if (waitingForEcho.current !== null) {
      if (remote === waitingForEcho.current) waitingForEcho.current = null;
      return;
    }
    if (dirty() || inFlight.current) return;
    const next = remote || (confirmed.current === remote ? baseline.current : fallback);
    // On an initial fetch with no source, display the imported text.
    const hydrated = next || (baseline.current === "" && !confirmed.current ? fallback : "");
    confirmed.current = remote;
    baseline.current = hydrated;
    edit(hydrated);
  }, [source, remote, fallback]);

  const save = (requirePersisted = false): Promise<string> => {
    if (inFlight.current) return inFlight.current;
    if (!dirty() && (!requirePersisted || draft.current.trim() === confirmed.current)) {
      return Promise.resolve(draft.current.trim());
    }
    setSaving(true);
    const request = Promise.resolve().then(async () => {
      do {
        const next = draft.current.trim();
        waitingForEcho.current = next;
        try {
          await persist(next);
        } catch (error) {
          waitingForEcho.current = null;
          throw error;
        }
        confirmed.current = next;
        baseline.current = next;
      } while (dirty());
      return confirmed.current;
    }).finally(() => {
      inFlight.current = null;
      setSaving(false);
    });
    inFlight.current = request;
    return request;
  };

  return {
    value,
    edit,
    save,
    saving,
    hasPendingChanges: () => dirty() || inFlight.current !== null,
    discard: () => edit(baseline.current),
  };
}
