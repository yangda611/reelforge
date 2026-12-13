// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";

export const BUILD_ID_SPEC_VERSION = "reelforge-build-id-v1";
export const BUILD_ID_PLACEHOLDER =
  "__REELFORGE_DETERMINISTIC_BUILD_ID_PLACEHOLDER_V1__";

const EXCLUDED_EXACT_DIST_PATHS = new Set([
  "version.json",
  "manifest.json",
  "desktop/manifest.json",
]);

const STAMPABLE_TEXT_EXTENSIONS = new Set([
  ".js",
  ".mjs",
  ".cjs",
  ".html",
  ".css",
]);

export function isDeliverableDistFile(relPosixPath: string): boolean {
  const normalized = relPosixPath.replace(/^\/+/, "");
  if (!normalized) return false;
  if (EXCLUDED_EXACT_DIST_PATHS.has(normalized)) return false;
  if (normalized.startsWith(".vite/")) return false;
  const baseName = path.posix.basename(normalized);
  if (
    baseName === ".DS_Store" ||
    baseName === "Thumbs.db" ||
    baseName.startsWith(".tmp-") ||
    baseName.endsWith(".tmp") ||
    baseName.endsWith(".part") ||
    baseName.endsWith(".swp") ||
    baseName.endsWith(".bak") ||
    baseName.endsWith(".map") ||
    baseName.endsWith(".manifest.json")
  ) {
    return false;
  }
  return true;
}

function collectFilesRecursively(
  rootDir: string,
  currentDir = rootDir,
): string[] {
  const results: string[] = [];
  const entries = readdirSync(currentDir, { withFileTypes: true });
  for (const entry of entries) {
    const absPath = path.join(currentDir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectFilesRecursively(rootDir, absPath));
    } else if (entry.isFile()) {
      const relPosix = path.relative(rootDir, absPath).split(path.sep).join("/");
      results.push(relPosix);
    }
  }
  return results;
}

function compareLexicographically(a: string, b: string): number {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

/**
 * Compute deterministic content-hash buildId over deliverable files in `distDir`:
 * `SHA-256(versioned-spec + sorted (relative-posix-path, SHA-256(file-bytes)))`.
 * Excludes self-referential manifests (`version.json`, `manifest.json`,
 * `desktop/manifest.json`) and temporary/map artifacts.
 */
export function computeDistBuildId(distDir: string): string {
  const relPaths = collectFilesRecursively(distDir)
    .filter(isDeliverableDistFile)
    .sort(compareLexicographically);

  const manifestHasher = createHash("sha256");
  manifestHasher.update(`${BUILD_ID_SPEC_VERSION}\n`, "utf8");

  for (const relPosix of relPaths) {
    const absPath = path.join(distDir, ...relPosix.split("/"));
    const contentHash = createHash("sha256")
      .update(readFileSync(absPath))
      .digest("hex");
    manifestHasher.update(`${relPosix}\0${contentHash}\n`, "utf8");
  }

  return manifestHasher.digest("hex");
}

/**
 * Compute the deterministic `buildId` from the clean `distDir`, replace the
 * build-time `__BUILD_ID__` placeholder across emitted bundle files (which also
 * stamps locale `?v=` URLs), and atomically emit `version.json`.
 */
export function stampDistBuildId(distDir: string, appVersion: string): string {
  const buildId = computeDistBuildId(distDir);
  const allFiles = collectFilesRecursively(distDir);

  for (const relPosix of allFiles) {
    if (!isDeliverableDistFile(relPosix)) continue;
    const ext = path.posix.extname(relPosix).toLowerCase();
    if (!STAMPABLE_TEXT_EXTENSIONS.has(ext)) continue;
    const absPath = path.join(distDir, ...relPosix.split("/"));
    const raw = readFileSync(absPath, "utf8");
    if (!raw.includes(BUILD_ID_PLACEHOLDER)) continue;
    const stamped = raw.split(BUILD_ID_PLACEHOLDER).join(buildId);
    writeFileSync(absPath, stamped, "utf8");
  }

  const versionJsonPath = path.join(distDir, "version.json");
  const tempVersionJsonPath = path.join(
    distDir,
    `.tmp-version-${process.pid}.tmp`,
  );
  writeFileSync(
    tempVersionJsonPath,
    JSON.stringify({ version: appVersion, buildId }),
    "utf8",
  );
  renameSync(tempVersionJsonPath, versionJsonPath);

  return buildId;
}
