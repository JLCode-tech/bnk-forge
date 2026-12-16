import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ShieldCheck,
  ShieldAlert,
  Network,
  FileSearch,
  Lock,
  Cpu,
  ArrowRight,
  ChevronDown,
  ChevronUp,
  Copy,
  Check,
  RotateCcw,
  Zap,
  Bot,
  CheckCircle2,
  AlertTriangle,
  Search,
  ExternalLink,
  Layers,
} from "lucide-react";
import { PageShell } from "@/components/layout/PageShell";
import { PageHeader } from "@/components/layout/PageHeader";
import { SectionCard } from "@/components/ui/section-card";
import { StatTile } from "@/components/observability/StatTile";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { useAuthStore } from "@/stores/authStore";
import { cn } from "@/lib/utils";
import {
  securityApi,
  type ClusterSecurityPosture,
  type DataplaneMode,
  type SecurityDecisionEvent,
  type SecurityVerdict,
} from "@/lib/api/security";

export type SecurityViewMode = "agents" | "network" | "runtime" | "audit";

interface SecurityPlaneProps {
  view: SecurityViewMode;
}

type AuditFilterKey = "all" | "403" | "429" | "401" | "argus";
type BedrockCaseFlow = "flow1" | "flow2" | "flow3";

const EMPTY_CLUSTERS: ClusterSecurityPosture[] = [];
const EMPTY_DECISIONS: SecurityDecisionEvent[] = [];

const VIEW_META: Record<
  SecurityViewMode,
  { title: string; subtitle: string; href: string; label: string }
> = {
  agents: {
    title: "AI Agent Security",
    subtitle:
      "L2–L7 AI agent guardrails, MCP JSON-RPC tool RBAC, runaway loop throttling, and governed egress DLP across your fleet.",
    href: "/security/agents",
    label: "AI Agent Security",
  },
  network: {
    title: "L2–L4 Network & Firewall",
    subtitle:
      "Cross-cluster Multus SR-IOV/DPDK isolation, VLAN segmentation, F5BigFwPolicy enforcement, DDoS scrubbing, and deterministic SNAT.",
    href: "/security/network",
    label: "L2–L4 Network & Firewall",
  },
  runtime: {
    title: "DPU & Runtime Containment · NVIDIA DOCA Argus",
    subtitle:
      "Out-of-band BlueField-3 ARM memory & syscall introspection coupled with F5 BNK TMM pool quarantine and active L4 TCP RST severing.",
    href: "/security/runtime",
    label: "DPU & Runtime (Argus)",
  },
  audit: {
    title: "Security Audit & Blocks",
    subtitle:
      "SecOps, APPI, and ISMAP enforcement audit log with zero-secret redacted JSON-RPC forensics.",
    href: "/security/audit",
    label: "Security Audit & Blocks",
  },
};

const DATAPLANE_LABELS: Record<
  DataplaneMode,
  { label: string; trustDomain: string; badgeClass: string }
> = {
  dpu_bf3_zerotrust: {
    label: "BF3 DPF Zero-Trust",
    trustDomain: "Host-Isolated ARM Domain (DOCA Argus Native)",
    badgeClass: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
  },
  dpu_bf3_trusted: {
    label: "BF3 Trusted Host",
    trustDomain: "BlueField-3 Accelerated Host Domain",
    badgeClass: "bg-sky-500/15 text-sky-400 border-sky-500/30",
  },
  multus_dpdk: {
    label: "Multus / DPDK",
    trustDomain: "Cloud / Multi-ENI VF Dataplane Isolation",
    badgeClass: "bg-indigo-500/15 text-indigo-400 border-indigo-500/30",
  },
  standard: {
    label: "Standard CNI",
    trustDomain: "Shared Host Kernel — Software CNI",
    badgeClass: "bg-muted text-muted-foreground border-border",
  },
};

function verdictBadge(verdict: SecurityVerdict) {
  switch (verdict) {
    case "ARGUS_QUARANTINE":
      return (
        <Badge
          variant="outline"
          className="bg-destructive/15 text-destructive border-destructive/40 font-mono text-2xs"
        >
          ARGUS_QUARANTINE
        </Badge>
      );
    case "403_TOOL_RBAC":
      return (
        <Badge
          variant="outline"
          className="bg-destructive/10 text-destructive border-destructive/30 font-mono text-2xs"
        >
          403_TOOL_RBAC
        </Badge>
      );
    case "403_EGRESS_DLP":
      return (
        <Badge
          variant="outline"
          className="bg-destructive/10 text-destructive border-destructive/30 font-mono text-2xs"
        >
          403_EGRESS_DLP
        </Badge>
      );
    case "429_LOOP_GUARD":
      return (
        <Badge
          variant="outline"
          className="bg-amber-500/15 text-amber-400 border-amber-500/30 font-mono text-2xs"
        >
          429_LOOP_GUARD
        </Badge>
      );
    case "401_UNAUTH":
      return (
        <Badge
          variant="outline"
          className="bg-orange-500/15 text-orange-400 border-orange-500/30 font-mono text-2xs"
        >
          401_UNAUTH
        </Badge>
      );
    default:
      return (
        <Badge
          variant="outline"
          className="bg-emerald-500/10 text-emerald-400 border-emerald-500/30 font-mono text-2xs"
        >
          200_GOVERNED
        </Badge>
      );
  }
}

