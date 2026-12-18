/**
 * BenchmarkTargetsTab — D-020: target CRUD, proxy deployment management,
 * scan/add dialogs. Detail view + list view rendered in SectionCards;
 * status conveyed via Badge variants only (no inline color styles).
 * Action buttons are outline/ghost; primary form-submit stays solid.
 */
import { useState, useMemo, useEffect } from "react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Checkbox } from "@/components/ui/checkbox";
import { Skeleton } from "@/components/ui/skeleton";
import { TimeAgo } from "@/components/ui/TimeAgo";
import { SectionCard } from "@/components/ui/section-card";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Zap,
  Trash2,
  Search,
  Loader2,
  Plus,
  Play,
  RefreshCw,
  Server,
  Pencil,
  SlidersHorizontal,
  Cpu,
  AlertTriangle,
  CheckCircle2,
  RotateCcw,
} from "lucide-react";
import {
  useBenchmarkTargets,
  useBenchmarkTarget,
  useCreateBenchmarkTarget,
  useUpdateBenchmarkTarget,
  useDeleteBenchmarkTarget,
  useValidateBenchmarkTarget,
  useTargetModels,
  useDeployProxy,
  useDeleteProxyDeployment,
  useRedeployProxy,
  useValidateProxyRoute,
  useUpdateF5EppConfig,
  useResetF5EppConfig,
  useF5EppMetrics,
  useDiscoverProxies,
  useDiscoverTargets,
  useDeployGpuSimulator,
  useSimulatorPresets,
  useTriggerRun,
  useRunScenario,
  useScenarios,
  useBenchmarkAgents,
} from "@/hooks/useBenchmarks";
import { useAllClusters } from "@/hooks/useK8sClusters";
import {
  useClusterNamespaces,
  useClusterResources,
} from "@/hooks/useK8sResources";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useRole } from "@/hooks/useRole";
import {
  DEFAULT_SIMULATOR_SELECTION,
  type SimulatorSelectionState,
} from "./benchmark-constants";
import {
  ProxyBadge,
  RoutingEngineBadge,
  SimulatedGpuBadge,
  ValidationStepsPanel,
  SimulatorConfigFields,
} from "./benchmark-utils";
import { BenchmarkRunGroupView } from "./BenchmarkRunGroupView";
import type {
  BenchmarkTargetDetail,
  ProxyDeployment,
  ValidationStep,
} from "@/types";

type TargetStatus = "active" | "inactive" | "validating" | "error";
type ProxyDeployStatus =
  | "discovered"
  | "pending"
  | "deploying"
  | "ready"
  | "failed"
  | "uninstalling"
  | "uninstalled";

const TARGET_STATUS_BADGE: Record<
  TargetStatus,
  { label: string; variant: BadgeProps["variant"] }
> = {
  active: { label: "Active", variant: "success" },
  inactive: { label: "Inactive", variant: "muted" },
  validating: { label: "Validating", variant: "warning" },
  error: { label: "Error", variant: "destructive" },
};

const PROXY_DEPLOY_BADGE: Record<
  ProxyDeployStatus,
  { label: string; variant: BadgeProps["variant"] }
> = {
  discovered: { label: "Discovered", variant: "info" },
  pending: { label: "Pending", variant: "muted" },
  deploying: { label: "Deploying", variant: "warning" },
  ready: { label: "Ready", variant: "success" },
  failed: { label: "Failed", variant: "destructive" },
  uninstalling: { label: "Uninstalling", variant: "warning" },
  uninstalled: { label: "Uninstalled", variant: "muted" },
};

// ProxyDeployment.routing_info keys shown on the proxy card, in order.
const ROUTING_INFO_LABELS: [string, string][] = [
  ["epp", "EPP"],
  ["model_server", "Model server"],
  ["tokens", "Tokens"],
  ["kv_events", "KV events"],
];

function targetBadge(status: string) {
  return (
    TARGET_STATUS_BADGE[status as TargetStatus] ?? TARGET_STATUS_BADGE.active
  );
}
function proxyDeployBadge(status: string) {
  return (
    PROXY_DEPLOY_BADGE[status as ProxyDeployStatus] ??
    PROXY_DEPLOY_BADGE.pending
  );
}

export interface BenchmarkTargetsTabProps {
  selectedClusterId?: number;
  projectId?: number | null;
  bnkVersionTarget?: string;
}

function EppMetricsInlineBadge({
  targetId,
  proxyId,
}: {
  targetId: number;
  proxyId: number;
}) {
  const { data } = useF5EppMetrics(targetId, proxyId);
  if (!data?.reachable) return null;
  return (
    <Badge
      variant="outline"
      className="text-2xs font-mono border-info/40 bg-info/10 text-info"
      title={data.detail}
    >
      :9090 HCL {Math.round(data.hcl_picks)} · Linear{" "}
      {Math.round(data.linear_weighted_picks)}
    </Badge>
  );
}

