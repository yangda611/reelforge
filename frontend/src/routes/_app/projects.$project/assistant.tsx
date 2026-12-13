// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Suspense, lazy } from "react";
import { createFileRoute } from "@tanstack/react-router";

const SuperChatPanel = lazy(() =>
  import("@/features/superchat/superchat-panel").then((mod) => ({
    default: mod.SuperChatPanel,
  })),
);

function ProjectAssistantPage() {
  return (
    <div className="h-full min-h-0 overflow-hidden bg-background">
      <Suspense fallback={<div className="h-full w-full bg-background" />}>
        <SuperChatPanel />
      </Suspense>
    </div>
  );
}

export const Route = createFileRoute("/_app/projects/$project/assistant")({
  component: ProjectAssistantPage,
});
