/**
 * Benchmark shared constants, types, and formatting/utility helpers.
 * Separated from benchmark-utils.tsx to maintain Fast Refresh boundaries.
 */
import type { BenchmarkRunStatus, BenchmarkTarget } from "@/types";

// ============================================================================
// Constants
// ============================================================================

export const PROXY_COLORS: Record<string, string> = {
  envoy: "#8b5cf6", // violet
  nginx: "#10b981", // emerald
  haproxy: "#f59e0b", // amber
  "f5-bnk": "#ef4444", // red
  "f5-bnk-epp": "#b91c1c", // dark red
  "f5-aigateway": "#e11d48", // rose
  direct: "#0ea5e9", // sky
  external: "#6366f1", // indigo
  nodeport: "#3b82f6", // blue
  "envoy-ai-gateway": "#ec4899", // pink
  "llm-d-router": "#06b6d4", // cyan
};

export const PROXY_LABELS: Record<string, string> = {
  envoy: "Envoy",
  nginx: "Nginx",
  haproxy: "HAProxy",
  "f5-bnk": "F5 BNK Baseline",
  "f5-bnk-epp": "F5 BNK + F5EPP",
  "f5-aigateway": "F5 AI Gateway",
  direct: "Direct K8s Service",
  external: "External Proxy",
  nodeport: "NodePort (Direct)",
  "envoy-ai-gateway": "Envoy AI Gateway",
  "llm-d-router": "llm-d Router",
};

export const STATUS_CONFIG: Record<
  BenchmarkRunStatus,
  {
    label: string;
    variant:
      | "default"
      | "secondary"
      | "destructive"
      | "outline"
      | "success"
      | "info"
      | "warning"
      | "muted";
  }
> = {
  pending: { label: "Pending", variant: "muted" },
  running: { label: "Running", variant: "info" },
  completed: { label: "Completed", variant: "success" },
  failed: { label: "Failed", variant: "destructive" },
  cancelled: { label: "Cancelled", variant: "muted" },
};

export const TARGET_STATUS_CONFIG: Record<
  string,
  {
    label: string;
    variant: "default" | "secondary" | "destructive" | "outline";
    color: string;
  }
> = {
  active: { label: "Active", variant: "default", color: "#10b981" },
  inactive: { label: "Inactive", variant: "secondary", color: "#71717a" },
  validating: { label: "Validating", variant: "outline", color: "#f59e0b" },
  error: { label: "Error", variant: "destructive", color: "#ef4444" },
};

export const PROXY_DEPLOY_STATUS_CONFIG: Record<
  string,
  {
    label: string;
    variant: "default" | "secondary" | "destructive" | "outline";
    color: string;
  }
> = {
  discovered: { label: "Discovered", variant: "default", color: "#3b82f6" },
  pending: { label: "Pending", variant: "secondary", color: "#71717a" },
  deploying: { label: "Deploying", variant: "outline", color: "#f59e0b" },
  ready: { label: "Ready", variant: "default", color: "#10b981" },
  failed: { label: "Failed", variant: "destructive", color: "#ef4444" },
  uninstalling: { label: "Uninstalling", variant: "outline", color: "#f59e0b" },
  uninstalled: { label: "Uninstalled", variant: "secondary", color: "#71717a" },
};

export const AVAILABLE_PROXY_TYPES = [
  "f5-bnk-epp",
  "f5-bnk",
  "f5-aigateway",
  "direct",
  "external",
  "envoy-ai-gateway",
  "llm-d-router",
  "envoy",
  "nginx",
  "haproxy",
  "nodeport",
] as const;

export const DEPLOYABLE_PROXY_TYPES = [
  "f5-bnk",
  "f5-bnk-epp",
  "f5-aigateway",
  "direct",
  "external",
] as const;

