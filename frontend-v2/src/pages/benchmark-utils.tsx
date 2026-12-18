/**
 * Benchmark badge and presentation components.
 * Pure constants, formatting, and calculation helpers live in benchmark-constants.ts.
 */
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Server,
  Anchor,
  TrendingUp,
  TrendingDown,
  BrainCircuit,
  Activity,
  Cpu,
  CheckCircle2,
  AlertTriangle,
  XCircle,
  MinusCircle,
} from "lucide-react";
import {
  PROXY_LABELS,
  getRoutingEngine,
  isInferenceX,
  getRegressionStatus,
  type RegressionInput,
  type SimulatorSelectionState,
} from "./benchmark-constants";
import type {
  SimulatorModelTier,
  SimulatorPresetsResponse,
  ValidationStep,
} from "@/types";
import { isSimulated } from "./benchmark-labels";

// ============================================================================
// Badge Components
// ============================================================================

export { StatusBadge } from "@/components/ui/StatusBadge";

export function ProxyBadge({
  proxy,
  className,
}: {
  proxy: string;
  className?: string;
}) {
  const isF5Epp = proxy === "f5-bnk-epp";
  const isF5 = proxy.startsWith("f5-bnk") || proxy === "f5-aigateway";
  const label = PROXY_LABELS[proxy] || proxy;
  return (
    <Badge
      variant="outline"
      className={cn(
        "gap-1.5 text-xs whitespace-nowrap font-medium",
        isF5Epp
          ? "border-primary/40 bg-primary/10 text-primary"
          : isF5
            ? "border-warning/40 bg-warning/10 text-warning"
            : "border-border bg-muted/40 text-foreground",
        className,
      )}
    >
      <Server className="h-3 w-3 shrink-0 opacity-70" />
      {label}
    </Badge>
  );
}

