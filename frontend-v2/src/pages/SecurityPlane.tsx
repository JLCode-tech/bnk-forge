import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  Check,
  Copy,
  Cpu,
  ExternalLink,
  FileSearch,
  HardDrive,
  Lock,
  Network,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { SectionCard } from "@/components/ui/section-card";
import { StatTile } from "@/components/observability/StatTile";
import { ClusterPicker } from "@/components/observability/pickers";
import { ErrorState } from "@/components/ui/error-state";
import { EmptyState } from "@/components/ui/empty-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { useAllClusters } from "@/hooks/useK8sClusters";
import { useClusterScope } from "@/hooks/useClusterScope";
import { usePageRefresh } from "@/hooks/usePageRefresh";
import { useAuthStore } from "@/stores/authStore";
import { cn } from "@/lib/utils";
import {
  securityApi,
  type AgentGuardrailEntity,
  type ArgusQuarantineRecord,
  type ClusterSecurityPosture,
  type DiscoveredDpuNode,
  type RuntimeContainmentAction,
  type RuntimeContainmentPolicy,
  type RuntimeSensorType,
  type RuntimeSeverityThreshold,
  type SecurityDecisionEvent,
} from "@/lib/api/security";

export type SecurityViewMode = "agents" | "network" | "runtime" | "audit";

interface SecurityPlaneProps {
  view: SecurityViewMode;
}

type AgentKindFilter = "all" | "agents" | "guardrails" | "access";
type AuditOutcomeFilter = "all" | "401" | "403" | "429" | "containment";

const ZERO_TRUST_ACCESS_RESOURCES: ReadonlyArray<{
  key: string;
  kind: string;
  label: string;
}> = [
  { key: "accesspolicymanagement", kind: "AccessPolicyManagement", label: "Access Policy Mgmt" },
  { key: "f5bigaccessprofile", kind: "F5BigAccessProfile", label: "Access Profiles" },
  { key: "f5bigaccessaccesspolicy", kind: "F5BigAccessAccessPolicy", label: "Access Policies" },
  { key: "f5bigaccessoauthserver", kind: "F5BigAccessOauthServer", label: "OAuth Servers" },
  { key: "f5bigaccessoauthprovider", kind: "F5BigAccessOauthProvider", label: "OAuth Providers" },
  { key: "f5bigaccessjwtconfig", kind: "F5BigAccessJwtConfig", label: "JWT Configs" },
  { key: "f5bigaccesssamlserver", kind: "F5BigAccessSamlServer", label: "SAML Servers" },
  { key: "f5bigoauthjwkconfig", kind: "F5BigOauthJwkConfig", label: "OAuth JWK Configs" },
];

const ACCESS_KIND_SET = new Set(ZERO_TRUST_ACCESS_RESOURCES.map((r) => r.kind));

function guardrailKindToBnkResourceKey(kind: string): string {
  const match = ZERO_TRUST_ACCESS_RESOURCES.find((r) => r.kind === kind);
  if (match) return match.key;
  const map: Record<string, string> = {
    SecPolicy: "secpolicy",
    BNKSecPolicy: "bnksecpolicy",
    AppPolicy: "apppolicy",
    AIGatewayProfile: "aigatewayprofile",
    F5BigPersistenceProfile: "f5bigpersistenceprofile",
    F5BigCneIrule: "f5bigcneirule",
  };
  return map[kind] ?? kind.toLowerCase();
}

function renderGuardrailStatusBadge(status: string) {
  const normalized = status.trim().toLowerCase();
  const cls =
    normalized === "degraded" || normalized === "failed"
      ? "border-rose-500/40 bg-rose-500/10 text-rose-400"
      : normalized === "pending" || normalized === "progressing"
        ? "border-amber-500/40 bg-amber-500/10 text-amber-400"
        : normalized === "discovered"
          ? "border-border bg-muted/40 text-muted-foreground"
          : "border-emerald-500/40 bg-emerald-500/10 text-emerald-400";
  return (
    <Badge variant="outline" className={cn("text-xs", cls)}>
      {status || "Discovered"}
    </Badge>
  );
}

const EMPTY_CLUSTERS: ClusterSecurityPosture[] = [];
const EMPTY_GUARDRAILS: AgentGuardrailEntity[] = [];
const EMPTY_DPUS: DiscoveredDpuNode[] = [];
const EMPTY_DECISIONS: SecurityDecisionEvent[] = [];
const EMPTY_POLICIES: RuntimeContainmentPolicy[] = [];
const EMPTY_EVENTS: ArgusQuarantineRecord[] = [];

const VIEW_META: Record<SecurityViewMode, { title: string; subtitle: string }> = {
  agents: {
    title: "AI Agent & Zero-Trust Access Security",
    subtitle: "Discovered A2A/MCP services, Zero-Trust Access (OAuth / JWT / SAML), persistence profiles, iRules, and gateway policies.",
  },
  network: {
    title: "L2–L4 Network & Firewall",
    subtitle: "Per-cluster firewall rules, NetPolicies, DDoS profiles, Infra / Multus VLANs, and GatewaySettings SNAT egress.",
  },
  runtime: {
    title: "DPU & Runtime",
    subtitle: "Runtime containment policies, BlueField DPU inventory, and authenticated alert telemetry.",
  },
  audit: {
    title: "Security Audit",
    subtitle: "Gateway enforcement decisions and runtime containment events across active cluster scope.",
  },
};

const SENSOR_LABELS: Record<RuntimeSensorType, string> = {
  nvidia_doca_argus: "NVIDIA DOCA Argus",
  ebpf_tetragon: "eBPF / Tetragon",
  generic_webhook: "Generic Webhook",
};

const ACTION_LABELS: Record<RuntimeContainmentAction, string> = {
  quarantine_bnk_pool: "Quarantine BNK Pool",
  fw_policy_drop_rst: "Firewall Drop + TCP RST",
  audit_only: "Audit Only",
};

const SEVERITY_LABELS: Record<RuntimeSeverityThreshold, string> = {
  critical: "Critical",
  high: "High+",
  medium: "Medium+",
  all: "All Alerts",
};

