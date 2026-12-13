// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
/**
 * Desktop installer downloads resolved from the same-origin release manifest.
 *
 * 严格遵循运维 CSP (`connect-src 'self'`)：前端只请求同源 `/desktop/manifest.json`，
 * 不再在浏览器端直连 GitHub API / GitHub Releases 拉取指针。清单缺失、返回非 JSON、
 * 或平台资产元数据不合法时优雅降级为不可用态，并保留明确的 GitHub Releases 兜底链接。
 */
export type DesktopPlatform = "mac" | "windows";

export type DesktopReleaseStatus = "loading" | "ready" | "unavailable";

export const DESKTOP_MANIFEST_URL = "/desktop/manifest.json";

const INSTALLER_EXT: Record<DesktopPlatform, string> = {
  mac: ".dmg",
  windows: ".exe",
};

/**
 * 清单缺失或非法时的兜底链接：用户主动导航至 GitHub Releases，不发起跨域 fetch。
 */
export const FALLBACK_DOWNLOAD_URL =
  "https://github.com/yangda611/reelforge/releases/latest";

export type DesktopRelease = {
  /** 校验通过的安装包 HTTPS 直链；不可用时退到 GitHub Releases 兜底页。 */
  url: string;
  /** 是否从同源清单严格校验并解析出当前平台安装包。 */
  resolved: boolean;
  /** 解析状态：加载中 / 可用 / 不可用。 */
  status: DesktopReleaseStatus;
  /** 语义版本号（如 "1.3.2"）；不可用时为 null。 */
  version: string | null;
  /** 发布日期（YYYY-MM-DD）；缺失或不可用时为 null。 */
  releaseDate: string | null;
  /** 安装包自身的 SHA-512（base64 或 128 位 hex）；不可用时为 null。 */
  sha512: string | null;
  /** 可选文件名元数据。 */
  filename?: string | null;
  /** 可选字节体积元数据。 */
  size?: number | null;
};

export type DesktopReleases = Record<DesktopPlatform, DesktopRelease>;

const SEMVER_PATTERN = /^v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$/;
const ISO_DATE_PREFIX = /^(\d{4})-(\d{2})-(\d{2})(?:$|T)/;
const BASE64_SHA512_PATTERN = /^[A-Za-z0-9+/]{16,}={0,2}$/;
const HEX_SHA512_PATTERN = /^[0-9a-fA-F]{128}$/;

export function unavailableDesktopRelease(): DesktopRelease {
  return {
    url: FALLBACK_DOWNLOAD_URL,
    resolved: false,
    status: "unavailable",
    version: null,
    releaseDate: null,
    sha512: null,
    filename: null,
    size: null,
  };
}

export function loadingDesktopRelease(): DesktopRelease {
  return {
    url: FALLBACK_DOWNLOAD_URL,
    resolved: false,
    status: "loading",
    version: null,
    releaseDate: null,
    sha512: null,
    filename: null,
    size: null,
  };
}

function parseStrictHttpsInstallerUrl(
  rawUrl: unknown,
  platform: DesktopPlatform,
): string | null {
  if (typeof rawUrl !== "string") return null;
  const trimmed = rawUrl.trim();
  if (!trimmed || /\s/.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:") return null;
    if (!parsed.hostname) return null;
    if (parsed.username || parsed.password) return null;
    const expectedExt = INSTALLER_EXT[platform];
    if (!parsed.pathname.toLowerCase().endsWith(expectedExt)) return null;
    return parsed.toString();
  } catch {
    return null;
  }
}

function parseStrictVersion(rawVersion: unknown): string | null {
  if (typeof rawVersion !== "string") return null;
  const match = SEMVER_PATTERN.exec(rawVersion.trim());
  return match ? match[1] : null;
}

function parseStrictReleaseDate(rawDate: unknown): string | null | "invalid" {
  if (rawDate === undefined || rawDate === null || rawDate === "") return null;
  if (typeof rawDate !== "string") return "invalid";
  const match = ISO_DATE_PREFIX.exec(rawDate.trim());
  if (!match) return "invalid";
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const probe = new Date(Date.UTC(year, month - 1, day));
  if (
    probe.getUTCFullYear() !== year ||
    probe.getUTCMonth() !== month - 1 ||
    probe.getUTCDate() !== day
  ) {
    return "invalid";
  }
  return `${match[1]}-${match[2]}-${match[3]}`;
}

function parseStrictSha512(rawSha512: unknown): string | null {
  if (typeof rawSha512 !== "string") return null;
  const trimmed = rawSha512.trim();
  if (!trimmed) return null;
  if (HEX_SHA512_PATTERN.test(trimmed) || BASE64_SHA512_PATTERN.test(trimmed)) {
    return trimmed;
  }
  return null;
}