export function getRoutingEngine(proxy: string): {
  label: string;
  shortLabel: string;
  tag: string;
  description: string;
} {
  if (proxy === "f5-bnk-epp") {
    return {
      label: "F5 BNK + F5EPP",
      shortLabel: "F5EPP",
      tag: "f5-epp",
      description:
        "F5 BNK Endpoint Picker (F5EPP) with KV-cache prefix-aware & picker-weighted routing",
    };
  }
  if (proxy === "f5-bnk") {
    return {
      label: "F5 BNK (TMM LB, no EPP)",
      shortLabel: "TMM LB",
      tag: "f5-tmm",
      description:
        "F5 BNK TMM Layer 7 load balancing without Endpoint Picker (cache-unaware baseline)",
    };
  }
  if (proxy === "f5-aigateway") {
    return {
      label: "F5 AI Gateway",
      shortLabel: "F5 AIGW",
      tag: "f5-aigw",
      description:
        "F5 BNK AIGateway with AITenant Virtual Key governance and model routing",
    };
  }
  if (proxy === "direct") {
    return {
      label: "Direct K8s Service Baseline",
      shortLabel: "K8s Direct",
      tag: "direct",
      description:
        "Zero-Helm in-cluster Kubernetes Service ClusterIP baseline",
    };
  }
  if (proxy === "external") {
    return {
      label: "Attached External Proxy",
      shortLabel: "External",
      tag: "external",
      description:
        "Customer-managed proxy Service or external gateway URL",
    };
  }
  if (proxy === "envoy-ai-gateway") {
    return {
      label: "Envoy GAIE + EPP",
      shortLabel: "GAIE + EPP",
      tag: "aigw",
      description:
        "Envoy Gateway API Inference Extension with upstream Endpoint Picker (EPP)",
    };
  }
  if (proxy === "llm-d-router") {
    return {
      label: "llm-d + Precise EPP",
      shortLabel: "llm-d",
      tag: "llmd",
      description:
        "llm-d router with ZMQ KV-event driven prefix-cache awareness",
    };
  }
  if (proxy === "haproxy") {
    return {
      label: "Standard L7 (Least-Conn)",
      shortLabel: "L7 least-conn",
      tag: "l7",
      description:
        "HAProxy Layer 7 proxy with least-connections load balancing",
    };
  }
  if (proxy === "nodeport") {
    return {
      label: "Raw K8s L4 (Direct)",
      shortLabel: "L4 direct",
      tag: "l4",
      description: "Direct Kubernetes Service NodePort access without L7 proxy",
    };
  }
  return {
    label: "Standard L7 (Round-Robin)",
    shortLabel: "L7 round-robin",
    tag: "l7",
    description:
      "Standard HTTP Layer 7 reverse proxy with round-robin balancing",
  };
}

export function isInferenceX(
  scenarioKey?: string | null,
  configSnapshot?: Record<string, unknown> | null,
  tags?: Record<string, string> | string[] | null,
): boolean {
  const key = (
    scenarioKey ||
    (configSnapshot?.scenario as string) ||
    (configSnapshot?._scenario_key as string) ||
    ""
  ).toLowerCase();
  const dataset = (
    (configSnapshot?.public_dataset as string) || ""
  ).toLowerCase();
  if (key.includes("inferencex") || key.includes("agentx")) return true;
  if (
    dataset.includes("traces") ||
    dataset.includes("semianalysis") ||
    dataset.includes("subagents")
  )
    return true;

  if (Array.isArray(tags)) {
    if (
      tags.some((t) =>
        ["inferencex", "agentx", "trace", "subagents"].includes(
          t.toLowerCase(),
        ),
      )
    )
      return true;
  } else if (tags && typeof tags === "object") {
    const vals = Object.values(tags).map((v) => String(v).toLowerCase());
    const keys = Object.keys(tags).map((k) => k.toLowerCase());
    if (
      keys.some((k) =>
        ["inferencex", "agentx", "trace", "subagents"].includes(k),
      )
    )
      return true;
    if (
      vals.some((v) =>
        ["inferencex", "agentx", "trace", "subagents"].includes(v),
      )
    )
      return true;
  }
  return false;
}

// ============================================================================
// Baseline / Regression — shared threshold + pure classifier
// ============================================================================

/** A run regresses when latency_p99 is this much WORSE, or overall_rps this much
 * LOWER, than its context's baseline. Shared between Runs list, Run Detail, and
 * the vitest coverage in benchmark-utils.test.ts. */
export const REGRESSION_THRESHOLD_PCT = 10;

export type RegressionStatus =
  | "baseline"
  | "regression"
  | "improvement"
  | "neutral"
  | null;

export interface RegressionInput {
  is_baseline?: boolean;
  latency_p99?: number | null;
  overall_rps?: number | null;
  baseline_latency_p99?: number | null;
  baseline_overall_rps?: number | null;
}

/**
 * Classify a completed run against its (target, scenario/config) baseline.
 * Returns null when the run has no baseline context to compare against —
 * callers must render no badge in that case (never a false "neutral").
 */
export function getRegressionStatus(run: RegressionInput): RegressionStatus {
  if (run.is_baseline) return "baseline";

  const hasLatency =
    run.baseline_latency_p99 != null && run.latency_p99 != null;
  const hasRps = run.baseline_overall_rps != null && run.overall_rps != null;
  if (!hasLatency && !hasRps) return null;

  const factor = REGRESSION_THRESHOLD_PCT / 100;
  const latencyWorse =
    hasLatency && run.latency_p99! > run.baseline_latency_p99! * (1 + factor);
  const rpsWorse =
    hasRps && run.overall_rps! < run.baseline_overall_rps! * (1 - factor);
  if (latencyWorse || rpsWorse) return "regression";

  const latencyBetter =
    hasLatency && run.latency_p99! < run.baseline_latency_p99! * (1 - factor);
  const rpsBetter =
    hasRps && run.overall_rps! > run.baseline_overall_rps! * (1 + factor);
  if (latencyBetter || rpsBetter) return "improvement";

  return "neutral";
}

