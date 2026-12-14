import { useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowRight,
  BookOpen,
  Box,
  FolderGit2,
  Layers,
  Package,
  Shield,
  Wrench,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { STORAGE_KEYS } from "@/lib/storage-keys";

const WALKTHROUGH_STEPS = [
  {
    step: 1,
    title: "Catalog & Blueprints",
    desc: "Select validated cloud, bare-metal DPU, or BNK blueprints.",
    to: "/catalog",
    icon: Package,
  },
  {
    step: 2,
    title: "Cluster Readiness Scan",
    desc: "Register clusters and verify CNI, Multus & HugePages prereqs.",
    to: "/kubernetes",
    icon: Box,
  },
  {
    step: 3,
    title: "Workspace & 4-Stage Readiness",
    desc: "Track Infra → BNK Ready → Licensed → Traffic Verified.",
    to: "/projects",
    icon: FolderGit2,
  },
  {
    step: 4,
    title: "Live CNF Dataplane",
    desc: "Inspect Gateway listeners, BGP/VLAN topology & TMM traffic.",
    to: "/bnk",
    icon: Shield,
  },
  {
    step: 5,
    title: "CWC Licensing & Recovery",
    desc: "Activate JWTs, collect QKViews & run 1-click Multus/Infra fixes.",
    to: "/bnk?tab=recovery",
    icon: Wrench,
  },
  {
    step: 6,
    title: "AI Token Governance",
    desc: "Configure AI Gateway models, virtual keys & token budgets.",
    to: "/ai/token-governance",
    icon: Layers,
  },
] as const;

export function GuidedWalkthroughCard() {
  const [dismissed, setDismissed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(STORAGE_KEYS.ONBOARDING_COMPLETE) === "true";
    } catch {
      return false;
    }
  });

  const handleDismiss = () => {
    try {
      localStorage.setItem(STORAGE_KEYS.ONBOARDING_COMPLETE, "true");
    } catch {
      // ignore storage restrictions
    }
    setDismissed(true);
  };

  const handleReopen = () => {
    try {
      localStorage.removeItem(STORAGE_KEYS.ONBOARDING_COMPLETE);
    } catch {
      // ignore storage restrictions
    }
    setDismissed(false);
  };

  if (dismissed) {
    return (
      <div className="flex justify-end">
        <Button
          type="button"
          variant="outline"
          size="sm"
          data-testid="reopen-guided-walkthrough"
          onClick={handleReopen}
          className="h-7 gap-1.5 text-xs text-muted-foreground hover:text-foreground"
        >
          <BookOpen className="h-3.5 w-3.5 text-primary" />
          SA/SE Guide (6 steps)
        </Button>
      </div>
    );
  }

  return (
    <section
      data-testid="guided-walkthrough-card"
      aria-label="SA/SE Guided Walkthrough"
      className="rounded-xl border border-border bg-card p-4 space-y-3"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <BookOpen className="h-4 w-4 text-primary shrink-0" />
          <h2 className="text-xs font-semibold uppercase tracking-wider text-foreground truncate">
            SA/SE Guide (6 steps)
          </h2>
          <span className="hidden sm:inline text-xs text-muted-foreground truncate">
            End-to-end BNK &amp; AI Gateway evaluation workflow
          </span>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          data-testid="dismiss-guided-walkthrough"
          onClick={handleDismiss}
          className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground gap-1 shrink-0"
        >
          <X className="h-3.5 w-3.5" />
          Dismiss
        </Button>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6 gap-2.5">
        {WALKTHROUGH_STEPS.map(({ step, title, desc, to, icon: Icon }) => (
          <Link
            key={step}
            to={to}
            className="group rounded-lg border border-border/70 bg-muted/20 hover:bg-muted/50 hover:border-primary/40 p-2.5 transition-colors flex flex-col justify-between gap-1.5"
          >
            <div>
              <div className="flex items-center justify-between gap-1.5 mb-1">
                <span className="inline-flex items-center gap-1 text-2xs font-mono font-semibold text-primary">
                  <Icon className="h-3 w-3" />
                  0{step}
                </span>
                <ArrowRight className="h-3 w-3 text-muted-foreground opacity-60 group-hover:opacity-100 group-hover:translate-x-0.5 transition-all" />
              </div>
              <p className="text-xs font-semibold text-foreground leading-snug">
                {title}
              </p>
            </div>
            <p className="text-[11px] text-muted-foreground leading-relaxed">
              {desc}
            </p>
          </Link>
        ))}
      </div>
    </section>
  );
}
