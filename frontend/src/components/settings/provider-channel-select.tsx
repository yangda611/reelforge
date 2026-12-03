// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { Check, ChevronDown, Search, X } from "lucide-react";

import { Input } from "@/components/ui/input";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/lib/utils";

export interface ProviderSelectOption {
  provider: string;
  name: string;
}

interface ProviderChannelSelectProps {
  value: string;
  options: readonly ProviderSelectOption[];
  selectedLabel: string;
  onValueChange: (provider: string) => void;
  disabled?: boolean;
  searchPlaceholder?: string;
  emptyText?: string;
  ariaLabel?: string;
  className?: string;
}

function normalizeCompact(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, "");
}

function subsequenceScore(target: string, query: string): number {
  if (!query || query.length > target.length) return -1;
  const lowerTarget = target.toLowerCase();
  let tIdx = 0;
  let score = 0;
  let lastMatchIdx = -1;

  for (let qIdx = 0; qIdx < query.length; qIdx += 1) {
    const ch = query[qIdx];
    const foundIdx = lowerTarget.indexOf(ch, tIdx);
    if (foundIdx === -1) return -1;

    const isBoundary =
      foundIdx === 0 ||
      /[\s\-_.]/.test(target[foundIdx - 1]) ||
      (target[foundIdx] >= "A" &&
        target[foundIdx] <= "Z" &&
        target[foundIdx - 1] >= "a" &&
        target[foundIdx - 1] <= "z");

    if (isBoundary) {
      score += 20;
    } else if (lastMatchIdx !== -1 && foundIdx === lastMatchIdx + 1) {
      score += 15;
    } else {
      score += Math.max(1, 10 - (foundIdx - Math.max(0, lastMatchIdx)));
    }

    lastMatchIdx = foundIdx;
    tIdx = foundIdx + 1;
  }

  return 100 + score - (target.length - query.length) * 0.1;
}

function scoreTarget(target: string, rawQuery: string, compactQuery: string): number {
  const lowerTarget = target.toLowerCase();
  if (lowerTarget === rawQuery) return 1000;
  if (lowerTarget.startsWith(rawQuery)) return 800 - lowerTarget.length * 0.01;

  const subIdx = lowerTarget.indexOf(rawQuery);
  if (subIdx !== -1) return 600 - subIdx * 2 - lowerTarget.length * 0.01;

  if (compactQuery) {
    const compactTarget = normalizeCompact(target);
    if (compactTarget === compactQuery) return 950;
    if (compactTarget.startsWith(compactQuery)) {
      return 750 - compactTarget.length * 0.01;
    }
    const compactIdx = compactTarget.indexOf(compactQuery);
    if (compactIdx !== -1) {
      return 500 - compactIdx * 2 - compactTarget.length * 0.01;
    }
    const seqScore = subsequenceScore(target, compactQuery);
    if (seqScore > 0) return seqScore;
  }

  return subsequenceScore(target, rawQuery);
}

export function filterProviderOptions<T extends ProviderSelectOption>(
  options: readonly T[],
  query: string,
): T[] {
  const trimmed = query.trim().toLowerCase();
  if (!trimmed) return [...options];
  const compactQuery = normalizeCompact(trimmed);

  const scored: Array<{ option: T; score: number; index: number }> = [];
  options.forEach((option, index) => {
    const nameScore = scoreTarget(option.name, trimmed, compactQuery);
    const keyScore = scoreTarget(option.provider, trimmed, compactQuery);
    const bestScore = Math.max(nameScore, keyScore);
    if (bestScore > 0) {
      scored.push({ option, score: bestScore, index });
    }
  });

  scored.sort((a, b) => b.score - a.score || a.index - b.index);
  return scored.map((entry) => entry.option);
}

