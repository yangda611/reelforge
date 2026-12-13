// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CanvasSaveRecovery } from "@/features/freezone/CanvasSaveRecovery";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

describe("canvas save recovery", () => {
  const props = {
    conflict: true,
    busy: false,
    persisted: false,
    error: null,
    onRetrySave: async () => true,
    onDiscardAndReload: vi.fn(async () => undefined),
    onSaveCopy: vi.fn(async () => undefined),
    readConflictSnapshot: () => ({ canvas_id: "same-canvas", nodes: [], edges: [], viewport: null, metadata: null, timestamp: "" }),
    readLegacySnapshot: async () => null,
  };

  it("requires confirmation, focuses Cancel and retains recovery when Cancel is selected", async () => {
    render(<CanvasSaveRecovery {...props} />);
    const name = "freezone.shell.conflict.discardAndReload";
    fireEvent.click(screen.getByRole("button", { name }));
    const dialog = await screen.findByRole("alertdialog");
    const cancel = within(dialog).getByRole("button", { name: "common.cancel" });
    await waitFor(() => expect(cancel).toHaveFocus());
    expect(props.onDiscardAndReload).not.toHaveBeenCalled();
    fireEvent.click(cancel);
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
    expect(props.onDiscardAndReload).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "freezone.shell.conflict.saveCopy" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "freezone.shell.conflict.download" })).toBeEnabled();
    expect(screen.queryByText("freezone.shell.conflict.snapshotHint")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name }));
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name }));
    expect(props.onDiscardAndReload).toHaveBeenCalledOnce();
  });
});