function parseOptionalSize(rawSize: unknown): number | null | "invalid" {
  if (rawSize === undefined || rawSize === null) return null;
  if (typeof rawSize !== "number" || !Number.isInteger(rawSize) || rawSize <= 0) {
    return "invalid";
  }
  return rawSize;
}

function parseOptionalFilename(rawFilename: unknown): string | null | "invalid" {
  if (rawFilename === undefined || rawFilename === null) return null;
  if (typeof rawFilename !== "string") return "invalid";
  const trimmed = rawFilename.trim();
  if (!trimmed || trimmed.includes("/") || trimmed.includes("\\")) {
    return "invalid";
  }
  return trimmed;
}

function extractPlatformEntry(
  manifest: Record<string, unknown>,
  platform: DesktopPlatform,
): Record<string, unknown> | null {
  const platforms = manifest.platforms;
  if (platforms && typeof platforms === "object" && !Array.isArray(platforms)) {
    const candidate = (platforms as Record<string, unknown>)[platform];
    if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
      return candidate as Record<string, unknown>;
    }
    return null;
  }
  const direct = manifest[platform];
  if (direct && typeof direct === "object" && !Array.isArray(direct)) {
    return direct as Record<string, unknown>;
  }
  return null;
}

/**
 * 严格解析并校验同源 `/desktop/manifest.json` 载荷。
 * 任一平台字段缺失、非 HTTPS、扩展名不匹配、版本号或校验值非法时，仅该平台降级为不可用。
 */
export function parseDesktopManifest(payload: unknown): DesktopReleases {
  const result: DesktopReleases = {
    mac: unavailableDesktopRelease(),
    windows: unavailableDesktopRelease(),
  };
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return result;
  }

  const root = payload as Record<string, unknown>;
  const rootVersion = root.version;
  const rootReleaseDate = root.releaseDate ?? root.release_date;

  for (const platform of ["mac", "windows"] as const) {
    const entry = extractPlatformEntry(root, platform);
    if (!entry) continue;

    const url = parseStrictHttpsInstallerUrl(entry.url, platform);
    const version = parseStrictVersion(entry.version ?? rootVersion);
    const releaseDate = parseStrictReleaseDate(
      entry.releaseDate ?? entry.release_date ?? rootReleaseDate,
    );
    const sha512 = parseStrictSha512(entry.sha512);
    const size = parseOptionalSize(entry.size);
    const filename = parseOptionalFilename(entry.filename);

    if (
      !url ||
      !version ||
      !sha512 ||
      releaseDate === "invalid" ||
      size === "invalid" ||
      filename === "invalid"
    ) {
      continue;
    }

    result[platform] = {
      url,
      resolved: true,
      status: "ready",
      version,
      releaseDate,
      sha512,
      filename,
      size,
    };
  }

  return result;
}

function warnManifestUnavailable(cause: unknown): void {
  console.warn(
    `[desktop-download] Failed to load or validate same-origin ${DESKTOP_MANIFEST_URL}; falling back to releases page.`,
    cause,
  );
}

/**
 * 一次性拉取同源 `/desktop/manifest.json` 并返回双平台解析结果。
 */
export async function resolveDesktopReleases(): Promise<DesktopReleases> {
  const fallback: DesktopReleases = {
    mac: unavailableDesktopRelease(),
    windows: unavailableDesktopRelease(),
  };
  try {
    const res = await fetch(DESKTOP_MANIFEST_URL, {
      cache: "no-store",
      credentials: "same-origin",
    });
    if (!res.ok) {
      warnManifestUnavailable(`manifest responded ${res.status}`);
      return fallback;
    }
    const payload: unknown = await res.json();
    const parsed = parseDesktopManifest(payload);
    if (!parsed.mac.resolved && !parsed.windows.resolved) {
      warnManifestUnavailable("manifest contained no valid platform assets");
    }
    return parsed;
  } catch (err) {
    warnManifestUnavailable(err);
    return fallback;
  }
}

/** 解析单个平台的当前发布；缺失或非法时优雅降级为不可用态。 */
export async function resolveDesktopRelease(
  platform: DesktopPlatform,
): Promise<DesktopRelease> {
  const releases = await resolveDesktopReleases();
  return releases[platform];
}

/**
 * Which installer to feature as the filled primary button. Falls back to macOS
 * on anything we can't identify (Linux, phones, bots) so the row never renders
 * empty — the other platform stays one click away as the adjacent text link.
 */
export function detectDesktopPlatform(
  userAgent: string = typeof navigator === "undefined" ? "" : navigator.userAgent,
): DesktopPlatform {
  return /windows|win32|win64/i.test(userAgent) ? "windows" : "mac";
}
