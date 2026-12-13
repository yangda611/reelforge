// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export function QueryLoadError({ cached, fetching, retry, className }: {
  cached: boolean;
  fetching?: boolean;
  retry: () => unknown;
  className?: string;
}) {
  const { t } = useTranslation();
  return (
    <div role={cached ? "status" : "alert"} className={cn(
      "flex flex-wrap items-center gap-2 text-sm",
      cached ? "text-muted-foreground" : "text-destructive",
      className,
    )}>
      <span>{cached ? t("common.queryRefreshFailed") : t("common.queryLoadFailed")}</span>
      <Button size="sm" variant="outline" disabled={fetching} onClick={() => void retry()}>
        {t("common.retry")}
      </Button>
    </div>
  );
}
