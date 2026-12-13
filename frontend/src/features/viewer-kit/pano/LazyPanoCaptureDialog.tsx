// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Suspense, lazy, type ComponentProps } from "react";
import type { PanoCaptureDialog as PanoCaptureDialogComponent } from "./PanoCaptureDialog";

const PanoCaptureDialogImpl = lazy(() =>
  import("./PanoCaptureDialog").then((mod) => ({
    default: mod.PanoCaptureDialog,
  })),
);

export function LazyPanoCaptureDialog(
  props: ComponentProps<typeof PanoCaptureDialogComponent>,
) {
  if (!props.open) return null;
  return (
    <Suspense fallback={null}>
      <PanoCaptureDialogImpl {...props} />
    </Suspense>
  );
}