const SELECT_CLS =
  "flex h-8 w-full rounded-md border border-input bg-background px-2.5 text-xs focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function formatTimestamp(iso: string): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function NotConfiguredBadge() {
  return (
    <Badge variant="outline" className="text-xs text-muted-foreground">
      Not Configured
    </Badge>
  );
}

function renderAuditOutcomeBadge(ev: SecurityDecisionEvent) {
  if (ev.verdict === "ARGUS_QUARANTINE") {
    const label = ev.raw_payload?.matched_action === "fw_policy_drop_rst" ? "TCP RST" : "Quarantine";
    return <Badge variant="outline" className="text-xs border-rose-500/40 bg-rose-500/10 text-rose-400">{label}</Badge>;
  }
  const styles: Record<number, string> = {
    401: "border-amber-500/40 bg-amber-500/10 text-amber-400",
    403: "border-rose-500/40 bg-rose-500/10 text-rose-400",
    429: "border-orange-500/40 bg-orange-500/10 text-orange-400",
  };
  const cls = styles[ev.http_status] ?? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400";
  return <Badge variant="outline" className={cn("text-xs", cls)}>{ev.http_status || 200}</Badge>;
}

export default function SecurityPlane({ view }: SecurityPlaneProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const user = useAuthStore((s) => s.user);
  const isViewer = user?.role === "viewer";
  const isAdmin = user?.role === "admin";

  const [selectedClusterId, setSelectedClusterId] = useClusterScope();
  const { refresh, isRefreshing } = usePageRefresh([["security"], ["k8s", "clusters"]]);
  const { data: allClustersData } = useAllClusters();
  const selectableClusters = useMemo(() => allClustersData?.clusters ?? [], [allClustersData?.clusters]);

  const [agentSearch, setAgentSearch] = useState("");
  const [agentFilter, setAgentFilter] = useState<AgentKindFilter>("all");
  const [auditSearch, setAuditSearch] = useState("");
  const [auditFilter, setAuditFilter] = useState<AuditOutcomeFilter>("all");
  const [selectedDecision, setSelectedDecision] = useState<SecurityDecisionEvent | null>(null);
  const [copiedWebhook, setCopiedWebhook] = useState(false);

  const [policyDialogOpen, setPolicyDialogOpen] = useState(false);
  const [policyName, setPolicyName] = useState("");
  const [policyClusterValue, setPolicyClusterValue] = useState("");
  const [policySensor, setPolicySensor] = useState<RuntimeSensorType>("nvidia_doca_argus");
  const [policySeverity, setPolicySeverity] = useState<RuntimeSeverityThreshold>("high");
  const [policyAction, setPolicyAction] = useState<RuntimeContainmentAction>("quarantine_bnk_pool");
  const [policyNamespace, setPolicyNamespace] = useState("default");
  const [policyPool, setPolicyPool] = useState("");
  const [policyEnabled, setPolicyEnabled] = useState(true);
  const [policyError, setPolicyError] = useState<string | null>(null);

  const postureQuery = useQuery({
    queryKey: ["security", "posture", selectedClusterId],
    queryFn: () => securityApi.getPosture(selectedClusterId),
    staleTime: 15_000,
  });

  const policiesQuery = useQuery({
    queryKey: ["security", "runtime-policies", selectedClusterId],
    queryFn: () => securityApi.listRuntimePolicies(selectedClusterId),
    enabled: view === "runtime",
    staleTime: 10_000,
  });

  const argusQuery = useQuery({
    queryKey: ["security", "argus", selectedClusterId],
    queryFn: () => securityApi.getArgusStatus(selectedClusterId),
    enabled: view === "runtime",
    staleTime: 10_000,
  });

  const createPolicyMutation = useMutation({
    mutationFn: securityApi.createRuntimePolicy,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["security"] });
      setPolicyDialogOpen(false);
      setPolicyName("");
      setPolicyNamespace("default");
      setPolicyPool("");
      setPolicyEnabled(true);
      setPolicyError(null);
    },
    onError: (err: Error) => setPolicyError(err.message || "Failed to create containment policy"),
  });

  const deletePolicyMutation = useMutation({
    mutationFn: securityApi.deleteRuntimePolicy,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["security"] }),
  });

  const resetQuarantineMutation = useMutation({
    mutationFn: (podName?: string) => securityApi.resetArgus({ cluster_id: selectedClusterId, pod_name: podName }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["security"] }),
  });

  const posture = postureQuery.data;
  const clusters = posture?.clusters ?? EMPTY_CLUSTERS;
  const agentGuardrails = posture?.agent_guardrails ?? EMPTY_GUARDRAILS;
  const dpuNodes = posture?.dpu_nodes ?? EMPTY_DPUS;
  const decisions = posture?.recent_decisions ?? EMPTY_DECISIONS;
  const policies = policiesQuery.data?.policies ?? EMPTY_POLICIES;
  const timelineEvents = argusQuery.data?.timeline_events ?? EMPTY_EVENTS;
  const activeQuarantinesCount =
    view === "runtime"
      ? (argusQuery.data?.active_quarantines_count ?? posture?.summary.active_argus_quarantines ?? 0)
      : (posture?.summary.active_argus_quarantines ?? 0);

  const webhookUrl = useMemo(
    () => `${typeof window !== "undefined" ? window.location.origin : ""}/api/security/argus/events`,
    [],
  );

  const handleOpenPolicyDialog = () => {
    if (isViewer) return;
    const defaultCid = selectedClusterId ?? selectableClusters[0]?.id ?? clusters[0]?.id ?? null;
    setPolicyClusterValue(defaultCid !== null ? String(defaultCid) : "all");
    setPolicyError(null);
    setPolicyDialogOpen(true);
  };

  const handleCreatePolicy = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmedName = policyName.trim();
    if (!trimmedName) return setPolicyError("Policy name is required");
    const resolvedClusterId = policyClusterValue === "all" || policyClusterValue === "" ? null : Number(policyClusterValue);
    if (resolvedClusterId === null && !isAdmin) return setPolicyError("Select a target cluster");
    createPolicyMutation.mutate({
      name: trimmedName,
      cluster_id: resolvedClusterId,
      sensor_type: policySensor,
      severity_threshold: policySeverity,
      action: policyAction,
      target_namespace: policyNamespace.trim() || "default",
      target_pool: policyPool.trim(),
      enabled: policyEnabled,
    });
  };

  const handleCopyWebhook = () => {
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      navigator.clipboard.writeText(webhookUrl).catch(() => undefined);
      setCopiedWebhook(true);
      setTimeout(() => setCopiedWebhook(false), 2000);
    }
  };

  const guardrailRulesCount = useMemo(
    () => agentGuardrails.filter((g) => g.kind !== "A2A / MCP Service").length,
    [agentGuardrails],
  );

  const accessCountsByKind = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const item of agentGuardrails) {
      if (ACCESS_KIND_SET.has(item.kind)) {
        counts[item.kind] = (counts[item.kind] ?? 0) + 1;
      }
    }
    return counts;
  }, [agentGuardrails]);

  const totalAccessCount = useMemo(
    () => Object.values(accessCountsByKind).reduce((sum, n) => sum + n, 0),
    [accessCountsByKind],
  );

  const filteredAgentEntities = useMemo(() => {
    const q = agentSearch.trim().toLowerCase();
    return agentGuardrails.filter((item) => {
      if (agentFilter === "agents" && item.kind !== "A2A / MCP Service") return false;
      if (agentFilter === "guardrails" && (item.kind === "A2A / MCP Service" || ACCESS_KIND_SET.has(item.kind))) {
        return false;
      }
      if (agentFilter === "access" && !ACCESS_KIND_SET.has(item.kind)) return false;
      return (
        !q ||
        item.name.toLowerCase().includes(q) ||
        item.namespace.toLowerCase().includes(q) ||
        item.cluster_name.toLowerCase().includes(q) ||
        item.kind.toLowerCase().includes(q) ||
        item.target.toLowerCase().includes(q)
      );
    });
  }, [agentGuardrails, agentFilter, agentSearch]);

  const networkTotals = useMemo(
    () =>
      clusters.reduce(
        (acc, c) => ({
          fw: acc.fw + c.fw_policies,
          net: acc.net + (c.net_policies ?? 0),
          ddos: acc.ddos + (c.ddos_profiles_count ?? (c.ddos_enabled ? 1 : 0)),
          nads: acc.nads + c.multus_nads,
          vlans: acc.vlans + c.vlans_count,
          snat: acc.snat + c.egress_snat_count,
        }),
        { fw: 0, net: 0, ddos: 0, nads: 0, vlans: 0, snat: 0 },
      ),
    [clusters],
  );

  const filteredDecisions = useMemo(() => {
    const q = auditSearch.trim().toLowerCase();
    return decisions.filter((d) => {
      if (auditFilter === "401" && d.http_status !== 401) return false;
      if (auditFilter === "403" && d.http_status !== 403) return false;
      if (auditFilter === "429" && d.http_status !== 429) return false;
      if (auditFilter === "containment" && d.verdict !== "ARGUS_QUARANTINE") return false;
      return (
        !q ||
        d.cluster_name.toLowerCase().includes(q) ||
        d.layer.toLowerCase().includes(q) ||
        d.caller_identity.toLowerCase().includes(q) ||
        d.target.toLowerCase().includes(q) ||
        d.session_id.toLowerCase().includes(q)
      );
    });
  }, [decisions, auditFilter, auditSearch]);

  const meta = VIEW_META[view];
  const bnkHref = selectedClusterId ? `/bnk?cluster=${selectedClusterId}` : "/bnk";
  const isReceiverConfigured = policies.some((p) => p.enabled) || timelineEvents.length > 0;
  const totalBlocks24h = posture ? posture.summary.blocked_calls_24h + posture.summary.loop_throttles_24h : 0;

  return (
    <div className="p-6 space-y-5">
      {/* Forge Standard Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-border">
        <div>
          <h2 className="text-base font-semibold text-foreground">{meta.title}</h2>
          <p className="text-xs text-muted-foreground mt-0.5">{meta.subtitle}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <ClusterPicker value={selectedClusterId} onChange={setSelectedClusterId} allowAll={true} showProjectSelector />
          <Button variant="outline" size="sm" className="h-8 gap-1.5 text-xs" onClick={refresh} disabled={isRefreshing}>
            <RefreshCw className={cn("h-3.5 w-3.5 text-muted-foreground", isRefreshing && "animate-spin")} />
            Refresh
          </Button>
          {view === "agents" && (
            <Button asChild size="sm" className="h-8 gap-1.5 text-xs">
              <Link to={isViewer ? "/ai/agents?tab=discovery" : bnkHref}>
                <ShieldCheck className="h-3.5 w-3.5" />
                {isViewer ? "Discovery Scanner" : "Deploy Agent Guardrail Policy"}
              </Link>
            </Button>
          )}
          {view === "network" && (
            <Button asChild variant={isViewer ? "outline" : "default"} size="sm" className="h-8 gap-1.5 text-xs">
              <Link to={isViewer ? "/crds" : bnkHref}>
                <Network className="h-3.5 w-3.5" />
                {isViewer ? "Inspect CRDs" : "Configure in F5 BNK"}
              </Link>
            </Button>
          )}
          {view === "runtime" && (
            <Button
              size="sm"
              className="h-8 gap-1.5 text-xs"
              disabled={isViewer}
              onClick={handleOpenPolicyDialog}
              title={isViewer ? "Operator or Admin role required to configure containment policies" : undefined}
            >
              <Plus className="h-3.5 w-3.5" />
              Configure Containment Policy
            </Button>
          )}
          {view === "audit" && (
            <Button asChild variant="outline" size="sm" className="h-8 gap-1.5 text-xs">
              <Link to="/ai/logs">
                <ExternalLink className="h-3.5 w-3.5" />
                AI Traffic Logs
              </Link>
            </Button>
          )}
        </div>
      </div>

      {postureQuery.error ? (
        <ErrorState error={postureQuery.error} onRetry={refresh} title="Failed to load security posture" />
      ) : (
        <>
          {/* VIEW A: /security/agents */}
          {view === "agents" && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <StatTile
                  label="Discovered Agents / MCP"
                  value={posture?.summary.protected_agents_count ?? 0}
                  icon={Bot}
                  tone="primary"
                  loading={postureQuery.isLoading}
                  subtext={selectedClusterId === null ? "Across All Clusters" : "Selected Cluster Scope"}
                />
                <StatTile
                  label="Guardrails & Zero-Trust Access"
                  value={guardrailRulesCount}
                  icon={ShieldCheck}
                  tone={guardrailRulesCount > 0 ? "success" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={
                    guardrailRulesCount > 0
                      ? `${totalAccessCount} Access/OAuth/JWT · ${guardrailRulesCount - totalAccessCount} Policies/iRules`
                      : "Not Configured"
                  }
                />
                <StatTile
                  label="Policy Enforcement Blocks (24h)"
                  value={posture ? totalBlocks24h : "—"}
                  icon={Lock}
                  tone={totalBlocks24h > 0 ? "warning" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={posture ? `${posture.summary.blocked_calls_24h} HTTP 401/403 · ${posture.summary.loop_throttles_24h} HTTP 429` : "No gateway telemetry"}
                />
                <StatTile
                  label="Active Quarantines"
                  value={activeQuarantinesCount}
                  icon={ShieldAlert}
                  tone={activeQuarantinesCount > 0 ? "destructive" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={activeQuarantinesCount > 0 ? "Runtime containment active" : "Nominal"}
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-2 flex-1">
                  <div className="relative w-full max-w-sm">
                    <Search className="absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
                    <Input
                      placeholder="Filter discovered agents, MCP profiles, or iRules..."
                      className="pl-8 text-xs h-8"
                      value={agentSearch}
                      onChange={(e) => setAgentSearch(e.target.value)}
                    />
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    {(
                      [
                        ["all", "All"],
                        ["agents", "Agents & MCP"],
                        ["guardrails", "Guardrails & Policies"],
                        ["access", `Zero-Trust Access (${totalAccessCount})`],
                      ] as const
                    ).map(([k, lbl]) => (
                      <Button key={k} variant={agentFilter === k ? "default" : "outline"} size="sm" className="text-xs h-7 px-2.5" onClick={() => setAgentFilter(k)}>
                        {lbl}
                      </Button>
                    ))}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Button asChild variant="outline" size="sm" className="h-7 text-xs"><Link to="/ai/agents?tab=discovery">Discovery Scanner</Link></Button>
                  <Button asChild variant="outline" size="sm" className="h-7 text-xs"><Link to="/ai/agents?tab=irules">A2A / MCP Guardrail iRules</Link></Button>
                  {!isViewer && (
                    <Button asChild variant="outline" size="sm" className="h-7 text-xs"><Link to={`${bnkHref}${bnkHref.includes("?") ? "&" : "?"}view=policy-builder`}>BNK Policy Builder</Link></Button>
                  )}
                </div>
              </div>

              {/* Curated Zero-Trust Access / OAuth / JWT / SAML Resource Strip */}
              <SectionCard
                compact
                title="Zero-Trust Access, OAuth, JWT & SAML"
                description="BNK 2.4 access.k8s.f5net.com identity and token enforcement resources across active cluster scope."
              >
                <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2">
                  {ZERO_TRUST_ACCESS_RESOURCES.map((res) => {
                    const count = accessCountsByKind[res.kind] ?? 0;
                    const targetHref = selectedClusterId
                      ? `/bnk?cluster=${selectedClusterId}&resource=${res.key}`
                      : `/bnk?resource=${res.key}`;
                    return (
                      <Link
                        key={res.key}
                        to={targetHref}
                        className="rounded-md border border-border bg-muted/20 hover:bg-muted/40 transition-colors px-2.5 py-2 flex flex-col justify-between gap-1"
                      >
                        <span className="text-[11px] font-medium text-foreground truncate" title={res.kind}>
                          {res.label}
                        </span>
                        <div className="flex items-center justify-between gap-1">
                          <span className="text-sm font-semibold tabular-nums">
                            {count}
                          </span>
                          <span className="text-[10px] text-muted-foreground">
                            {count > 0 ? "Active" : "Not Configured"}
                          </span>
                        </div>
                      </Link>
                    );
                  })}
                </div>
              </SectionCard>

              <div className="rounded-md border border-border bg-card overflow-hidden">
                {filteredAgentEntities.length === 0 ? (
                  <EmptyState
                    icon={ShieldCheck}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="No agent guardrails or access policies configured on selected cluster"
                    description="Discover A2A and MCP services or deploy SecPolicy, AppPolicy, F5BigAccessProfile, OAuth/JWT/SAML, F5BigPersistenceProfile, and F5BigCneIrule resources."
                    action={{
                      label: isViewer ? "Open Discovery Scanner" : "Deploy Agent Guardrail Policy",
                      onClick: () => navigate(isViewer ? "/ai/agents?tab=discovery" : bnkHref),
                    }}
                    secondaryAction={{ label: "Guardrail iRule Templates", onClick: () => navigate("/ai/agents?tab=irules") }}
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Namespace</TableHead>
                        <TableHead>Name</TableHead>
                        <TableHead>Resource Kind</TableHead>
                        <TableHead>Target / Gateway</TableHead>
                        <TableHead>Status</TableHead>
                        <TableHead className="text-right">Action</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {filteredAgentEntities.map((item) => (
                        <TableRow key={item.id}>
                          <TableCell className="text-xs font-medium">{item.cluster_name}</TableCell>
                          <TableCell className="text-xs font-mono text-muted-foreground">{item.namespace}</TableCell>
                          <TableCell className="text-xs font-mono font-medium">{item.name}</TableCell>
                          <TableCell><Badge variant="outline" className="text-xs">{item.kind}</Badge></TableCell>
                          <TableCell className="text-xs text-muted-foreground">{item.target || "—"}</TableCell>
                          <TableCell>
                            {renderGuardrailStatusBadge(item.status)}
                          </TableCell>
                          <TableCell className="text-right">
                            <Button asChild variant="ghost" size="sm" className="h-7 text-xs">
                              <Link
                                to={
                                  item.kind === "A2A / MCP Service"
                                    ? "/ai/agents"
                                    : `/bnk?cluster=${item.cluster_id}&resource=${guardrailKindToBnkResourceKey(item.kind)}&namespace=${encodeURIComponent(item.namespace)}&name=${encodeURIComponent(item.name)}`
                                }
                              >
                                {item.kind === "A2A / MCP Service" ? "View Agent" : isViewer ? "Inspect" : "Configure"}
                              </Link>
                            </Button>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </div>
            </div>
          )}

          {/* VIEW B: /security/network */}
          {view === "network" && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <StatTile
                  label="Firewall & NetPolicies"
                  value={networkTotals.fw + networkTotals.net}
                  icon={ShieldCheck}
                  tone={networkTotals.fw + networkTotals.net > 0 ? "success" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={
                    networkTotals.fw + networkTotals.net > 0
                      ? `${networkTotals.fw} FwPolicies · ${networkTotals.net} NetPolicies`
                      : "Not Configured"
                  }
                />
                <StatTile
                  label="DDoS Profiles (F5BigDdosGlobal)"
                  value={networkTotals.ddos}
                  icon={ShieldAlert}
                  tone={networkTotals.ddos > 0 ? "success" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={networkTotals.ddos > 0 ? "Global DDoS protection" : "Not Configured"}
                />
                <StatTile
                  label="Infra / Multus NADs & VLANs"
                  value={`${networkTotals.nads} / ${networkTotals.vlans}`}
                  icon={Network}
                  tone={networkTotals.nads + networkTotals.vlans > 0 ? "primary" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={`${networkTotals.nads} NADs · ${networkTotals.vlans} Infra/SPK VLANs`}
                />
                <StatTile
                  label="GatewaySettings / Egress & SNAT"
                  value={networkTotals.snat}
                  icon={Lock}
                  tone={networkTotals.snat > 0 ? "primary" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={networkTotals.snat > 0 ? "GatewaySettings & SNAT pools" : "Not Configured"}
                />
              </div>

              <div className="rounded-md border border-border bg-card overflow-hidden">
                {clusters.length === 0 ? (
                  <EmptyState
                    icon={Network}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="No clusters registered in selected scope"
                    description="Register or connect a Kubernetes cluster to inspect L2–L4 firewall, NetPolicy, DDoS, Infra/Multus, and GatewaySettings SNAT resources."
                    action={{ label: "Open Cluster Fleet", onClick: () => navigate("/fleet") }}
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Reachability</TableHead>
                        <TableHead>Firewall / NetPolicy</TableHead>
                        <TableHead>DDoS Profiles</TableHead>
                        <TableHead>Infra / Multus VLANs</TableHead>
                        <TableHead>GatewaySettings / SNAT</TableHead>
                        <TableHead className="text-right">Actions</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {clusters.map((cl) => {
                        const ddosCount = cl.ddos_profiles_count ?? (cl.ddos_enabled ? 1 : 0);
                        const netCount = cl.net_policies ?? 0;
                        const totalFwNet = cl.fw_policies + netCount;
                        const hasL2 = cl.multus_nads > 0 || cl.vlans_count > 0;
                        return (
                          <TableRow key={cl.id}>
                            <TableCell className="text-xs font-medium">
                              <div>{cl.name}</div>
                              <div className="text-[11px] text-muted-foreground">{cl.provider}</div>
                            </TableCell>
                            <TableCell>
                              <Badge
                                variant="outline"
                                className={cn(
                                  "text-xs",
                                  cl.reachable
                                    ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400"
                                    : "border-amber-500/40 bg-amber-500/10 text-amber-400",
                                )}
                              >
                                {cl.reachable ? "Connected" : "Offline"}
                              </Badge>
                            </TableCell>
                            <TableCell className="text-xs tabular-nums">
                              {totalFwNet > 0 ? (
                                <span className="font-medium">
                                  {cl.fw_policies} FW · {netCount} NetPolicy
                                </span>
                              ) : (
                                <NotConfiguredBadge />
                              )}
                            </TableCell>
                            <TableCell className="text-xs tabular-nums">
                              {ddosCount > 0 ? <span className="font-medium">{ddosCount} active</span> : <NotConfiguredBadge />}
                            </TableCell>
                            <TableCell className="text-xs tabular-nums">
                              {hasL2 ? <span>{cl.multus_nads} NADs · {cl.vlans_count} VLANs</span> : <NotConfiguredBadge />}
                            </TableCell>
                            <TableCell className="text-xs tabular-nums">
                              {cl.egress_snat_count > 0 ? <span className="font-medium">{cl.egress_snat_count} configured</span> : <NotConfiguredBadge />}
                            </TableCell>
                            <TableCell className="text-right">
                              <div className="inline-flex items-center gap-1.5">
                                {!isViewer && (
                                  <Button asChild variant="outline" size="sm" className="h-7 text-xs">
                                    <Link to={`/bnk?cluster=${cl.id}`}>Configure in F5 BNK</Link>
                                  </Button>
                                )}
                                <Button asChild variant="ghost" size="sm" className="h-7 text-xs">
                                  <Link to={`/crds?cluster=${cl.id}`}>Inspect CRDs</Link>
                                </Button>
                              </div>
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                )}
              </div>
            </div>
          )}

          {/* VIEW C: /security/runtime */}
          {view === "runtime" && (
            <div className="space-y-5">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <StatTile
                  label="Receiver Status"
                  value={isReceiverConfigured ? "Configured" : "Not Configured"}
                  icon={ShieldCheck}
                  tone={isReceiverConfigured ? "success" : "muted"}
                  loading={policiesQuery.isLoading || argusQuery.isLoading}
                  subtext="POST /api/security/argus/events"
                />
                <StatTile
                  label="Containment Policies"
                  value={policies.length}
                  icon={Lock}
                  tone={policies.length > 0 ? "primary" : "muted"}
                  loading={policiesQuery.isLoading}
                  subtext={policies.length > 0 ? `${policies.filter((p) => p.enabled).length} enabled` : "0 configured"}
                />
                <StatTile
                  label="BlueField DPU Nodes"
                  value={dpuNodes.length}
                  icon={Cpu}
                  tone={dpuNodes.length > 0 ? "primary" : "muted"}
                  loading={postureQuery.isLoading}
                  subtext={dpuNodes.length > 0 ? "Discovered DPU hosts" : "No DPU hosts detected"}
                />
                <StatTile
                  label="Active Quarantines"
                  value={activeQuarantinesCount}
                  icon={ShieldAlert}
                  tone={activeQuarantinesCount > 0 ? "destructive" : "muted"}
                  loading={argusQuery.isLoading}
                  subtext={activeQuarantinesCount > 0 ? "Containment active" : "Nominal"}
                />
              </div>

              {isViewer && (
                <div className="flex items-center gap-2 rounded-md border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
                  <Lock className="h-3.5 w-3.5 shrink-0" />
                  <span>Read-only viewer role: Operator or Admin permissions are required to create or delete runtime containment policies.</span>
                </div>
              )}

              <SectionCard
                compact
                title="Containment Policies"
                description={`Authenticated webhook receiver: POST ${webhookUrl}`}
                action={
                  <div className="flex items-center gap-2">
                    <Button variant="outline" size="sm" className="h-7 text-xs gap-1.5" onClick={handleCopyWebhook}>
                      {copiedWebhook ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
                      {copiedWebhook ? "Copied URL" : "Copy Receiver URL"}
                    </Button>
                    <Button size="sm" className="h-7 text-xs gap-1" disabled={isViewer} onClick={handleOpenPolicyDialog}>
                      <Plus className="h-3.5 w-3.5" />
                      New Policy
                    </Button>
                  </div>
                }
              >
                {policies.length === 0 ? (
                  <EmptyState
                    icon={Lock}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="Not Configured — Create a runtime containment policy to arm automated BNK pool quarantine and firewall blocking"
                    description="Bind runtime telemetry sensors (NVIDIA DOCA Argus, eBPF/Tetragon, or cluster webhooks) to namespace and BNK pool enforcement rules."
                    action={isViewer ? undefined : { label: "Configure Containment Policy", onClick: handleOpenPolicyDialog }}
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Policy Name</TableHead>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Sensor</TableHead>
                        <TableHead>Threshold</TableHead>
                        <TableHead>Action</TableHead>
                        <TableHead>Namespace / Pool</TableHead>
                        <TableHead>Status</TableHead>
                        <TableHead className="text-right">Manage</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {policies.map((pol) => (
                        <TableRow key={pol.id}>
                          <TableCell className="text-xs font-medium">{pol.name}</TableCell>
                          <TableCell className="text-xs">{pol.cluster_name}</TableCell>
                          <TableCell className="text-xs">{SENSOR_LABELS[pol.sensor_type] ?? pol.sensor_type}</TableCell>
                          <TableCell><Badge variant="outline" className="text-xs">{SEVERITY_LABELS[pol.severity_threshold] ?? pol.severity_threshold}</Badge></TableCell>
                          <TableCell className="text-xs">{ACTION_LABELS[pol.action] ?? pol.action}</TableCell>
                          <TableCell className="text-xs font-mono text-muted-foreground">
                            {pol.target_namespace}{pol.target_pool ? ` / ${pol.target_pool}` : ""}
                          </TableCell>
                          <TableCell>
                            <Badge variant="outline" className={cn("text-xs", pol.enabled ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400" : "text-muted-foreground")}>
                              {pol.enabled ? "Enabled" : "Disabled"}
                            </Badge>
                          </TableCell>
                          <TableCell className="text-right">
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-7 text-xs text-destructive hover:text-destructive gap-1"
                              disabled={isViewer || deletePolicyMutation.isPending}
                              onClick={() => deletePolicyMutation.mutate(pol.id)}
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                              Delete
                            </Button>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </SectionCard>

              <SectionCard
                compact
                title="BlueField DPU Inventory"
                description="Discovered NVIDIA DPU devices and DPF-managed hosts across selected cluster scope"
                action={
                  <Button asChild variant="outline" size="sm" className="h-7 text-xs gap-1">
                    <Link to="/infrastructure"><HardDrive className="h-3.5 w-3.5" />View Infrastructure</Link>
                  </Button>
                }
              >
                {dpuNodes.length === 0 ? (
                  <EmptyState
                    icon={Cpu}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="No DPU hosts detected on selected cluster"
                    description="Register BlueField DPU hosts or enable NVIDIA DPF discovery in Infrastructure."
                    action={{ label: "View Infrastructure", variant: "outline", onClick: () => navigate("/infrastructure") }}
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Host / Device</TableHead>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Identifier</TableHead>
                        <TableHead>Mode</TableHead>
                        <TableHead>Status</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {dpuNodes.map((dpu) => (
                        <TableRow key={dpu.id}>
                          <TableCell className="text-xs font-mono font-medium">{dpu.name}</TableCell>
                          <TableCell className="text-xs">{dpu.cluster_name}</TableCell>
                          <TableCell className="text-xs font-mono text-muted-foreground">{dpu.identifier}</TableCell>
                          <TableCell className="text-xs">{dpu.mode}</TableCell>
                          <TableCell><Badge variant="outline" className="text-xs border-emerald-500/40 bg-emerald-500/10 text-emerald-400">{dpu.status}</Badge></TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </SectionCard>

              <SectionCard
                compact
                title="Runtime Containment Events"
                description="Authenticated alerts received at POST /api/security/argus/events"
                action={
                  !isViewer && activeQuarantinesCount > 0 ? (
                    <Button variant="outline" size="sm" className="h-7 text-xs gap-1.5" disabled={resetQuarantineMutation.isPending} onClick={() => resetQuarantineMutation.mutate(undefined)}>
                      <RotateCcw className="h-3.5 w-3.5" />
                      Release Quarantine
                    </Button>
                  ) : undefined
                }
              >
                {timelineEvents.length === 0 ? (
                  <EmptyState
                    icon={ShieldAlert}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="No runtime events received"
                    description="Authenticated alerts posted to /api/security/argus/events will appear here with matched policy correlation."
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Timestamp</TableHead>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Workload</TableHead>
                        <TableHead>Detection</TableHead>
                        <TableHead>Matched Policy</TableHead>
                        <TableHead>Target Pool</TableHead>
                        <TableHead className="text-right">Action</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {timelineEvents.map((ev) => (
                        <TableRow key={ev.event_id}>
                          <TableCell className="text-xs tabular-nums text-muted-foreground">{formatTimestamp(ev.timestamp)}</TableCell>
                          <TableCell className="text-xs">{ev.cluster_name}</TableCell>
                          <TableCell className="text-xs font-mono">{ev.namespace}/{ev.pod_name}</TableCell>
                          <TableCell className="text-xs">
                            <div className="font-medium">{ev.detection_type}</div>
                            <div className="text-[11px] font-mono text-muted-foreground truncate max-w-xs">{ev.process_cmd}</div>
                          </TableCell>
                          <TableCell className="text-xs">
                            {ev.matched_policy_name
                              ? `${ev.matched_policy_name} (${ev.matched_action ? ACTION_LABELS[ev.matched_action] : "correlated"})`
                              : <span className="text-muted-foreground">Unmatched (audit)</span>}
                          </TableCell>
                          <TableCell className="text-xs font-mono">{ev.pool_name}</TableCell>
                          <TableCell className="text-right">
                            {!isViewer && (
                              <Button variant="ghost" size="sm" className="h-7 text-xs" disabled={resetQuarantineMutation.isPending} onClick={() => resetQuarantineMutation.mutate(ev.pod_name)}>
                                Release Quarantine
                              </Button>
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </SectionCard>
            </div>
          )}

          {/* VIEW D: /security/audit */}
          {view === "audit" && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <StatTile label="Recorded Audit Events" value={decisions.length} icon={FileSearch} tone="primary" loading={postureQuery.isLoading} subtext="Recent enforcement window" />
                <StatTile label="HTTP 401 / 403 Blocks (24h)" value={posture ? posture.summary.blocked_calls_24h : "—"} icon={Lock} tone={(posture?.summary.blocked_calls_24h ?? 0) > 0 ? "warning" : "muted"} loading={postureQuery.isLoading} subtext="Auth, RBAC & egress blocks" />
                <StatTile label="HTTP 429 Throttles (24h)" value={posture ? posture.summary.loop_throttles_24h : "—"} icon={ShieldCheck} tone={(posture?.summary.loop_throttles_24h ?? 0) > 0 ? "warning" : "muted"} loading={postureQuery.isLoading} subtext="Rate & loop guardrails" />
                <StatTile label="Active Quarantines" value={activeQuarantinesCount} icon={ShieldAlert} tone={activeQuarantinesCount > 0 ? "destructive" : "muted"} loading={postureQuery.isLoading} subtext="Runtime containment state" />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="relative w-full max-w-sm">
                  <Search className="absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
                  <Input
                    placeholder="Filter by cluster, source plane, target, or request ID..."
                    className="pl-8 text-xs h-8"
                    value={auditSearch}
                    onChange={(e) => setAuditSearch(e.target.value)}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-1">
                  {([["all", "All"], ["401", "401"], ["403", "403"], ["429", "429"], ["containment", "TCP RST / Quarantine"]] as const).map(([k, lbl]) => (
                    <Button key={k} variant={auditFilter === k ? "default" : "outline"} size="sm" className="text-xs h-7 px-2.5" onClick={() => setAuditFilter(k)}>
                      {lbl}
                    </Button>
                  ))}
                </div>
              </div>

              <div className="rounded-md border border-border bg-card overflow-hidden">
                {filteredDecisions.length === 0 ? (
                  <EmptyState
                    icon={FileSearch}
                    showAccent={false}
                    illustration={false}
                    size="sm"
                    title="No security audit events recorded"
                    description="Gateway HTTP 401/403/429 enforcement decisions and runtime containment events will appear here."
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Timestamp</TableHead>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Source / Plane</TableHead>
                        <TableHead>Outcome / Code</TableHead>
                        <TableHead>Target / Route</TableHead>
                        <TableHead className="text-right">Action</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {filteredDecisions.map((ev) => (
                        <TableRow key={ev.id}>
                          <TableCell className="text-xs tabular-nums text-muted-foreground">{formatTimestamp(ev.timestamp)}</TableCell>
                          <TableCell className="text-xs font-medium">{ev.cluster_name}</TableCell>
                          <TableCell className="text-xs">
                            <div>{ev.layer}</div>
                            <div className="text-[11px] text-muted-foreground font-mono">{ev.caller_identity}</div>
                          </TableCell>
                          <TableCell>{renderAuditOutcomeBadge(ev)}</TableCell>
                          <TableCell className="text-xs font-mono">{ev.target}</TableCell>
                          <TableCell className="text-right">
                            <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={() => setSelectedDecision(ev)}>Inspect</Button>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </div>
            </div>
          )}
        </>
      )}

      {/* Configure Containment Policy Dialog */}
      <Dialog open={policyDialogOpen} onOpenChange={setPolicyDialogOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle className="text-base">Configure Containment Policy</DialogTitle>
            <DialogDescription className="text-xs">
              Define how incoming runtime sensor alerts map to BNK pool quarantine or firewall enforcement.
            </DialogDescription>
          </DialogHeader>

          <form onSubmit={handleCreatePolicy} className="space-y-3.5">
            <div className="space-y-1.5">
              <Label htmlFor="rcp-name" className="text-xs">Policy Name</Label>
              <Input id="rcp-name" placeholder="e.g. prod-agent-pool-quarantine" className="h-8 text-xs" value={policyName} onChange={(e) => setPolicyName(e.target.value)} required />
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label htmlFor="rcp-cluster" className="text-xs">Target Cluster</Label>
                <select id="rcp-cluster" className={SELECT_CLS} value={policyClusterValue} onChange={(e) => setPolicyClusterValue(e.target.value)}>
                  {isAdmin && <option value="all">All Clusters (Global)</option>}
                  {(selectableClusters.length > 0 ? selectableClusters : clusters).map((cl) => (
                    <option key={cl.id} value={String(cl.id)}>{cl.name}</option>
                  ))}
                </select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="rcp-sensor" className="text-xs">Runtime Sensor</Label>
                <select id="rcp-sensor" className={SELECT_CLS} value={policySensor} onChange={(e) => setPolicySensor(e.target.value as RuntimeSensorType)}>
                  <option value="nvidia_doca_argus">NVIDIA DOCA Argus</option>
                  <option value="ebpf_tetragon">eBPF / Tetragon</option>
                  <option value="generic_webhook">Generic Webhook</option>
                </select>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label htmlFor="rcp-severity" className="text-xs">Severity Threshold</Label>
                <select id="rcp-severity" className={SELECT_CLS} value={policySeverity} onChange={(e) => setPolicySeverity(e.target.value as RuntimeSeverityThreshold)}>
                  <option value="critical">Critical</option>
                  <option value="high">High &amp; Critical</option>
                  <option value="medium">Medium &amp; Above</option>
                  <option value="all">All Alerts</option>
                </select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="rcp-action" className="text-xs">Enforcement Action</Label>
                <select id="rcp-action" className={SELECT_CLS} value={policyAction} onChange={(e) => setPolicyAction(e.target.value as RuntimeContainmentAction)}>
                  <option value="quarantine_bnk_pool">Quarantine BNK Pool</option>
                  <option value="fw_policy_drop_rst">Firewall Drop + TCP RST</option>
                  <option value="audit_only">Audit Only</option>
                </select>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label htmlFor="rcp-namespace" className="text-xs">Target Namespace</Label>
                <Input id="rcp-namespace" placeholder="default or *" className="h-8 text-xs font-mono" value={policyNamespace} onChange={(e) => setPolicyNamespace(e.target.value)} />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="rcp-pool" className="text-xs">BNK Pool Target (optional)</Label>
                <Input id="rcp-pool" placeholder="e.g. agent-mcp-pool" className="h-8 text-xs font-mono" value={policyPool} onChange={(e) => setPolicyPool(e.target.value)} />
              </div>
            </div>

            <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
              <div>
                <div className="text-xs font-medium">Policy Enabled</div>
                <div className="text-[11px] text-muted-foreground">Correlate incoming runtime alerts against this policy</div>
              </div>
              <Switch checked={policyEnabled} onCheckedChange={setPolicyEnabled} aria-label="Enable containment policy" />
            </div>

            <div className="rounded-md border border-border bg-muted/30 p-2.5 space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] font-medium text-muted-foreground">Authenticated Webhook Receiver URL</span>
                <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-[11px] gap-1" onClick={handleCopyWebhook}>
                  {copiedWebhook ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
                  {copiedWebhook ? "Copied" : "Copy"}
                </Button>
              </div>
              <div className="text-xs font-mono break-all text-foreground">POST {webhookUrl}</div>
              <div className="text-[11px] text-muted-foreground">Header: Authorization: Bearer &lt;bnk_api_token&gt;</div>
            </div>

            {policyError && <p className="text-xs text-destructive">{policyError}</p>}

            <DialogFooter>
              <Button type="button" variant="outline" size="sm" className="h-8 text-xs" onClick={() => setPolicyDialogOpen(false)}>Cancel</Button>
              <Button type="submit" size="sm" className="h-8 text-xs" disabled={createPolicyMutation.isPending}>
                {createPolicyMutation.isPending ? "Saving..." : "Save Policy"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Security Audit Event Detail Drawer */}
      <Sheet open={selectedDecision !== null} onOpenChange={(open) => { if (!open) setSelectedDecision(null); }}>
        <SheetContent className="sm:max-w-xl overflow-y-auto">
          <SheetHeader>
            <SheetTitle className="text-sm font-semibold">Security Audit Event</SheetTitle>
          </SheetHeader>
          {selectedDecision && (
            <div className="mt-4 space-y-4 text-xs">
              <div className="grid grid-cols-2 gap-3 rounded-md border border-border p-3">
                <div><div className="text-muted-foreground">Timestamp</div><div className="font-mono mt-0.5">{selectedDecision.timestamp}</div></div>
                <div><div className="text-muted-foreground">Outcome</div><div className="mt-0.5">{renderAuditOutcomeBadge(selectedDecision)}</div></div>
                <div><div className="text-muted-foreground">Cluster</div><div className="font-medium mt-0.5">{selectedDecision.cluster_name}</div></div>
                <div><div className="text-muted-foreground">Source / Plane</div><div className="mt-0.5">{selectedDecision.layer}</div></div>
                <div><div className="text-muted-foreground">Caller</div><div className="font-mono mt-0.5 break-all">{selectedDecision.caller_identity}</div></div>
                <div><div className="text-muted-foreground">Target / Route</div><div className="font-mono mt-0.5 break-all">{selectedDecision.target}</div></div>
                <div className="col-span-2"><div className="text-muted-foreground">Request / Event ID</div><div className="font-mono mt-0.5 break-all">{selectedDecision.session_id}</div></div>
              </div>
              <div className="space-y-1.5">
                <div className="font-medium text-muted-foreground">Redacted Event Payload</div>
                <pre className="rounded-md border border-border bg-muted/40 p-3 text-[11px] font-mono overflow-x-auto whitespace-pre-wrap break-all">
                  {JSON.stringify(selectedDecision.raw_payload, null, 2)}
                </pre>
              </div>
            </div>
          )}
        </SheetContent>
      </Sheet>
    </div>
  );
}
