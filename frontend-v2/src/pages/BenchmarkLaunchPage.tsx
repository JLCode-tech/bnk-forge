/**
 * BenchmarkLaunchPage — Linear full-page `/benchmarks/run` workspace (modeled on `/build`).
 *
 * Replaces the 4-step RunBenchmarkWizard modal with one coherent top-to-bottom workflow:
 *   1. Cluster & Load Agent (In-Cluster zero-SSH auto-deploy vs external SSH/token agents; never forge-local)
 *   2. Target or CPU-Only GPU Simulator (smart default to CPU Simulator on 0-GPU / 0-target clusters)
 *   3. Blueprint, BNK Target Version & collapsed Advanced aiperf Tuning -> Launch
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SectionCard } from "@/components/ui/section-card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cpu,
  GitCompare,
  KeyRound,
  Loader2,
  Play,
  Rocket,
  Server,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import { cn } from "@/lib/utils";
import {
  useBenchmarkAgents,
  useBenchmarkBlueprints,
  useBenchmarkTargets,
  useClusterBenchmarkReadiness,
  useCreateBenchmarkTarget,
  useDeployInClusterAgent,
  useRunBenchmarkBlueprint,
  useSimulatorPresets,
} from "@/hooks/useBenchmarks";
import { useDeployableReleases } from "@/hooks/useBareMetal";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import { parseApiError } from "@/lib/error-handler";
import {
  AiperfSettingsEditor,
  type AiperfSettings,
} from "./AiperfSettingsEditor";
import {
  checkBnkVersionSupport,
  DEFAULT_SIMULATOR_SELECTION,
  type SimulatorSelectionState,
} from "./benchmark-constants";
import { BnkVersionTargetSelect, SimulatorConfigFields } from "./benchmark-utils";
import type { BenchmarkAgent, BenchmarkBlueprintItem } from "@/types";

export interface BenchmarkLaunchResult {
  runId?: number;
  groupId?: number;
  compareRunIds?: number[];
}

interface BenchmarkLaunchPageProps {
  projectId?: number | null;
  selectedClusterId?: number;
  initialBnkVersionTarget?: string;
  onSelectCluster?: (clusterId: number | null | undefined) => void;
  onLaunched: (result: BenchmarkLaunchResult) => void;
  onCancel: () => void;
}

function isBuiltinControlAgent(agent: BenchmarkAgent): boolean {
  const tags = agent.tags as Record<string, unknown> | null;
  return (
    agent.name === "forge-local" ||
    tags?._forge_builtin === true ||
    (!agent.managed && (tags?.builtin === true || tags?.builtin === "true"))
  );
}

export function BenchmarkLaunchPage({
  projectId,
  selectedClusterId,
  initialBnkVersionTarget = "auto",
  onSelectCluster,
  onLaunched,
  onCancel,
}: BenchmarkLaunchPageProps) {
  const { isOperator: canWrite } = useRole();
  const [searchParams] = useSearchParams();
  const blueprintParam = searchParams.get("blueprint");
  const targetParam = searchParams.get("target");
  const clusterParam = searchParams.get("cluster");

  const { data: clustersData } = useAllClusters();
  const { data: releases = [] } = useDeployableReleases();
  const { data: simPresetsCatalog } = useSimulatorPresets(true);
  const { states: connectivityStates } = useConnectivity();

  const clusters = useMemo(() => {
    const all = clustersData?.clusters ?? [];
    return projectId != null
      ? all.filter((c) => c.project_id === projectId)
      : all;
  }, [clustersData?.clusters, projectId]);

  const isOffline = (cid: number | null | undefined) =>
    cid != null &&
    connectivityStates[reachabilityKey("cluster", cid)]?.state === "unreachable";

  const [clusterId, setClusterId] = useState<number | null>(() => {
    const parsed = clusterParam ? Number(clusterParam) : NaN;
    if (Number.isFinite(parsed) && parsed > 0) return parsed;
    return selectedClusterId ?? null;
  });

  useEffect(() => {
    if (selectedClusterId != null && selectedClusterId !== clusterId) {
      setClusterId(selectedClusterId);
      return;
    }
    if ((clusterId == null || isOffline(clusterId)) && clusters.length > 0) {
      const firstReachable = clusters.find((c) => !isOffline(c.id));
      if (firstReachable) {
        setClusterId(firstReachable.id);
        onSelectCluster?.(firstReachable.id);
      }
    }
  }, [selectedClusterId, clusters]); // eslint-disable-line react-hooks/exhaustive-deps

  const { data: readiness } = useClusterBenchmarkReadiness(
    clusterId ?? undefined,
    clusterId != null && !isOffline(clusterId),
  );

  // 1. Agent state
  const [agentMode, setAgentMode] = useState<"incluster" | "external">("incluster");
  const [externalAgentId, setExternalAgentId] = useState<number | null>(null);
  const [multusNetwork, setMultusNetwork] = useState("");
  const [showMultus, setShowMultus] = useState(false);

  const { data: agents = [] } = useBenchmarkAgents(
    clusterId ? { cluster_id: clusterId } : undefined,
  );
  const inClusterAgent = useMemo(
    () =>
      agents.find((a) => {
        const tags = a.tags as Record<string, unknown> | null;
        return (
          (a.status === "connected" || a.status === "running") &&
          (tags?.mode === "incluster" ||
            tags?.agent_mode === "incluster" ||
            a.provision_status === "incluster" ||
            a.name === `incluster-cluster-${clusterId}`) &&
          (a.cluster_id == null || a.cluster_id === clusterId)
        );
      }),
    [agents, clusterId],
  );
  const externalAgents = useMemo(
    () =>
      agents.filter((a) => {
        const tags = a.tags as Record<string, unknown> | null;
        return (
          (a.status === "connected" || a.status === "running") &&
          !isBuiltinControlAgent(a) &&
          tags?.mode !== "incluster" &&
          tags?.agent_mode !== "incluster" &&
          a.provision_status !== "incluster" &&
          !a.name.startsWith("incluster-cluster-")
        );
      }),
    [agents],
  );

  useEffect(() => {
    if (externalAgentId == null && externalAgents.length > 0) {
      setExternalAgentId(externalAgents[0].id);
    }
  }, [externalAgentId, externalAgents]);

  // 2. Target vs CPU Simulator state
  const { data: targetsData } = useBenchmarkTargets(
    clusterId ? { cluster_id: clusterId } : undefined,
  );
  const clusterTargets = useMemo(
    () => (targetsData?.targets ?? []).filter((t) => t.status !== "inactive"),
    [targetsData?.targets],
  );

  const [targetMode, setTargetMode] = useState<"target" | "simulator" | "custom">(
    targetParam ? "target" : "simulator",
  );
  const [targetId, setTargetId] = useState<number | null>(() => {
    const parsed = targetParam ? Number(targetParam) : NaN;
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  });
  const [customUrl, setCustomUrl] = useState("");
  const [customModel, setCustomModel] = useState("Qwen/Qwen2.5-72B-Instruct");
  const [simState, setSimState] = useState<SimulatorSelectionState>(
    DEFAULT_SIMULATOR_SELECTION,
  );
  const userChoseTargetModeRef = useRef(Boolean(targetParam));

  // 3. Blueprint, BNK version & overrides state
  const { data: blueprintsResp } = useBenchmarkBlueprints(
    clusterId ? { cluster_id: clusterId } : undefined,
  );
  const blueprints = useMemo(
    () => blueprintsResp?.blueprints ?? [],
    [blueprintsResp?.blueprints],
  );
  const [blueprintKey, setBlueprintKey] = useState<string>(
    blueprintParam || "f5-bnk-epp-prefix-cache-ab",
  );
  const [bnkVersionTarget, setBnkVersionTarget] = useState<string>(
    initialBnkVersionTarget,
  );
  const [abCompare, setAbCompare] = useState<boolean>(true);
  const [pickerWeights, setPickerWeights] = useState({
    prefix: "4.0",
    queue: "2.0",
    kv: "2.0",
  });
  const [virtualKey, setVirtualKey] = useState("");
  const [runLabel, setRunLabel] = useState("");
  const [overrides, setOverrides] = useState<Record<string, unknown>>({});
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const submittingRef = useRef(false);

  useEffect(() => {
    if (blueprints.length === 0) return;
    if (blueprintParam && blueprints.some((b) => b.key === blueprintParam)) {
      const found = blueprints.find((b) => b.key === blueprintParam)!;
      setBlueprintKey(found.key);
      setAbCompare(Boolean(found.recommended_ab));
      return;
    }
    if (!blueprints.some((b) => b.key === blueprintKey)) {
      const preferred =
        (readiness?.has_f5_epp_crd
          ? blueprints.find((b) => b.key === "f5-bnk-epp-prefix-cache-ab")
          : blueprints.find((b) => b.key === "gateway-http-latency-smoke")) ??
        blueprints[0];
      setBlueprintKey(preferred.key);
      setAbCompare(Boolean(preferred.recommended_ab));
    }
  }, [blueprints, blueprintParam, readiness?.has_f5_epp_crd]); // eslint-disable-line react-hooks/exhaustive-deps

  const selectedBlueprint: BenchmarkBlueprintItem | undefined = useMemo(
    () => blueprints.find((b) => b.key === blueprintKey),
    [blueprints, blueprintKey],
  );

  // Smart target vs CPU-simulator auto-selection whenever cluster targets/readiness arrive
  useEffect(() => {
    if (clusterTargets.length > 0) {
      if (targetId == null || !clusterTargets.some((t) => t.id === targetId)) {
        setTargetId(clusterTargets[0].id);
      }
      if (!userChoseTargetModeRef.current) {
        setTargetMode("target");
      }
    } else if (!userChoseTargetModeRef.current) {
      setTargetId(null);
      if (selectedBlueprint?.requires_virtual_key) {
        setTargetMode("custom");
      } else {
        setTargetMode("simulator");
      }
    }
  }, [clusterTargets, targetId, selectedBlueprint?.requires_virtual_key]);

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

  const baseSettings = useMemo(
    () =>
      ((selectedBlueprint?.default_overrides as Record<string, unknown>) ??
        {}) as AiperfSettings,
    [selectedBlueprint],
  );
  const effectiveSettings = useMemo<AiperfSettings>(
    () => ({ ...baseSettings, ...overrides }),
    [baseSettings, overrides],
  );

  const createTarget = useCreateBenchmarkTarget();
  const deployInCluster = useDeployInClusterAgent();
  const runBlueprintMut = useRunBenchmarkBlueprint();
  const isLaunching =
    createTarget.isPending || deployInCluster.isPending || runBlueprintMut.isPending;

  const isPickerAb = Boolean(selectedBlueprint?.picker_ab);
  const isPairedAb = isPickerAb || Boolean(abCompare && selectedBlueprint?.recommended_ab);

  const canLaunch =
    canWrite &&
    !isLaunching &&
    clusterId != null &&
    !isOffline(clusterId) &&
    !!selectedBlueprint &&
    bnkCapCheck.supported &&
    (agentMode === "incluster" || externalAgentId != null) &&
    (targetMode === "simulator"
      ? simState.modelPreset !== "custom" || !!simState.customModel.trim()
      : targetMode === "custom"
        ? !!customUrl.trim() && !!customModel.trim()
        : targetId != null);

  const handleLaunch = async () => {
    if (!canLaunch || clusterId == null || submittingRef.current) return;
    setLaunchError(null);
    submittingRef.current = true;
    const forgeUrl =
      typeof window !== "undefined" ? window.location.origin : undefined;

    try {
      let resolvedTargetId = targetId ?? undefined;
      if (
        agentMode === "incluster" &&
        !inClusterAgent &&
        multusNetwork.trim()
      ) {
        await deployInCluster.mutateAsync({
          clusterId,
          data: {
            multus_network: multusNetwork.trim(),
            forge_url: forgeUrl,
          },
        });
      }
      if (targetMode === "custom") {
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

      const useSim = targetMode === "simulator";
      const parsedSpeedup = parseFloat(simState.speedupRatio);
      const res = await runBlueprintMut.mutateAsync({
        blueprint_key: blueprintKey,
        cluster_id: clusterId,
        target_id: useSim ? undefined : resolvedTargetId,
        ab_compare: isPairedAb,
        reset_prefix_cache: true,
        bnk_version_target: bnkVersionTarget,
        forge_url: forgeUrl,
        picker_weights: isPickerAb
          ? {
              prefix_weight: parseFloat(pickerWeights.prefix) || 4.0,
              queue_weight: parseFloat(pickerWeights.queue) || 2.0,
              kv_weight: parseFloat(pickerWeights.kv) || 2.0,
            }
          : undefined,
        virtual_key: virtualKey.trim() || undefined,
        agent_id:
          agentMode === "external"
            ? (externalAgentId ?? undefined)
            : (inClusterAgent?.id ?? undefined),
        auto_deploy_incluster_agent:
          agentMode === "incluster" && !inClusterAgent,
        auto_deploy_simulator: useSim,
        simulator_engine: useSim ? simState.engine : undefined,
        simulator_model_preset: useSim ? simState.modelPreset : undefined,
        simulator_model:
          useSim && simState.modelPreset === "custom" && simState.customModel.trim()
            ? simState.customModel.trim()
            : undefined,
        hf_token_secret_id:
          useSim && simState.modelPreset === "custom" && simState.hfTokenSecret.trim()
            ? simState.hfTokenSecret.trim()
            : undefined,
        kv_cache_size: useSim ? parseInt(simState.kvCacheSize, 10) || undefined : undefined,
        prefill_overhead_ms: useSim
          ? parseInt(simState.prefillOverheadMs, 10) || undefined
          : undefined,
        prefill_per_token_ms: useSim
          ? parseFloat(simState.prefillPerTokenMs) || undefined
          : undefined,
        inter_token_latency_ms: useSim
          ? parseInt(simState.itlMs, 10) || undefined
          : undefined,
        speedup_ratio:
          useSim &&
          simState.engine === "nvidia-dynamo-mocker" &&
          Number.isFinite(parsedSpeedup)
            ? parsedSpeedup
            : undefined,
        hardware_profile:
          useSim &&
          simState.engine === "nvidia-dynamo-mocker" &&
          simState.hardwareProfile.trim()
            ? simState.hardwareProfile.trim()
            : undefined,
        run_label: runLabel.trim() || undefined,
        overrides: Object.keys(overrides).length > 0 ? overrides : undefined,
      });

      const runIds = res.run_ids ?? [];
      const groupIds = res.run_group_ids ?? [];
      if (isPairedAb && runIds.length >= 2) {
        onLaunched({ compareRunIds: runIds });
      } else if (groupIds.length > 0) {
        onLaunched({ groupId: groupIds[0] });
      } else if (runIds.length > 0) {
        onLaunched({ runId: runIds[0] });
      }
    } catch (err) {
      submittingRef.current = false;
      setLaunchError(parseApiError(err).message);
    }
  };

  return (
    <div className="max-w-5xl space-y-5" data-testid="benchmark-launch-page">
      {launchError && (
        <Alert variant="destructive">
          <AlertTriangle className="h-4 w-4" />
          <AlertDescription className="text-xs">{launchError}</AlertDescription>
        </Alert>
      )}

      {/* Step 1: Cluster & Load Agent */}
      <SectionCard title="1. Cluster & Load Agent" compact>
        <div className="space-y-4 text-xs">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 items-end">
            <div className="space-y-1.5">
              <Label>Target Kubernetes / OpenShift Cluster</Label>
              <Select
                value={clusterId != null ? String(clusterId) : ""}
                onValueChange={(val) => {
                  const next = Number(val);
                  setClusterId(next);
                  userChoseTargetModeRef.current = false;
                  onSelectCluster?.(next);
                }}
              >
                <SelectTrigger className="h-8 text-xs">
                  <SelectValue placeholder="Select a cluster…" />
                </SelectTrigger>
                <SelectContent>
                  {clusters.map((c) => {
                    const offline = isOffline(c.id);
                    return (
                      <SelectItem
                        key={c.id}
                        value={String(c.id)}
                        disabled={offline}
                        className="text-xs"
                      >
                        {c.name}
                        {offline ? " (Unreachable)" : ""}
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
            </div>

            {readiness && (
              <div className="flex flex-wrap items-center gap-1.5 pb-1">
                {readiness.bnk_version && (
                  <Badge variant="outline" className="text-2xs font-mono">
                    BNK {readiness.bnk_version}
                  </Badge>
                )}
                {readiness.has_f5_epp_crd && (
                  <Badge variant="info" className="text-2xs">
                    F5EPP CRD
                  </Badge>
                )}
                {readiness.has_aigateway_crd && (
                  <Badge variant="outline" className="text-2xs">
                    AIGateway
                  </Badge>
                )}
                {readiness.gpu_capacity > 0 ? (
                  <Badge variant="success" className="text-2xs">
                    {readiness.gpu_capacity} GPUs
                  </Badge>
                ) : (
                  <Badge variant="muted" className="text-2xs">
                    0 GPUs · CPU Sim Ready
                  </Badge>
                )}
              </div>
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <button
              type="button"
              onClick={() => setAgentMode("incluster")}
              className={cn(
                "rounded-lg border p-3 text-left space-y-1 transition-colors",
                agentMode === "incluster"
                  ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                  : "border-border bg-card hover:bg-muted/40",
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-foreground flex items-center gap-1.5">
                  <Rocket className="h-3.5 w-3.5 text-primary" />
                  In-Cluster Load Agent (Recommended)
                </span>
                {inClusterAgent ? (
                  <Badge variant="success" className="text-2xs gap-1">
                    <CheckCircle2 className="h-3 w-3" />
                    Connected
                  </Badge>
                ) : (
                  <Badge variant="outline" className="text-2xs">
                    Auto-deploy &amp; wait on launch
                  </Badge>
                )}
              </div>
              <p className="text-2xs text-muted-foreground">
                Zero-SSH <code className="font-mono">aiperf</code> pod inside{" "}
                <code className="font-mono">forge-benchmarks</code> with direct
                access to cluster VIPs and Services.
              </p>
            </button>

            <button
              type="button"
              onClick={() => setAgentMode("external")}
              className={cn(
                "rounded-lg border p-3 text-left space-y-1 transition-colors",
                agentMode === "external"
                  ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                  : "border-border bg-card hover:bg-muted/40",
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-foreground flex items-center gap-1.5">
                  <Server className="h-3.5 w-3.5 text-muted-foreground" />
                  External SSH / Token Agent
                </span>
                <Badge variant="outline" className="text-2xs">
                  {externalAgents.length} Online
                </Badge>
              </div>
              <p className="text-2xs text-muted-foreground">
                Dispatch from an external Linux VM that has direct L3 reachability
                to the Gateway VIP.
              </p>
            </button>
          </div>

          {agentMode === "incluster" && !inClusterAgent && (
            <div className="flex items-center gap-2 flex-wrap">
              <button
                type="button"
                onClick={() => setShowMultus((v) => !v)}
                className="text-2xs text-muted-foreground hover:text-foreground inline-flex items-center gap-1"
              >
                {showMultus ? (
                  <ChevronDown className="h-3 w-3" />
                ) : (
                  <ChevronRight className="h-3 w-3" />
                )}
                Optional Multus VLAN attachment
              </button>
              {showMultus && (
                <Input
                  value={multusNetwork}
                  onChange={(e) => setMultusNetwork(e.target.value)}
                  placeholder="e.g. f5-utils/ext-vlan"
                  className="h-7 w-56 text-xs font-mono"
                />
              )}
            </div>
          )}

          {agentMode === "external" && (
            <div className="space-y-1.5">
              <Label>Connected External Agent</Label>
              {externalAgents.length === 0 ? (
                <p className="text-xs text-warning">
                  No external load agents are connected for this cluster. Switch
                  to In-Cluster Load Agent above or provision one on Load Agents.
                </p>
              ) : (
                <Select
                  value={externalAgentId != null ? String(externalAgentId) : ""}
                  onValueChange={(v) => setExternalAgentId(Number(v))}
                >
                  <SelectTrigger className="h-8 text-xs">
                    <SelectValue placeholder="Select external agent…" />
                  </SelectTrigger>
                  <SelectContent>
                    {externalAgents.map((a) => (
                      <SelectItem key={a.id} value={String(a.id)} className="text-xs">
                        {a.name} ({a.ip_address || a.host_ip || "connected"})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
          )}
        </div>
      </SectionCard>

      {/* Step 2: Target or CPU-Only GPU Simulator */}
      <SectionCard title="2. Target or CPU-Only GPU Simulator" compact>
        <div className="space-y-4 text-xs">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
            <button
              type="button"
              disabled={clusterTargets.length === 0}
              onClick={() => {
                userChoseTargetModeRef.current = true;
                setTargetMode("target");
              }}
              className={cn(
                "rounded-lg border p-3 text-left space-y-1 transition-colors",
                clusterTargets.length === 0 && "opacity-50 cursor-not-allowed",
                targetMode === "target"
                  ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                  : "border-border bg-card hover:bg-muted/40",
              )}
            >
              <div className="flex items-center justify-between">
                <span className="font-semibold text-foreground">
                  Existing Target
                </span>
                <Badge variant="outline" className="text-2xs">
                  {clusterTargets.length} Active
                </Badge>
              </div>
              <p className="text-2xs text-muted-foreground">
                Use a discovered GPU LLM service or active simulator target on
                this cluster.
              </p>
            </button>

            <button
              type="button"
              onClick={() => {
                userChoseTargetModeRef.current = true;
                setTargetMode("simulator");
              }}
              className={cn(
                "rounded-lg border p-3 text-left space-y-1 transition-colors",
                targetMode === "simulator"
                  ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                  : "border-border bg-card hover:bg-muted/40",
              )}
            >
              <div className="flex items-center justify-between">
                <span className="font-semibold text-foreground flex items-center gap-1">
                  <Cpu className="h-3.5 w-3.5 text-info" />
                  CPU-Only GPU Simulator
                </span>
                <Badge variant="info" className="text-2xs">
                  Zero GPUs Needed
                </Badge>
              </div>
              <p className="text-2xs text-muted-foreground">
                Auto-deploy 3 KV-cache-aware replicas + F5EPP &amp; Baseline
                routes (Large 72B default).
              </p>
            </button>

            <button
              type="button"
              onClick={() => {
                userChoseTargetModeRef.current = true;
                setTargetMode("custom");
              }}
              className={cn(
                "rounded-lg border p-3 text-left space-y-1 transition-colors",
                targetMode === "custom"
                  ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                  : "border-border bg-card hover:bg-muted/40",
              )}
            >
              <span className="font-semibold text-foreground block">
                Custom Gateway VIP / URL
              </span>
              <p className="text-2xs text-muted-foreground">
                Register an F5 BNK Gateway VIP, AI Gateway URL, or OpenAI-compatible
                service inline.
              </p>
            </button>
          </div>

          {targetMode === "target" && clusterTargets.length > 0 && (
            <div className="space-y-1.5">
              <Label>Active Cluster Target</Label>
              <Select
                value={targetId != null ? String(targetId) : ""}
                onValueChange={(v) => setTargetId(Number(v))}
              >
                <SelectTrigger className="h-8 text-xs font-mono">
                  <SelectValue placeholder="Select target…" />
                </SelectTrigger>
                <SelectContent>
                  {clusterTargets.map((t) => (
                    <SelectItem
                      key={t.id}
                      value={String(t.id)}
                      className="text-xs font-mono"
                    >
                      {t.name} — {t.llm_model} ({t.proxy_count ?? 0} routes)
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}

          {targetMode === "simulator" && (
            <SimulatorConfigFields
              value={simState}
              onChange={setSimState}
              presetsCatalog={simPresetsCatalog}
            />
          )}

          {targetMode === "custom" && (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div className="space-y-1">
                <Label>Endpoint / Gateway VIP Base URL</Label>
                <Input
                  value={customUrl}
                  onChange={(e) => setCustomUrl(e.target.value)}
                  placeholder="http://192.0.2.10:8080"
                  className="h-8 text-xs font-mono"
                />
              </div>
              <div className="space-y-1">
                <Label>Served Model Identifier</Label>
                <Input
                  value={customModel}
                  onChange={(e) => setCustomModel(e.target.value)}
                  placeholder="Qwen/Qwen2.5-72B-Instruct"
                  className="h-8 text-xs font-mono"
                />
              </div>
            </div>
          )}
        </div>
      </SectionCard>

      {/* Step 3: Blueprint, BNK Target Version & Optional Overrides */}
      <SectionCard title="3. Blueprint & Launch Configuration" compact>
        <div className="space-y-4 text-xs">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 items-end">
            <div className="md:col-span-2 space-y-1.5">
              <Label>Benchmark Blueprint or Custom Profile</Label>
              <Select
                value={blueprintKey}
                onValueChange={(val) => {
                  setBlueprintKey(val);
                  const bp = blueprints.find((b) => b.key === val);
                  if (bp) setAbCompare(Boolean(bp.recommended_ab));
                  setOverrides({});
                }}
              >
                <SelectTrigger className="h-8 text-xs" data-testid="launch-blueprint-select">
                  <SelectValue placeholder="Select blueprint…" />
                </SelectTrigger>
                <SelectContent>
                  {blueprints.map((bp) => (
                    <SelectItem key={bp.key} value={bp.key} className="text-xs">
                      <span className="inline-flex items-center gap-1.5">
                        <Sparkles className="h-3 w-3 text-primary shrink-0" />
                        {bp.name}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-1.5">
              <Label>BNK Target Version</Label>
              <div>
                <BnkVersionTargetSelect
                  value={bnkVersionTarget}
                  onChange={setBnkVersionTarget}
                  detectedVersion={readiness?.bnk_version ?? null}
                  releaseVersions={releaseVersions}
                />
              </div>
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

          <div className="flex flex-wrap items-center gap-4">
            {selectedBlueprint?.recommended_ab && !isPickerAb && (
              <label className="flex items-center gap-2 cursor-pointer">
                <Checkbox
                  checked={abCompare}
                  onCheckedChange={(v) => setAbCompare(Boolean(v))}
                />
                <span className="font-medium text-foreground inline-flex items-center gap-1">
                  <GitCompare className="h-3.5 w-3.5 text-primary" />
                  Paired A/B Run (Baseline vs F5 BNK EPP with KV-cache reset)
                </span>
              </label>
            )}
            <div className="flex items-center gap-2 ml-auto">
              <Label htmlFor="launch-run-label" className="shrink-0">
                Run Label (optional)
              </Label>
              <Input
                id="launch-run-label"
                value={runLabel}
                onChange={(e) => setRunLabel(e.target.value)}
                placeholder={blueprintKey}
                className="h-8 w-56 text-xs"
              />
            </div>
          </div>

          {isPickerAb && (
            <div className="grid grid-cols-3 gap-3 rounded-md border border-border bg-muted/20 p-3">
              <div className="space-y-1">
                <Label className="text-2xs">Arm B Prefix Weight</Label>
                <Input
                  type="number"
                  step="0.5"
                  value={pickerWeights.prefix}
                  onChange={(e) =>
                    setPickerWeights((w) => ({ ...w, prefix: e.target.value }))
                  }
                  className="h-7 text-xs font-mono"
                />
              </div>
              <div className="space-y-1">
                <Label className="text-2xs">Arm B Queue Weight</Label>
                <Input
                  type="number"
                  step="0.5"
                  value={pickerWeights.queue}
                  onChange={(e) =>
                    setPickerWeights((w) => ({ ...w, queue: e.target.value }))
                  }
                  className="h-7 text-xs font-mono"
                />
              </div>
              <div className="space-y-1">
                <Label className="text-2xs">Arm B KV Weight</Label>
                <Input
                  type="number"
                  step="0.5"
                  value={pickerWeights.kv}
                  onChange={(e) =>
                    setPickerWeights((w) => ({ ...w, kv: e.target.value }))
                  }
                  className="h-7 text-xs font-mono"
                />
              </div>
            </div>
          )}

          {selectedBlueprint?.requires_virtual_key && (
            <div className="space-y-1.5">
              <Label className="inline-flex items-center gap-1">
                <KeyRound className="h-3.5 w-3.5 text-primary" />
                AITenant Virtual Key (Bearer Token)
              </Label>
              <Input
                type="password"
                value={virtualKey}
                onChange={(e) => setVirtualKey(e.target.value)}
                placeholder="sk-… (leave blank if stored on target route)"
                className="h-8 text-xs font-mono"
              />
            </div>
          )}

          <div className="pt-1 border-t border-border/60">
            <button
              type="button"
              onClick={() => setAdvancedOpen((v) => !v)}
              className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground hover:text-foreground"
              data-testid="toggle-advanced-aiperf"
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              Advanced aiperf Tuning
              {Object.keys(overrides).length > 0 && (
                <Badge variant="info" className="text-2xs">
                  {Object.keys(overrides).length} customized
                </Badge>
              )}
              {advancedOpen ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
            </button>
            {advancedOpen && (
              <div className="mt-3">
                <AiperfSettingsEditor
                  value={effectiveSettings}
                  onChange={(next) => {
                    const diff: Record<string, unknown> = {};
                    for (const [k, v] of Object.entries(next)) {
                      if (baseSettings[k] !== v) diff[k] = v;
                    }
                    setOverrides(diff);
                  }}
                  lockedNote="Target URL, model, and endpoint are bound from Step 2 at launch."
                />
              </div>
            )}
          </div>
        </div>
      </SectionCard>

      <div className="flex items-center justify-between gap-3 pt-1">
        <Button variant="outline" size="sm" onClick={onCancel} className="gap-1.5">
          <ArrowLeft className="h-3.5 w-3.5" />
          Cancel
        </Button>
        <Button
          size="sm"
          disabled={!canLaunch}
          onClick={handleLaunch}
          className="gap-1.5 px-5"
          data-testid="launch-benchmark-submit"
        >
          {isLaunching ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <Play className="h-4 w-4" />
          )}
          {isPairedAb ? "Launch Paired A/B Run" : "Launch Benchmark"}
        </Button>
      </div>
    </div>
  );
}
