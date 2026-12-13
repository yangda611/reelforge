// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Suspense, lazy, type ComponentProps } from "react";
import type {
  ThreeDDirectorCaptureMeta,
  ThreeDDirectorDialog as ThreeDDirectorDialogComponent,
} from "./ThreeDDirectorDialog";

export type { ThreeDDirectorCaptureMeta };

const ThreeDDirectorDialogImpl = lazy(() =>
  import("./ThreeDDirectorDialog").then((mod) => ({
    default: mod.ThreeDDirectorDialog,
  })),
);

export function LazyThreeDDirectorDialog(
  props: ComponentProps<typeof ThreeDDirectorDialogComponent>,
) {
  if (!props.open) return null;
  return (
    <Suspense fallback={null}>
      <ThreeDDirectorDialogImpl {...props} />
    </Suspense>
  );
}
