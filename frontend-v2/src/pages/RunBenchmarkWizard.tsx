/**
 * RunBenchmarkWizard — Guided 4-Step Easy Setup & Run Wizard (v4.11.0).
 *
 * Step 1: Pick Cluster (live readiness: BNK version, VIPs, F5EPP, GPUs, simulator, agents)
 * Step 2: Pick Agent (1-click Zero-SSH In-Cluster Agent w/ optional Multus OR External Host + scoped token)
 * Step 3: Pick Benchmark Blueprint (curated or saved profile + 1-click A/B F5EPP vs Baseline toggle)
 * Step 4: "Do you have GPUs?" — Yes (GPU / AIGateway / Custom VIP + Virtual Key + 3-Step Validate)
 *         vs No (CPU-only GPU Simulator: llm-d-sim OR nvidia-dynamo-mocker with Small-to-Frontier presets)
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  History,
  Loader2,
  Play,
  AlertTriangle,
  RefreshCw,
  SlidersHorizontal,
  Server,
  Rocket,
  Sparkles,
  Cpu,
  CheckCircle2,
  GitCompare,
  KeyRound,
  Search,
  Copy,
} from "lucide-react";
import { cn } from "@/lib/utils";
import {
  useBenchmarkTargets,
  useBenchmarkAgents,
  useBenchmarkBlueprints,
  useBenchmarkRuns,
  useClusterBenchmarkReadiness,
  useCreateBenchmarkTarget,
  useDeployGpuSimulator,
  useDeployInClusterAgent,
  useDiscoverTargets,
  useMintBenchmarkAgentToken,
  useRunBenchmarkBlueprint,
  useSimulatorPresets,
  useTriggerRun,
  useRunScenario,
  useValidateBenchmarkTarget,
} from "@/hooks/useBenchmarks";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useDeployableReleases } from "@/hooks/useBareMetal";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import { parseApiError } from "@/lib/error-handler";
import { AiperfSettingsEditor } from "./AiperfSettingsEditor";
import {
  checkBnkVersionSupport,
  DEFAULT_SIMULATOR_SELECTION,
  type SimulatorSelectionState,
} from "./benchmark-constants";
import {
  BnkVersionTargetSelect,
  SimulatorConfigFields,
  ValidationStepsPanel,
} from "./benchmark-utils";
import {
  RUN_DEFAULTS,
  effectiveSettings,
  diffOverrides,
  type WizardStep,
} from "./run-benchmark-wizard-logic";
import type { SetupSection } from "./benchmark-runs-view";
import type { BenchmarkBlueprintItem } from "@/types";

export interface RunBenchmarkWizardLaunchResult {
  runId?: number;
  groupId?: number;
  compareRunIds?: number[];
}

interface RunBenchmarkWizardProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onLaunched: (result: RunBenchmarkWizardLaunchResult) => void;
  onGoToSetup: (section: SetupSection) => void;
  initialReRunLast?: boolean;
  initialClusterId?: number;
  initialBlueprintKey?: string;
  initialBnkVersionTarget?: string;
  projectId?: number | null;
}

export function RunBenchmarkWizard({
  open,
  onOpenChange,
  onLaunched,
  onGoToSetup,
  initialReRunLast,
  initialClusterId,
  initialBlueprintKey,
  initialBnkVersionTarget,
  projectId,
}: RunBenchmarkWizardProps) {
  const { isOperator: canWrite } = useRole();
  const [step, setStep] = useState<WizardStep>(1);
  const [clusterId, setClusterId] = useState<number | null>(
    initialClusterId ?? null,
  );
  const [agentMode, setAgentMode] = useState<"incluster" | "external">(
    "incluster",
  );
  const [externalAgentId, setExternalAgentId] = useState<number | null>(null);
  const [multusNetwork, setMultusNetwork] = useState("");
  const [showMultusInput, setShowMultusInput] = useState(false);
  const [mintedTokenCmd, setMintedTokenCmd] = useState<string | null>(null);
  const [copiedTokenCmd, setCopiedTokenCmd] = useState(false);

  const [blueprintKey, setBlueprintKey] = useState<string>(
    initialBlueprintKey || "f5-bnk-epp-prefix-cache-ab",
  );
  const [bnkVersionTarget, setBnkVersionTarget] = useState<string>(
    initialBnkVersionTarget || "auto",
  );
  const [abCompare, setAbCompare] = useState<boolean>(true);
  const [pickerPrefixWeight, setPickerPrefixWeight] = useState("4.0");
  const [pickerQueueWeight, setPickerQueueWeight] = useState("2.0");
  const [pickerKvWeight, setPickerKvWeight] = useState("2.0");
  const [runLabel, setRunLabel] = useState("");
  const [overrides, setOverrides] = useState<Record<string, unknown>>({});
  const [settingsOpen, setSettingsOpen] = useState(false);

  const [hasGpus, setHasGpus] = useState<"yes" | "no">("no");
  const [targetSource, setTargetSource] = useState<"existing" | "custom">(
    "existing",
  );
  const [targetId, setTargetId] = useState<number | null>(null);
  const [customUrl, setCustomUrl] = useState("");
  const [customModel, setCustomModel] = useState("Qwen/Qwen2.5-72B-Instruct");
  const [virtualKey, setVirtualKey] = useState("");

  const [simState, setSimState] = useState<SimulatorSelectionState>(
    DEFAULT_SIMULATOR_SELECTION,
  );
  const [autoPatchEppNs, setAutoPatchEppNs] = useState(true);

  const [launchError, setLaunchError] = useState<string | null>(null);
  const submittingRef = useRef(false);

  const { data: clustersData } = useAllClusters();
  const { data: releases = [] } = useDeployableReleases();
  const { data: simPresetsCatalog } = useSimulatorPresets(open);
  const { states: connectivityStates } = useConnectivity();
  const clusters = useMemo(() => {
    const all = clustersData?.clusters ?? [];
    return projectId != null
      ? all.filter((c) => c.project_id === projectId)
      : all;
  }, [clustersData?.clusters, projectId]);

  const isClusterOffline = useCallback(
    (cid: number | null | undefined) =>
      cid != null &&
      connectivityStates[reachabilityKey("cluster", cid)]?.state ===
        "unreachable",
    [connectivityStates],
  );

  // Auto-select first reachable cluster when opening
  useEffect(() => {
    if (!open) return;
    if (initialClusterId != null && !isClusterOffline(initialClusterId)) {
      setClusterId(initialClusterId);
      return;
    }
    if (clusterId == null || isClusterOffline(clusterId)) {
      const firstReachable = clusters.find((c) => !isClusterOffline(c.id));
      if (firstReachable) setClusterId(firstReachable.id);
    }
  }, [open, initialClusterId, clusters, clusterId, isClusterOffline]);

  const { data: readiness, isLoading: readinessLoading } =
    useClusterBenchmarkReadiness(
      clusterId ?? undefined,
      open && clusterId != null && !isClusterOffline(clusterId),
    );

  // Sync GPU vs Simulator default when cluster readiness arrives
  useEffect(() => {
    if (!readiness) return;
    if (readiness.simulator_deployed) {
      setHasGpus("no");
      if (
        readiness.simulator_engine === "nvidia-dynamo-mocker" ||
        readiness.simulator_engine === "llm-d-sim"
      ) {
        const eng = readiness.simulator_engine;
        setSimState((prev) => ({ ...prev, engine: eng }));
      }
    } else if (
      readiness.gpu_capacity > 0 ||
      (readiness.ai_gateways?.length ?? 0) > 0
    ) {
      setHasGpus("yes");
    } else {
      setHasGpus("no");
    }
  }, [readiness]);

  const {
    data: agents,
    refetch: refetchAgents,
    isFetching: isFetchingAgents,
  } = useBenchmarkAgents(clusterId ? { cluster_id: clusterId } : undefined);

  const connectedExternalAgents = useMemo(
    () =>
      (agents ?? []).filter((a) => {
        const tags = a.tags as Record<string, unknown> | null;
        return (
          (a.status === "connected" || a.status === "running") &&
          tags?.mode !== "incluster" &&
          tags?.agent_mode !== "incluster" &&
          tags?.builtin !== true &&
          a.name !== "forge-local"
        );
      }),
    [agents],
  );

  const inClusterConnectedAgent = useMemo(
    () =>
      (agents ?? []).find((a) => {
        const tags = a.tags as Record<string, unknown> | null;
        return (
          (a.status === "connected" || a.status === "running") &&
          (tags?.mode === "incluster" ||
            tags?.agent_mode === "incluster" ||
            a.infra === "kubernetes") &&
          (a.cluster_id == null || a.cluster_id === clusterId)
        );
      }),
    [agents, clusterId],
  );

  useEffect(() => {
    if (
      externalAgentId == null &&
      connectedExternalAgents.length > 0 &&
      !inClusterConnectedAgent
    ) {
      setExternalAgentId(connectedExternalAgents[0].id);
    }
  }, [externalAgentId, connectedExternalAgents, inClusterConnectedAgent]);

  const { data: blueprintsResp } = useBenchmarkBlueprints(
    clusterId ? { cluster_id: clusterId } : undefined,
  );
  const blueprints = useMemo(
    () => blueprintsResp?.blueprints ?? [],
    [blueprintsResp?.blueprints],
  );

  useEffect(() => {
    if (!open) return;
    if (initialBlueprintKey) {
      setBlueprintKey(initialBlueprintKey);
      const found = blueprints.find((b) => b.key === initialBlueprintKey);
      if (found) setAbCompare(found.recommended_ab);
    } else if (
      blueprints.length > 0 &&
      !blueprints.some((b) => b.key === blueprintKey)
    ) {
      setBlueprintKey(blueprints[0].key);
      setAbCompare(blueprints[0].recommended_ab);
    }
  }, [open, initialBlueprintKey, blueprints, blueprintKey]);

  const selectedBlueprint: BenchmarkBlueprintItem | undefined = useMemo(
    () => blueprints.find((b) => b.key === blueprintKey),
    [blueprints, blueprintKey],
  );

  const { data: targetsData } = useBenchmarkTargets(
    clusterId ? { cluster_id: clusterId } : undefined,
  );
  const clusterTargets = useMemo(
    () => targetsData?.targets ?? [],
    [targetsData?.targets],
  );

  useEffect(() => {
    if (clusterTargets.length > 0 && targetId == null) {
      setTargetId(clusterTargets[0].id);
    } else if (
      targetId != null &&
      !clusterTargets.some((t) => t.id === targetId)
    ) {
      setTargetId(clusterTargets[0]?.id ?? null);
    }
  }, [clusterTargets, targetId]);

  const { data: lastCompletedData } = useBenchmarkRuns({
    status: "completed",
    cluster_id: clusterId ?? undefined,
    limit: 1,
    pollingEnabled: false,
  });
  const lastCompletedRun = lastCompletedData?.runs?.[0];

  const deployInCluster = useDeployInClusterAgent();
  const deploySimulator = useDeployGpuSimulator();
  const discoverTargets = useDiscoverTargets();
  const createTarget = useCreateBenchmarkTarget();
  const validateTarget = useValidateBenchmarkTarget();
  const mintToken = useMintBenchmarkAgentToken();
  const runBlueprintMut = useRunBenchmarkBlueprint();
  const triggerRun = useTriggerRun();
  const runScenario = useRunScenario();

  const isLaunching =
    runBlueprintMut.isPending ||
    createTarget.isPending ||
    triggerRun.isPending ||
    runScenario.isPending;

  // Reset transient state on close
  useEffect(() => {
    if (!open) {
      setStep(1);
      setLaunchError(null);
      setSettingsOpen(false);
      setMintedTokenCmd(null);
      submittingRef.current = false;
    }
  }, [open]);

  // Handle "Re-run last" shortcut
  const handleReRunLast = useCallback(() => {
    if (!lastCompletedRun) return;
    if (
      lastCompletedRun.target_id != null &&
      lastCompletedRun.proxy_deployment_id != null
    ) {
      if (lastCompletedRun.scenario_key) {
        runScenario.mutate(
          {
            targetId: lastCompletedRun.target_id,
            proxyId: lastCompletedRun.proxy_deployment_id,
            data: {
              scenario_key: lastCompletedRun.scenario_key,
              agent_id: lastCompletedRun.agent_id ?? undefined,
              run_label: lastCompletedRun.run_label
                ? `${lastCompletedRun.run_label} (re-run)`
                : undefined,
            },
          },
          {
            onSuccess: (res) => {
              onLaunched({ groupId: res.run_group_id });
              onOpenChange(false);
            },
            onError: (err) => setLaunchError(parseApiError(err).message),
          },
        );
      } else {
        triggerRun.mutate(
          {
            targetId: lastCompletedRun.target_id,
            proxyId: lastCompletedRun.proxy_deployment_id,
            data: {
              config_id: lastCompletedRun.config_id ?? undefined,
              agent_id: lastCompletedRun.agent_id ?? undefined,
              run_label: lastCompletedRun.run_label
                ? `${lastCompletedRun.run_label} (re-run)`
                : undefined,
            },
          },
          {
            onSuccess: (res) => {
              onLaunched({ runId: res.run_id });
              onOpenChange(false);
            },
            onError: (err) => setLaunchError(parseApiError(err).message),
          },
        );
      }
    }
  }, [lastCompletedRun, runScenario, triggerRun, onLaunched, onOpenChange]);

  useEffect(() => {
    if (open && initialReRunLast && lastCompletedRun) {
      if (lastCompletedRun.cluster_id != null) {
        setClusterId(lastCompletedRun.cluster_id);
      }
      setStep(4);
    }
  }, [open, initialReRunLast, lastCompletedRun]);

  const baseSettings = useMemo(
    () =>
      (selectedBlueprint?.default_overrides as Record<string, unknown>) ?? {},
    [selectedBlueprint],
  );
  const editedSettings = useMemo(
    () => effectiveSettings(baseSettings, overrides),
    [baseSettings, overrides],
  );
  const changedKeys = Object.keys(overrides);

  const releaseVersions = useMemo(() => {
    const fromRel = releases
      .filter((r) => r.is_active !== false)
      .map((r) => r.bnk_manifest_version)
      .filter((v): v is string => typeof v === "string" && v.length > 0);
    return Array.from(
      new Set([...fromRel, ...(readiness?.available_bnk_versions ?? [])]),
    );
  }, [releases, readiness?.available_bnk_versions]);

  const bnkCapCheck = useMemo(
    () =>
      checkBnkVersionSupport(bnkVersionTarget, readiness?.bnk_version, {
        requiresEpp: selectedBlueprint?.requires_epp,
        requiresVirtualKey: selectedBlueprint?.requires_virtual_key,
        pickerAb: selectedBlueprint?.picker_ab,
        minBnkVersion: selectedBlueprint?.min_bnk_version,
      }),
    [bnkVersionTarget, readiness?.bnk_version, selectedBlueprint],
  );

  const canAdvance = useMemo(() => {
    if (step === 1) return clusterId != null && !isClusterOffline(clusterId);
    if (step === 2) {
      return agentMode === "incluster" || externalAgentId != null;
    }
    if (step === 3) return !!blueprintKey && bnkCapCheck.supported;
    if (step === 4) {
      if (hasGpus === "no") {
        return (
          simState.modelPreset !== "custom" || !!simState.customModel.trim()
        );
      }
      if (targetSource === "custom") {
        return !!customUrl.trim() && !!customModel.trim();
      }
      return targetId != null;
    }
    return false;
  }, [
    step,
    clusterId,
    isClusterOffline,
    agentMode,
    externalAgentId,
    blueprintKey,
    bnkCapCheck.supported,
    hasGpus,
    simState.modelPreset,
    simState.customModel,
    targetSource,
    customUrl,
    customModel,
    targetId,
  ]);

  const handleLaunch = async () => {
    if (!canWrite || isLaunching || submittingRef.current) return;
    if (clusterId == null) {
      setLaunchError("Select a reachable cluster first.");
      return;
    }
    setLaunchError(null);
    submittingRef.current = true;

    try {
      let resolvedTargetId = targetId;

      if (hasGpus === "yes" && targetSource === "custom") {
        const created = await createTarget.mutateAsync({
          name: `custom-${clusterId}-${Date.now().toString().slice(-5)}`,
          cluster_id: clusterId,
          llm_base_url: customUrl.trim(),
          llm_model: customModel.trim(),
          llm_namespace: "default",
          llm_endpoint: "/v1/chat/completions",
          proxy_namespace: "forge-benchmarks",
        });
        resolvedTargetId = created.id;
      }

      const parsedSpeedup = parseFloat(simState.speedupRatio);
      const isPickerAb = Boolean(selectedBlueprint?.picker_ab);
      const res = await runBlueprintMut.mutateAsync({
        blueprint_key: blueprintKey,
        cluster_id: clusterId,
        target_id: hasGpus === "yes" ? resolvedTargetId : undefined,
        ab_compare: isPickerAb ? true : abCompare,
        reset_prefix_cache: true,
        bnk_version_target: bnkVersionTarget,
        picker_weights: isPickerAb
          ? {
              prefix_weight: parseFloat(pickerPrefixWeight) || 4.0,
              queue_weight: parseFloat(pickerQueueWeight) || 2.0,
              kv_weight: parseFloat(pickerKvWeight) || 2.0,
            }
          : undefined,
        virtual_key: virtualKey.trim() || undefined,
        agent_id:
          agentMode === "external"
            ? (externalAgentId ?? undefined)
            : (inClusterConnectedAgent?.id ?? undefined),
        auto_deploy_incluster_agent:
          agentMode === "incluster" && !inClusterConnectedAgent,
        auto_deploy_simulator: hasGpus === "no",
        simulator_engine: hasGpus === "no" ? simState.engine : undefined,
        simulator_model_preset:
          hasGpus === "no" ? simState.modelPreset : undefined,
        simulator_model:
          hasGpus === "no" &&
          simState.modelPreset === "custom" &&
          simState.customModel.trim()
            ? simState.customModel.trim()
            : undefined,
        hf_token_secret_id:
          hasGpus === "no" &&
          simState.modelPreset === "custom" &&
          simState.hfTokenSecret.trim()
            ? simState.hfTokenSecret.trim()
            : undefined,
        kv_cache_size:
          hasGpus === "no"
            ? parseInt(simState.kvCacheSize, 10) || undefined
            : undefined,
        prefill_overhead_ms:
          hasGpus === "no"
            ? parseInt(simState.prefillOverheadMs, 10) || undefined
            : undefined,
        prefill_per_token_ms:
          hasGpus === "no"
            ? parseFloat(simState.prefillPerTokenMs) || undefined
            : undefined,
        inter_token_latency_ms:
          hasGpus === "no"
            ? parseInt(simState.itlMs, 10) || undefined
            : undefined,
        speedup_ratio:
          hasGpus === "no" &&
          simState.engine === "nvidia-dynamo-mocker" &&
          Number.isFinite(parsedSpeedup)
            ? parsedSpeedup
            : undefined,
        hardware_profile:
          hasGpus === "no" &&
          simState.engine === "nvidia-dynamo-mocker" &&
          simState.hardwareProfile.trim()
            ? simState.hardwareProfile.trim()
            : undefined,
        run_label: runLabel.trim() || undefined,
        overrides: changedKeys.length > 0 ? overrides : undefined,
      });

      const runIds = res.run_ids ?? [];
      const groupIds = res.run_group_ids ?? [];
      if (abCompare && runIds.length >= 2) {
        onLaunched({ compareRunIds: runIds });
      } else if (groupIds.length > 0) {
        onLaunched({ groupId: groupIds[0] });
      } else if (runIds.length > 0) {
        onLaunched({ runId: runIds[0] });
      }
      onOpenChange(false);
    } catch (err) {
      submittingRef.current = false;
      setLaunchError(parseApiError(err).message);
    }
  };

  const selectedTargetObj = clusterTargets.find((t) => t.id === targetId);
  const forgeOrigin =
    typeof window !== "undefined" ? window.location.origin : "https://forge";

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <div className="flex items-center justify-between gap-2">
            <DialogTitle>Guided Benchmark Setup &amp; Run</DialogTitle>
            {canWrite && lastCompletedRun && (
              <Button
                variant="ghost"
                size="sm"
                className="gap-1.5 text-xs"
                onClick={handleReRunLast}
                disabled={isLaunching}
              >
                <History className="h-3.5 w-3.5" />
                Re-run last (#{lastCompletedRun.id})
              </Button>
            )}
          </div>
          <DialogDescription>
            Step {step} of 4 —{" "}
            {step === 1
              ? "Pick Cluster & Check Readiness"
              : step === 2
                ? "Pick Load-Generator Agent"
                : step === 3
                  ? "Pick Benchmark Blueprint & A/B Mode"
                  : "GPU Target vs CPU-Only GPU Simulator"}
          </DialogDescription>
        </DialogHeader>

        {/* Step Indicator Pills */}
        <div className="grid grid-cols-4 gap-1.5 text-2xs">
          {(
            [
              [1, "1. Cluster"],
              [2, "2. Agent"],
              [3, "3. Blueprint"],
              [4, "4. GPUs / Sim"],
            ] as const
          ).map(([num, label]) => (
            <button
              key={num}
              type="button"
              disabled={num > step && !canAdvance}
              onClick={() => {
                if (num <= step) setStep(num);
              }}
              className={cn(
                "rounded-md py-1.5 px-2 font-medium border text-center transition-colors",
                step === num
                  ? "border-primary bg-primary/10 text-primary"
                  : num < step
                    ? "border-success/40 bg-success/5 text-foreground cursor-pointer"
                    : "border-border bg-muted/30 text-muted-foreground",
              )}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="space-y-4 min-h-[240px] py-1">
          {/* ────────────────────── STEP 1: PICK CLUSTER ────────────────────── */}
          {step === 1 && (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <Label className="text-xs">Target Kubernetes Cluster</Label>
                <Select
                  value={clusterId != null ? String(clusterId) : ""}
                  onValueChange={(v) => {
                    setClusterId(Number(v));
                    setTargetId(null);
                  }}
                >
                  <SelectTrigger data-testid="wizard-cluster-select">
                    <SelectValue placeholder="Select a cluster…" />
                  </SelectTrigger>
                  <SelectContent>
                    {clusters.map((c) => {
                      const offline = isClusterOffline(c.id);
                      return (
                        <SelectItem
                          key={c.id}
                          value={String(c.id)}
                          disabled={offline}
                        >
                          {c.name}
                          {offline ? " (Offline — Unreachable)" : ""}
                        </SelectItem>
                      );
                    })}
                  </SelectContent>
                </Select>
              </div>

              {clusterId != null && (
                <div className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2.5 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-foreground flex items-center gap-1.5">
                      <Server className="h-3.5 w-3.5 text-primary" />
                      Cluster Benchmark Readiness
                    </span>
                    {readinessLoading && (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                    )}
                  </div>

                  {readiness ? (
                    <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5 pt-1">
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          BNK Version
                        </span>
                        <span className="font-mono font-medium text-foreground">
                          {readiness.bnk_version ?? "Not detected"}
                        </span>
                      </div>
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          F5EPP Status
                        </span>
                        {readiness.epp_ready ? (
                          <Badge variant="success" className="text-2xs mt-0.5">
                            F5EPP Ready
                          </Badge>
                        ) : readiness.has_f5_epp_crd ? (
                          <Badge variant="info" className="text-2xs mt-0.5">
                            F5EPP CRD Installed
                          </Badge>
                        ) : (
                          <span className="text-muted-foreground">
                            No F5EPP CRD
                          </span>
                        )}
                      </div>
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          AIGateway (k8s.f5.com/v1)
                        </span>
                        <span className="font-medium text-foreground">
                          {readiness.has_aigateway_crd
                            ? `${readiness.ai_gateways?.length ?? 0} gateway(s)`
                            : "Not installed"}
                        </span>
                      </div>
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          Physical GPUs
                        </span>
                        <span className="font-semibold text-foreground">
                          {readiness.gpu_capacity} GPU
                          {readiness.gpu_capacity === 1 ? "" : "s"}
                        </span>
                      </div>
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          GPU Simulator
                        </span>
                        <span className="font-medium text-foreground">
                          {readiness.simulator_deployed
                            ? `Deployed (${readiness.simulator_engine ?? "llm-d-sim"})`
                            : "Not deployed (1-click in Step 4)"}
                        </span>
                      </div>
                      <div>
                        <span className="text-2xs text-muted-foreground block">
                          In-Cluster Agent
                        </span>
                        <span className="font-medium text-foreground">
                          {readiness.incluster_agent_connected
                            ? "Connected"
                            : readiness.incluster_agent_deployed
                              ? "Deployed (connecting…)"
                              : "1-click in Step 2"}
                        </span>
                      </div>
                    </div>
                  ) : !readinessLoading ? (
                    <p className="text-muted-foreground">
                      Readiness probe unavailable; you can still continue.
                    </p>
                  ) : null}
                </div>
              )}
            </div>
          )}

          {/* ────────────────────── STEP 2: PICK AGENT ────────────────────── */}
          {step === 2 && (
            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <button
                  type="button"
                  onClick={() => setAgentMode("incluster")}
                  className={cn(
                    "rounded-lg border p-3.5 text-left space-y-1 transition-all",
                    agentMode === "incluster"
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "border-border bg-card hover:bg-muted/30",
                  )}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                      <Rocket className="h-3.5 w-3.5 text-primary" />
                      In-Cluster Agent
                    </span>
                    <Badge variant="success" className="text-2xs">
                      Recommended
                    </Badge>
                  </div>
                  <p className="text-2xs text-muted-foreground">
                    Zero SSH required. Runs aiperf inside{" "}
                    <code className="font-mono">forge-benchmarks</code> with
                    direct ClusterIP &amp; Gateway VIP access.
                  </p>
                </button>

                <button
                  type="button"
                  onClick={() => setAgentMode("external")}
                  className={cn(
                    "rounded-lg border p-3.5 text-left space-y-1 transition-all",
                    agentMode === "external"
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "border-border bg-card hover:bg-muted/30",
                  )}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                      <Server className="h-3.5 w-3.5 text-muted-foreground" />
                      External Host
                    </span>
                    <Badge variant="outline" className="text-2xs">
                      {connectedExternalAgents.length} Online
                    </Badge>
                  </div>
                  <p className="text-2xs text-muted-foreground">
                    Drive traffic from outside the cluster via an SSH-managed
                    Ubuntu/RHEL host or scoped agent token.
                  </p>
                </button>
              </div>

              {agentMode === "incluster" ? (
                <div className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-3 text-xs">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div className="flex items-center gap-2">
                      {inClusterConnectedAgent ? (
                        <>
                          <CheckCircle2 className="h-4 w-4 text-success shrink-0" />
                          <span className="font-medium text-foreground">
                            Connected: {inClusterConnectedAgent.name}
                          </span>
                        </>
                      ) : (
                        <span className="text-muted-foreground">
                          Will auto-deploy{" "}
                          <code className="font-mono text-foreground">
                            f5-benchmark-agent
                          </code>{" "}
                          on launch, or deploy now:
                        </span>
                      )}
                    </div>
                    {canWrite && clusterId != null && (
                      <Button
                        type="button"
                        size="sm"
                        variant={
                          inClusterConnectedAgent ? "outline" : "default"
                        }
                        className="h-7 text-xs gap-1.5"
                        disabled={deployInCluster.isPending}
                        onClick={() =>
                          deployInCluster.mutate({
                            clusterId,
                            data: multusNetwork.trim()
                              ? { multus_network: multusNetwork.trim() }
                              : undefined,
                          })
                        }
                      >
                        {deployInCluster.isPending ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Rocket className="h-3 w-3" />
                        )}
                        {inClusterConnectedAgent
                          ? "Reconcile Agent"
                          : "Deploy In-Cluster Agent"}
                      </Button>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <button
                      type="button"
                      className="inline-flex items-center gap-1 text-2xs text-muted-foreground hover:text-foreground"
                      onClick={() => setShowMultusInput((v) => !v)}
                    >
                      {showMultusInput ? (
                        <ChevronDown className="h-3 w-3" />
                      ) : (
                        <ChevronRight className="h-3 w-3" />
                      )}
                      Advanced networking (Multus VLAN)
                    </button>
                    {showMultusInput && (
                      <Input
                        value={multusNetwork}
                        onChange={(e) => setMultusNetwork(e.target.value)}
                        placeholder="e.g. f5-utils/ext-vlan (leave blank for standard pod network)"
                        className="h-8 text-xs font-mono"
                      />
                    )}
                  </div>
                </div>
              ) : (
                <div className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-3 text-xs">
                  <div className="flex items-center justify-between">
                    <Label className="text-xs">Connected External Agent</Label>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-6 text-2xs gap-1"
                      onClick={() => refetchAgents()}
                      disabled={isFetchingAgents}
                    >
                      <RefreshCw
                        className={cn(
                          "h-3 w-3",
                          isFetchingAgents && "animate-spin",
                        )}
                      />
                      Refresh
                    </Button>
                  </div>

                  {connectedExternalAgents.length > 0 ? (
                    <Select
                      value={
                        externalAgentId != null ? String(externalAgentId) : ""
                      }
                      onValueChange={(v) => setExternalAgentId(Number(v))}
                    >
                      <SelectTrigger className="h-8 text-xs">
                        <SelectValue placeholder="Pick connected external agent…" />
                      </SelectTrigger>
                      <SelectContent>
                        {connectedExternalAgents.map((a) => (
                          <SelectItem key={a.id} value={String(a.id)}>
                            {a.name} ({a.ip_address || a.hostname || "online"})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  ) : (
                    <p className="text-warning">
                      No external agents currently connected.
                    </p>
                  )}

                  <div className="flex items-center justify-between gap-2 pt-1 border-t border-border/60 flex-wrap">
                    <button
                      type="button"
                      className="underline text-primary font-medium"
                      onClick={() => {
                        onOpenChange(false);
                        onGoToSetup("agents");
                      }}
                    >
                      Provision SSH Host (Ubuntu apt / RHEL dnf) →
                    </button>
                    {canWrite && (agents ?? []).length > 0 && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-7 text-2xs gap-1"
                        disabled={mintToken.isPending}
                        onClick={() => {
                          const targetAgent =
                            connectedExternalAgents[0] ?? (agents ?? [])[0];
                          if (!targetAgent) return;
                          mintToken.mutate(targetAgent.id, {
                            onSuccess: (res) => {
                              setMintedTokenCmd(
                                `FORGE_URL="${forgeOrigin}" AGENT_TOKEN="${res.token}" AGENT_NAME="${res.agent_name}" python3 forge_agent.py`,
                              );
                            },
                          });
                        }}
                      >
                        <KeyRound className="h-3 w-3" />
                        Mint Scoped Token
                      </Button>
                    )}
                  </div>

                  {mintedTokenCmd && (
                    <div className="flex items-center gap-2 bg-card border border-border rounded p-2">
                      <code className="font-mono text-[11px] truncate flex-1">
                        {mintedTokenCmd}
                      </code>
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        className="h-6 w-6 shrink-0"
                        onClick={() => {
                          navigator.clipboard.writeText(mintedTokenCmd);
                          setCopiedTokenCmd(true);
                          setTimeout(() => setCopiedTokenCmd(false), 2000);
                        }}
                      >
                        {copiedTokenCmd ? (
                          <CheckCircle2 className="h-3.5 w-3.5 text-success" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" />
                        )}
                      </Button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* ────────────────────── STEP 3: PICK BLUEPRINT ────────────────────── */}
          {step === 3 && (
            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 items-end">
                <div className="space-y-1.5">
                  <Label className="text-xs">Benchmark Blueprint</Label>
                  <Select
                    value={blueprintKey}
                    onValueChange={(val) => {
                      setBlueprintKey(val);
                      const bp = blueprints.find((b) => b.key === val);
                      if (bp) setAbCompare(bp.recommended_ab);
                      setOverrides({});
                    }}
                  >
                    <SelectTrigger data-testid="wizard-blueprint-select">
                      <SelectValue placeholder="Select a benchmark blueprint…" />
                    </SelectTrigger>
                    <SelectContent>
                      {blueprints.map((bp) => (
                        <SelectItem key={bp.key} value={bp.key}>
                          <span className="flex items-center gap-2">
                            <Sparkles className="h-3 w-3 text-primary shrink-0" />
                            <span>{bp.name}</span>
                            <span className="text-muted-foreground text-2xs">
                              ({bp.source === "builtin" ? bp.category : "saved"})
                            </span>
                          </span>
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs">BNK Target Version</Label>
                  <BnkVersionTargetSelect
                    value={bnkVersionTarget}
                    onChange={setBnkVersionTarget}
                    detectedVersion={readiness?.bnk_version}
                    releaseVersions={releaseVersions}
                    className="w-full"
                  />
                </div>
              </div>

              {selectedBlueprint && (
                <p className="text-xs text-muted-foreground">
                  {selectedBlueprint.description}
                </p>
              )}

              {!bnkCapCheck.supported && bnkCapCheck.reason && (
                <Alert variant="destructive">
                  <AlertTriangle className="h-4 w-4" />
                  <AlertDescription className="text-xs">
                    {bnkCapCheck.reason}
                  </AlertDescription>
                </Alert>
              )}

              {selectedBlueprint?.picker_ab ? (
                <div className="rounded-lg border border-info/40 bg-info/5 p-3 space-y-2 text-xs">
                  <span className="font-semibold text-foreground flex items-center gap-1.5">
                    <GitCompare className="h-3.5 w-3.5 text-info" />
                    Sequential Picker A/B: HCL Picker vs Linear-Weighted Picker
                  </span>
                  <p className="text-2xs text-muted-foreground">
                    Runs Arm A on <code className="font-mono">hcl-picker</code>{" "}
                    (Generated), resets KV prefix cache, patches F5EPP to{" "}
                    <code className="font-mono">linear-weighted-picker</code>{" "}
                    with 4-gate rollout + <code className="font-mono">:9090/metrics</code>{" "}
                    verification, then runs Arm B.
                  </p>
                  <div className="grid grid-cols-3 gap-2 pt-1">
                    <div className="space-y-1">
                      <Label className="text-2xs">Prefix Weight</Label>
                      <Input
                        type="number"
                        step="0.5"
                        min="0"
                        value={pickerPrefixWeight}
                        onChange={(e) => setPickerPrefixWeight(e.target.value)}
                        className="h-7 text-xs font-mono"
                      />
                    </div>
                    <div className="space-y-1">
                      <Label className="text-2xs">Queue Weight</Label>
                      <Input
                        type="number"
                        step="0.5"
                        min="0"
                        value={pickerQueueWeight}
                        onChange={(e) => setPickerQueueWeight(e.target.value)}
                        className="h-7 text-xs font-mono"
                      />
                    </div>
                    <div className="space-y-1">
                      <Label className="text-2xs">KV Weight</Label>
                      <Input
                        type="number"
                        step="0.5"
                        min="0"
                        value={pickerKvWeight}
                        onChange={(e) => setPickerKvWeight(e.target.value)}
                        className="h-7 text-xs font-mono"
                      />
                    </div>
                  </div>
                </div>
              ) : (
                <label className="flex items-start gap-3 rounded-lg border border-primary/30 bg-primary/5 p-3 cursor-pointer">
                  <Checkbox
                    checked={abCompare}
                    onCheckedChange={(v) => setAbCompare(Boolean(v))}
                    className="mt-0.5"
                  />
                  <div className="space-y-0.5 text-xs">
                    <span className="font-semibold text-foreground flex items-center gap-1.5">
                      <GitCompare className="h-3.5 w-3.5 text-primary" />
                      A/B: F5EPP vs Baseline (Sequential Paired Run)
                    </span>
                    <p className="text-2xs text-muted-foreground">
                      Executes Arm A (cache-unaware baseline), flushes
                      model-server KV prefix caches via{" "}
                      <code className="font-mono">/reset_prefix_cache</code>,
                      then executes Arm B (F5 BNK + F5EPP) for an uncontaminated
                      comparison.
                    </p>
                  </div>
                </label>
              )}

              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">
                  Run Label (optional)
                </Label>
                <Input
                  value={runLabel}
                  onChange={(e) => setRunLabel(e.target.value)}
                  placeholder="e.g. sydney-c2-f5epp-ab"
                  className="h-8 text-xs"
                />
              </div>

              <div className="rounded-md border border-border">
                <button
                  type="button"
                  className="w-full flex items-center justify-between px-3 py-2 text-xs font-medium"
                  onClick={() => setSettingsOpen((o) => !o)}
                >
                  <span className="flex items-center gap-2">
                    <SlidersHorizontal className="h-3.5 w-3.5" />
                    Customize aiperf request count / concurrency
                    {changedKeys.length > 0 && (
                      <Badge variant="muted" className="text-2xs">
                        {changedKeys.length} customized
                      </Badge>
                    )}
                  </span>
                  {settingsOpen ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )}
                </button>
                {settingsOpen && (
                  <div className="border-t border-border p-3">
                    <AiperfSettingsEditor
                      value={editedSettings}
                      defaults={{ ...RUN_DEFAULTS, ...baseSettings }}
                      onChange={(next) =>
                        setOverrides(diffOverrides(baseSettings, next))
                      }
                      lockedNote="Target URL, model, and Authorization headers are bound in Step 4."
                    />
                  </div>
                )}
              </div>
            </div>
          )}

          {/* ────────────────────── STEP 4: DO YOU HAVE GPUS? ────────────────────── */}
          {step === 4 && (
            <div className="space-y-3">
              <Label className="text-xs font-semibold">
                Do you have GPUs on this cluster?
              </Label>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <button
                  type="button"
                  onClick={() => setHasGpus("yes")}
                  className={cn(
                    "rounded-lg border p-3.5 text-left space-y-1 transition-all",
                    hasGpus === "yes"
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "border-border bg-card hover:bg-muted/30",
                  )}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-foreground">
                      Yes — GPU / BNK AIGateway
                    </span>
                    <Badge variant="outline" className="text-2xs">
                      {readiness?.gpu_capacity ?? 0} GPUs
                    </Badge>
                  </div>
                  <p className="text-2xs text-muted-foreground">
                    Benchmark real vLLM / NIM / SGLang pods, F5 BNK{" "}
                    <code className="font-mono">AIGateway</code>, or a custom
                    Gateway VIP.
                  </p>
                </button>

                <button
                  type="button"
                  onClick={() => setHasGpus("no")}
                  className={cn(
                    "rounded-lg border p-3.5 text-left space-y-1 transition-all",
                    hasGpus === "no"
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "border-border bg-card hover:bg-muted/30",
                  )}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                      <Cpu className="h-3.5 w-3.5 text-info" />
                      No — Use GPU Simulator
                    </span>
                    <Badge
                      variant="outline"
                      className="text-2xs border-info/40 text-info"
                    >
                      CPU-Only
                    </Badge>
                  </div>
                  <p className="text-2xs text-muted-foreground">
                    1-click deploy KV-cache-aware simulator replicas emitting
                    real ZMQ KV events into F5EPP.
                  </p>
                </button>
              </div>

              {hasGpus === "yes" ? (
                <div className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-3 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1">
                      <Button
                        type="button"
                        size="sm"
                        variant={
                          targetSource === "existing" ? "secondary" : "ghost"
                        }
                        className="h-6 px-2 text-2xs"
                        onClick={() => setTargetSource("existing")}
                      >
                        Discovered Target ({clusterTargets.length})
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant={
                          targetSource === "custom" ? "secondary" : "ghost"
                        }
                        className="h-6 px-2 text-2xs"
                        onClick={() => setTargetSource("custom")}
                      >
                        Custom Gateway VIP / URL
                      </Button>
                    </div>
                    {canWrite && clusterId != null && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-6 text-2xs gap-1"
                        disabled={discoverTargets.isPending}
                        onClick={() =>
                          discoverTargets.mutate({
                            cluster_id: clusterId,
                            auto_create: true,
                          })
                        }
                      >
                        {discoverTargets.isPending ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Search className="h-3 w-3" />
                        )}
                        Scan Cluster
                      </Button>
                    )}
                  </div>

                  {targetSource === "existing" ? (
                    clusterTargets.length > 0 ? (
                      <div className="space-y-2">
                        <Select
                          value={targetId != null ? String(targetId) : ""}
                          onValueChange={(v) => setTargetId(Number(v))}
                        >
                          <SelectTrigger className="h-8 text-xs">
                            <SelectValue placeholder="Select target…" />
                          </SelectTrigger>
                          <SelectContent>
                            {clusterTargets.map((t) => (
                              <SelectItem key={t.id} value={String(t.id)}>
                                {t.name} ({t.llm_base_url})
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                        {selectedTargetObj && canWrite && (
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-muted-foreground truncate">
                              Status:{" "}
                              <strong className="text-foreground">
                                {selectedTargetObj.status}
                              </strong>
                              {selectedTargetObj.validation_msg
                                ? ` · ${selectedTargetObj.validation_msg}`
                                : ""}
                            </span>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              className="h-6 text-2xs gap-1 shrink-0"
                              disabled={validateTarget.isPending}
                              onClick={() =>
                                validateTarget.mutate(selectedTargetObj.id)
                              }
                            >
                              {validateTarget.isPending ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <RefreshCw className="h-3 w-3" />
                              )}
                              Validate (3-Step)
                            </Button>
                          </div>
                        )}
                        {selectedTargetObj &&
                          validateTarget.data?.id === selectedTargetObj.id &&
                          validateTarget.data.steps && (
                            <ValidationStepsPanel
                              steps={validateTarget.data.steps}
                              detectedModels={
                                validateTarget.data.detected_models
                              }
                            />
                          )}
                      </div>
                    ) : (
                      <p className="text-muted-foreground">
                        No targets registered on this cluster yet — click{" "}
                        <strong>Scan Cluster</strong> or switch to{" "}
                        <strong>Custom Gateway VIP / URL</strong>.
                      </p>
                    )
                  ) : (
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                      <div className="space-y-1">
                        <Label className="text-2xs">
                          Gateway VIP / Endpoint URL
                        </Label>
                        <Input
                          value={customUrl}
                          onChange={(e) => setCustomUrl(e.target.value)}
                          placeholder="http://192.0.2.10:8080"
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-2xs">Model Identifier</Label>
                        <Input
                          value={customModel}
                          onChange={(e) => setCustomModel(e.target.value)}
                          placeholder="meta-llama/Llama-3.1-8B-Instruct"
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                    </div>
                  )}

                  <div className="space-y-1 pt-1 border-t border-border/60">
                    <Label className="text-2xs flex items-center gap-1">
                      <KeyRound className="h-3 w-3 text-muted-foreground" />
                      Optional AIGateway Virtual Key (Bearer Token)
                    </Label>
                    <Input
                      type="password"
                      value={virtualKey}
                      onChange={(e) => setVirtualKey(e.target.value)}
                      placeholder="sk-… (injected as Authorization: Bearer header)"
                      className="h-8 text-xs font-mono"
                    />
                  </div>
                </div>
              ) : (
                <div className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-3 text-xs">
                  <SimulatorConfigFields
                    value={simState}
                    onChange={setSimState}
                    presetsCatalog={simPresetsCatalog}
                  />

                  {readiness &&
                    readiness.has_f5_epp_crd &&
                    !readiness.epp_ready && (
                      <label className="flex items-center gap-2 text-2xs text-muted-foreground cursor-pointer">
                        <Checkbox
                          checked={autoPatchEppNs}
                          onCheckedChange={(v) => setAutoPatchEppNs(Boolean(v))}
                        />
                        <span>
                          Also add{" "}
                          <code className="font-mono">forge-benchmarks</code>{" "}
                          to BNK{" "}
                          <code className="font-mono">eppNamespaces</code> if
                          needed
                        </span>
                      </label>
                    )}

                  <div className="flex items-center justify-between pt-1 border-t border-border/60 gap-2">
                    <span className="text-muted-foreground">
                      {readiness?.simulator_deployed
                        ? `Simulator active (${readiness.simulator_engine ?? "llm-d-sim"})`
                        : "Deploys 3 replicas + F5EPP / Direct K8s Service routes"}
                    </span>
                    {canWrite && clusterId != null && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-7 text-xs gap-1"
                        disabled={deploySimulator.isPending}
                        onClick={() =>
                          deploySimulator.mutate({
                            clusterId,
                            data: {
                              simulator_engine: simState.engine,
                              model_preset: simState.modelPreset,
                              model:
                                simState.modelPreset === "custom"
                                  ? simState.customModel.trim()
                                  : undefined,
                              hf_token_secret_id:
                                simState.modelPreset === "custom" &&
                                simState.hfTokenSecret.trim()
                                  ? simState.hfTokenSecret.trim()
                                  : undefined,
                              auto_patch_epp_namespaces: autoPatchEppNs,
                              kv_cache_size:
                                parseInt(simState.kvCacheSize, 10) || undefined,
                              prefill_overhead_ms:
                                parseInt(simState.prefillOverheadMs, 10) ||
                                undefined,
                              prefill_per_token_ms:
                                parseFloat(simState.prefillPerTokenMs) ||
                                undefined,
                              inter_token_latency_ms:
                                parseInt(simState.itlMs, 10) || undefined,
                              speedup_ratio:
                                simState.engine === "nvidia-dynamo-mocker"
                                  ? parseFloat(simState.speedupRatio) || 1
                                  : undefined,
                              hardware_profile:
                                simState.engine === "nvidia-dynamo-mocker" &&
                                simState.hardwareProfile.trim()
                                  ? simState.hardwareProfile.trim()
                                  : undefined,
                            },
                          })
                        }
                      >
                        {deploySimulator.isPending ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Cpu className="h-3 w-3" />
                        )}
                        {readiness?.simulator_deployed
                          ? "Reconcile Simulator"
                          : "Deploy Simulator"}
                      </Button>
                    )}
                  </div>
                </div>
              )}

              {launchError && (
                <Alert variant="destructive">
                  <AlertTriangle className="h-4 w-4" />
                  <AlertDescription className="text-xs">
                    {launchError}
                  </AlertDescription>
                </Alert>
              )}
            </div>
          )}
        </div>

        <DialogFooter className="flex items-center justify-between sm:justify-between">
          <div>
            {step > 1 && (
              <Button
                variant="ghost"
                size="sm"
                className="gap-1"
                onClick={() =>
                  setStep((s) => Math.max(1, s - 1) as WizardStep)
                }
                disabled={isLaunching}
              >
                <ArrowLeft className="h-3.5 w-3.5" />
                Back
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Badge variant="muted">{step}/4</Badge>
            {step < 4 ? (
              <Button
                size="sm"
                className="gap-1"
                disabled={!canAdvance}
                onClick={() =>
                  setStep((s) => Math.min(4, s + 1) as WizardStep)
                }
              >
                Next
                <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            ) : canWrite ? (
              <Button
                size="sm"
                className="gap-1.5"
                onClick={handleLaunch}
                disabled={isLaunching || !canAdvance}
              >
                {isLaunching ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Play className="h-3.5 w-3.5" />
                )}
                {abCompare ? "Launch Paired A/B Run" : "Launch Benchmark"}
              </Button>
            ) : null}
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