function formatTs(iso: string): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export default function SecurityPlane({ view }: SecurityPlaneProps) {
  const user = useAuthStore((s) => s.user);
  const isViewer = !user || user.role === "viewer";
  const queryClient = useQueryClient();

  const [selectedClusterId, setSelectedClusterId] = useState<number | null>(
    null,
  );
  const [caseStudyExpanded, setCaseStudyExpanded] = useState(true);
  const [activeCaseFlow, setActiveCaseFlow] =
    useState<BedrockCaseFlow>("flow1");
  const [auditFilter, setAuditFilter] = useState<AuditFilterKey>("all");
  const [auditSearch, setAuditSearch] = useState("");
  const [selectedDecision, setSelectedDecision] =
    useState<SecurityDecisionEvent | null>(null);
  const [copiedWebhook, setCopiedWebhook] = useState(false);
  const [copiedEvidence, setCopiedEvidence] = useState(false);
  const [actionBanner, setActionBanner] = useState<string | null>(null);

  const postureQuery = useQuery({
    queryKey: ["security", "posture", selectedClusterId],
    queryFn: () => securityApi.getPosture(selectedClusterId),
    staleTime: 15_000,
  });

  const argusQuery = useQuery({
    queryKey: ["security", "argus", selectedClusterId],
    queryFn: () => securityApi.getArgusStatus(selectedClusterId),
    staleTime: 10_000,
  });

  const simulateMutation = useMutation({
    mutationFn: () => {
      const targetCluster =
        postureQuery.data?.clusters.find((c) => c.id === selectedClusterId) ??
        postureQuery.data?.clusters[0];
      return securityApi.triggerArgusEvent({
        cluster_id: targetCluster?.id ?? null,
        cluster_name: targetCluster?.name ?? "bf3-dpu-fabric",
        namespace: "ai-agents",
        pod_name: "mcp-tool-runner-7d9f8b-xk2p",
        node_name: "bf3-worker-01",
        dpu_id: "bf3-dpu-0000:03:00",
        detection_type: "Unexpected Child Shell Spawn (RCE Signature)",
        severity: "critical",
        process_cmd: "/bin/sh -c curl -s http://169.254.169.254/latest/meta-data/",
        pool_name: "ai-agents-mcp-gateway-pool",
        active_sessions_reset: 4,
        simulation: true,
      });
    },
    onSuccess: (rec) => {
      setActionBanner(
        rec.simulation
          ? `Dry-run simulation recorded (${rec.event_id}): modeled quarantine of ${rec.namespace}/${rec.pod_name} on ${rec.pool_name} (${rec.active_sessions_reset} simulated TCP RST; no live pool modified).`
          : `Argus alert recorded (${rec.event_id}): correlated ${rec.namespace}/${rec.pod_name} to ${rec.pool_name}; TMM quarantine pending enforcement.`,
      );
      void queryClient.invalidateQueries({ queryKey: ["security"] });
    },
    onError: (err: unknown) => {
      const msg =
        (err as { response?: { data?: { error?: { message?: string } } } })
          ?.response?.data?.error?.message ??
        "Mutable cluster access or Platform Admin role is required to trigger DOCA Argus events.";
      setActionBanner(`Action restricted: ${msg}`);
    },
  });

  const resetMutation = useMutation({
    mutationFn: () =>
      securityApi.resetArgus(
        selectedClusterId != null ? { cluster_id: selectedClusterId } : {},
      ),
    onSuccess: () => {
      setActionBanner(
        "Active DOCA Argus containment state cleared — nominal posture restored.",
      );
      void queryClient.invalidateQueries({ queryKey: ["security"] });
    },
    onError: (err: unknown) => {
      const msg =
        (err as { response?: { data?: { error?: { message?: string } } } })
          ?.response?.data?.error?.message ??
        "Mutable cluster access or Platform Admin role is required to reset DOCA Argus state.";
      setActionBanner(`Reset restricted: ${msg}`);
    },
  });

  const handleRefresh = () => {
    void postureQuery.refetch();
    void argusQuery.refetch();
  };

  const summary = postureQuery.data?.summary;
  const clusters: ClusterSecurityPosture[] =
    postureQuery.data?.clusters ?? EMPTY_CLUSTERS;
  const decisions: SecurityDecisionEvent[] =
    postureQuery.data?.recent_decisions ?? EMPTY_DECISIONS;
  const argusStatus = argusQuery.data;
  const activeQuarantines =
    argusStatus?.active_quarantines_count ??
    summary?.active_argus_quarantines ??
    0;

  const webhookCurlSnippet = useMemo(() => {
    const origin =
      typeof window !== "undefined" && window.location?.origin
        ? window.location.origin
        : "https://bnk-forge.example.com";
    const sampleClusterId = selectedClusterId ?? clusters[0]?.id ?? 1;
    return `curl -X POST "${origin}/api/security/argus/events" \\
  -H "Authorization: Bearer <OPERATOR_OR_MCP_TOKEN>" \\
  -H "Content-Type: application/json" \\
  -d '{
    "cluster_id": ${sampleClusterId},
    "namespace": "ai-agents",
    "pod_name": "mcp-tool-runner-7d9f8b-xk2p",
    "node_name": "bf3-worker-01",
    "dpu_id": "bf3-dpu-0000:03:00",
    "detection_type": "Out-of-Band Kernel Syscall Anomaly",
    "severity": "critical",
    "process_cmd": "/bin/sh -c unexpected-spawn",
    "pool_name": "ai-agents-mcp-gateway-pool",
    "active_sessions_reset": 4,
    "simulation": false
  }'`;
  }, [selectedClusterId, clusters]);

  const filteredAuditEvents = useMemo(() => {
    return decisions.filter((ev) => {
      if (auditFilter === "403" && ev.http_status !== 403) return false;
      if (auditFilter === "429" && ev.http_status !== 429) return false;
      if (auditFilter === "401" && ev.http_status !== 401) return false;
      if (auditFilter === "argus" && ev.verdict !== "ARGUS_QUARANTINE")
        return false;
      if (auditSearch.trim()) {
        const q = auditSearch.toLowerCase();
        return (
          ev.caller_identity.toLowerCase().includes(q) ||
          ev.target.toLowerCase().includes(q) ||
          ev.cluster_name.toLowerCase().includes(q) ||
          ev.verdict.toLowerCase().includes(q) ||
          ev.session_id.toLowerCase().includes(q)
        );
      }
      return true;
    });
  }, [decisions, auditFilter, auditSearch]);

  const meta = VIEW_META[view];
  const isRefreshing = postureQuery.isFetching || argusQuery.isFetching;

  const copyText = (text: string, which: "webhook" | "evidence") => {
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      void navigator.clipboard.writeText(text);
    }
    if (which === "webhook") {
      setCopiedWebhook(true);
      setTimeout(() => setCopiedWebhook(false), 2000);
    } else {
      setCopiedEvidence(true);
      setTimeout(() => setCopiedEvidence(false), 2000);
    }
  };

  return (
    <PageShell>
      <PageHeader
        title={meta.title}
        subtitle={meta.subtitle}
        titleBadge={
          activeQuarantines > 0 ? (
            <Badge
              variant="outline"
              className="bg-destructive/15 text-destructive border-destructive/40 gap-1"
            >
              <ShieldAlert className="h-3.5 w-3.5" />
              {activeQuarantines} Active Quarantine
              {activeQuarantines > 1 ? "s" : ""}
            </Badge>
          ) : (
            <Badge
              variant="outline"
              className="bg-emerald-500/10 text-emerald-400 border-emerald-500/30 gap-1"
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              Zero-Trust Nominal
            </Badge>
          )
        }
        actions={
          <div className="flex items-center gap-2">
            <select
              aria-label="Security cluster scope"
              value={selectedClusterId ?? ""}
              onChange={(e) =>
                setSelectedClusterId(
                  e.target.value ? Number(e.target.value) : null,
                )
              }
              className="h-9 rounded-md border border-border bg-card px-3 text-xs font-medium text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
            >
              <option value="">All Accessible Clusters ({clusters.length})</option>
              {clusters.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name} {!c.reachable ? "(Offline)" : ""}
                </option>
              ))}
            </select>
          </div>
        }
        onRefresh={handleRefresh}
        isRefreshing={isRefreshing}
      >
        <div className="flex flex-wrap items-center gap-1.5 mt-4">
          {(
            [
              ["agents", "AI Agent Security", ShieldCheck],
              ["network", "L2–L4 Network & Firewall", Network],
              ["runtime", "DPU & Runtime (Argus)", ShieldAlert],
              ["audit", "Security Audit & Blocks", FileSearch],
            ] as const
          ).map(([key, label, Icon]) => {
            const active = view === key;
            return (
              <Link
                key={key}
                to={`/security/${key}`}
                className={cn(
                  "inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md text-xs font-medium border transition-colors",
                  active
                    ? "bg-primary/10 text-primary border-primary/30"
                    : "bg-card text-muted-foreground border-border hover:text-foreground hover:bg-muted/40",
                )}
              >
                <Icon className="h-3.5 w-3.5" />
                {label}
              </Link>
            );
          })}
        </div>
      </PageHeader>

      {/* =================================================================== */}
      {/* VIEW 1: /security/agents — AI Agent Security                        */}
      {/* =================================================================== */}
      {view === "agents" && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <StatTile
              label="Protected Agents & MCPs"
              value={String(summary?.protected_agents_count ?? 0)}
              subtext="Discovered A2A & MCP services behind BNK"
              icon={Bot}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Active L4–L7 Guardrails"
              value={String(summary?.active_guardrails_count ?? 0)}
              subtext="FwPolicy · SecPolicy · NetPolicy · iRules · MCP · DDoS"
              icon={ShieldCheck}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Blocked Tool & DLP Calls (24h)"
              value={String(summary?.blocked_calls_24h ?? 0)}
              subtext="HTTP 401 / 403 unauthorized tool & egress blocks"
              icon={Lock}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Runaway Loops Throttled (24h)"
              value={String(summary?.loop_throttles_24h ?? 0)}
              subtext="HTTP 429 multi-ENI dSSM loop circuit-breakers"
              icon={Zap}
              loading={postureQuery.isLoading}
            />
          </div>

          <SectionCard
            title="3-Lane L2–L7 Action-Path Defense Architecture"
            description="Hardware-anchored inspection across inbound MCP/A2A protocols, tenant VRF micro-segmentation, and governed agent egress."
            action={
              <div className="flex items-center gap-2">
                <Button asChild variant="outline" size="sm" className="h-8 text-xs">
                  <Link to="/ai/agents">
                    <Bot className="h-3.5 w-3.5 mr-1.5" />
                    Agent Fleet
                  </Link>
                </Button>
                <Button
                  asChild
                  variant={isViewer ? "outline" : "default"}
                  size="sm"
                  className="h-8 text-xs"
                >
                  <Link to="/bnk">
                    <ShieldCheck className="h-3.5 w-3.5 mr-1.5" />
                    {isViewer ? "Inspect BNK Policies" : "BNK Policy Builder"}
                  </Link>
                </Button>
              </div>
            }
          >
            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <div className="rounded-lg border border-border bg-muted/20 p-4 space-y-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-2xs font-semibold uppercase tracking-wider text-primary">
                    Lane 1 · North-South Inbound
                  </span>
                  <Badge variant="outline" className="text-2xs font-mono">
                    L7 JSON-RPC + L4
                  </Badge>
                </div>
                <h4 className="text-sm font-semibold text-foreground">
                  Inbound MCP & A2A Zero-Trust
                </h4>
                <p className="text-xs text-muted-foreground leading-relaxed">
                  Enforces JWT / Virtual Key caller identity, per-method MCP{" "}
                  <code className="font-mono text-foreground">tools/call</code>{" "}
                  RBAC, <code className="font-mono text-foreground">MODEL_CONTEXT_PROTOCOL</code>{" "}
                  stateful session affinity, and inline{" "}
                  <code className="font-mono text-foreground">F5BigCneIrule</code>{" "}
                  payload validation before packets reach agent pods.
                </p>
              </div>

              <div className="rounded-lg border border-border bg-muted/20 p-4 space-y-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-2xs font-semibold uppercase tracking-wider text-sky-400">
                    Lane 2 · East-West Fabric
                  </span>
                  <Badge variant="outline" className="text-2xs font-mono">
                    L2–L4 VRF / VF
                  </Badge>
                </div>
                <h4 className="text-sm font-semibold text-foreground">
                  Multus & BlueField-3 VRF Tenant Isolation
                </h4>
                <p className="text-xs text-muted-foreground leading-relaxed">
                  Pins agent dataplanes onto dedicated Multus{" "}
                  <code className="font-mono text-foreground">net1/net2</code>{" "}
                  SR-IOV/DPDK interfaces or NVIDIA BlueField-3 DPF Zero-Trust
                  VRFs with hardware-offloaded{" "}
                  <code className="font-mono text-foreground">F5BigFwPolicy</code>{" "}
                  east-west blast-radius containment.
                </p>
              </div>

              <div className="rounded-lg border border-border bg-muted/20 p-4 space-y-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-2xs font-semibold uppercase tracking-wider text-emerald-400">
                    Lane 3 · Governed Egress
                  </span>
                  <Badge variant="outline" className="text-2xs font-mono">
                    SNAT + OAuth + DLP
                  </Badge>
                </div>
                <h4 className="text-sm font-semibold text-foreground">
                  Agent Egress SNAT, OAuth Brokering & DLP
                </h4>
                <p className="text-xs text-muted-foreground leading-relaxed">
                  Steers outbound agent tool and API calls through{" "}
                  <code className="font-mono text-foreground">EgressGateway</code>{" "}
                  deterministic SNAT pools, injects short-lived OAuth credentials
                  outside the pod boundary, and blocks PII/secret exfiltration
                  with <code className="font-mono text-foreground">HTTP 403</code>.
                </p>
              </div>
            </div>
          </SectionCard>

          <SectionCard
            title="Reference Case Study: AWS Bedrock AgentCore + F5 BNK"
            description="Production reference blueprint mapping multi-ENI F5 BNK TMM enforcement in front of AWS Bedrock AgentCore workloads."
            action={
              <Button
                variant="ghost"
                size="sm"
                className="h-8 text-xs"
                onClick={() => setCaseStudyExpanded((prev) => !prev)}
              >
                {caseStudyExpanded ? (
                  <>
                    Collapse Blueprint <ChevronUp className="h-3.5 w-3.5 ml-1" />
                  </>
                ) : (
                  <>
                    Expand Blueprint <ChevronDown className="h-3.5 w-3.5 ml-1" />
                  </>
                )}
              </Button>
            }
          >
            {caseStudyExpanded && (
              <div className="space-y-4">
                <div className="flex flex-wrap gap-2">
                  {(
                    [
                      [
                        "flow1",
                        "Flow 1 · VIP .150 Inbound MCP RBAC & Loop Guard",
                      ],
                      [
                        "flow2",
                        "Flow 2 · VIP .152 Egress SNAT, OAuth & Outbound DLP",
                      ],
                      ["flow3", "Flow 3 · Inbound A2A Federation Bridge"],
                    ] as const
                  ).map(([fkey, flabel]) => (
                    <button
                      key={fkey}
                      type="button"
                      onClick={() => setActiveCaseFlow(fkey)}
                      className={cn(
                        "px-3 py-1.5 rounded-md text-xs font-medium border transition-colors",
                        activeCaseFlow === fkey
                          ? "bg-primary/15 text-primary border-primary/40"
                          : "bg-muted/30 text-muted-foreground border-border hover:text-foreground",
                      )}
                    >
                      {flabel}
                    </button>
                  ))}
                </div>

                {activeCaseFlow === "flow1" && (
                  <div className="rounded-lg border border-border bg-muted/15 p-4 grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-primary">
                        VIP 10.x.x.150 · JSON-RPC Tool RBAC
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Method-Level 200 / 403 Gate
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Inspects <code className="font-mono">tools/call</code>{" "}
                        method names against caller JWT claims; permits
                        authorized read tools (<code className="font-mono">200</code>)
                        and blocks destructive/unscoped tools with{" "}
                        <code className="font-mono">403_TOOL_RBAC</code>.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-amber-400">
                        Multi-ENI dSSM · Shared State
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Runaway Agent Loop 429 Breaker
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Tracks recursive tool-call velocity per{" "}
                        <code className="font-mono">Mcp-Session-Id</code> across
                        all TMM pods via distributed session state (<code className="font-mono">dSSM</code>),
                        halting runaway agent loops with deterministic{" "}
                        <code className="font-mono">429</code>.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-destructive">
                        L4 Sub-Millisecond Cut-Off
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Active TCP RST Termination
                      </div>
                      <p className="text-xs text-muted-foreground">
                        On critical policy or runtime violation, TMM emits
                        immediate L4 <code className="font-mono">TCP RST</code>{" "}
                        on both client and upstream sockets so poisoned streams
                        cannot complete.
                      </p>
                    </div>
                  </div>
                )}

                {activeCaseFlow === "flow2" && (
                  <div className="rounded-lg border border-border bg-muted/15 p-4 grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-emerald-400">
                        VIP 10.x.x.152 · EgressGateway
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Deterministic Multi-ENI SNAT
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Routes Bedrock AgentCore tool egress through dedicated
                        TMM external ENIs with auditable per-tenant SNAT IP
                        allowlisting for downstream SaaS & enterprise APIs.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-sky-400">
                        Zero-Secret Pod Posture
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Inline OAuth Token Brokering
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Agent containers hold zero long-lived upstream API keys;
                        BNK exchanges workload identity for scoped OAuth tokens
                        at egress wire speed.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-destructive">
                        Outbound Payload Inspection
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        403 Egress DLP Enforcement
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Scans outbound JSON-RPC/HTTP bodies for credentials,
                        APPI personal data patterns, and unauthorized domains,
                        blocking leaks with <code className="font-mono">403_EGRESS_DLP</code>.
                      </p>
                    </div>
                  </div>
                )}

                {activeCaseFlow === "flow3" && (
                  <div className="rounded-lg border border-border bg-muted/15 p-4 grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-primary">
                        /.well-known/agent-card.json
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Verified A2A Card Publication
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Publishes governed A2A capability cards through BNK{" "}
                        <code className="font-mono">HTTPRoute</code> listeners
                        while hiding internal cluster pod IPs and unapproved skills.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-sky-400">
                        mTLS + SPIFFE / JWT Claims
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        Cross-Domain Agent Authentication
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Validates external orchestrator mTLS certificates and
                        federated JWT scopes before bridging A2A tasks into AWS
                        Bedrock AgentCore runtimes.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <div className="text-2xs font-mono text-emerald-400">
                        Unified Forensics
                      </div>
                      <div className="text-sm font-semibold text-foreground">
                        End-to-End Correlation IDs
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Stamps every inbound A2A delegation and downstream MCP
                        tool invocation with correlated request IDs into
                        ClickHouse & Loki security logs.
                      </p>
                    </div>
                  </div>
                )}
              </div>
            )}
          </SectionCard>

          <SectionCard
            title="Live Enforcement & Guardrail Feed"
            description="Real-time security decisions from ClickHouse, Loki, and NVIDIA DOCA Argus runtime containment (click any row to inspect redacted evidence)."
          >
            {decisions.length === 0 ? (
              <div className="rounded-lg border border-dashed border-border bg-muted/15 p-8 text-center space-y-2">
                <CheckCircle2 className="h-7 w-7 text-emerald-400 mx-auto" />
                <div className="text-sm font-medium text-foreground">
                  0 security blocks or guardrail violations in the last 24 hours
                </div>
                <p className="text-xs text-muted-foreground max-w-xl mx-auto">
                  All reachable clusters report nominal enforcement posture with
                  zero <code className="font-mono">401</code>,{" "}
                  <code className="font-mono">403</code>,{" "}
                  <code className="font-mono">429</code>, or DOCA Argus
                  quarantine events recorded.
                </p>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Timestamp</TableHead>
                      <TableHead>Cluster</TableHead>
                      <TableHead>Verdict</TableHead>
                      <TableHead>Layer</TableHead>
                      <TableHead>Caller Identity</TableHead>
                      <TableHead>Target</TableHead>
                      <TableHead>Session ID</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {decisions.slice(0, 20).map((ev) => (
                      <TableRow
                        key={ev.id}
                        onClick={() => setSelectedDecision(ev)}
                        className="cursor-pointer hover:bg-muted/40"
                      >
                        <TableCell className="text-xs font-mono text-muted-foreground whitespace-nowrap">
                          {formatTs(ev.timestamp)}
                        </TableCell>
                        <TableCell className="text-xs font-medium">
                          {ev.cluster_name}
                        </TableCell>
                        <TableCell>{verdictBadge(ev.verdict)}</TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {ev.layer}
                        </TableCell>
                        <TableCell className="text-xs font-mono">
                          {ev.caller_identity}
                        </TableCell>
                        <TableCell className="text-xs font-mono">
                          {ev.target}
                        </TableCell>
                        <TableCell className="text-xs font-mono text-muted-foreground">
                          {ev.session_id}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </SectionCard>
        </div>
      )}

      {/* =================================================================== */}
      {/* VIEW 2: /security/network — L2–L4 Network & Firewall                */}
      {/* =================================================================== */}
      {view === "network" && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <StatTile
              label="Hardware / Multus Isolated Clusters"
              value={String(summary?.isolated_clusters_count ?? 0)}
              subtext={`Of ${clusters.length} accessible cluster(s)`}
              icon={Layers}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Firewall & SecPolicy Rules"
              value={String(
                clusters.reduce((acc, c) => acc + c.fw_policies, 0),
              )}
              subtext="F5BigFwPolicy + Gateway SecPolicy CRDs"
              icon={ShieldCheck}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Segmented TMM VLANs"
              value={String(
                clusters.reduce((acc, c) => acc + c.vlans_count, 0),
              )}
              subtext="F5SPKVlan + BNK 2.4 Infra VLANs"
              icon={Network}
              loading={postureQuery.isLoading}
            />
            <StatTile
              label="Governed Egress & SNAT"
              value={String(
                clusters.reduce((acc, c) => acc + c.egress_snat_count, 0),
              )}
              subtext="EgressGateway + SNAT pool attachments"
              icon={ArrowRight}
              loading={postureQuery.isLoading}
            />
          </div>

          <SectionCard
            title="Cross-Cluster L2–L4 Network & Firewall Posture"
            description="Live inventory of Multus net1/net2 attachments, VLANs, F5BigFwPolicy rules, DDoS protection, and egress SNAT across clusters."
          >
            {clusters.length === 0 ? (
              <div className="rounded-lg border border-dashed border-border bg-muted/15 p-8 text-center text-xs text-muted-foreground">
                No accessible Kubernetes or bare-metal clusters registered yet.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Cluster</TableHead>
                      <TableHead>Reachability</TableHead>
                      <TableHead>Dataplane Mode</TableHead>
                      <TableHead>Multus (net1/net2)</TableHead>
                      <TableHead>VLANs</TableHead>
                      <TableHead>F5BigFwPolicy / iRules</TableHead>
                      <TableHead>DDoS</TableHead>
                      <TableHead>Egress SNAT</TableHead>
                      <TableHead className="text-right">Policy Action</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {clusters.map((c) => {
                      const dp = DATAPLANE_LABELS[c.dataplane_mode];
                      return (
                        <TableRow key={c.id}>
                          <TableCell>
                            <div className="font-medium text-sm text-foreground">
                              {c.name}
                            </div>
                            <div className="text-2xs text-muted-foreground uppercase">
                              {c.provider}
                            </div>
                          </TableCell>
                          <TableCell>
                            {c.reachable ? (
                              <Badge
                                variant="outline"
                                className="bg-emerald-500/10 text-emerald-400 border-emerald-500/30 text-2xs"
                              >
                                Reachable
                              </Badge>
                            ) : (
                              <Badge
                                variant="outline"
                                className="bg-amber-500/15 text-amber-400 border-amber-500/30 text-2xs"
                              >
                                Offline
                              </Badge>
                            )}
                          </TableCell>
                          <TableCell>
                            <Badge
                              variant="outline"
                              className={cn("text-2xs", dp.badgeClass)}
                            >
                              {dp.label}
                            </Badge>
                          </TableCell>
                          <TableCell className="text-xs font-mono">
                            {c.multus_nads > 0 ? (
                              <span title={c.multus_nad_names.join(", ")}>
                                {c.multus_nads} NAD
                                {c.multus_nads > 1 ? "s" : ""} (
                                {c.multus_nad_names.slice(0, 2).join(", ")})
                              </span>
                            ) : (
                              <span className="text-muted-foreground">0 NADs</span>
                            )}
                          </TableCell>
                          <TableCell className="text-xs font-mono">
                            {c.vlans_count}
                          </TableCell>
                          <TableCell className="text-xs font-mono">
                            {c.fw_policies} FW · {c.irules} iRule
                            {c.irules === 1 ? "" : "s"}
                          </TableCell>
                          <TableCell>
                            {c.ddos_enabled ? (
                              <Badge
                                variant="outline"
                                className="bg-emerald-500/10 text-emerald-400 border-emerald-500/30 text-2xs"
                              >
                                Enabled
                              </Badge>
                            ) : (
                              <span className="text-xs text-muted-foreground">
                                Not Configured
                              </span>
                            )}
                          </TableCell>
                          <TableCell className="text-xs font-mono">
                            {c.egress_snat_count}
                          </TableCell>
                          <TableCell className="text-right">
                            {!isViewer ? (
                              <Button
                                asChild
                                variant="outline"
                                size="sm"
                                className="h-7 text-xs"
                              >
                                <Link to={`/bnk?cluster=${c.id}`}>
                                  Configure in /bnk
                                  <ExternalLink className="h-3 w-3 ml-1.5" />
                                </Link>
                              </Button>
                            ) : (
                              <Link
                                to={`/bnk?cluster=${c.id}`}
                                className="text-xs text-muted-foreground hover:text-foreground inline-flex items-center gap-1"
                              >
                                Inspect
                                <ExternalLink className="h-3 w-3" />
                              </Link>
                            )}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </div>
            )}
          </SectionCard>
        </div>
      )}

      {/* =================================================================== */}
      {/* VIEW 3: /security/runtime — DPU & Runtime Containment (DOCA Argus)  */}
      {/* =================================================================== */}
      {view === "runtime" && (
        <div className="space-y-6">
          {actionBanner && (
            <div className="rounded-lg border border-primary/30 bg-primary/10 px-4 py-3 text-xs text-foreground flex items-center justify-between gap-4">
              <span>{actionBanner}</span>
              <button
                type="button"
                onClick={() => setActionBanner(null)}
                className="text-muted-foreground hover:text-foreground text-xs font-medium"
              >
                Dismiss
              </button>
            </div>
          )}

          <SectionCard
            title="4-Step Closed-Loop Runtime Containment Pipeline"
            description="Hardware-isolated NVIDIA DOCA Argus runtime detection on BlueField-3 ARM coupled with sub-second F5 BNK TMM network quarantine."
            action={
              !isViewer ? (
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    variant="destructive"
                    size="sm"
                    className="h-8 text-xs"
                    disabled={simulateMutation.isPending}
                    onClick={() => simulateMutation.mutate()}
                  >
                    <ShieldAlert className="h-3.5 w-3.5 mr-1.5" />
                    {simulateMutation.isPending
                      ? "Simulating Alert…"
                      : "Simulate DOCA Argus RCE Alert (Safe Dry-Run)"}
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-8 text-xs"
                    disabled={
                      resetMutation.isPending || activeQuarantines === 0
                    }
                    onClick={() => resetMutation.mutate()}
                  >
                    <RotateCcw className="h-3.5 w-3.5 mr-1.5" />
                    Restore Pool
                  </Button>
                </div>
              ) : (
                <Badge
                  variant="outline"
                  className="text-2xs text-muted-foreground"
                >
                  Viewer Read-Only · Simulation & Reset Restricted
                </Badge>
              )
            }
          >
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
              {[
                {
                  step: "Step 1 · Detect",
                  title: "DOCA Argus Out-of-Band Detect on BlueField-3 ARM",
                  detail:
                    "Introspects host kernel memory & syscalls from the isolated BlueField-3 ARM subsystem at 0 host CPU overhead — immune to host rootkit tampering.",
                  icon: Cpu,
                },
                {
                  step: "Step 2 · Correlate",
                  title: "Forge Signal Correlation",
                  detail:
                    "BNK Forge ingests the signed Argus telemetry event and resolves the compromised pod/node to its active Gateway VIP, HTTPRoute, and agent pool.",
                  icon: Layers,
                },
                {
                  step: "Step 3 · Quarantine",
                  title: "F5 BNK TMM Pool Quarantine",
                  detail:
                    "TMM immediately drains/isolates the compromised pod endpoint from the active MCP/agent backend pool and blocks outbound pod egress.",
                  icon: Lock,
                },
                {
                  step: "Step 4 · Sever",
                  title: "Active TCP RST Session Severing",
                  detail:
                    "Transmits immediate L4 TCP RST frames on in-flight MCP/HTTP sockets bound to the compromised pod while healthy peer pods serve 100% of traffic.",
                  icon: Zap,
                },
              ].map((item) => (
                <div
                  key={item.step}
                  className={cn(
                    "rounded-lg border p-4 space-y-2 transition-colors",
                    activeQuarantines > 0
                      ? "border-destructive/40 bg-destructive/5"
                      : "border-border bg-muted/20",
                  )}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-2xs font-mono font-semibold uppercase text-primary">
                      {item.step}
                    </span>
                    <item.icon className="h-4 w-4 text-muted-foreground" />
                  </div>
                  <h4 className="text-sm font-semibold text-foreground">
                    {item.title}
                  </h4>
                  <p className="text-xs text-muted-foreground leading-relaxed">
                    {item.detail}
                  </p>
                </div>
              ))}
            </div>

            {argusStatus && argusStatus.quarantined_workloads.length > 0 && (
              <div className="mt-5 rounded-lg border border-destructive/40 bg-destructive/10 p-4 space-y-3">
                <div className="flex items-center gap-2 text-sm font-semibold text-destructive">
                  <AlertTriangle className="h-4 w-4" />
                  Active Runtime Quarantine ({argusStatus.quarantined_workloads.length})
                </div>
                {argusStatus.quarantined_workloads.map((q) => (
                  <div
                    key={q.event_id}
                    className="rounded-md border border-border bg-card p-3 space-y-2"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                      <span className="font-mono font-semibold text-foreground">
                        {q.cluster_name} · {q.namespace}/{q.pod_name}
                      </span>
                      <div className="flex items-center gap-2">
                        {q.simulation && (
                          <Badge variant="outline" className="text-2xs">
                            Safe Dry-Run Simulation
                          </Badge>
                        )}
                        <Badge
                          variant="outline"
                          className="bg-destructive/15 text-destructive border-destructive/40 text-2xs font-mono"
                        >
                          Pool Isolated: {q.pool_name} ({q.active_sessions_reset}{" "}
                          TCP RST)
                        </Badge>
                      </div>
                    </div>
                    <div className="text-xs text-muted-foreground font-mono">
                      DPU: {q.dpu_id} ({q.node_name}) · Detection:{" "}
                      {q.detection_type} · Cmd: {q.process_cmd}
                    </div>
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-1">
                      {q.steps.map((st) => (
                        <div
                          key={st.key}
                          className="text-2xs rounded border border-border bg-muted/25 px-2.5 py-1.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-semibold text-foreground">
                              {st.title}
                            </span>
                            <Badge variant="outline" className="text-2xs uppercase">
                              {st.status}
                            </Badge>
                          </div>
                          <div className="text-muted-foreground mt-0.5">
                            {st.detail}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </SectionCard>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <SectionCard
              title="Cluster Dataplane & Trust-Domain Inventory"
              description="Honest hardware vs cloud software dataplane classification across registered clusters."
            >
              {clusters.length === 0 ? (
                <div className="text-xs text-muted-foreground py-4 text-center">
                  No accessible clusters registered.
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Cluster</TableHead>
                        <TableHead>Dataplane Mode</TableHead>
                        <TableHead>Trust-Domain Boundary</TableHead>
                        <TableHead>Status</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {clusters.map((c) => {
                        const dp = DATAPLANE_LABELS[c.dataplane_mode];
                        return (
                          <TableRow key={c.id}>
                            <TableCell className="text-xs font-medium">
                              {c.name}
                            </TableCell>
                            <TableCell>
                              <Badge
                                variant="outline"
                                className={cn("text-2xs", dp.badgeClass)}
                              >
                                {dp.label}
                              </Badge>
                            </TableCell>
                            <TableCell className="text-xs text-muted-foreground">
                              {dp.trustDomain}
                            </TableCell>
                            <TableCell>
                              <span
                                className={cn(
                                  "text-2xs font-medium",
                                  c.reachable
                                    ? "text-emerald-400"
                                    : "text-amber-400",
                                )}
                              >
                                {c.reachable ? "Reachable" : "Offline"}
                              </span>
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                </div>
              )}
            </SectionCard>

            <SectionCard
              title="DOCA Argus Webhook Integration Schema"
              description="Authenticated endpoint (POST /api/security/argus/events) for NVIDIA DOCA Argus fluent-bit / webhook forwarders."
              action={
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7 text-xs"
                  onClick={() => copyText(webhookCurlSnippet, "webhook")}
                >
                  {copiedWebhook ? (
                    <>
                      <Check className="h-3.5 w-3.5 mr-1 text-emerald-400" />
                      Copied
                    </>
                  ) : (
                    <>
                      <Copy className="h-3.5 w-3.5 mr-1" />
                      Copy Webhook cURL
                    </>
                  )}
                </Button>
              }
            >
              <pre className="rounded-lg border border-border bg-muted/30 p-3 text-2xs font-mono text-foreground overflow-x-auto leading-relaxed">
                {webhookCurlSnippet}
              </pre>
            </SectionCard>
          </div>
        </div>
      )}

      {/* =================================================================== */}
      {/* VIEW 4: /security/audit — Security Audit & Blocks                   */}
      {/* =================================================================== */}
      {view === "audit" && (
        <div className="space-y-6">
          <SectionCard
            title="SecOps / APPI / ISMAP Security Audit & Block Log"
            description="Immutable view of authentication rejections, MCP tool RBAC blocks, outbound DLP denials, loop throttles, and DPU runtime quarantines."
            action={
              <div className="flex items-center gap-2">
                <Badge variant="outline" className="text-2xs">
                  APPI Art. 23 · Redacted
                </Badge>
                <Badge variant="outline" className="text-2xs">
                  ISMAP Audit Ready
                </Badge>
              </div>
            }
          >
            <div className="flex flex-col md:flex-row md:items-center justify-between gap-3 mb-4">
              <div className="flex flex-wrap items-center gap-1.5">
                {(
                  [
                    ["all", "All Security Events"],
                    ["403", "Blocked 403"],
                    ["429", "Throttled 429"],
                    ["401", "Unauth 401"],
                    ["argus", "Argus Quarantine"],
                  ] as const
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setAuditFilter(key)}
                    className={cn(
                      "px-2.5 py-1 rounded-md text-xs font-medium border transition-colors",
                      auditFilter === key
                        ? "bg-primary/15 text-primary border-primary/40"
                        : "bg-muted/20 text-muted-foreground border-border hover:text-foreground",
                    )}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div className="relative w-full md:w-72">
                <Search className="h-3.5 w-3.5 text-muted-foreground absolute left-2.5 top-1/2 -translate-y-1/2" />
                <Input
                  value={auditSearch}
                  onChange={(e) => setAuditSearch(e.target.value)}
                  placeholder="Filter caller, target, cluster, session…"
                  className="h-8 pl-8 text-xs"
                />
              </div>
            </div>

            {filteredAuditEvents.length === 0 ? (
              <div className="rounded-lg border border-dashed border-border bg-muted/15 p-8 text-center space-y-1.5">
                <div className="text-sm font-medium text-foreground">
                  0 matching security events
                </div>
                <p className="text-xs text-muted-foreground">
                  No enforcement records match the active filter across
                  reachable Loki, ClickHouse, or DOCA Argus streams.
                </p>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Timestamp</TableHead>
                      <TableHead>Cluster</TableHead>
                      <TableHead>Verdict</TableHead>
                      <TableHead>HTTP</TableHead>
                      <TableHead>Control Layer</TableHead>
                      <TableHead>Caller Identity</TableHead>
                      <TableHead>Target</TableHead>
                      <TableHead>Session ID</TableHead>
                      <TableHead className="text-right">Forensics</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {filteredAuditEvents.map((ev) => (
                      <TableRow
                        key={ev.id}
                        onClick={() => setSelectedDecision(ev)}
                        className="cursor-pointer hover:bg-muted/40"
                      >
                        <TableCell className="text-xs font-mono text-muted-foreground whitespace-nowrap">
                          {formatTs(ev.timestamp)}
                        </TableCell>
                        <TableCell className="text-xs font-medium">
                          {ev.cluster_name}
                        </TableCell>
                        <TableCell>{verdictBadge(ev.verdict)}</TableCell>
                        <TableCell className="text-xs font-mono">
                          {ev.http_status}
                        </TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {ev.layer}
                        </TableCell>
                        <TableCell className="text-xs font-mono">
                          {ev.caller_identity}
                        </TableCell>
                        <TableCell className="text-xs font-mono">
                          {ev.target}
                        </TableCell>
                        <TableCell className="text-xs font-mono text-muted-foreground">
                          {ev.session_id}
                        </TableCell>
                        <TableCell className="text-right">
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-7 text-xs"
                            onClick={(e) => {
                              e.stopPropagation();
                              setSelectedDecision(ev);
                            }}
                          >
                            Inspect JSON
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </SectionCard>
        </div>
      )}

      {/* =================================================================== */}
      {/* Redacted JSON-RPC / Enforcement Forensics Drawer                    */}
      {/* =================================================================== */}
      <Sheet
        open={selectedDecision !== null}
        onOpenChange={(open) => {
          if (!open) setSelectedDecision(null);
        }}
      >
        <SheetContent className="w-full sm:max-w-xl overflow-y-auto">
          <SheetHeader>
            <SheetTitle className="flex items-center gap-2 text-base">
              <ShieldCheck className="h-4 w-4 text-primary" />
              Redacted Security Evidence
            </SheetTitle>
          </SheetHeader>
          {selectedDecision && (
            <div className="mt-5 space-y-4">
              <div className="flex flex-wrap items-center gap-2">
                {verdictBadge(selectedDecision.verdict)}
                <Badge variant="outline" className="font-mono text-2xs">
                  HTTP {selectedDecision.http_status}
                </Badge>
                <Badge variant="outline" className="text-2xs">
                  Secrets Scrubbed
                </Badge>
              </div>

              <div className="rounded-lg border border-border bg-muted/20 p-3 space-y-1.5 text-xs">
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Timestamp</span>
                  <span className="font-mono text-foreground">
                    {selectedDecision.timestamp}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Cluster</span>
                  <span className="font-medium text-foreground">
                    {selectedDecision.cluster_name}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Control Layer</span>
                  <span className="text-foreground">
                    {selectedDecision.layer}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Caller Identity</span>
                  <span className="font-mono text-foreground">
                    {selectedDecision.caller_identity}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Target</span>
                  <span className="font-mono text-foreground">
                    {selectedDecision.target}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-muted-foreground">Session ID</span>
                  <span className="font-mono text-foreground">
                    {selectedDecision.session_id}
                  </span>
                </div>
              </div>

              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    Redacted Payload & Forensics
                  </span>
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() =>
                      copyText(
                        JSON.stringify(selectedDecision.raw_payload, null, 2),
                        "evidence",
                      )
                    }
                  >
                    {copiedEvidence ? (
                      <>
                        <Check className="h-3.5 w-3.5 mr-1 text-emerald-400" />
                        Copied
                      </>
                    ) : (
                      <>
                        <Copy className="h-3.5 w-3.5 mr-1" />
                        Copy JSON
                      </>
                    )}
                  </Button>
                </div>
                <pre className="rounded-lg border border-border bg-muted/30 p-3 text-2xs font-mono text-foreground overflow-x-auto leading-relaxed">
                  {JSON.stringify(selectedDecision.raw_payload, null, 2)}
                </pre>
              </div>
            </div>
          )}
        </SheetContent>
      </Sheet>
    </PageShell>
  );
}
