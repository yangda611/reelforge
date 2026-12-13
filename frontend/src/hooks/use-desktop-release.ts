// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useEffect, useState } from "react";
import {
  loadingDesktopRelease,
  resolveDesktopReleases,
  type DesktopReleases,
} from "@/lib/desktop-download";

let cached: DesktopReleases | null = null;

function pending(): DesktopReleases {
  return {
    mac: loadingDesktopRelease(),
    windows: loadingDesktopRelease(),
  };
}

export function resetDesktopReleaseCacheForTests(): void {
  cached = null;
}

/**
 * 挂载后从同源 `/desktop/manifest.json` 读取并校验当前桌面端发布信息。
 * 仅当双平台均校验通过时写入会话级缓存；清单缺失或瞬时错误不写死缓存，
 * 便于下一次挂载自动重试，且始终保留明确的兜底入口。
 */
export function useDesktopRelease(): DesktopReleases {
  const [releases, setReleases] = useState<DesktopReleases>(cached ?? pending());

  useEffect(() => {
    if (cached !== null) return;
    let active = true;
    void resolveDesktopReleases().then((next) => {
      if (Object.values(next).every((r) => r.resolved)) {
        cached = next;
      }
      if (active) setReleases(next);
    });
    return () => {
      active = false;
    };
  }, []);

  return releases;
}
