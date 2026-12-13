// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DESKTOP_MANIFEST_URL,
  detectDesktopPlatform,
  FALLBACK_DOWNLOAD_URL,
  parseDesktopManifest,
  resolveDesktopRelease,
  resolveDesktopReleases,
} from "./desktop-download";
import {
  resetDesktopReleaseCacheForTests,
  useDesktopRelease,
} from "@/hooks/use-desktop-release";

const VALID_MANIFEST = {
  version: "1.3.2",
  releaseDate: "2026-08-07T08:45:34.419Z",
  platforms: {
    mac: {
      url: "https://dl.example.com/releases/ReelForge-1.3.2-arm64.dmg",
      sha512: "5xw1uPGkX0Yl3m2n4o5p6q==",
      filename: "ReelForge-1.3.2-arm64.dmg",
      size: 969342976,
    },
    windows: {
      url: "https://dl.example.com/releases/ReelForge%20Setup%201.3.2.exe",
      sha512: "occFiM5M3gMp2RqWdM+5Fjw==",
      filename: "ReelForge Setup 1.3.2.exe",
      size: 883116200,
    },
  },
};

describe("parseDesktopManifest", () => {
  it("validates HTTPS URL, extension, semver, releaseDate, sha512, filename, and size", () => {
    const parsed = parseDesktopManifest(VALID_MANIFEST);
    expect(parsed.mac).toEqual({
      url: "https://dl.example.com/releases/ReelForge-1.3.2-arm64.dmg",
      resolved: true,
      status: "ready",
      version: "1.3.2",
      releaseDate: "2026-08-07",
      sha512: "5xw1uPGkX0Yl3m2n4o5p6q==",
      filename: "ReelForge-1.3.2-arm64.dmg",
      size: 969342976,
    });
    expect(parsed.windows).toEqual({
      url: "https://dl.example.com/releases/ReelForge%20Setup%201.3.2.exe",
      resolved: true,
      status: "ready",
      version: "1.3.2",
      releaseDate: "2026-08-07",
      sha512: "occFiM5M3gMp2RqWdM+5Fjw==",
      filename: "ReelForge Setup 1.3.2.exe",
      size: 883116200,
    });
  });

  it("rejects non-HTTPS URLs, wrong installer extensions, credentials in URL, invalid version, and missing/invalid checksum", () => {
    const bad = parseDesktopManifest({
      version: "1.3.2",
      releaseDate: "2026-08-07",
      platforms: {
        mac: {
          // http:// is forbidden
          url: "http://dl.example.com/ReelForge-1.3.2.dmg",
          sha512: "5xw1uPGkX0Yl3m2n4o5p6q==",
        },
        windows: {
          // .zip is not a Windows .exe installer
          url: "https://dl.example.com/ReelForge-1.3.2.zip",
          sha512: "occFiM5M3gMp2RqWdM+5Fjw==",
        },
      },
    });
    expect(bad.mac.resolved).toBe(false);
    expect(bad.mac.status).toBe("unavailable");
    expect(bad.mac.url).toBe(FALLBACK_DOWNLOAD_URL);
    expect(bad.windows.resolved).toBe(false);
    expect(bad.windows.status).toBe("unavailable");
    expect(bad.windows.url).toBe(FALLBACK_DOWNLOAD_URL);

    const badMeta = parseDesktopManifest({
      version: "not-a-semver",
      releaseDate: "2026-02-31",
      platforms: {
        mac: {
          url: "https://user:pass@dl.example.com/ReelForge-1.3.2.dmg",
          sha512: "bad",
        },
        windows: {
          url: "https://dl.example.com/ReelForge-1.3.2.exe",
          sha512: "occFiM5M3gMp2RqWdM+5Fjw==",
          size: -5,
        },
      },
    });
    expect(badMeta.mac.resolved).toBe(false);
    expect(badMeta.windows.resolved).toBe(false);
  });
});

describe("resolveDesktopReleases & useDesktopRelease (same-origin /desktop/manifest.json)", () => {
  afterEach(() => {
    resetDesktopReleaseCacheForTests();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("fetches strictly same-origin /desktop/manifest.json and never contacts github.com", async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toBe(DESKTOP_MANIFEST_URL);
      expect(String(input)).not.toContain("github.com");
      return new Response(JSON.stringify(VALID_MANIFEST), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchSpy);

    const mac = await resolveDesktopRelease("mac");
    expect(mac.resolved).toBe(true);
    expect(mac.status).toBe("ready");
    expect(mac.url).toBe("https://dl.example.com/releases/ReelForge-1.3.2-arm64.dmg");
    expect(fetchSpy).toHaveBeenCalledWith(DESKTOP_MANIFEST_URL, {
      cache: "no-store",
      credentials: "same-origin",
    });
  });

  it("degrades cleanly to unavailable with explicit fallback URL when manifest returns 404 or invalid JSON", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("Not Found", { status: 404 })),
    );

    const releases = await resolveDesktopReleases();
    expect(releases.mac).toEqual({
      url: FALLBACK_DOWNLOAD_URL,
      resolved: false,
      status: "unavailable",
      version: null,
      releaseDate: null,
      sha512: null,
      filename: null,
      size: null,
    });
    expect(releases.windows.status).toBe("unavailable");
    expect(warn).toHaveBeenCalled();
  });

  it("loads both platforms in a single same-origin request in useDesktopRelease and retries if prior load failed", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const fetchSpy = vi
      .fn()
      .mockResolvedValueOnce(new Response("Not Found", { status: 404 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify(VALID_MANIFEST), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchSpy);

    // First mount: 404 -> unavailable, NOT cached.
    const first = renderHook(() => useDesktopRelease());
    await waitFor(() => expect(first.result.current.mac.status).toBe("unavailable"));
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    first.unmount();

    // Second mount: retries and resolves both platforms, then caches.
    const second = renderHook(() => useDesktopRelease());
    await waitFor(() => expect(second.result.current.mac.status).toBe("ready"));
    expect(second.result.current.windows.status).toBe("ready");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    second.unmount();

    // Third mount: served from cache with no extra fetch.
    const third = renderHook(() => useDesktopRelease());
    expect(third.result.current.mac.status).toBe("ready");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });
});

describe("detectDesktopPlatform", () => {
  it("classifies Windows user agents", () => {
    expect(
      detectDesktopPlatform("Mozilla/5.0 (Windows NT 10.0; Win64; x64)"),
    ).toBe("windows");
  });

  it("falls back to mac for everything else", () => {
    expect(
      detectDesktopPlatform("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"),
    ).toBe("mac");
    expect(detectDesktopPlatform("")).toBe("mac");
  });
});
