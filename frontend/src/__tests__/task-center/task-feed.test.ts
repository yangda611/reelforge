// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { describe, expect, it } from "vitest";
import { sampleTask } from "@/__mocks__/msw/handlers/tasks";
import { TaskFeed } from "@/task-center/task-feed";

const row = (version: string, taskId: string, status: "running" | "completed" = "running", taskKey = "slot") =>
  sampleTask({ version, task_id: taskId, task_key: taskKey, project_id: "p", status });

describe("TaskFeed", () => {
  it("orders decimal versions numerically, preserves a terminal run and rejects wrong project data", () => {
    const feed = new TaskFeed("p", true);
    expect(feed.accept(row("9", "A"))).toBeDefined();
    expect(feed.accept(row("10", "A", "completed"))).toBeDefined();
    expect(feed.accept(row("10", "A", "completed"))).toBeUndefined();
    expect(feed.accept(row("11", "A"))).toBeUndefined();
    expect(feed.accept({ ...row("13", "wrong"), project_id: "q" })).toBeUndefined();
    expect(feed.accept(row("12", "B"))).toBeDefined();
    expect(feed.accept(row("11", "A", "completed"))).toBeUndefined();
    expect(feed.delete({ task_key: "slot", task_id: "A", version: "11" })).toBe(false);
    expect(feed.rows.get("slot")?.task_id).toBe("B");
  });

  it("merges a GET that races live events and fences delayed observations of deleted slots", () => {
    const feed = new TaskFeed("p", true);
    const started = feed.beginSnapshot();
    feed.accept(row("9007199254740994", "New"));
    feed.accept(row("9007199254740992", "Old", "running", "disappeared"));
    const result = feed.reconcile({ snapshot_version: "9007199254740993", tasks: [] }, started);
    expect(result?.removed).toEqual(["disappeared"]);
    expect(feed.rows.get("slot")?.task_id).toBe("New");
    expect(feed.accept(row("9007199254740992", "Old", "completed", "disappeared"))).toBeUndefined();
    expect(feed.delete({ task_key: "slot", task_id: "New", version: "9007199254740995" })).toBe(true);
    expect(feed.accept(row("9007199254740994", "New"))).toBeUndefined();
  });

  it("retains a legacy SSE row first seen while a GET was in flight", () => {
    const feed = new TaskFeed("p", false);
    const started = feed.beginSnapshot();
    feed.accept({ ...row("0", "New"), version: undefined });
    feed.reconcile({ tasks: [] }, started);
    expect(feed.rows.get("slot")?.task_id).toBe("New");
  });
});