export function BenchmarkTargetsTab({
  selectedClusterId,
  projectId,
  bnkVersionTarget = "auto",
}: BenchmarkTargetsTabProps = {}) {
  const { isOperator: canWrite } = useRole();
  const { states: connectivityStates } = useConnectivity();
  const targetParams = useMemo(() => {
    const p: { cluster_id?: number; project_id?: number } = {};
    if (selectedClusterId != null) p.cluster_id = selectedClusterId;
    if (projectId != null) p.project_id = projectId;
    return Object.keys(p).length > 0 ? p : undefined;
  }, [selectedClusterId, projectId]);
  const { data: targetsData, isLoading } = useBenchmarkTargets(targetParams);
  const [selectedTargetId, setSelectedTargetId] = useState<number | null>(null);
  const { data: targetDetail } = useBenchmarkTarget(
    selectedTargetId ?? undefined,
  );
  const [showCreateDialog, setShowCreateDialog] = useState(false);
  const [showEditDialog, setShowEditDialog] = useState(false);
  const [showSimulatorDialog, setShowSimulatorDialog] = useState(false);
  const [simClusterId, setSimClusterId] = useState("");
  const [simAutoPatchNs, setSimAutoPatchNs] = useState(true);
  const [simState, setSimState] = useState<SimulatorSelectionState>(
    DEFAULT_SIMULATOR_SELECTION,
  );

  // Edit Target form state
  const [editBaseUrl, setEditBaseUrl] = useState("");
  const [editEndpoint, setEditEndpoint] = useState("/v1/chat/completions");
  const [editModel, setEditModel] = useState("");
  const [editHostHeader, setEditHostHeader] = useState("");
  const [editVirtualKey, setEditVirtualKey] = useState("");
  const [editVerifyTls, setEditVerifyTls] = useState(false);

  // Guided Proxy Wiring Dialogs ("f5-bnk-epp" | "f5-aigateway" | "external" | null)
  const [wireMode, setWireMode] = useState<
    "f5-bnk-epp" | "f5-aigateway" | "external" | null
  >(null);
  const [wireGatewayName, setWireGatewayName] = useState("");
  const [wireGatewayNs, setWireGatewayNs] = useState("");
  const [wireAutoPatchNs, setWireAutoPatchNs] = useState(true);
  const [wireEppEngine, setWireEppEngine] = useState<"vllm" | "dynamo">("vllm");
  const [wireNatsUrl, setWireNatsUrl] = useState("");
  const [wireAigwName, setWireAigwName] = useState("");
  const [wireHostHeader, setWireHostHeader] = useState("");
  const [wireVirtualKey, setWireVirtualKey] = useState("");
  const [wireExtType, setWireExtType] = useState("istio");
  const [wireCustomLabel, setWireCustomLabel] = useState("");
  const [wireExtUrl, setWireExtUrl] = useState("");

  // Per-proxy 3-step validation results + Configure Picker drawer state
  const [proxyValidationSteps, setProxyValidationSteps] = useState<
    Record<number, { steps: ValidationStep[]; detectedModels: string[] }>
  >({});
  const [pickerProxy, setPickerProxy] = useState<ProxyDeployment | null>(null);
  const [pickerType, setPickerType] = useState<
    "hcl-picker" | "linear-weighted-picker"
  >("linear-weighted-picker");
  const [prefixWeight, setPrefixWeight] = useState("4.0");
  const [queueWeight, setQueueWeight] = useState("2.0");
  const [kvWeight, setKvWeight] = useState("2.0");

  const createTarget = useCreateBenchmarkTarget();
  const updateTarget = useUpdateBenchmarkTarget();
  const deleteTarget = useDeleteBenchmarkTarget();
  const validateTarget = useValidateBenchmarkTarget();
  const { data: targetModelsResp } = useTargetModels(
    selectedTargetId ?? undefined,
    showEditDialog && selectedTargetId != null,
  );
  const deployProxy = useDeployProxy();
  const deleteProxyDeploy = useDeleteProxyDeployment();
  const redeployProxy = useRedeployProxy();
  const validateProxyRoute = useValidateProxyRoute();
  const updateEppConfig = useUpdateF5EppConfig();
  const resetEppConfig = useResetF5EppConfig();
  const discoverProxies = useDiscoverProxies();
  const discoverTargets = useDiscoverTargets();
  const deploySimulator = useDeployGpuSimulator();
  const { data: simPresetsCatalog } = useSimulatorPresets(showSimulatorDialog);
  const triggerRun = useTriggerRun();
  const runScenario = useRunScenario();

  // Scenario picker + the run-group launched from this view (parent + N child runs)
  const { data: scenarioCatalog } = useScenarios();
  const scenarios = useMemo(
    () => scenarioCatalog?.scenarios ?? [],
    [scenarioCatalog?.scenarios],
  );
  const defaultScenarioKey = scenarios[0]?.key ?? "inferencex-agentx-mvp";
  const [selectedScenarioKey, setSelectedScenarioKey] =
    useState(defaultScenarioKey);
  const [activeRunGroupId, setActiveRunGroupId] = useState<number | null>(null);

  useEffect(() => {
    if (!selectedScenarioKey && scenarios.length > 0) {
      setSelectedScenarioKey(defaultScenarioKey);
    }
  }, [scenarios, defaultScenarioKey, selectedScenarioKey]);

  // Check if any agents are connected or actively running
  const { data: agents } = useBenchmarkAgents();
  const hasConnectedAgent = (agents ?? []).some(
    (a) => a.status === "connected" || a.status === "running",
  );

  // K8s discovery hooks for the form
  const { data: clustersData } = useAllClusters();
  const clusters = useMemo(() => {
    const all = clustersData?.clusters ?? [];
    return projectId != null
      ? all.filter((c) => c.project_id === projectId)
      : all;
  }, [clustersData?.clusters, projectId]);

  const isClusterOffline = (cid: number | string) => {
    const id = Number(cid);
    return (
      id > 0 &&
      connectivityStates[reachabilityKey("cluster", id)]?.state ===
        "unreachable"
    );
  };

  // Scan Cluster state
  const [showScanDialog, setShowScanDialog] = useState(false);
  const [scanClusterId, setScanClusterId] = useState("");
  const [selectedScanUrls, setSelectedScanUrls] = useState<Set<string>>(
    new Set(),
  );

  // Create form state
  const [formName, setFormName] = useState("");
  const [formDescription, setFormDescription] = useState("");
  const [formClusterId, setFormClusterId] = useState("");
  const [formLlmBaseUrl, setFormLlmBaseUrl] = useState("");
  const [formLlmModel, setFormLlmModel] = useState("");
  const [formLlmNamespace, setFormLlmNamespace] = useState("");
  const [formProxyNamespace, setFormProxyNamespace] = useState("perf-proxies");
  const [useCustomUrl, setUseCustomUrl] = useState(false);

  const formClusterOffline = isClusterOffline(formClusterId);

  // Fetch namespaces + services when a REACHABLE cluster is selected
  const { data: nsData } = useClusterNamespaces(Number(formClusterId) || 0, {
    enabled: !!formClusterId && !formClusterOffline,
  });
  const namespaces = nsData?.namespaces ?? [];

  const { data: svcData } = useClusterResources(
    Number(formClusterId) || 0,
    "service",
    formLlmNamespace ? { namespace: formLlmNamespace } : undefined,
    { enabled: !!formClusterId && !!formLlmNamespace && !formClusterOffline },
  );

  // Build service URL options from discovered services
  const serviceOptions = useMemo(() => {
    if (!svcData?.resources) return [];
    return svcData.resources.map((svc) => {
      const ports = (svc.spec as Record<string, unknown>)?.ports as
        | Array<{ port: number; name?: string }>
        | undefined;
      const port = ports?.[0]?.port ?? 80;
      const ns = svc.metadata?.namespace || formLlmNamespace || "default";
      const url = `http://${svc.metadata.name}.${ns}:${port}`;
      return { name: svc.metadata.name, url, port };
    });
  }, [svcData, formLlmNamespace]);

  const resetForm = () => {
    setFormName("");
    setFormDescription("");
    setFormClusterId(
      selectedClusterId && !isClusterOffline(selectedClusterId)
        ? String(selectedClusterId)
        : "",
    );
    setFormLlmBaseUrl("");
    setFormLlmModel("");
    setFormLlmNamespace("");
    setFormProxyNamespace("perf-proxies");
    setUseCustomUrl(false);
  };

  const targets = targetsData?.targets ?? [];

  if (isLoading) {
    return (
      <div className="space-y-3">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-full" />
      </div>
    );
  }

  // Detail view for selected target
  if (selectedTargetId && targetDetail) {
    const isVal = validateTarget.isPending;
    const tBadge = targetBadge(targetDetail.status);
    const clusterName =
      targetDetail.cluster_name ||
      clusters.find((c) => c.id === targetDetail.cluster_id)?.name ||
      `Cluster #${targetDetail.cluster_id}`;
    const proxies =
      (targetDetail as BenchmarkTargetDetail).proxy_deployments ?? [];
    const deployedTypes = new Set(proxies.map((p) => p.proxy_type));
    const targetTags =
      (targetDetail.tags as Record<string, unknown> | null) ?? {};
    const targetSteps =
      validateTarget.data?.id === targetDetail.id
        ? validateTarget.data.steps
        : targetDetail.steps;
    const discoveredModels = Array.from(
      new Set([
        ...(targetModelsResp?.detected_models ?? []),
        ...(validateTarget.data?.detected_models ?? []),
        ...(targetDetail.detected_models ?? []),
      ]),
    );

    return (
      <div className="space-y-6">
        {/* Header with back button */}
        <div className="flex items-center justify-between flex-wrap gap-3">
          <div className="flex items-center gap-3">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setSelectedTargetId(null);
                setActiveRunGroupId(null);
              }}
            >
              ← Back to targets
            </Button>
            <h3 className="text-lg font-semibold text-foreground">
              {targetDetail.name}
            </h3>
            <Badge variant={tBadge.variant}>{tBadge.label}</Badge>
            <SimulatedGpuBadge
              tags={targetDetail.tags as Record<string, unknown> | null}
              isSimulatedGpu={targetDetail.is_simulated_gpu}
            />
          </div>
          {canWrite && (
            <div className="flex gap-2 flex-wrap">
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  setEditBaseUrl(targetDetail.llm_base_url || "");
                  setEditEndpoint(
                    targetDetail.llm_endpoint || "/v1/chat/completions",
                  );
                  setEditModel(targetDetail.llm_model || "");
                  setEditHostHeader(String(targetTags.host_header ?? ""));
                  setEditVirtualKey("");
                  setEditVerifyTls(Boolean(targetTags.verify_tls));
                  setShowEditDialog(true);
                }}
              >
                <Pencil className="h-3.5 w-3.5 mr-1" />
                Edit Target
              </Button>
              <Button
                variant="outline"
                size="sm"
                disabled={isVal}
                onClick={() => validateTarget.mutate(targetDetail.id)}
              >
                {isVal ? (
                  <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                ) : (
                  <RefreshCw className="h-4 w-4 mr-1" />
                )}
                Validate
              </Button>
              <Button
                variant="outline"
                size="sm"
                className="text-destructive hover:bg-destructive/10"
                onClick={() => {
                  if (
                    confirm(
                      `Delete target "${targetDetail.name}" and cancel any active benchmark runs?`,
                    )
                  ) {
                    deleteTarget.mutate(targetDetail.id, {
                      onSuccess: () => setSelectedTargetId(null),
                    });
                  }
                }}
              >
                <Trash2 className="h-4 w-4 mr-1" />
                Delete
              </Button>
            </div>
          )}
        </div>

        {/* Target Info */}
        <SectionCard title="Target details" compact>
          <div className="grid grid-cols-2 md:grid-cols-5 gap-4 text-sm">
            <div>
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                Cluster
              </span>
              <p className="flex items-center gap-1.5 text-xs font-medium mt-1 text-foreground">
                <Server className="h-3.5 w-3.5 text-primary shrink-0" />
                {clusterName}
              </p>
            </div>
            <div>
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                LLM endpoint
              </span>
              <p className="font-mono text-xs mt-1 text-foreground/80 break-all">
                {targetDetail.llm_base_url}
              </p>
            </div>
            <div>
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                Model
              </span>
              <p className="font-mono text-xs mt-1 text-foreground/80">
                {targetDetail.llm_model}
              </p>
            </div>
            <div>
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                LLM namespace
              </span>
              <p className="font-mono text-xs mt-1 text-foreground/80">
                {targetDetail.llm_namespace}
              </p>
            </div>
            <div>
              <span className="text-xs uppercase tracking-wider text-muted-foreground">
                Last validated
              </span>
              <p className="text-xs mt-1 text-foreground/80">
                {targetDetail.last_validated ? (
                  <TimeAgo dateStr={targetDetail.last_validated} />
                ) : (
                  "—"
                )}
              </p>
            </div>
          </div>
          {targetDetail.validation_msg && (
            <p
              className={cn(
                "text-xs mt-3 pt-2 border-t border-border/60",
                targetDetail.status === "error"
                  ? "text-destructive font-medium"
                  : "text-muted-foreground",
              )}
            >
              {targetDetail.validation_msg}
            </p>
          )}
          {targetSteps && targetSteps.length > 0 && (
            <ValidationStepsPanel
              steps={targetSteps}
              detectedModels={discoveredModels}
              className="mt-3"
            />
          )}
        </SectionCard>

        {/* Proxy Deployments */}
        <div>
          <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
            <h4 className="text-sm font-semibold text-foreground">
              Proxy routes ({proxies.length})
            </h4>
            {canWrite && (
              <div className="flex gap-2 items-center flex-wrap">
                {scenarios.length > 0 && (
                  <Select
                    value={selectedScenarioKey}
                    onValueChange={setSelectedScenarioKey}
                  >
                    <SelectTrigger className="h-7 w-auto min-w-[210px] max-w-[320px] text-xs [&>span]:truncate">
                      <SelectValue placeholder="Select scenario…" />
                    </SelectTrigger>
                    <SelectContent>
                      {scenarios.map((s) => (
                        <SelectItem
                          key={s.key}
                          value={s.key}
                          className="text-xs whitespace-nowrap"
                        >
                          <span className="flex items-center gap-2 whitespace-nowrap">
                            <span>{s.name}</span>
                            {s.trace_driven && (
                              <Badge
                                variant="outline"
                                className="h-4 px-1 text-2xs border-info text-info shrink-0"
                              >
                                trace
                              </Badge>
                            )}
                            <span className="text-muted-foreground shrink-0">
                              ({s.child_run_count} runs)
                            </span>
                          </span>
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
                <div className="flex gap-1.5 flex-wrap">
                  {!deployedTypes.has("f5-bnk") && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs"
                      disabled={deployProxy.isPending}
                      onClick={() =>
                        deployProxy.mutate({
                          targetId: selectedTargetId,
                          data: {
                            proxy_type: "f5-bnk",
                            bnk_version_target: bnkVersionTarget,
                          },
                        })
                      }
                    >
                      <Plus className="h-3 w-3 mr-1" />
                      Wire F5 BNK Baseline
                    </Button>
                  )}
                  {!deployedTypes.has("f5-bnk-epp") && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs border-primary/40 text-primary"
                      onClick={() => {
                        setWireGatewayName("");
                        setWireGatewayNs("");
                        setWireAutoPatchNs(true);
                        setWireEppEngine("vllm");
                        setWireNatsUrl("");
                        setWireMode("f5-bnk-epp");
                      }}
                    >
                      <Plus className="h-3 w-3 mr-1" />
                      Wire F5 EPP Route
                    </Button>
                  )}
                  {!deployedTypes.has("f5-aigateway") && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs"
                      onClick={() => {
                        setWireAigwName("");
                        setWireHostHeader("");
                        setWireVirtualKey("");
                        setWireMode("f5-aigateway");
                      }}
                    >
                      <Plus className="h-3 w-3 mr-1" />
                      Wire F5 AI Gateway
                    </Button>
                  )}
                  {!deployedTypes.has("direct") && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs"
                      disabled={deployProxy.isPending}
                      onClick={() =>
                        deployProxy.mutate({
                          targetId: selectedTargetId,
                          data: { proxy_type: "direct" },
                        })
                      }
                    >
                      <Plus className="h-3 w-3 mr-1" />
                      Direct Service Baseline
                    </Button>
                  )}
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() => {
                      setWireExtType("istio");
                      setWireCustomLabel("");
                      setWireExtUrl("");
                      setWireHostHeader("");
                      setWireVirtualKey("");
                      setWireMode("external");
                    }}
                  >
                    <Plus className="h-3 w-3 mr-1" />
                    Attach Existing Proxy
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 text-xs"
                    disabled={discoverProxies.isPending}
                    onClick={() => discoverProxies.mutate(selectedTargetId)}
                  >
                    <Search className="h-3 w-3 mr-1" />
                    Rediscover
                  </Button>
                </div>
              </div>
            )}
          </div>

          {proxies.length === 0 ? (
            <SectionCard>
              <div className="text-center py-6">
                <Search className="h-8 w-8 mx-auto text-muted-foreground mb-2" />
                <p className="text-sm text-foreground mb-3">
                  No proxies found yet.
                </p>
                {canWrite && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => discoverProxies.mutate(selectedTargetId)}
                    disabled={discoverProxies.isPending}
                  >
                    {discoverProxies.isPending ? (
                      <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                    ) : (
                      <Search className="h-4 w-4 mr-1" />
                    )}
                    {discoverProxies.isPending
                      ? "Scanning cluster..."
                      : "Discover existing proxies"}
                  </Button>
                )}
                <p className="text-xs text-muted-foreground mt-3">
                  Scans the cluster for F5 BNK + F5EPP, F5 BNK TMM, Envoy AI
                  Gateway, llm-d Router, Envoy, Nginx, HAProxy, and NodePort.
                </p>
              </div>
            </SectionCard>
          ) : (
            <div className="grid gap-3 md:grid-cols-2">
              {proxies.map((proxy) => {
                const pBadge = proxyDeployBadge(proxy.status);
                const isTransitional =
                  proxy.status === "deploying" ||
                  proxy.status === "uninstalling" ||
                  proxy.status === "pending";
                const canRun =
                  proxy.status === "ready" || proxy.status === "discovered";
                const canRedeploy =
                  proxy.status === "ready" ||
                  proxy.status === "failed" ||
                  proxy.status === "uninstalled";

                const rinfo =
                  (proxy.routing_info as Record<string, unknown> | null) ?? {};
                const isF5Epp = proxy.proxy_type === "f5-bnk-epp";
                const eppEngine = String(rinfo.engine || "vllm");
                const eppPicker = String(rinfo.picker_type || "hcl-picker");
                const eppSource = String(rinfo.config_source || "Generated");
                const eppWeights = rinfo.picker_weights as
                  | Record<string, number>
                  | undefined;
                const weightsSummary = eppWeights
                  ? `${eppWeights.prefix_weight ?? 4}/${eppWeights.queue_weight ?? 2}/${eppWeights.kv_weight ?? 2} · `
                  : "";
                const pValSteps = proxyValidationSteps[proxy.id];

                return (
                  <SectionCard key={proxy.id} compact>
                    <div className="flex items-center justify-between mb-2 gap-2 flex-wrap">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <ProxyBadge proxy={proxy.proxy_type} />
                        <RoutingEngineBadge proxy={proxy.proxy_type} />
                        <Badge
                          variant={pBadge.variant}
                          className="text-xs gap-1"
                        >
                          {isTransitional && (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          )}
                          {pBadge.label}
                        </Badge>
                        {isF5Epp && canRun && (
                          <>
                            <Badge variant="outline" className="text-2xs font-mono">
                              Engine:{" "}
                              {eppEngine === "dynamo"
                                ? "dynamo (NATS)"
                                : "vllm (ZMQ)"}
                            </Badge>
                            <Badge
                              variant="outline"
                              className="text-2xs font-mono border-primary/40 text-primary"
                            >
                              Picker: {eppPicker} ({weightsSummary}
                              {eppSource})
                            </Badge>
                            <EppMetricsInlineBadge
                              targetId={selectedTargetId}
                              proxyId={proxy.id}
                            />
                          </>
                        )}
                      </div>
                      {canWrite && (
                      <div className="flex items-center gap-1 flex-wrap">
                        {canRun && (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-6 px-2 text-xs"
                            disabled={validateProxyRoute.isPending}
                            onClick={() =>
                              validateProxyRoute.mutate(
                                {
                                  targetId: selectedTargetId,
                                  proxyId: proxy.id,
                                },
                                {
                                  onSuccess: (res) =>
                                    setProxyValidationSteps((prev) => ({
                                      ...prev,
                                      [proxy.id]: {
                                        steps: res.steps ?? [],
                                        detectedModels:
                                          res.detected_models ?? [],
                                      },
                                    })),
                                },
                              )
                            }
                          >
                            <CheckCircle2 className="h-3 w-3 mr-1" />
                            Validate Route
                          </Button>
                        )}
                        {isF5Epp && canRun && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-6 px-2 text-xs gap-1"
                            onClick={() => {
                              setPickerProxy(proxy);
                              setPickerType(
                                eppPicker === "linear-weighted-picker"
                                  ? "linear-weighted-picker"
                                  : "hcl-picker",
                              );
                              setPrefixWeight(
                                String(eppWeights?.prefix_weight ?? 4.0),
                              );
                              setQueueWeight(
                                String(eppWeights?.queue_weight ?? 2.0),
                              );
                              setKvWeight(String(eppWeights?.kv_weight ?? 2.0));
                            }}
                          >
                            <SlidersHorizontal className="h-3 w-3" />
                            Configure Picker
                          </Button>
                        )}
                        {canRun && (
                          <TooltipProvider delayDuration={200}>
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <span tabIndex={0}>
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    className={cn(
                                      "h-6 px-2 text-xs",
                                      !hasConnectedAgent && "opacity-50",
                                    )}
                                    onClick={() => {
                                      if (!hasConnectedAgent) return;
                                      triggerRun.mutate({
                                        targetId: selectedTargetId,
                                        proxyId: proxy.id,
                                        data: {
                                          run_label: `${proxy.proxy_type}-${targetDetail.name}`,
                                        },
                                      });
                                    }}
                                    disabled={
                                      !hasConnectedAgent || triggerRun.isPending
                                    }
                                  >
                                    <Play
                                      className={cn(
                                        "h-3 w-3 mr-1",
                                        triggerRun.isPending && "animate-pulse",
                                      )}
                                    />
                                    Run test
                                  </Button>
                                </span>
                              </TooltipTrigger>
                              <TooltipContent
                                side="top"
                                className="max-w-[250px] text-xs"
                              >
                                {hasConnectedAgent
                                  ? "Trigger a benchmark run via the connected agent"
                                  : "No connected agent — register one on the Agents tab first"}
                              </TooltipContent>
                            </Tooltip>
                          </TooltipProvider>
                        )}
                        {canRun && (
                          <TooltipProvider delayDuration={200}>
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <span tabIndex={0}>
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    className={cn(
                                      "h-6 px-2 text-xs",
                                      hasConnectedAgent && selectedScenarioKey
                                        ? "text-primary hover:text-primary hover:bg-primary/10"
                                        : "text-muted-foreground opacity-50",
                                    )}
                                    onClick={() => {
                                      if (
                                        !hasConnectedAgent ||
                                        !selectedScenarioKey
                                      )
                                        return;
                                      runScenario.mutate(
                                        {
                                          targetId: selectedTargetId,
                                          proxyId: proxy.id,
                                          data: {
                                            scenario_key: selectedScenarioKey,
                                            run_label: `${selectedScenarioKey}-${proxy.proxy_type}-${targetDetail.name}`,
                                          },
                                        },
                                        {
                                          onSuccess: (res) =>
                                            setActiveRunGroupId(
                                              res.run_group_id,
                                            ),
                                        },
                                      );
                                    }}
                                    disabled={
                                      !hasConnectedAgent ||
                                      !selectedScenarioKey ||
                                      runScenario.isPending
                                    }
                                  >
                                    <Zap
                                      className={cn(
                                        "h-3 w-3 mr-1",
                                        runScenario.isPending &&
                                          "animate-pulse",
                                      )}
                                    />
                                    Run Scenario
                                  </Button>
                                </span>
                              </TooltipTrigger>
                              <TooltipContent
                                side="top"
                                className="max-w-[250px] text-xs"
                              >
                                {!hasConnectedAgent
                                  ? "No connected agent — register one on the Agents tab first"
                                  : !selectedScenarioKey
                                    ? "Select a scenario above first"
                                    : "Expand the scenario into a run-group (parent + N child runs)"}
                              </TooltipContent>
                            </Tooltip>
                          </TooltipProvider>
                        )}
                        {canRedeploy && (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground"
                            onClick={() =>
                              redeployProxy.mutate({
                                targetId: selectedTargetId,
                                proxyId: proxy.id,
                              })
                            }
                            disabled={redeployProxy.isPending}
                          >
                            <RefreshCw
                              className={cn(
                                "h-3 w-3 mr-1",
                                redeployProxy.isPending && "animate-spin",
                              )}
                            />
                            Redeploy
                          </Button>
                        )}
                        <Button
                          variant="ghost"
                          size="sm"
                          className="h-6 w-6 p-0 text-muted-foreground hover:text-destructive"
                          disabled={isTransitional || deleteProxyDeploy.isPending}
                          title="Delete proxy route"
                          onClick={() => {
                            if (
                              confirm(`Remove ${proxy.proxy_type} route?`)
                            ) {
                              deleteProxyDeploy.mutate({
                                targetId: selectedTargetId,
                                proxyId: proxy.id,
                              });
                            }
                          }}
                        >
                          <Trash2 className="h-3 w-3" />
                        </Button>
                      </div>
                      )}
                    </div>
                    <div className="space-y-1 text-xs">
                      {proxy.helm_chart && (
                        <p className="text-muted-foreground">
                          Chart:{" "}
                          <span className="font-mono text-foreground/80">
                            {proxy.helm_chart}:{proxy.helm_version}
                          </span>
                        </p>
                      )}
                      {proxy.proxy_url && (
                        <p className="text-muted-foreground">
                          Internal:{" "}
                          <span className="font-mono text-foreground/80">
                            {proxy.proxy_url}
                          </span>
                        </p>
                      )}
                      {proxy.external_url && (
                        <p className="text-muted-foreground">
                          External:{" "}
                          <span className="font-mono text-foreground/80">
                            {proxy.external_url}
                          </span>
                        </p>
                      )}
                      {proxy.routing_info &&
                        ROUTING_INFO_LABELS.filter(
                          ([key]) => proxy.routing_info?.[key],
                        ).map(([key, label]) => (
                          <p key={key} className="text-muted-foreground">
                            {label}:{" "}
                            <span className="text-foreground/80">
                              {String(proxy.routing_info?.[key])}
                            </span>
                          </p>
                        ))}
                      {proxy.deployed_at && (
                        <p className="text-muted-foreground">
                          Deployed: <TimeAgo dateStr={proxy.deployed_at} />
                        </p>
                      )}
                      {proxy.status_message && (
                        <p
                          className={cn(
                            "italic",
                            proxy.status === "failed"
                              ? "text-destructive"
                              : "text-muted-foreground",
                          )}
                        >
                          {proxy.status_message}
                        </p>
                      )}
                      {pValSteps && pValSteps.steps.length > 0 && (
                        <ValidationStepsPanel
                          steps={pValSteps.steps}
                          detectedModels={pValSteps.detectedModels}
                          className="mt-2"
                        />
                      )}
                    </div>
                  </SectionCard>
                );
              })}
            </div>
          )}
        </div>

        {/* Scenario run-group results (parent aggregate + child runs) */}
        {activeRunGroupId !== null && (
          <BenchmarkRunGroupView groupId={activeRunGroupId} />
        )}

        {/* Edit Target Dialog */}
        <Dialog open={showEditDialog} onOpenChange={setShowEditDialog}>
          <DialogContent className="sm:max-w-lg">
            <DialogHeader>
              <DialogTitle>Edit Target — {targetDetail.name}</DialogTitle>
              <DialogDescription>
                Update upstream URL, OpenAI endpoint path, model identifier, or
                optional Host / Virtual Key headers.
              </DialogDescription>
            </DialogHeader>
            <div className="space-y-3 py-2 text-xs">
              <div className="space-y-1">
                <Label>LLM Base URL</Label>
                <Input
                  value={editBaseUrl}
                  onChange={(e) => setEditBaseUrl(e.target.value)}
                  className="font-mono text-xs"
                />
              </div>
              <div className="space-y-1">
                <Label>OpenAI Endpoint Path</Label>
                <Input
                  value={editEndpoint}
                  onChange={(e) => setEditEndpoint(e.target.value)}
                  className="font-mono text-xs"
                />
              </div>
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <Label>LLM Model</Label>
                  {discoveredModels.length > 0 && (
                    <span className="text-2xs text-muted-foreground">
                      {discoveredModels.length} detected from cluster/endpoint
                    </span>
                  )}
                </div>
                {discoveredModels.length > 0 && (
                  <Select value={editModel} onValueChange={setEditModel}>
                    <SelectTrigger className="h-8 text-xs font-mono mb-1.5">
                      <SelectValue placeholder="Pick detected model…" />
                    </SelectTrigger>
                    <SelectContent>
                      {discoveredModels.map((m) => (
                        <SelectItem key={m} value={m} className="font-mono text-xs">
                          {m}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
                <Input
                  value={editModel}
                  onChange={(e) => setEditModel(e.target.value)}
                  placeholder="e.g. Qwen/Qwen2.5-72B-Instruct"
                  className="font-mono text-xs"
                />
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <div className="space-y-1">
                  <Label>Host Header (optional)</Label>
                  <Input
                    value={editHostHeader}
                    onChange={(e) => setEditHostHeader(e.target.value)}
                    placeholder="e.g. llm.forge.local"
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <Label>Virtual Key / Bearer Token (optional)</Label>
                  <Input
                    type="password"
                    value={editVirtualKey}
                    onChange={(e) => setEditVirtualKey(e.target.value)}
                    placeholder="Leave blank to keep existing"
                    className="font-mono text-xs"
                  />
                </div>
              </div>
              <label className="flex items-center gap-2 cursor-pointer pt-1">
                <Checkbox
                  checked={editVerifyTls}
                  onCheckedChange={(v) => setEditVerifyTls(Boolean(v))}
                />
                <span>Verify TLS certificates on HTTPS upstream checks</span>
              </label>
            </div>
            <DialogFooter>
              <Button variant="outline" onClick={() => setShowEditDialog(false)}>
                Cancel
              </Button>
              <Button
                disabled={
                  updateTarget.isPending ||
                  !editBaseUrl.trim() ||
                  !editModel.trim()
                }
                onClick={() => {
                  const nextTags: Record<string, unknown> = {
                    ...targetTags,
                    verify_tls: editVerifyTls,
                  };
                  if (editHostHeader.trim()) {
                    nextTags.host_header = editHostHeader.trim();
                  } else {
                    delete nextTags.host_header;
                  }
                  if (editVirtualKey.trim()) {
                    nextTags.virtual_key = editVirtualKey.trim();
                  }
                  updateTarget.mutate(
                    {
                      targetId: targetDetail.id,
                      data: {
                        llm_base_url: editBaseUrl.trim(),
                        llm_endpoint: editEndpoint.trim() || "/v1/chat/completions",
                        llm_model: editModel.trim(),
                        tags: nextTags,
                      },
                    },
                    { onSuccess: () => setShowEditDialog(false) },
                  );
                }}
              >
                Save Changes
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>

        {/* Guided Native F5 / External Proxy Wiring Dialog */}
        <Dialog
          open={wireMode !== null}
          onOpenChange={(o) => {
            if (!o) setWireMode(null);
          }}
        >
          <DialogContent className="sm:max-w-lg">
            <DialogHeader>
              <DialogTitle>
                {wireMode === "f5-bnk-epp"
                  ? "Wire F5 EPP Route"
                  : wireMode === "f5-aigateway"
                    ? "Wire F5 AI Gateway"
                    : "Attach Existing Proxy"}
              </DialogTitle>
              <DialogDescription>
                {wireMode === "f5-bnk-epp"
                  ? "Wires InferencePool + F5EPP + cross-namespace Gateway listener (sectionName) with bundled offline GIE CRD support."
                  : wireMode === "f5-aigateway"
                    ? "Attaches an F5 BNK AIGateway route with encrypted AITenant Virtual Key metadata."
                    : "Attaches a customer-managed proxy URL or cluster Service (Istio, Kong, Traefik, LiteLLM, Envoy, Nginx, or custom)."}
              </DialogDescription>
            </DialogHeader>
            <div className="space-y-3 py-2 text-xs">
              {wireMode === "f5-bnk-epp" && (
                <>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <Label>Gateway Name (optional, auto-detected)</Label>
                      <Input
                        value={wireGatewayName}
                        onChange={(e) => setWireGatewayName(e.target.value)}
                        placeholder="e.g. f5-bnk-gateway"
                        className="font-mono text-xs"
                      />
                    </div>
                    <div className="space-y-1">
                      <Label>Gateway Namespace (optional)</Label>
                      <Input
                        value={wireGatewayNs}
                        onChange={(e) => setWireGatewayNs(e.target.value)}
                        placeholder="e.g. f5-bnk"
                        className="font-mono text-xs"
                      />
                    </div>
                  </div>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <Label>Inference Engine</Label>
                      <Select
                        value={wireEppEngine}
                        onValueChange={(v) =>
                          setWireEppEngine(v as "vllm" | "dynamo")
                        }
                      >
                        <SelectTrigger className="h-8 text-xs font-mono">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="vllm" className="text-xs font-mono">
                            vllm (ZMQ :20080 KV events)
                          </SelectItem>
                          <SelectItem
                            value="dynamo"
                            className="text-xs font-mono"
                          >
                            dynamo (NATS KV events, BNK 2.4.3+)
                          </SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                    {wireEppEngine === "dynamo" && (
                      <div className="space-y-1">
                        <Label>Dynamo NATS URL</Label>
                        <Input
                          value={wireNatsUrl}
                          onChange={(e) => setWireNatsUrl(e.target.value)}
                          placeholder="nats://dynamo-nats.default.svc:4222"
                          className="font-mono text-xs"
                        />
                      </div>
                    )}
                  </div>
                  <label className="flex items-center gap-2 cursor-pointer pt-1">
                    <Checkbox
                      checked={wireAutoPatchNs}
                      onCheckedChange={(v) => setWireAutoPatchNs(Boolean(v))}
                    />
                    <span>
                      Automatically add target namespace to BNK{" "}
                      <code className="font-mono">CNEInstance.spec.eppNamespaces</code>{" "}
                      if missing
                    </span>
                  </label>
                </>
              )}

              {wireMode === "f5-aigateway" && (
                <>
                  <div className="space-y-1">
                    <Label>AIGateway Name (optional, auto-detected)</Label>
                    <Input
                      value={wireAigwName}
                      onChange={(e) => setWireAigwName(e.target.value)}
                      placeholder="e.g. bnk-aigateway"
                      className="font-mono text-xs"
                    />
                  </div>
                  <div className="space-y-1">
                    <Label>Host Header (optional)</Label>
                    <Input
                      value={wireHostHeader}
                      onChange={(e) => setWireHostHeader(e.target.value)}
                      placeholder="e.g. ai.example.com"
                      className="font-mono text-xs"
                    />
                  </div>
                  <div className="space-y-1">
                    <Label>AITenant Virtual Key (encrypted at rest)</Label>
                    <Input
                      type="password"
                      value={wireVirtualKey}
                      onChange={(e) => setWireVirtualKey(e.target.value)}
                      placeholder="sk-…"
                      className="font-mono text-xs"
                    />
                  </div>
                </>
              )}

              {wireMode === "external" && (
                <>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <Label>Proxy Type</Label>
                      <Select value={wireExtType} onValueChange={setWireExtType}>
                        <SelectTrigger className="h-8 text-xs">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {[
                            "istio",
                            "kong",
                            "traefik",
                            "litellm",
                            "envoy",
                            "nginx",
                            "custom",
                          ].map((k) => (
                            <SelectItem key={k} value={k} className="text-xs">
                              {k}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </div>
                    <div className="space-y-1">
                      <Label>Custom Label (optional)</Label>
                      <Input
                        value={wireCustomLabel}
                        onChange={(e) => setWireCustomLabel(e.target.value)}
                        placeholder="e.g. Istio Ambient Mesh"
                        className="text-xs"
                      />
                    </div>
                  </div>
                  <div className="space-y-1">
                    <Label>Proxy Base URL</Label>
                    <Input
                      value={wireExtUrl}
                      onChange={(e) => setWireExtUrl(e.target.value)}
                      placeholder="http://istio-ingressgateway.istio-system.svc.cluster.local:80"
                      className="font-mono text-xs"
                    />
                  </div>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <Label>Host Header (optional)</Label>
                      <Input
                        value={wireHostHeader}
                        onChange={(e) => setWireHostHeader(e.target.value)}
                        placeholder="llm.internal"
                        className="font-mono text-xs"
                      />
                    </div>
                    <div className="space-y-1">
                      <Label>Authorization / Virtual Key (optional)</Label>
                      <Input
                        type="password"
                        value={wireVirtualKey}
                        onChange={(e) => setWireVirtualKey(e.target.value)}
                        placeholder="Bearer …"
                        className="font-mono text-xs"
                      />
                    </div>
                  </div>
                </>
              )}
            </div>
            <DialogFooter>
              <Button variant="outline" onClick={() => setWireMode(null)}>
                Cancel
              </Button>
              <Button
                disabled={
                  deployProxy.isPending ||
                  (wireMode === "external" && !wireExtUrl.trim()) ||
                  (wireMode === "f5-bnk-epp" &&
                    wireEppEngine === "dynamo" &&
                    !wireNatsUrl.trim())
                }
                onClick={() => {
                  if (!wireMode) return;
                  deployProxy.mutate(
                    {
                      targetId: selectedTargetId,
                      data: {
                        proxy_type: wireMode,
                        bnk_version_target: bnkVersionTarget,
                        gateway_name: wireGatewayName.trim() || undefined,
                        gateway_namespace: wireGatewayNs.trim() || undefined,
                        auto_patch_epp_namespaces: wireAutoPatchNs,
                        engine:
                          wireMode === "f5-bnk-epp" ? wireEppEngine : undefined,
                        nats_url:
                          wireMode === "f5-bnk-epp" && wireEppEngine === "dynamo"
                            ? wireNatsUrl.trim()
                            : undefined,
                        aigateway_name:
                          wireMode === "f5-aigateway" && wireAigwName.trim()
                            ? wireAigwName.trim()
                            : undefined,
                        proxy_url:
                          wireMode === "external"
                            ? wireExtUrl.trim()
                            : undefined,
                        external_type:
                          wireMode === "external" ? wireExtType : undefined,
                        custom_label:
                          wireMode === "external" && wireCustomLabel.trim()
                            ? wireCustomLabel.trim()
                            : undefined,
                        host_header: wireHostHeader.trim() || undefined,
                        virtual_key: wireVirtualKey.trim() || undefined,
                      },
                    },
                    { onSuccess: () => setWireMode(null) },
                  );
                }}
              >
                Wire Route
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>

        {/* Configure F5EPP Picker Dialog */}
        <Dialog
          open={pickerProxy !== null}
          onOpenChange={(o) => {
            if (!o) setPickerProxy(null);
          }}
        >
          <DialogContent className="sm:max-w-lg">
            <DialogHeader>
              <DialogTitle>Configure F5EPP Endpoint Picker</DialogTitle>
              <DialogDescription>
                Safely switch between <code className="font-mono">hcl-picker</code>{" "}
                and <code className="font-mono">linear-weighted-picker</code>{" "}
                with 4-gate Deployment rollout watch and automatic CrashLoop
                rollback.
              </DialogDescription>
            </DialogHeader>
            {pickerProxy && (
              <div className="space-y-3 py-2 text-xs">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <button
                    type="button"
                    onClick={() => setPickerType("hcl-picker")}
                    className={cn(
                      "rounded-md border p-3 text-left space-y-1",
                      pickerType === "hcl-picker"
                        ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                        : "border-border bg-card",
                    )}
                  >
                    <span className="font-semibold text-foreground block">
                      HCL Picker (Default — Generated)
                    </span>
                    <span className="text-2xs text-muted-foreground block">
                      Hierarchical capacity &amp; predictive prefill load
                      balancing (<code className="font-mono">hcl-picker</code>).
                    </span>
                  </button>

                  <button
                    type="button"
                    onClick={() => setPickerType("linear-weighted-picker")}
                    className={cn(
                      "rounded-md border p-3 text-left space-y-1",
                      pickerType === "linear-weighted-picker"
                        ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                        : "border-border bg-card",
                    )}
                  >
                    <span className="font-semibold text-foreground block">
                      Linear-Weighted Picker (Merged Override)
                    </span>
                    <span className="text-2xs text-muted-foreground block">
                      Explicit weighted scoring across prefix cache hit, queue
                      depth, and KV utilization.
                    </span>
                  </button>
                </div>

                {pickerType === "linear-weighted-picker" && (
                  <div className="space-y-2 rounded-md border border-border bg-muted/20 p-3">
                    <div className="grid grid-cols-3 gap-2.5">
                      <div className="space-y-1">
                        <Label className="text-2xs">Prefix Weight</Label>
                        <Input
                          type="number"
                          step="0.5"
                          min="0"
                          max="100"
                          value={prefixWeight}
                          onChange={(e) => setPrefixWeight(e.target.value)}
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-2xs">Queue Weight</Label>
                        <Input
                          type="number"
                          step="0.5"
                          min="0"
                          max="100"
                          value={queueWeight}
                          onChange={(e) => setQueueWeight(e.target.value)}
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-2xs">KV Weight</Label>
                        <Input
                          type="number"
                          step="0.5"
                          min="0"
                          max="100"
                          value={kvWeight}
                          onChange={(e) => setKvWeight(e.target.value)}
                          className="h-8 text-xs font-mono"
                        />
                      </div>
                    </div>
                    <p className="text-2xs text-muted-foreground">
                      Note: <code className="font-mono">prefill_weight</code> is
                      intentionally omitted (unsupported by F5 EPP v0.12.x{" "}
                      <code className="font-mono">linear-weighted-picker</code>);{" "}
                      <code className="font-mono">hcl-picker</code> handles
                      predictive prefill load natively.
                    </p>
                  </div>
                )}
              </div>
            )}
            <DialogFooter className="flex items-center justify-between sm:justify-between gap-2">
              <div>
                {pickerProxy &&
                  String(
                    (
                      pickerProxy.routing_info as
                        | Record<string, unknown>
                        | null
                    )?.config_source || "",
                  ) === "Merged" && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={resetEppConfig.isPending}
                      onClick={() => {
                        if (!pickerProxy) return;
                        resetEppConfig.mutate(
                          {
                            targetId: selectedTargetId,
                            proxyId: pickerProxy.id,
                          },
                          { onSuccess: () => setPickerProxy(null) },
                        );
                      }}
                    >
                      <RotateCcw className="h-3.5 w-3.5 mr-1" />
                      Reset to Generated Default
                    </Button>
                  )}
              </div>
              <div className="flex items-center gap-2">
                <Button
                  variant="outline"
                  onClick={() => setPickerProxy(null)}
                >
                  Cancel
                </Button>
                <Button
                  disabled={updateEppConfig.isPending || !pickerProxy}
                  onClick={() => {
                    if (!pickerProxy) return;
                    updateEppConfig.mutate(
                      {
                        targetId: selectedTargetId,
                        proxyId: pickerProxy.id,
                        data: {
                          picker_type: pickerType,
                          weights:
                            pickerType === "linear-weighted-picker"
                              ? {
                                  prefix_weight:
                                    parseFloat(prefixWeight) || 4.0,
                                  queue_weight: parseFloat(queueWeight) || 2.0,
                                  kv_weight: parseFloat(kvWeight) || 2.0,
                                }
                              : undefined,
                        },
                      },
                      { onSuccess: () => setPickerProxy(null) },
                    );
                  }}
                >
                  {updateEppConfig.isPending && (
                    <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />
                  )}
                  Apply &amp; Verify Rollout
                </Button>
              </div>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </div>
    );
  }

  // List view
  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <p className="text-sm text-muted-foreground">
          K8s clusters + LLM endpoints used as benchmark targets. Wire Native F5
          routes, validate readiness, or deploy a CPU-only GPU simulator.
        </p>
        {canWrite && (
          <div className="flex gap-2 flex-wrap">
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setSimClusterId(
                  selectedClusterId && !isClusterOffline(selectedClusterId)
                    ? String(selectedClusterId)
                    : "",
                );
                setShowSimulatorDialog(true);
              }}
            >
              <Cpu className="h-4 w-4 mr-1 text-info" />
              Deploy Simulator
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setScanClusterId(
                  selectedClusterId && !isClusterOffline(selectedClusterId)
                    ? String(selectedClusterId)
                    : "",
                );
                setShowScanDialog(true);
              }}
            >
              <Search className="h-4 w-4 mr-1" />
              Scan cluster
            </Button>
            <Button
              size="sm"
              onClick={() => {
                resetForm();
                setShowCreateDialog(true);
              }}
            >
              <Plus className="h-4 w-4 mr-1" />
              Add target
            </Button>
          </div>
        )}
      </div>

      {targets.length === 0 ? (
        <SectionCard>
          <div className="text-center py-8">
            <Zap className="h-10 w-10 mx-auto text-muted-foreground mb-3" />
            <h3 className="text-sm font-semibold mb-1 text-foreground">
              No benchmark targets
            </h3>
            <p className="text-sm text-muted-foreground max-w-md mx-auto mb-4">
              Scan a cluster to auto-discover LLM services and F5 BNK AI Gateway
              / F5EPP endpoints, deploy a CPU-only GPU simulator, or add a
              target manually.
            </p>
            {canWrite && (
              <div className="flex gap-2 justify-center">
                <Button
                  size="sm"
                  onClick={() => {
                    setScanClusterId(
                      selectedClusterId && !isClusterOffline(selectedClusterId)
                        ? String(selectedClusterId)
                        : "",
                    );
                    setShowScanDialog(true);
                  }}
                >
                  <Search className="h-4 w-4 mr-1" />
                  Scan cluster
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    resetForm();
                    setShowCreateDialog(true);
                  }}
                >
                  <Plus className="h-4 w-4 mr-1" />
                  Add manually
                </Button>
              </div>
            )}
          </div>
        </SectionCard>
      ) : (
        <SectionCard
          title={`${targets.length} ${targets.length === 1 ? "target" : "targets"}`}
          compact
        >
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Name</TableHead>
                  <TableHead>Cluster</TableHead>
                  <TableHead>LLM endpoint</TableHead>
                  <TableHead>Model</TableHead>
                  <TableHead>Proxies</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead>Created</TableHead>
                  <TableHead className="w-[50px]"></TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {targets.map((target) => {
                  const tBadge = targetBadge(target.status);
                  const clusterName =
                    target.cluster_name ||
                    clusters.find((c) => c.id === target.cluster_id)?.name ||
                    `Cluster #${target.cluster_id}`;
                  return (
                    <TableRow
                      key={target.id}
                      className="cursor-pointer"
                      onClick={() => {
                        setActiveRunGroupId(null);
                        setSelectedTargetId(target.id);
                      }}
                    >
                      <TableCell className="font-medium text-foreground">
                        <div className="flex items-center gap-1.5">
                          <span>{target.name}</span>
                          <SimulatedGpuBadge
                            tags={target.tags as Record<string, unknown> | null}
                            isSimulatedGpu={target.is_simulated_gpu}
                          />
                        </div>
                      </TableCell>
                      <TableCell>
                        <div>
                          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground/90">
                            <Server className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
                            {clusterName}
                          </span>
                          {projectId == null && target.project_name && (
                            <span className="block text-2xs text-muted-foreground pl-5">
                              {target.project_name}
                            </span>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="font-mono text-xs text-foreground/80">
                        {target.llm_base_url}
                      </TableCell>
                      <TableCell className="text-xs text-foreground/80">
                        {target.llm_model}
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline" className="text-xs">
                          {target.proxy_count ?? 0}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <Badge
                            variant={tBadge.variant}
                            className="text-xs"
                            title={target.validation_msg ?? undefined}
                          >
                            {tBadge.label}
                          </Badge>
                          {target.status === "error" && target.validation_msg && (
                            <AlertTriangle
                              className="h-3.5 w-3.5 text-destructive shrink-0"
                              aria-label={target.validation_msg}
                            />
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <TimeAgo dateStr={target.created_at} />
                      </TableCell>
                      <TableCell>
                        {canWrite && (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-6 w-6 p-0 text-muted-foreground hover:text-destructive"
                            onClick={(e) => {
                              e.stopPropagation();
                              if (confirm(`Delete target "${target.name}"?`)) {
                                deleteTarget.mutate(target.id);
                              }
                            }}
                          >
                            <Trash2 className="h-3 w-3" />
                          </Button>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        </SectionCard>
      )}

      {/* Create Target Dialog */}
      <Dialog open={showCreateDialog} onOpenChange={setShowCreateDialog}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Add Benchmark Target</DialogTitle>
            <DialogDescription>
              Define a K8s cluster + LLM endpoint to benchmark against.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 py-2">
            <div>
              <Label>Name</Label>
              <Input
                placeholder="e.g. gpu-cluster-1"
                value={formName}
                onChange={(e) => setFormName(e.target.value)}
              />
            </div>
            <div>
              <Label>Description</Label>
              <Input
                placeholder="Optional description"
                value={formDescription}
                onChange={(e) => setFormDescription(e.target.value)}
              />
            </div>

            {/* Cluster dropdown */}
            <div>
              <Label>Cluster</Label>
              <Select
                value={formClusterId}
                onValueChange={(val) => {
                  setFormClusterId(val);
                  setFormLlmNamespace("");
                  setFormLlmBaseUrl("");
                }}
              >
                <SelectTrigger>
                  <SelectValue
                    placeholder={
                      clusters.length === 0
                        ? "No clusters available"
                        : "Select a cluster"
                    }
                  />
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
                        {offline
                          ? " (Offline — Unreachable)"
                          : c.status !== "active"
                            ? ` (${c.status})`
                            : ""}
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
            </div>

            {/* LLM Namespace dropdown */}
            <div>
              <Label>
                LLM Service Namespace{" "}
                {useCustomUrl && (
                  <span className="text-muted-foreground font-normal">
                    (optional for custom VIP)
                  </span>
                )}
              </Label>
              <Select
                value={formLlmNamespace}
                onValueChange={(val) => {
                  setFormLlmNamespace(val);
                  if (!useCustomUrl) setFormLlmBaseUrl("");
                }}
                disabled={!formClusterId || formClusterOffline}
              >
                <SelectTrigger>
                  <SelectValue
                    placeholder={
                      !formClusterId
                        ? "Select a cluster first"
                        : formClusterOffline
                          ? "Cluster unreachable"
                          : namespaces.length === 0
                            ? "Select or enter custom URL below"
                            : "Select namespace"
                    }
                  />
                </SelectTrigger>
                <SelectContent>
                  {namespaces.map((ns) => (
                    <SelectItem key={ns.name} value={ns.name}>
                      {ns.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            {/* LLM Service / Custom VIP URL */}
            <div>
              <div className="flex items-center justify-between mb-1">
                <Label>LLM Endpoint / Gateway VIP (Base URL)</Label>
                <div className="flex items-center gap-1">
                  <Button
                    type="button"
                    size="sm"
                    variant={!useCustomUrl ? "secondary" : "ghost"}
                    className="h-6 px-2 text-2xs"
                    onClick={() => setUseCustomUrl(false)}
                  >
                    K8s Service
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={useCustomUrl ? "secondary" : "ghost"}
                    className="h-6 px-2 text-2xs"
                    onClick={() => setUseCustomUrl(true)}
                  >
                    Custom VIP / URL
                  </Button>
                </div>
              </div>
              {!useCustomUrl && serviceOptions.length > 0 ? (
                <Select
                  value={formLlmBaseUrl}
                  onValueChange={setFormLlmBaseUrl}
                  disabled={!formLlmNamespace}
                >
                  <SelectTrigger>
                    <SelectValue
                      placeholder={
                        !formLlmNamespace
                          ? "Select a namespace first"
                          : "Select a service"
                      }
                    />
                  </SelectTrigger>
                  <SelectContent>
                    {serviceOptions.map((svc) => (
                      <SelectItem key={svc.url} value={svc.url}>
                        {svc.name}{" "}
                        <span className="text-muted-foreground">
                          :{svc.port}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <Input
                  placeholder="http://192.0.2.10:8080 or http://service.namespace:8000"
                  value={formLlmBaseUrl}
                  onChange={(e) => setFormLlmBaseUrl(e.target.value)}
                  disabled={!formClusterId}
                />
              )}
              <p className="text-xs text-muted-foreground mt-1">
                Pick an in-cluster Service or enter a custom BNK Gateway VIP /
                AIGateway URL.
              </p>
            </div>

            {/* LLM Model — text input (app-level concept) */}
            <div>
              <Label>LLM Model</Label>
              <Input
                placeholder="e.g. openai/gpt-oss-120b"
                value={formLlmModel}
                onChange={(e) => setFormLlmModel(e.target.value)}
              />
            </div>

            {/* Proxy Namespace dropdown */}
            <div>
              <Label>Proxy Namespace</Label>
              <Select
                value={formProxyNamespace}
                onValueChange={setFormProxyNamespace}
                disabled={!formClusterId}
              >
                <SelectTrigger>
                  <SelectValue
                    placeholder={
                      !formClusterId
                        ? "Select a cluster first"
                        : "Select namespace for proxies"
                    }
                  />
                </SelectTrigger>
                <SelectContent>
                  {namespaces.map((ns) => (
                    <SelectItem key={ns.name} value={ns.name}>
                      {ns.name}
                    </SelectItem>
                  ))}
                  {/* Always include perf-proxies as an option even if it doesn't exist yet */}
                  {!namespaces.some((ns) => ns.name === "perf-proxies") && (
                    <SelectItem value="perf-proxies">
                      perf-proxies{" "}
                      <span className="text-muted-foreground">
                        (will be created)
                      </span>
                    </SelectItem>
                  )}
                </SelectContent>
              </Select>
              <p className="text-xs text-muted-foreground mt-1">
                Where proxy pods will be deployed
              </p>
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowCreateDialog(false)}
            >
              Cancel
            </Button>
            <Button
              disabled={
                !formName ||
                !formClusterId ||
                formClusterOffline ||
                !formLlmBaseUrl ||
                !formLlmModel ||
                (!useCustomUrl && !formLlmNamespace)
              }
              onClick={() => {
                createTarget.mutate(
                  {
                    name: formName,
                    description: formDescription || undefined,
                    cluster_id: Number(formClusterId),
                    llm_base_url: formLlmBaseUrl,
                    llm_model: formLlmModel,
                    llm_namespace: formLlmNamespace || "default",
                    llm_endpoint: "/v1/chat/completions",
                    proxy_namespace: formProxyNamespace,
                  },
                  {
                    onSuccess: () => {
                      setShowCreateDialog(false);
                      resetForm();
                    },
                  },
                );
              }}
            >
              Create target
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Scan Cluster Dialog — two-step: scan → select → create */}
      <Dialog
        open={showScanDialog}
        onOpenChange={(open) => {
          setShowScanDialog(open);
          if (!open) {
            discoverTargets.reset();
            setSelectedScanUrls(new Set());
          }
        }}
      >
        <DialogContent className="sm:max-w-lg flex max-h-[85vh] flex-col">
          <DialogHeader>
            <DialogTitle>Scan Cluster for LLM Services</DialogTitle>
            <DialogDescription>
              Auto-discover LLM inference services (vLLM, TGI, LiteLLM, etc.)
              and existing proxies. Select which services to add as benchmark
              targets.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 py-2 flex-1 overflow-y-auto min-h-0">
            {/* Step 1: Pick cluster */}
            <div>
              <Label>Cluster</Label>
              <Select
                value={scanClusterId}
                onValueChange={(val) => {
                  setScanClusterId(val);
                  discoverTargets.reset();
                  setSelectedScanUrls(new Set());
                }}
              >
                <SelectTrigger>
                  <SelectValue
                    placeholder={
                      clusters.length === 0
                        ? "No clusters available"
                        : "Select a cluster to scan"
                    }
                  />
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
                        {offline
                          ? " (Offline — Unreachable)"
                          : c.status !== "active"
                            ? ` (${c.status})`
                            : ""}
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
            </div>

            {/* Step 2: Show scan results with checkboxes */}
            {discoverTargets.data &&
              discoverTargets.data.discovered_count > 0 &&
              !discoverTargets.data.created_targets.length && (
                <div className="rounded-md border border-border bg-muted/40 p-3 text-sm space-y-2">
                  <div className="flex items-center justify-between">
                    <p className="font-medium text-foreground">
                      Found {discoverTargets.data.discovered_count} LLM
                      service(s)
                    </p>
                    <button
                      className="text-xs text-muted-foreground hover:text-foreground"
                      onClick={() => {
                        const all = new Set(
                          discoverTargets.data!.discovered_services.map(
                            (s) => s.base_url,
                          ),
                        );
                        setSelectedScanUrls(
                          selectedScanUrls.size === all.size ? new Set() : all,
                        );
                      }}
                    >
                      {selectedScanUrls.size ===
                      discoverTargets.data.discovered_count
                        ? "Deselect all"
                        : "Select all"}
                    </button>
                  </div>
                  {discoverTargets.data.discovered_services.map((svc) => (
                    <label
                      key={svc.base_url}
                      className="flex items-start gap-2 cursor-pointer py-1"
                    >
                      <Checkbox
                        checked={selectedScanUrls.has(svc.base_url)}
                        onCheckedChange={(checked) => {
                          const next = new Set(selectedScanUrls);
                          if (checked) next.add(svc.base_url);
                          else next.delete(svc.base_url);
                          setSelectedScanUrls(next);
                        }}
                        className="mt-0.5"
                      />
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-1.5">
                          <Badge
                            variant={
                              svc.confidence === "high"
                                ? "success"
                                : svc.confidence === "medium"
                                  ? "warning"
                                  : "muted"
                            }
                            className="text-2xs shrink-0"
                          >
                            {svc.confidence}
                          </Badge>
                          <span className="font-mono text-xs truncate text-foreground/80">
                            {svc.service_name}
                          </span>
                          <span className="text-xs text-muted-foreground shrink-0">
                            in {svc.namespace}
                          </span>
                        </div>
                        <div className="text-2xs text-muted-foreground mt-0.5">
                          {svc.base_url}
                          {svc.gpu_count > 0 && (
                            <span className="ml-2">• {svc.gpu_count} GPU</span>
                          )}
                          {svc.image && (
                            <span className="ml-2">
                              • {svc.image.split("/").pop()}
                            </span>
                          )}
                        </div>
                        <div className="text-2xs text-muted-foreground/70 mt-0.5">
                          {svc.reason}
                        </div>
                      </div>
                    </label>
                  ))}
                </div>
              )}

            {/* No services found */}
            {discoverTargets.data &&
              discoverTargets.data.discovered_count === 0 && (
                <div className="rounded-md border border-border bg-muted/40 p-4 text-center text-sm">
                  <p className="text-foreground">
                    No LLM services found on this cluster.
                  </p>
                  <p className="text-xs text-muted-foreground mt-1">
                    Services are detected by name patterns (vllm, tgi, etc.),
                    known ports, container images, and GPU requests.
                  </p>
                </div>
              )}

            {/* Creation results */}
            {discoverTargets.data &&
              discoverTargets.data.created_targets.length > 0 && (
                <div className="rounded-md border border-success/30 bg-success/10 p-3 text-sm">
                  <p className="font-medium text-success mb-1">
                    Created {discoverTargets.data.created_targets.length}{" "}
                    target(s)
                  </p>
                  {discoverTargets.data.created_targets.map((t) => (
                    <div key={t.id} className="text-xs text-muted-foreground">
                      <span className="font-mono text-foreground/80">
                        {t.name}
                      </span>{" "}
                      → {t.llm_base_url}
                    </div>
                  ))}
                  {discoverTargets.data.proxy_results.length > 0 && (
                    <p className="text-xs text-muted-foreground mt-2">
                      Proxies:{" "}
                      {discoverTargets.data.proxy_results.reduce(
                        (sum, r) => sum + (r.discovered_proxies || 0),
                        0,
                      )}{" "}
                      proxy type(s) discovered
                    </p>
                  )}
                  {(discoverTargets.data.created_configs?.length ?? 0) > 0 && (
                    <p className="text-xs text-muted-foreground mt-1">
                      Configs: {discoverTargets.data.created_configs.length}{" "}
                      benchmark config(s) generated
                    </p>
                  )}
                </div>
              )}
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                setShowScanDialog(false);
                discoverTargets.reset();
                setSelectedScanUrls(new Set());
              }}
            >
              {discoverTargets.data?.created_targets.length ? "Done" : "Cancel"}
            </Button>
            {/* Show "Create Selected" button when there are scan results with no creation yet */}
            {discoverTargets.data &&
              discoverTargets.data.discovered_count > 0 &&
              !discoverTargets.data.created_targets.length && (
                <Button
                  disabled={
                    selectedScanUrls.size === 0 || discoverTargets.isPending
                  }
                  onClick={() => {
                    discoverTargets.mutate({
                      cluster_id: Number(scanClusterId),
                      auto_create: true,
                      selected_services: Array.from(selectedScanUrls),
                    });
                  }}
                >
                  {discoverTargets.isPending ? (
                    <>
                      <Loader2 className="h-4 w-4 mr-1 animate-spin" />{" "}
                      Creating...
                    </>
                  ) : (
                    <>
                      <Plus className="h-4 w-4 mr-1" /> Create{" "}
                      {selectedScanUrls.size} target(s)
                    </>
                  )}
                </Button>
              )}
            {/* Show Scan button when no results yet or after creation (to scan again) */}
            {(!discoverTargets.data ||
              discoverTargets.data.created_targets.length > 0) && (
              <Button
                disabled={!scanClusterId || discoverTargets.isPending}
                onClick={() => {
                  setSelectedScanUrls(new Set());
                  discoverTargets.mutate({ cluster_id: Number(scanClusterId) });
                }}
              >
                {discoverTargets.isPending ? (
                  <>
                    <Loader2 className="h-4 w-4 mr-1 animate-spin" />{" "}
                    Scanning...
                  </>
                ) : (
                  <>
                    <Search className="h-4 w-4 mr-1" />{" "}
                    {discoverTargets.data ? "Scan again" : "Scan cluster"}
                  </>
                )}
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Deploy Simulator Dialog (Targets & Routing toolbar) */}
      <Dialog
        open={showSimulatorDialog}
        onOpenChange={setShowSimulatorDialog}
      >
        <DialogContent className="sm:max-w-xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Deploy CPU-Only GPU Simulator</DialogTitle>
            <DialogDescription>
              Deploys 3 KV-cache-aware simulator replicas + F5EPP / Direct K8s
              Service routes in <code className="font-mono">forge-benchmarks</code>{" "}
              with calibrated GPU prefill &amp; KV pressure.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 py-2 text-xs">
            <div className="space-y-1">
              <Label>Cluster</Label>
              <Select value={simClusterId} onValueChange={setSimClusterId}>
                <SelectTrigger>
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
                        {offline ? " (Offline)" : ""}
                      </SelectItem>
                    );
                  })}
                </SelectContent>
              </Select>
            </div>

            <SimulatorConfigFields
              value={simState}
              onChange={setSimState}
              presetsCatalog={simPresetsCatalog}
            />

            <label className="flex items-center gap-2 cursor-pointer pt-1">
              <Checkbox
                checked={simAutoPatchNs}
                onCheckedChange={(v) => setSimAutoPatchNs(Boolean(v))}
              />
              <span>
                Add <code className="font-mono">forge-benchmarks</code> to BNK{" "}
                <code className="font-mono">eppNamespaces</code> if missing
              </span>
            </label>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setShowSimulatorDialog(false)}
            >
              Cancel
            </Button>
            <Button
              disabled={
                !simClusterId ||
                deploySimulator.isPending ||
                (simState.modelPreset === "custom" &&
                  !simState.customModel.trim())
              }
              onClick={() => {
                deploySimulator.mutate(
                  {
                    clusterId: Number(simClusterId),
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
                      auto_patch_epp_namespaces: simAutoPatchNs,
                      kv_cache_size: parseInt(simState.kvCacheSize, 10) || undefined,
                      prefill_overhead_ms:
                        parseInt(simState.prefillOverheadMs, 10) || undefined,
                      prefill_per_token_ms:
                        parseFloat(simState.prefillPerTokenMs) || undefined,
                      inter_token_latency_ms:
                        parseInt(simState.itlMs, 10) || undefined,
                      speedup_ratio:
                        simState.engine === "nvidia-dynamo-mocker"
                          ? parseFloat(simState.speedupRatio) || 1.0
                          : undefined,
                      hardware_profile:
                        simState.engine === "nvidia-dynamo-mocker"
                          ? simState.hardwareProfile
                          : undefined,
                    },
                  },
                  { onSuccess: () => setShowSimulatorDialog(false) },
                );
              }}
            >
              {deploySimulator.isPending && (
                <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />
              )}
              Deploy Simulator
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
