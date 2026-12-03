// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useState } from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";

import {
  ProviderChannelSelect,
  filterProviderOptions,
  type ProviderSelectOption,
} from "../provider-channel-select";

afterEach(cleanup);

const OPTIONS: ProviderSelectOption[] = [
  { provider: "openai", name: "OpenAI" },
  { provider: "opencode", name: "OpenCode" },
  { provider: "commandcode", name: "Command Code" },
  { provider: "opendesign", name: "OpenDesign" },
  { provider: "deepseek", name: "DeepSeek" },
  { provider: "volcengine", name: "VolcEngine" },
  { provider: "ali", name: "Ali" },
];

function Harness() {
  const [value, setValue] = useState("openai");
  const label = OPTIONS.find((item) => item.provider === value)?.name ?? value;
  return (
    <ProviderChannelSelect
      value={value}
      options={OPTIONS}
      selectedLabel={label}
      onValueChange={setValue}
      searchPlaceholder="搜索渠道名称或标识"
      emptyText="没有符合条件的渠道。"
    />
  );
}

describe("ProviderChannelSelect", () => {
  it("supports fuzzy matching across display names and provider ids", () => {
    expect(filterProviderOptions(OPTIONS, "").map((o) => o.provider)).toEqual(
      OPTIONS.map((o) => o.provider),
    );
    expect(filterProviderOptions(OPTIONS, "opcd")[0]?.provider).toBe("opencode");
    expect(filterProviderOptions(OPTIONS, "cmdc")[0]?.provider).toBe(
      "commandcode",
    );
    expect(filterProviderOptions(OPTIONS, "open-design")[0]?.provider).toBe(
      "opendesign",
    );
    expect(filterProviderOptions(OPTIONS, "opds")[0]?.provider).toBe(
      "opendesign",
    );
    expect(filterProviderOptions(OPTIONS, "ds")[0]?.provider).toBe("deepseek");
  });

  it("opens popover, fuzzy-filters options, and selects via keyboard and click", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    const trigger = screen.getByRole("combobox", { name: "OpenAI" });
    await user.click(trigger);

    const searchInput = await screen.findByPlaceholderText("搜索渠道名称或标识");
    await user.type(searchInput, "cmdc");

    expect(
      screen.getByRole("option", { name: /Command Code/i }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: /OpenAI/i }),
    ).not.toBeInTheDocument();

    await user.keyboard("{Enter}");

    await waitFor(() =>
      expect(screen.queryByRole("listbox")).not.toBeInTheDocument(),
    );
    expect(
      screen.getByRole("combobox", { name: "Command Code" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Command Code" }));
    const searchInputAgain =
      await screen.findByPlaceholderText("搜索渠道名称或标识");
    await user.type(searchInputAgain, "nonexistent-xyz");
    expect(screen.getByText("没有符合条件的渠道。")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear search" }));
    await user.click(screen.getByRole("option", { name: /OpenDesign/i }));
    expect(
      screen.getByRole("combobox", { name: "OpenDesign" }),
    ).toBeInTheDocument();
  });
});
