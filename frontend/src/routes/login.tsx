// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Suspense, lazy } from "react";
import { createFileRoute, redirect } from "@tanstack/react-router";
import { useAuthStore } from "@/stores/auth-store";
import { ensureAuthenticatedForAppRoute } from "@/lib/auth-mode";
import { clusterConfig } from "@/lib/cluster-config";
import { getRegionCookie } from "@/lib/region-cookie";
import { authRequired } from "@/lib/runtime-config";

const LoginCinematicPage = lazy(() =>
  import("@/components/login/cinematic/LoginCinematicPage").then((mod) => ({
    default: mod.LoginCinematicPage,
  })),
);

function LazyLoginRoutePage() {
  return (
    <Suspense fallback={<div className="min-h-dvh w-full bg-[#181818]" />}>
      <LoginCinematicPage />
    </Suspense>
  );
}

export const Route = createFileRoute("/login")({
  beforeLoad: async () => {
    // In multi-region mode, if region cookie is missing, stay on /login —
    // user must re-pick a region. Also clear the stale persisted username
    // so the picker can gate the submit button cleanly.
    if (clusterConfig.mode === "multi-region" && !getRegionCookie()) {
      useAuthStore.getState().reset();
      return;
    }

    if (!authRequired()) {
      throw redirect({ to: "/", replace: true });
    }
    if (!(await ensureAuthenticatedForAppRoute())) return; // stay on /login

    throw redirect({ to: "/", replace: true });
  },
  component: LazyLoginRoutePage,
});