export function ProviderChannelSelect({
  value,
  options,
  selectedLabel,
  onValueChange,
  disabled = false,
  searchPlaceholder = "Search provider...",
  emptyText = "No matching channels.",
  ariaLabel,
  className,
}: ProviderChannelSelectProps) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [highlightedIndex, setHighlightedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const listboxId = useId();

  const filteredOptions = useMemo(
    () => filterProviderOptions(options, query),
    [options, query],
  );

  useEffect(() => {
    if (!open) {
      setQuery("");
      return;
    }
    const selectedIdx = filteredOptions.findIndex(
      (item) => item.provider === value,
    );
    setHighlightedIndex(selectedIdx >= 0 ? selectedIdx : 0);
    const frame = requestAnimationFrame(() => {
      inputRef.current?.focus();
    });
    return () => cancelAnimationFrame(frame);
    // Only reset initial highlight & focus when opening/closing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    setHighlightedIndex(0);
  }, [query]);

  useEffect(() => {
    if (!open) return;
    const el = listRef.current?.querySelector<HTMLElement>(
      `[data-index="${highlightedIndex}"]`,
    );
    el?.scrollIntoView?.({ block: "nearest" });
  }, [highlightedIndex, open]);

  const selectOption = (provider: string) => {
    onValueChange(provider);
    setOpen(false);
  };

  const handleSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (filteredOptions.length === 0) return;
      setHighlightedIndex((prev) => (prev + 1) % filteredOptions.length);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (filteredOptions.length === 0) return;
      setHighlightedIndex(
        (prev) => (prev - 1 + filteredOptions.length) % filteredOptions.length,
      );
    } else if (event.key === "Enter") {
      event.preventDefault();
      const target = filteredOptions[highlightedIndex];
      if (target) selectOption(target.provider);
    } else if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false);
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen} modal={false}>
      <PopoverTrigger
        type="button"
        role="combobox"
        aria-expanded={open}
        aria-controls={listboxId}
        aria-haspopup="listbox"
        aria-label={ariaLabel || selectedLabel}
        disabled={disabled}
        className={cn(
          "flex h-7 min-w-[170px] flex-1 items-center justify-between gap-1.5 rounded-[min(var(--radius-md),10px)] border border-input bg-transparent py-2 pr-2 pl-2.5 text-sm whitespace-nowrap transition-colors outline-none select-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30 dark:hover:bg-input/50",
          className,
        )}
      >
        <span className="truncate text-left">{selectedLabel}</span>
        <ChevronDown className="pointer-events-none size-4 shrink-0 text-muted-foreground" />
      </PopoverTrigger>
      <PopoverContent
        align="start"
        side="bottom"
        sideOffset={4}
        className="w-(--anchor-width) min-w-[220px] rounded-md bg-popover p-1 text-popover-foreground shadow-md ring-1 ring-foreground/10"
      >
        <div className="relative border-b border-border/60 p-1">
          <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleSearchKeyDown}
            placeholder={searchPlaceholder}
            aria-label={searchPlaceholder}
            autoComplete="off"
            spellCheck={false}
            className="h-7 rounded-sm border-input/70 pr-7 pl-7 text-xs focus-visible:border-ring/70 focus-visible:ring-1 focus-visible:ring-ring/30"
          />
          {query ? (
            <button
              type="button"
              onClick={() => {
                setQuery("");
                inputRef.current?.focus();
              }}
              aria-label="Clear search"
              className="absolute top-1/2 right-2.5 -translate-y-1/2 rounded p-0.5 text-muted-foreground hover:text-foreground"
            >
              <X className="size-3" />
            </button>
          ) : null}
        </div>
        <div
          ref={listRef}
          id={listboxId}
          role="listbox"
          className="max-h-60 overflow-y-auto py-1"
        >
          {filteredOptions.length === 0 ? (
            <div className="px-2.5 py-3 text-center text-xs text-muted-foreground">
              {emptyText}
            </div>
          ) : (
            filteredOptions.map((item, idx) => {
              const isSelected = item.provider === value;
              const isHighlighted = idx === highlightedIndex;
              return (
                <button
                  key={item.provider}
                  type="button"
                  role="option"
                  aria-selected={isSelected}
                  data-index={idx}
                  onMouseEnter={() => setHighlightedIndex(idx)}
                  onClick={() => selectOption(item.provider)}
                  className={cn(
                    "relative flex w-full cursor-default items-center justify-between gap-2 rounded-md py-1.5 pr-7 pl-2 text-left text-sm outline-none select-none",
                    isHighlighted && "bg-accent text-accent-foreground",
                  )}
                >
                  <span className="truncate">{item.name}</span>
                  {item.name.toLowerCase() !== item.provider.toLowerCase() ? (
                    <span className="shrink-0 text-[11px] text-muted-foreground">
                      {item.provider}
                    </span>
                  ) : null}
                  {isSelected ? (
                    <Check className="pointer-events-none absolute right-2 size-3.5 text-primary" />
                  ) : null}
                </button>
              );
            })
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