// ============================================================================
// Format Helpers
// ============================================================================

export function fmtDuration(s: number | null | undefined): string {
  if (!s) return "—";
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
}

export function fmtLatency(s: number | null | undefined): string {
  if (s == null) return "—";
  if (s < 0.001) return `${(s * 1_000_000).toFixed(0)}µs`;
  if (s < 1) return `${(s * 1000).toFixed(1)}ms`;
  return `${s.toFixed(2)}s`;
}

export function fmtLatencyMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return "—";
  return `${ms.toFixed(1)} ms`;
}

export interface SimulatorSelectionState {
  engine: "llm-d-sim" | "nvidia-dynamo-mocker";
  modelPreset: "nano" | "small" | "medium" | "large" | "frontier" | "custom";
  customModel: string;
  hfTokenSecret: string;
  hardwareProfile: string;
  speedupRatio: string;
  kvCacheSize: string;
  prefillOverheadMs: string;
  prefillPerTokenMs: string;
  itlMs: string;
}

export const DEFAULT_SIMULATOR_SELECTION: SimulatorSelectionState = {
  engine: "llm-d-sim",
  modelPreset: "large",
  customModel: "",
  hfTokenSecret: "",
  hardwareProfile: "H100",
  speedupRatio: "1.0",
  kvCacheSize: "4096",
  prefillOverheadMs: "65",
  prefillPerTokenMs: "4",
  itlMs: "22",
};

export function parseBnkMajorMinorPatch(
  raw?: string | null,
): [number, number, number] | null {
  if (!raw) return null;
  const m = /(\d+)\.(\d+)(?:\.(\d+|x))?/.exec(raw.trim());
  if (!m) return null;
  const maj = Number(m[1]);
  const min = Number(m[2]);
  const pat = m[3] && m[3] !== "x" ? Number(m[3]) : 0;
  return [maj, min, pat];
}

export function checkBnkVersionSupport(
  bnkTarget: string,
  detectedClusterVersion: string | null | undefined,
  opts: {
    requiresEpp?: boolean;
    requiresVirtualKey?: boolean;
    pickerAb?: boolean;
    minBnkVersion?: string | null;
  },
): { supported: boolean; effectiveVersion: string | null; reason?: string } {
  const effective =
    bnkTarget && bnkTarget !== "auto"
      ? bnkTarget
      : (detectedClusterVersion ?? null);
  const verTuple = parseBnkMajorMinorPatch(effective);
  if (!verTuple) {
    return { supported: true, effectiveVersion: effective };
  }
  const [maj, min, pat] = verTuple;
  if (
    (maj < 2 || (maj === 2 && min < 4)) &&
    (opts.requiresEpp || opts.requiresVirtualKey || opts.pickerAb)
  ) {
    return {
      supported: false,
      effectiveVersion: effective,
      reason: `BNK ${effective} supports TMM Baseline routing only; F5EPP and AIGateway require BNK 2.4+.`,
    };
  }
  const minTuple = parseBnkMajorMinorPatch(opts.minBnkVersion);
  if (
    minTuple &&
    (maj < minTuple[0] ||
      (maj === minTuple[0] && min < minTuple[1]) ||
      (maj === minTuple[0] && min === minTuple[1] && pat < minTuple[2]))
  ) {
    return {
      supported: false,
      effectiveVersion: effective,
      reason: `Requires BNK ${opts.minBnkVersion}+ (selected/detected BNK ${effective}).`,
    };
  }
  if (opts.pickerAb && maj === 2 && min === 4 && pat < 3) {
    return {
      supported: false,
      effectiveVersion: effective,
      reason: `linear-weighted-picker A/B requires BNK 2.4.3+ (selected/detected BNK ${effective}).`,
    };
  }
  return { supported: true, effectiveVersion: effective };
}

export function fmtNum(n: number | null | undefined, decimals = 1): string {
  if (n == null) return "—";
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return n.toFixed(decimals);
}

export function fmtTokens(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return n.toLocaleString();
}

export function fmtPct(n: number | null | undefined): string {
  if (n == null) return "—";
  return `${n.toFixed(1)}%`;
}

// ============================================================================
// Utility Helpers
// ============================================================================

/**
 * Target picker label. Target names are unique per cluster and cluster names
 * only per project, so the cluster id disambiguates across projects.
 */
export function targetOptionLabel(
  t: Pick<BenchmarkTarget, "name" | "cluster_id" | "cluster_name">,
): string {
  return `${t.name} (${t.cluster_name ? `${t.cluster_name} ` : "cluster "}#${t.cluster_id})`;
}

/** Download helper — creates a Blob and triggers download */
export function downloadJson(data: object, filename: string) {
  const blob = new Blob([JSON.stringify(data, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}
