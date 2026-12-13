// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  deployedVersionDiffers,
  isValidBuildId,
} from "@/lib/version-update-watch";
import {
  dismissUpdateAvailable,
  markUpdateAvailable,
  resetUpdateAvailableForTests,
  useUpdateAvailable,
} from "@/lib/app-update-available";
import {
  BUILD_ID_PLACEHOLDER,
  computeDistBuildId,
  isDeliverableDistFile,
  stampDistBuildId,
} from "@/lib/deterministic-build-id";

describe("deployedVersionDiffers & isValidBuildId", () => {
  it("is false when the deployed version matches the running one", () => {
    expect(deployedVersionDiffers("260630-abc123", "260630-abc123")).toBe(false);
  });

  it("is true when the deployed version differs from the running one", () => {
    expect(deployedVersionDiffers("260701-def456", "260630-abc123")).toBe(true);
  });

  it("is false when the manifest could not be read (null) or contains an unstamped placeholder", () => {
    expect(deployedVersionDiffers(null, "260630-abc123")).toBe(false);
    expect(isValidBuildId(BUILD_ID_PLACEHOLDER)).toBe(false);
    expect(deployedVersionDiffers(BUILD_ID_PLACEHOLDER, "260630-abc123")).toBe(false);
    expect(deployedVersionDiffers("260701-def456", BUILD_ID_PLACEHOLDER)).toBe(false);
  });
});

describe("FE-14 / OPS-16 deterministic content-hash buildId", () => {
  const tempDirs: string[] = [];

  function makeDistFixture(files: Record<string, string>): string {
    const dir = mkdtempSync(path.join(tmpdir(), "reelforge-buildid-"));
    tempDirs.push(dir);
    for (const [relPath, content] of Object.entries(files)) {
      const fullPath = path.join(dir, ...relPath.split("/"));
      mkdirSync(path.dirname(fullPath), { recursive: true });
      writeFileSync(fullPath, content, "utf8");
    }
    return dir;
  }

  afterEach(() => {
    while (tempDirs.length > 0) {
      const dir = tempDirs.pop()!;
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("produces identical 64-char SHA-256 buildIds for identical clean dists and ignores version.json / manifests / temp files", () => {
    const baseFiles = {
      "index.html": "<html><script src='/assets/index.js'></script></html>",
      "assets/index.js": `const BUILD_ID="${BUILD_ID_PLACEHOLDER}";const loc="/locales/{{lng}}/translation.json?v=${BUILD_ID_PLACEHOLDER}";`,
      "locales/zh/translation.json": '{"common":{"ok":"确定"}}',
    };
    const dist1 = makeDistFixture(baseFiles);
    const dist2 = makeDistFixture({
      ...baseFiles,
      // Self-referential / excluded files must not affect buildId
      "version.json": '{"version":"v0","buildId":"stale"}',
      "desktop/manifest.json": '{"version":"1.0.0"}',
      ".vite/manifest.json": '{"index.html":{}}',
      "assets/index.js.map": "sourcemap",
      ".tmp-noise.tmp": "tmp",
    });

    expect(isDeliverableDistFile("version.json")).toBe(false);
    expect(isDeliverableDistFile("desktop/manifest.json")).toBe(false);
    expect(isDeliverableDistFile(".vite/manifest.json")).toBe(false);
    expect(isDeliverableDistFile("assets/index.js")).toBe(true);
    expect(isDeliverableDistFile("locales/zh/translation.json")).toBe(true);

    const id1 = computeDistBuildId(dist1);
    const id2 = computeDistBuildId(dist2);
    expect(id1).toMatch(/^[0-9a-f]{64}$/);
    expect(id1).toBe(id2);
  });

  it("produces a different buildId whenever any deliverable asset, config, or locale changes, and stamps bundle + version.json identically", () => {
    const distA = makeDistFixture({
      "index.html": "<html><script src='/assets/app.js'></script></html>",
      "assets/app.js": `export const BUILD_ID="${BUILD_ID_PLACEHOLDER}";export const p="/locales/{{lng}}/translation.json?v="+encodeURIComponent("${BUILD_ID_PLACEHOLDER}");`,
      "locales/zh/translation.json": '{"hello":"你好"}',
    });
    const distB = makeDistFixture({
      "index.html": "<html><script src='/assets/app.js'></script></html>",
      "assets/app.js": `export const BUILD_ID="${BUILD_ID_PLACEHOLDER}";export const p="/locales/{{lng}}/translation.json?v="+encodeURIComponent("${BUILD_ID_PLACEHOLDER}");`,
      "locales/zh/translation.json": '{"hello":"你好，世界"}',
    });

    const buildIdA = stampDistBuildId(distA, "v1.3.2");
    const buildIdB = stampDistBuildId(distB, "v1.3.2");

    expect(buildIdA).toMatch(/^[0-9a-f]{64}$/);
    expect(buildIdB).toMatch(/^[0-9a-f]{64}$/);
    expect(buildIdA).not.toBe(buildIdB);

    const stampedJs = readFileSync(path.join(distA, "assets", "app.js"), "utf8");
    expect(stampedJs).not.toContain(BUILD_ID_PLACEHOLDER);
    expect(stampedJs).toContain(`BUILD_ID="${buildIdA}"`);
    expect(stampedJs).toContain(`encodeURIComponent("${buildIdA}")`);

    const versionJson = JSON.parse(
      readFileSync(path.join(distA, "version.json"), "utf8"),
    ) as { version: string; buildId: string };
    expect(versionJson).toEqual({ version: "v1.3.2", buildId: buildIdA });
    expect(deployedVersionDiffers(buildIdB, buildIdA)).toBe(true);
    expect(deployedVersionDiffers(buildIdA, buildIdA)).toBe(false);
  });
});

describe("app-update-available store", () => {
  afterEach(() => {
    resetUpdateAvailableForTests();
  });

  it("flips to available and back to hidden on dismiss", () => {
    const { result } = renderHook(() => useUpdateAvailable());
    expect(result.current).toBe(false);

    act(() => markUpdateAvailable());
    expect(result.current).toBe(true);

    act(() => dismissUpdateAvailable());
    expect(result.current).toBe(false);
  });

  it("is idempotent: a second markUpdateAvailable after dismiss stays hidden", () => {
    const { result } = renderHook(() => useUpdateAvailable());
    act(() => markUpdateAvailable());
    act(() => dismissUpdateAvailable());
    act(() => markUpdateAvailable());
    // Once dismissed for this session we never re-nag.
    expect(result.current).toBe(false);
  });

  it("ignores dismiss before an update is available", () => {
    const { result } = renderHook(() => useUpdateAvailable());
    act(() => dismissUpdateAvailable());
    expect(result.current).toBe(false);
  });
});