export function RoutingEngineBadge({
  proxy,
  className,
}: {
  proxy: string;
  className?: string;
}) {
  const engine = getRoutingEngine(proxy);
  const isF5Epp = engine.tag === "f5-epp";
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className={cn(
              "cursor-help inline-flex items-center px-1.5 py-0.5 rounded text-2xs font-medium border whitespace-nowrap transition-colors",
              isF5Epp
                ? "border-primary/30 bg-primary/10 text-primary font-semibold"
                : "border-border/60 bg-muted/50 text-muted-foreground hover:text-foreground hover:border-border",
              className,
            )}
          >
            {engine.shortLabel}
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs max-w-xs p-2.5">
          <p className="font-semibold text-foreground mb-0.5">{engine.label}</p>
          <p className="text-muted-foreground text-2xs leading-relaxed">
            {engine.description}
          </p>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export function SimulatedGpuBadge({
  tags,
  isSimulatedGpu,
  className,
}: {
  tags?: Record<string, unknown> | null;
  isSimulatedGpu?: boolean | null;
  className?: string;
}) {
  if (!isSimulated(tags, isSimulatedGpu)) return null;
  const engine = String(
    tags?.simulator_engine ?? tags?.model_server ?? "llm-d-sim",
  );
  return (
    <Badge
      variant="outline"
      className={cn(
        "border-info/40 bg-info/10 text-info gap-1 text-2xs whitespace-nowrap",
        className,
      )}
      title={`Simulated GPU Timing (${engine}) — Routing & KV-Cache Behavior Validated`}
    >
      <Cpu className="h-3 w-3 shrink-0" />
      Simulated GPU
    </Badge>
  );
}

export function SimulatedGpuBanner({
  tags,
  isSimulatedGpu,
  className,
}: {
  tags?: Record<string, unknown> | null;
  isSimulatedGpu?: boolean | null;
  className?: string;
}) {
  if (!isSimulated(tags, isSimulatedGpu)) return null;
  const rawEngine = String(
    tags?.simulator_engine ?? tags?.model_server ?? "llm-d-sim",
  );
  const rawImage = typeof tags?.simulator_image === "string" ? tags.simulator_image : "";
  const imageVersion = rawImage.includes(":") ? rawImage.split(":").pop() : "";
  const baseName =
    rawEngine === "nvidia-dynamo-mocker"
      ? "NVIDIA Dynamo Mocker"
      : "llm-d-inference-sim";
  const engineLabel = imageVersion ? `${baseName} (${imageVersion})` : baseName;
  return (
    <div
      data-testid="simulated-gpu-banner"
      className={cn(
        "flex items-start gap-2.5 rounded-lg border border-info/30 bg-info/10 px-4 py-2.5 text-xs text-foreground",
        className,
      )}
    >
      <Cpu className="h-4 w-4 text-info shrink-0 mt-0.5" />
      <div>
        <p className="font-semibold text-info">
          Simulated GPU Timing (Routing &amp; KV-Cache Behavior Validated)
        </p>
        <p className="text-muted-foreground mt-0.5">
          Served by CPU-only KV-event simulator ({engineLabel}). Prefix-cache
          routing, ZMQ KV block-hash locality, and gateway overhead are real;
          token generation cadence is simulated.
        </p>
      </div>
    </div>
  );
}

export function BenchmarkMethodologyBadge({
  scenarioKey,
  configSnapshot,
  tags,
  className,
}: {
  scenarioKey?: string | null;
  configSnapshot?: Record<string, unknown> | null;
  tags?: Record<string, string> | string[] | null;
  className?: string;
}) {
  const isInfX = isInferenceX(scenarioKey, configSnapshot, tags);
  if (isInfX) {
    return (
      <Badge
        variant="outline"
        className={cn(
          "bg-primary/10 text-foreground border-primary/30 gap-1.5 font-medium whitespace-nowrap text-2xs",
          className,
        )}
        title="InferenceX AgentX Benchmark (Agentic trace-driven evaluation with Claude Code multi-turn session trees, 128k context, and KV cache reuse)"
      >
        <BrainCircuit className="h-3 w-3 text-primary" />
        InferenceX AgentX
      </Badge>
    );
  }
  return (
    <Badge
      variant="outline"
      className={cn(
        "bg-muted/50 text-muted-foreground border-border gap-1.5 font-medium whitespace-nowrap text-2xs",
        className,
      )}
      title="AIPerf Synthetic Benchmark (Standard fixed ISL/OSL synthetic concurrency sweep)"
    >
      <Activity className="h-3 w-3 text-muted-foreground" />
      AIPerf Synthetic
    </Badge>
  );
}

export function RegressionBadge({ run }: { run: RegressionInput }) {
  const status = getRegressionStatus(run);
  if (!status || status === "neutral") return null;

  if (status === "baseline") {
    return (
      <Badge variant="info" className="gap-1">
        <Anchor className="h-3 w-3" />
        Baseline
      </Badge>
    );
  }
  if (status === "regression") {
    return (
      <Badge variant="destructive" className="gap-1">
        <TrendingDown className="h-3 w-3" />
        Regression
      </Badge>
    );
  }
  return (
    <Badge variant="success" className="gap-1">
      <TrendingUp className="h-3 w-3" />
      Improved
    </Badge>
  );
}

// ============================================================================
// /catalog-style BNK Target Version Select
// ============================================================================

export function BnkVersionTargetSelect({
  value,
  onChange,
  detectedVersion,
  releaseVersions = [],
  className,
}: {
  value: string;
  onChange: (next: string) => void;
  detectedVersion?: string | null;
  releaseVersions?: string[];
  className?: string;
}) {
  const versions = Array.from(
    new Set(
      [...releaseVersions, "2.4.3", "2.4.1", "2.3.0"]
        .map((v) => v.trim())
        .filter(Boolean),
    ),
  );
  return (
    <Select value={value || "auto"} onValueChange={onChange}>
      <SelectTrigger
        aria-label="BNK Target Version"
        data-testid="bnk-version-target-select"
        className={cn(
          "h-8 min-w-[210px] w-auto rounded-md border border-border bg-card px-2.5 text-xs font-mono",
          className,
        )}
      >
        <SelectValue placeholder="BNK Target Version" />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="auto" className="text-xs font-mono">
          Auto — match cluster
          {detectedVersion ? ` (Detected: BNK ${detectedVersion})` : ""} ★
        </SelectItem>
        {versions.map((ver) => (
          <SelectItem key={ver} value={ver} className="text-xs font-mono">
            BNK {ver}
            {ver.startsWith("2.3")
              ? " (TMM Baseline)"
              : ver === "2.4.1"
                ? " (F5EPP hcl-picker)"
                : ver.startsWith("2.4.3") || ver.startsWith("2.5")
                  ? " (F5EPP + Dynamo + Picker)"
                  : ""}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

// ============================================================================
// Structured 3-Step Validate Stepper & Shared Simulator Preset Selector
// ============================================================================

export function ValidationStepsPanel({
  steps,
  detectedModels,
  className,
}: {
  steps?: ValidationStep[] | null;
  detectedModels?: string[] | null;
  className?: string;
}) {
  if (!steps || steps.length === 0) return null;
  return (
    <div
      data-testid="validation-steps-panel"
      className={cn(
        "rounded-lg border border-border bg-muted/20 p-3 space-y-2 text-xs",
        className,
      )}
    >
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <span className="font-semibold text-foreground text-2xs uppercase tracking-wider">
          3-Step Validation Preflight
        </span>
        {detectedModels && detectedModels.length > 0 && (
          <span className="text-2xs text-muted-foreground font-mono">
            Models: {detectedModels.join(", ")}
          </span>
        )}
      </div>
      <div className="space-y-1.5">
        {steps.map((s) => {
          const icon =
            s.status === "ok" ? (
              <CheckCircle2 className="h-3.5 w-3.5 text-success shrink-0 mt-0.5" />
            ) : s.status === "error" ? (
              <XCircle className="h-3.5 w-3.5 text-destructive shrink-0 mt-0.5" />
            ) : s.status === "warn" ? (
              <AlertTriangle className="h-3.5 w-3.5 text-warning shrink-0 mt-0.5" />
            ) : (
              <MinusCircle className="h-3.5 w-3.5 text-muted-foreground shrink-0 mt-0.5" />
            );
          return (
            <div
              key={s.step}
              className="flex items-start gap-2 rounded border border-border/60 bg-card/60 px-2.5 py-1.5"
            >
              {icon}
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-foreground">
                    {s.step}. {s.title}
                  </span>
                  {s.latency_ms != null && (
                    <span className="text-2xs font-mono text-muted-foreground shrink-0">
                      {s.latency_ms.toFixed(0)} ms
                    </span>
                  )}
                </div>
                <p className="text-2xs text-muted-foreground break-words">
                  {s.detail}
                </p>
                {s.remediation && (
                  <p className="text-2xs text-warning font-medium">
                    Remediation: {s.remediation}
                  </p>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

const FALLBACK_MODEL_PRESETS = [
  {
    key: "large" as const,
    label: "Large (70B–72B)",
    model: "Qwen/Qwen2.5-72B-Instruct",
    prefill_overhead_ms: 65,
    prefill_per_token_ms: 4,
    inter_token_latency_ms: 22,
    kv_cache_size: 4096,
    default_hardware_profile: "H100",
    is_default: true,
  },
  {
    key: "small" as const,
    label: "Small (7B–8B)",
    model: "Qwen/Qwen2.5-7B-Instruct",
    prefill_overhead_ms: 18,
    prefill_per_token_ms: 0.6,
    inter_token_latency_ms: 8,
    kv_cache_size: 16384,
    default_hardware_profile: "H100",
    is_default: false,
  },
  {
    key: "medium" as const,
    label: "Medium (32B)",
    model: "Qwen/Qwen2.5-32B-Instruct",
    prefill_overhead_ms: 35,
    prefill_per_token_ms: 2,
    inter_token_latency_ms: 14,
    kv_cache_size: 8192,
    default_hardware_profile: "H100",
    is_default: false,
  },
  {
    key: "frontier" as const,
    label: "Frontier MoE (235B+)",
    model: "Qwen/Qwen3-235B-A22B",
    prefill_overhead_ms: 95,
    prefill_per_token_ms: 6,
    inter_token_latency_ms: 28,
    kv_cache_size: 2048,
    default_hardware_profile: "H200",
    is_default: false,
  },
  {
    key: "nano" as const,
    label: "Nano Smoke-Test (0.6B)",
    model: "Qwen/Qwen3-0.6B",
    prefill_overhead_ms: 8,
    prefill_per_token_ms: 0.2,
    inter_token_latency_ms: 4,
    kv_cache_size: 32768,
    default_hardware_profile: "A100",
    is_default: false,
  },
  {
    key: "custom" as const,
    label: "Custom Model ID",
    model: "",
    prefill_overhead_ms: 65,
    prefill_per_token_ms: 4,
    inter_token_latency_ms: 22,
    kv_cache_size: 4096,
    default_hardware_profile: "H100",
    is_default: false,
  },
];

export function SimulatorConfigFields({
  value,
  onChange,
  presetsCatalog,
}: {
  value: SimulatorSelectionState;
  onChange: (next: SimulatorSelectionState) => void;
  presetsCatalog?: SimulatorPresetsResponse | null;
}) {
  const presets = presetsCatalog?.model_presets?.length
    ? presetsCatalog.model_presets
    : FALLBACK_MODEL_PRESETS;
  const hwProfiles = presetsCatalog?.hardware_profiles?.length
    ? presetsCatalog.hardware_profiles
    : [
        { key: "H100", gpu_family: "H100", label: "NVIDIA H100 SXM (80GB)", is_default: true },
        { key: "H200", gpu_family: "H200", label: "NVIDIA H200 SXM (141GB)", is_default: false },
        { key: "B200", gpu_family: "B200", label: "NVIDIA Blackwell B200 (192GB)", is_default: false },
        { key: "A100", gpu_family: "A100", label: "NVIDIA A100 SXM (80GB)", is_default: false },
      ];
  const engines = presetsCatalog?.engines ?? [];
  const llmdImg = engines.find((e) => e.key === "llm-d-sim")?.default_image;
  const dynImg = engines.find((e) => e.key === "nvidia-dynamo-mocker")?.default_image;
  const llmdVer = llmdImg?.includes(":") ? llmdImg.split(":").pop() : null;
  const dynVer = dynImg?.includes(":") ? dynImg.split(":").pop() : null;

  const handlePresetChange = (tier: SimulatorModelTier) => {
    const found = presets.find((p) => p.key === tier);
    onChange({
      ...value,
      modelPreset: tier,
      hardwareProfile: found?.default_hardware_profile || value.hardwareProfile || "H100",
      kvCacheSize: found ? String(found.kv_cache_size) : value.kvCacheSize,
      prefillOverheadMs: found ? String(found.prefill_overhead_ms) : value.prefillOverheadMs,
      prefillPerTokenMs: found ? String(found.prefill_per_token_ms) : value.prefillPerTokenMs,
      itlMs: found ? String(found.inter_token_latency_ms) : value.itlMs,
    });
  };

  return (
    <div className="space-y-3 text-xs">
      <div className="space-y-1.5">
        <Label className="text-xs">Simulator Engine</Label>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <button
            type="button"
            onClick={() => onChange({ ...value, engine: "llm-d-sim" })}
            className={cn(
              "rounded-md border p-2.5 text-left space-y-1 transition-colors",
              value.engine === "llm-d-sim"
                ? "border-primary bg-card font-medium ring-1 ring-primary/30"
                : "border-border bg-card/50 hover:bg-muted/30",
            )}
          >
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-foreground">
                llm-d-inference-sim
              </span>
              <Badge variant="success" className="text-2xs">
                {llmdVer ? `${llmdVer} · Default` : "ZMQ KV · Default"}
              </Badge>
            </div>
            <p className="text-2xs text-muted-foreground">
              Fast CPU-only KV-cache simulator emitting native ZMQ{" "}
              <code className="font-mono">:20080</code> block-hash events.
            </p>
          </button>

          <button
            type="button"
            onClick={() => onChange({ ...value, engine: "nvidia-dynamo-mocker" })}
            className={cn(
              "rounded-md border p-2.5 text-left space-y-1 transition-colors",
              value.engine === "nvidia-dynamo-mocker"
                ? "border-primary bg-card font-medium ring-1 ring-primary/30"
                : "border-border bg-card/50 hover:bg-muted/30",
            )}
          >
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-foreground">
                NVIDIA Dynamo Mocker
              </span>
              <Badge variant="info" className="text-2xs">
                {dynVer || "ZMQ mode"}
              </Badge>
            </div>
            <p className="text-2xs text-muted-foreground">
              Hardware-profiled GPU prefill/decode mocker (ZMQ mode) with
              selectable GPU family &amp; speedup ratio.
            </p>
          </button>
        </div>
      </div>

      <div className="space-y-1.5">
        <Label className="text-xs">Simulated Model Size Tier</Label>
        <Select
          value={value.modelPreset}
          onValueChange={(v) => handlePresetChange(v as SimulatorModelTier)}
        >
          <SelectTrigger
            data-testid="simulator-model-preset-select"
            className="h-8 text-xs"
          >
            <SelectValue placeholder="Select simulated model size tier…" />
          </SelectTrigger>
          <SelectContent>
            {presets.map((p) => (
              <SelectItem key={p.key} value={p.key} className="text-xs">
                {p.label}
                {p.model ? ` — ${p.model}` : ""}
                {p.key === "large" ? " ★ Default" : ""}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {value.modelPreset === "custom" && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <div className="space-y-1">
            <Label className="text-2xs">Custom HuggingFace Model ID</Label>
            <Input
              value={value.customModel}
              onChange={(e) =>
                onChange({ ...value, customModel: e.target.value })
              }
              placeholder="e.g. NousResearch/Hermes-3-Llama-3.1-70B"
              className="h-8 text-xs font-mono"
            />
          </div>
          <div className="space-y-1">
            <Label className="text-2xs">
              HF Token K8s Secret Name (optional, gated repos)
            </Label>
            <Input
              value={value.hfTokenSecret}
              onChange={(e) =>
                onChange({ ...value, hfTokenSecret: e.target.value })
              }
              placeholder="e.g. hf-token-secret"
              className="h-8 text-xs font-mono"
            />
          </div>
        </div>
      )}

      {value.engine === "nvidia-dynamo-mocker" && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <div className="space-y-1">
            <Label className="text-2xs">GPU Hardware Profile</Label>
            <Select
              value={value.hardwareProfile || "H100"}
              onValueChange={(v) => onChange({ ...value, hardwareProfile: v })}
            >
              <SelectTrigger className="h-8 text-xs font-mono">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {hwProfiles.map((hp) => (
                  <SelectItem
                    key={hp.key}
                    value={hp.key}
                    className="text-xs font-mono"
                  >
                    {hp.key} — {hp.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <Label className="text-2xs">Speedup Ratio</Label>
            <Input
              type="number"
              step="0.5"
              min="0.1"
              value={value.speedupRatio}
              onChange={(e) =>
                onChange({ ...value, speedupRatio: e.target.value })
              }
              className="h-8 text-xs font-mono"
            />
          </div>
        </div>
      )}

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-1">
        <div className="space-y-1">
          <Label className="text-2xs text-muted-foreground">
            Prefill Overhead (ms)
          </Label>
          <Input
            type="number"
            min="1"
            value={value.prefillOverheadMs}
            onChange={(e) =>
              onChange({ ...value, prefillOverheadMs: e.target.value })
            }
            className="h-7 text-xs font-mono"
          />
        </div>
        <div className="space-y-1">
          <Label className="text-2xs text-muted-foreground">
            Prefill / Token (ms)
          </Label>
          <Input
            type="number"
            step="0.1"
            min="0.1"
            value={value.prefillPerTokenMs}
            onChange={(e) =>
              onChange({ ...value, prefillPerTokenMs: e.target.value })
            }
            className="h-7 text-xs font-mono"
          />
        </div>
        <div className="space-y-1">
          <Label className="text-2xs text-muted-foreground">ITL (ms)</Label>
          <Input
            type="number"
            min="1"
            value={value.itlMs}
            onChange={(e) => onChange({ ...value, itlMs: e.target.value })}
            className="h-7 text-xs font-mono"
          />
        </div>
        <div className="space-y-1">
          <Label className="text-2xs text-muted-foreground">
            KV Cache Blocks
          </Label>
          <Input
            type="number"
            min="64"
            value={value.kvCacheSize}
            onChange={(e) =>
              onChange({ ...value, kvCacheSize: e.target.value })
            }
            className="h-7 text-xs font-mono"
          />
        </div>
      </div>
    </div>
  );
}
