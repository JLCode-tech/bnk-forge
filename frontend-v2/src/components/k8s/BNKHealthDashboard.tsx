/**
 * BNK Health Dashboard
 *
 * Shows at-a-glance health status for all F5 BNK components:
 *   - Platform:    FLO, Controller, CRD Installer, Analyzer
 *   - Data Plane:  TMM pods, container readiness, CNEInstance features
 *   - Networking:  Gateways, VLANs, Listeners, Routes
 *   - Security:    Firewall policies, iRules, Security/Network policies
 *   - AI:          Analyzers, Intelligent LB status
 *
 * UX-009: Each component now has expandable detail cards with:
 *   - WHY explanations (what happens if this is broken)
 *   - WHAT'S WRONG (pod-level issues)
 *   - Action buttons: View Logs, Restart Pod, Describe
 *
 * Polls every 30 seconds. Color-coded severity (green/amber/red).
 * Warning/Critical cards auto-expand. Sorted by severity.
 */

import { useState, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { cn } from "@/lib/utils";
import { useBnkRefresh, useF5BNKHealth } from "@/hooks/useK8s";
import { useClusterDriftStatus } from "@/hooks/useDrift";
import { LicenseStatusCard } from "@/components/k8s/LicenseStatusCard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { HealthDetailCard } from "@/components/health/HealthDetailCard";
import { PodLogsViewer } from "@/components/k8s/PodLogsViewer";
import { ResourceDescribeViewer } from "@/components/k8s/ResourceDescribeViewer";
import type { K8sResource } from "@/types/kubernetes";
import {
  RefreshCw,
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Loader2,
  GitCompareArrows,
  Wifi,
  Link2,
  ChevronDown,
  ChevronRight,
  Zap,
} from "lucide-react";
import type {
  HealthSeverity,
  HealthPodDetail,
  HealthRemediationAction,
  ClusterDriftStatus,
  HealthConnectivityStatus,
  HealthIntegrationStatus,
} from "@/types";
import {
  SEVERITY_CONFIG,
  getSeverityConfig,
  compareSeverity,
} from "@/lib/health-severity";
import { ErrorState } from "@/components/ui/error-state";
import { parseApiError } from "@/lib/error-handler";

interface BNKHealthDashboardProps {
  clusterId: number;
  namespace?: string;
}

// ---- Severity helpers (use shared config from PLAT-REL-001) ----

// Alias for local usage — same shape, backed by shared SEVERITY_CONFIG.
const severityConfig = SEVERITY_CONFIG;

function SeverityDot({ severity }: { severity: HealthSeverity }) {
  const cfg = getSeverityConfig(severity);
  return (
    <span className={cn("inline-block h-2.5 w-2.5 rounded-full", cfg.dot)} />
  );
}

// ---- Stat row ----

function StatRow({
  label,
  value,
  total,
  suffix,
  severity,
}: {
  label: string;
  value: number | string;
  total?: number | string;
  suffix?: string;
  severity?: HealthSeverity;
}) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-sm text-muted-foreground">{label}</span>
      <div className="flex items-center gap-2">
        {severity && <SeverityDot severity={severity} />}
        <span className="text-sm font-medium tabular-nums">
          {value}
          {total !== undefined ? `/${total}` : ""}
          {suffix ? ` ${suffix}` : ""}
        </span>
      </div>
    </div>
  );
}

// ---- Feature toggle badge ----

function FeatureBadge({ label, enabled }: { label: string; enabled: boolean }) {
  return (
    <Badge variant={enabled ? "success" : "muted"} className="text-xs gap-1">
      {enabled ? (
        <CheckCircle2 className="h-3 w-3" />
      ) : (
        <XCircle className="h-3 w-3" />
      )}
      {label}
    </Badge>
  );
}

// ---- Connectivity / integration badges ----

function ConnectivityBadge({
  connectivity,
}: {
  connectivity: HealthConnectivityStatus;
}) {
  const statusConfig: Record<
    string,
    {
      variant: "success" | "warning" | "destructive" | "muted";
      icon: typeof Wifi;
      label: string;
    }
  > = {
    connected: { variant: "success", icon: CheckCircle2, label: "Connected" },
    reachable: { variant: "warning", icon: Wifi, label: "Reachable" },
    partial: { variant: "warning", icon: AlertTriangle, label: "Partial" },
    unreachable: {
      variant: "destructive",
      icon: XCircle,
      label: "Unreachable",
    },
    unknown: { variant: "muted", icon: Wifi, label: "Unknown" },
  };
  const cfg = statusConfig[connectivity.status] || statusConfig.unknown;
  const Icon = cfg.icon;
  return (
    <Badge
      variant={cfg.variant}
      className="text-xs gap-1 font-normal"
      title={connectivity.message}
    >
      <Icon className="h-3 w-3" />
      {cfg.label}
    </Badge>
  );
}

function IntegrationBadge({
  integration,
}: {
  integration: HealthIntegrationStatus;
}) {
  const severityConfigMap: Record<
    string,
    {
      variant: "success" | "warning" | "destructive" | "muted";
      icon: typeof Link2;
      label: string;
    }
  > = {
    healthy: {
      variant: "success",
      icon: CheckCircle2,
      label: "Operator Connected",
    },
    warning: {
      variant: "warning",
      icon: AlertTriangle,
      label: "Operator Disconnected",
    },
    critical: {
      variant: "destructive",
      icon: XCircle,
      label: "Integration Failed",
    },
    unknown: { variant: "muted", icon: Link2, label: "Integration Unknown" },
  };
  const cfg =
    severityConfigMap[integration.status] || severityConfigMap.unknown;
  const Icon = cfg.icon;
  const label =
    integration.operatorMode === "kubeconfig" ? "Kubeconfig" : cfg.label;
  return (
    <Badge
      variant={cfg.variant}
      className="text-xs gap-1 font-normal"
      title={integration.message}
    >
      <Icon className="h-3 w-3" />
      {label}
    </Badge>
  );
}

// ---- Component card data builder ----

interface ComponentCardData {
  name: string;
  severity: HealthSeverity;
  summary: string;
  explanation: string;
  podDetails: HealthPodDetail[];
  remediationActions: HealthRemediationAction[];
  namespaces: string[];
  zones: string[];
  nodes: string[];
  children?: React.ReactNode;
}

// ---- Main component ----

export function BNKHealthDashboard({
  clusterId,
  namespace,
}: BNKHealthDashboardProps) {
  const navigate = useNavigate();
  const {
    data: health,
    isLoading,
    isError,
    error,
    refetch,
    isFetching,
    dataUpdatedAt,
  } = useF5BNKHealth(clusterId, namespace ? { namespace } : undefined, {
    pollingEnabled: true,
  });
  const { data: driftStatus } = useClusterDriftStatus(clusterId);
  const refresh = useBnkRefresh(clusterId);

  // Collapsible Recommendations state (default collapsed)
  const [recsExpanded, setRecsExpanded] = useState(false);

  // Dialog state for View Logs
  const [logsDialogOpen, setLogsDialogOpen] = useState(false);
  const [logsPod, setLogsPod] = useState<{
    name: string;
    namespace: string;
  } | null>(null);

  // Dialog state for Describe
  const [describeDialogOpen, setDescribeDialogOpen] = useState(false);
  const [describePod, setDescribePod] = useState<{
    name: string;
    namespace: string;
  } | null>(null);

  const handleViewLogs = useCallback((podName: string, ns: string) => {
    setLogsPod({ name: podName, namespace: ns });
    setLogsDialogOpen(true);
  }, []);

  const handleDescribe = useCallback((podName: string, ns: string) => {
    setDescribePod({ name: podName, namespace: ns });
    setDescribeDialogOpen(true);
  }, []);

  // Build component card data from health response
  const componentCards: ComponentCardData[] = useMemo(() => {
    if (!health) return [];

    const cards: ComponentCardData[] = [];

    // Platform components — each gets its own card
    const platformComponents: Array<{
      key: "flo" | "controller" | "crdInstaller" | "analyzer";
      name: string;
      summaryFn: (comp: Record<string, unknown>) => string;
      show: boolean;
    }> = [
      {
        key: "flo",
        name: "FLO Operator",
        summaryFn: (c) => `${c.running ?? 0}/${c.total ?? 0} running`,
        // Only show FLO for a confirmed FLO deploy-flow install. Direct-helm
        // installs genuinely have no FLO/lifecycle-operator pod, and an
        // 'unknown' shape (e.g. transient cluster-connectivity issue) should
        // not flash a misleading permanent 0/0 "unknown" card either.
        show: health.installShape === "flo",
      },
      {
        key: "controller",
        name: "CNE Controller",
        summaryFn: (c) => `${c.running ?? 0}/${c.total ?? 0} running`,
        show: true,
      },
      {
        key: "crdInstaller",
        name: "CRD Installer",
        summaryFn: (c) => `${c.completed ?? 0}/${c.total ?? 0} done`,
        // One-shot Job; pods are garbage-collected after the CRDs are
        // installed. Steady-state on a working cluster is 0/0 — hide the card
        // then to avoid signalling "Unknown" when there's nothing to inspect.
        // However, if the Job failed (pods GC'd, severity=critical), show the
        // card so operators can see the failure.
        show:
          (health.platform?.crdInstaller?.total ?? 0) > 0 ||
          health.platform?.crdInstaller?.severity === "critical",
      },
      {
        key: "analyzer",
        name: "F5 Analyzer",
        summaryFn: (c) => `${c.running ?? 0}/${c.total ?? 0} running`,
        show: (health.platform?.analyzer?.total ?? 0) > 0,
      },
    ];

    for (const pc of platformComponents) {
      if (!pc.show) continue;
      const comp = health.platform?.[pc.key];
      if (!comp) continue;
      cards.push({
        name: pc.name,
        severity: (comp.severity as HealthSeverity) || "unknown",
        summary: pc.summaryFn(comp as unknown as Record<string, unknown>),
        explanation: (comp.explanation as string) || "",
        podDetails: (comp.podDetails as HealthPodDetail[]) || [],
        remediationActions:
          (comp.remediationActions as HealthRemediationAction[]) || [],
        namespaces: (comp.namespaces as string[]) || [],
        zones: (comp.zones as string[]) || [],
        nodes: (comp.nodes as string[]) || [],
      });
    }

    // TMM / Data Plane
    const tmm = health.dataPlane?.tmm;
    if (tmm) {
      const cneInstance = health.dataPlane?.cneInstance;
      const hasCne = cneInstance && "name" in cneInstance && cneInstance.name;
      cards.push({
        name: "TMM (Data Plane)",
        severity: (tmm.severity as HealthSeverity) || "unknown",
        summary: `${tmm.running ?? 0}/${tmm.pods ?? 0} pods running · ${tmm.containersReady ?? 0}/${tmm.containersTotal ?? 0} containers · ${tmm.totalRestarts ?? 0} restarts`,
        explanation: (tmm.explanation as string) || "",
        podDetails: (tmm.podDetails as HealthPodDetail[]) || [],
        remediationActions:
          (tmm.remediationActions as HealthRemediationAction[]) || [],
        namespaces: (tmm.namespaces as string[]) || [],
        zones: (tmm.zones as string[]) || [],
        nodes: (tmm.nodes as string[]) || [],
        children: hasCne ? (
          <div className="pt-2 border-t border-border">
            <p className="text-xs mb-2 text-muted-foreground">
              CNEInstance: {cneInstance.name as string}
            </p>
            <div className="flex flex-wrap gap-1.5">
              <FeatureBadge
                label="Firewall"
                enabled={!!cneInstance.firewallACL}
              />
              <FeatureBadge
                label="IntelligentLB"
                enabled={!!cneInstance.intelligentLB}
              />
              <FeatureBadge
                label="PseudoCNI"
                enabled={!!cneInstance.pseudoCNI}
              />
              <FeatureBadge
                label="Metrics"
                enabled={!!cneInstance.metricSubsystem}
              />
              <FeatureBadge
                label="Logging"
                enabled={!!cneInstance.loggingSubsystem}
              />
            </div>
          </div>
        ) : undefined,
      });
    }

    // Networking — Gateways
    const gateways = health.networking?.gateways;
    if (gateways && (gateways.total ?? 0) > 0) {
      const addresses = (gateways.addresses as string[]) || [];
      cards.push({
        name: "Gateways",
        severity: (gateways.severity as HealthSeverity) || "unknown",
        summary: `${gateways.programmed ?? 0}/${gateways.total ?? 0} programmed${addresses.length ? ` · VIPs: ${addresses.join(", ")}` : ""}`,
        explanation: (gateways.explanation as string) || "",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children: (
          <>
            <StatRow
              label="Listeners"
              value={health.networking?.listeners ?? 0}
            />
            <StatRow
              label="HTTP Routes"
              value={health.networking?.httpRoutes ?? 0}
            />
          </>
        ),
      });
    }

    // Networking — VLANs
    const vlans = health.networking?.vlans;
    if (vlans && (vlans.total ?? 0) > 0) {
      cards.push({
        name: "VLANs",
        severity: (vlans.severity as HealthSeverity) || "unknown",
        summary: `${vlans.programmed ?? 0}/${vlans.total ?? 0} programmed`,
        explanation: (vlans.explanation as string) || "",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children: (
          <>
            {(
              vlans.details as Array<{
                name: string;
                interfaces: string[];
                selfIPs: string[];
              }>
            )?.map((vlan) => (
              <div
                key={vlan.name}
                className="flex items-center justify-between text-xs text-muted-foreground"
              >
                <span>
                  {vlan.name} ({vlan.interfaces?.join(", ")})
                </span>
                <span className="font-mono">{vlan.selfIPs?.join(", ")}</span>
              </div>
            ))}
          </>
        ),
      });
    }

    // Networking — BNK 2.4 Infra (networks, VRFs, VXLAN, static routes, IPAM pools)
    const infra = health.networking?.infra;
    if (infra && infra.total > 0) {
      cards.push({
        name: "Infra",
        severity: infra.severity || "unknown",
        summary: `${infra.programmed}/${infra.total} programmed`,
        explanation: infra.explanation || "",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children: (
          <>
            {infra.details.map((item) => {
              const ext = item as unknown as {
                name: string;
                programmed: boolean;
                networks: number;
                ipams: number;
                vrfs?: number;
                vxlan?: number;
                staticRoutes?: number;
                networkAttachments?: number;
              };
              const extras = [
                ext.vrfs ? `${ext.vrfs} VRFs` : null,
                ext.vxlan ? `${ext.vxlan} VXLAN` : null,
                ext.staticRoutes ? `${ext.staticRoutes} routes` : null,
                ext.networkAttachments ? `${ext.networkAttachments} NADs` : null,
              ]
                .filter(Boolean)
                .join(" · ");
              return (
                <div
                  key={item.name}
                  className="space-y-0.5 text-xs text-muted-foreground"
                >
                  <div className="flex items-center justify-between">
                    <span>
                      {item.name}
                      {item.programmed ? "" : " (not programmed)"}
                    </span>
                    <span className="font-mono">
                      {item.networks} networks · {item.ipams} IPAM pools
                    </span>
                  </div>
                  {extras && (
                    <div className="font-mono text-2xs text-muted-foreground/80">
                      {extras}
                    </div>
                  )}
                </div>
              );
            })}
          </>
        ),
      });
    }

    // Networking — BNK 2.4 GatewaySettings & EgressGateways
    const extHealth = health as unknown as {
      networking?: {
        gatewaySettings?: number;
        gatewaySettingsHealth?: {
          total?: number;
          programmed?: number;
          severity?: HealthSeverity;
          explanation?: string;
        };
        egressGateways?: number;
        egressGatewaysHealth?: {
          total?: number;
          programmed?: number;
          severity?: HealthSeverity;
        };
      };
      networkingDetails?: {
        gatewaySettings?: Array<{
          name: string;
          sourceNATPools?: number;
          egressConfigs?: number;
          programmed?: boolean;
        }>;
      };
    };
    const gwSettingsTotal =
      extHealth.networking?.gatewaySettingsHealth?.total ??
      extHealth.networking?.gatewaySettings ??
      0;
    const egressGwTotal =
      extHealth.networking?.egressGatewaysHealth?.total ??
      extHealth.networking?.egressGateways ??
      0;
    if (gwSettingsTotal > 0 || egressGwTotal > 0) {
      const gwProg =
        extHealth.networking?.gatewaySettingsHealth?.programmed ??
        gwSettingsTotal;
      const gwSev =
        extHealth.networking?.gatewaySettingsHealth?.severity ?? "healthy";
      const gwDetails = extHealth.networkingDetails?.gatewaySettings ?? [];
      cards.push({
        name: "GatewaySettings & Egress",
        severity: gwSev,
        summary: `${gwProg}/${gwSettingsTotal} GatewaySettings · ${egressGwTotal} EgressGateways`,
        explanation:
          extHealth.networking?.gatewaySettingsHealth?.explanation ||
          "BNK 2.4 GatewaySettings and EgressGateway resources manage listener infrastructure, SNAT pools, and outbound steering.",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children: (
          <>
            <StatRow label="GatewaySettings" value={gwProg} total={gwSettingsTotal} />
            <StatRow label="EgressGateways" value={egressGwTotal} />
            {gwDetails.map((gs) => (
              <div
                key={gs.name}
                className="flex items-center justify-between text-xs text-muted-foreground"
              >
                <span className="font-mono">{gs.name}</span>
                <span className="font-mono">
                  {gs.sourceNATPools ?? 0} SNAT · {gs.egressConfigs ?? 0} egress
                </span>
              </div>
            ))}
          </>
        ),
      });
    }

    // Security — iRules (if any have issues)
    const irules = health.security?.irules;
    if (irules && (irules.total ?? 0) > 0) {
      const errorIrules =
        (
          irules.details as Array<{ name: string; error: string | null }>
        )?.filter((ir) => ir.error) || [];
      cards.push({
        name: "iRules",
        severity: (irules.severity as HealthSeverity) || "unknown",
        summary: `${irules.accepted ?? 0}/${irules.total ?? 0} accepted`,
        explanation: (irules.explanation as string) || "",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children:
          errorIrules.length > 0 ? (
            <>
              {errorIrules.map((ir) => (
                <div key={ir.name} className="flex items-start gap-2">
                  <AlertTriangle className="h-3.5 w-3.5 text-warning mt-0.5 shrink-0" />
                  <div>
                    <span className="text-xs font-medium text-warning">
                      {ir.name}
                    </span>
                    <p className="text-xs text-muted-foreground line-clamp-2">
                      {ir.error}
                    </p>
                  </div>
                </div>
              ))}
            </>
          ) : undefined,
      });
    }

    // Security — counts summary card (always show if any policies exist)
    const secPolicyCount =
      (health.security?.firewallPolicies ?? 0) +
      (health.security?.securityPolicies ?? 0) +
      (health.security?.networkPolicies ?? 0);
    if (secPolicyCount > 0) {
      cards.push({
        name: "Security Policies",
        severity: (health.security?.severity as HealthSeverity) || "unknown",
        summary: `${secPolicyCount} policies · ${health.security?.addressLists ?? 0} address lists · ${health.security?.portLists ?? 0} port lists`,
        explanation:
          "Security policies protect your network functions with firewall rules, network segmentation, and access control.",
        podDetails: [],
        remediationActions: [],
        namespaces: [],
        zones: [],
        nodes: [],
        children: (
          <>
            <StatRow
              label="Firewall Policies"
              value={health.security?.firewallPolicies ?? 0}
            />
            <StatRow
              label="Security Policies"
              value={health.security?.securityPolicies ?? 0}
            />
            <StatRow
              label="Network Policies"
              value={health.security?.networkPolicies ?? 0}
            />
          </>
        ),
      });
    }

    // Sort: worst severity first (unhealthy/critical → degraded/warning → unknown → healthy)
    cards.sort((a, b) => compareSeverity(a.severity, b.severity));

    return cards;
  }, [health]);

  if (isLoading && !health) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 className="h-8 w-8 animate-spin text-primary" />
        <span className="ml-3 text-sm text-muted-foreground">
          Loading BNK health data...
        </span>
      </div>
    );
  }

  if (isError) {
    const parsedHealthError = parseApiError(error);
    const healthErrorRoute = parsedHealthError.action?.route;
    return (
      <ErrorState
        error={error}
        onRetry={() => refetch()}
        size="sm"
        {...(healthErrorRoute
          ? {
              secondaryAction: {
                label: parsedHealthError.action!.label,
                onClick: () => navigate(healthErrorRoute),
              },
            }
          : {})}
      />
    );
  }

  if (!health) return null;

  const lastUpdated = dataUpdatedAt
    ? new Date(dataUpdatedAt).toLocaleTimeString()
    : "never";

  const overallConfig =
    severityConfig[health.overall as HealthSeverity] || severityConfig.unknown;
  const OverallIcon = overallConfig.icon;

  return (
    <div className="space-y-6">
      {/* Overall Status Banner */}
      <div
        className={cn(
          "rounded-lg border p-4 flex items-center justify-between",
          overallConfig.bg,
          overallConfig.border,
        )}
      >
        <div className="flex items-center gap-3">
          <OverallIcon className={cn("h-6 w-6", overallConfig.color)} />
          <div>
            <h2 className="font-semibold text-lg flex items-center gap-2">
              BNK Platform {overallConfig.label}
              {health.installMethod && (
                <Badge variant="outline" className="text-xs font-normal">
                  {health.installMethod}
                </Badge>
              )}
              {health.connectivity && (
                <ConnectivityBadge connectivity={health.connectivity} />
              )}
              {health.integration && (
                <IntegrationBadge integration={health.integration} />
              )}
            </h2>
            <p className="text-sm text-muted-foreground">
              {health.counts?.tmm_containers || "0/0"} TMM containers
              {" · "}
              {health.counts?.gateways || 0} gateway
              {health.counts?.gateways !== 1 ? "s" : ""}
              {" · "}
              {health.counts?.httpRoutes || 0} routes
              {" · "}
              {health.counts?.vlans || 0} VLANs
            </p>
          </div>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-xs text-muted-foreground">
            Updated {lastUpdated}
          </span>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => refresh()}
            disabled={isFetching}
          >
            <RefreshCw
              className={cn("h-3.5 w-3.5", isFetching && "animate-spin")}
            />
          </Button>
        </div>
      </div>

      {/* CNEManifest BOM Summary & Wave 3A Quirk Diagnostics */}
      {(() => {
        const ext = health as unknown as {
          cneManifest?: {
            name?: string;
            version?: string;
            chartsCount?: number;
            imagesCount?: number;
            keyVersions?: Record<string, string>;
          } | null;
          diagnostics?: Array<{
            code: string;
            severity: string;
            component?: string;
            message: string;
          }>;
        };
        const manifest = ext.cneManifest;
        const diagnostics = ext.diagnostics ?? [];
        return (
          <>
            {manifest && (manifest.name || manifest.version) && (
              <div className="rounded-lg border border-border bg-card p-3.5 flex flex-wrap items-center justify-between gap-3">
                <div className="space-y-0.5">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    <span>CNEManifest Release BOM</span>
                    {manifest.name && (
                      <code className="text-xs font-mono text-muted-foreground">
                        {manifest.name}
                      </code>
                    )}
                    {manifest.version && (
                      <Badge variant="outline" className="text-2xs font-mono">
                        v{manifest.version.replace(/^v/, "")}
                      </Badge>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {manifest.chartsCount ?? 0} Helm charts ·{" "}
                    {manifest.imagesCount ?? 0} container images verified in BOM
                  </p>
                </div>
                {manifest.keyVersions &&
                  Object.keys(manifest.keyVersions).length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {Object.entries(manifest.keyVersions)
                        .slice(0, 5)
                        .map(([k, v]) => (
                          <Badge
                            key={k}
                            variant="outline"
                            className="text-2xs font-mono"
                          >
                            {k}: {v}
                          </Badge>
                        ))}
                    </div>
                  )}
              </div>
            )}

            {diagnostics.length > 0 && (
              <div className="rounded-lg border border-warning/40 bg-warning/10 p-3.5 space-y-2">
                <div className="flex items-center gap-2 text-sm font-semibold text-warning">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>BNK 2.4 Data-Plane Configuration Diagnostics</span>
                </div>
                <div className="space-y-1.5">
                  {diagnostics.map((diag, idx) => (
                    <div
                      key={`${diag.code}-${idx}`}
                      className="flex flex-wrap items-start justify-between gap-2 text-xs"
                    >
                      <div className="space-x-2">
                        <Badge variant="outline" className="text-2xs font-mono">
                          {diag.code}
                        </Badge>
                        <span className="text-foreground/90">
                          {diag.message}
                        </span>
                      </div>
                      {diag.component && (
                        <code className="text-2xs font-mono text-muted-foreground">
                          {diag.component}
                        </code>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </>
        );
      })()}

      {/* License Status Card — K8S-UX-010 */}
      <LicenseStatusCard clusterId={clusterId} />

      {/* Drift Status Banner */}
      {driftStatus && driftStatus.total_modules > 0 && (
        <DriftStatusBanner driftStatus={driftStatus} />
      )}

      {/* Collapsible Recommendations (default collapsed) */}
      {(() => {
        const degradedCards = componentCards.filter(
          (c) => c.severity === "critical" || c.severity === "warning",
        );
        const recs = [
          ...degradedCards.map((c) => ({
            id: `comp-${c.name}`,
            title: `Investigate ${c.name} (${c.summary})`,
            severity: c.severity,
            description: c.explanation,
          })),
          ...(driftStatus && driftStatus.modules_with_drift > 0
            ? [
                {
                  id: "drift-rec",
                  title: "Reconcile Configuration Drift",
                  severity: "warning" as HealthSeverity,
                  description: `${driftStatus.modules_with_drift} of ${driftStatus.total_modules} module(s) have drifted from desired state.`,
                },
              ]
            : []),
          ...((health.counts?.gateways ?? 0) === 0
            ? [
                {
                  id: "gateway-rec",
                  title: "Configure a Gateway Listener",
                  severity: "unknown" as HealthSeverity,
                  description:
                    "No Gateway API resources detected. Create a Gateway and L4/HTTP Routes to begin processing traffic through TMM.",
                },
              ]
            : []),
        ];
        if (recs.length === 0) return null;
        return (
          <div className="rounded-lg border p-4 bg-card border-border">
            <button
              type="button"
              onClick={() => setRecsExpanded((prev) => !prev)}
              aria-expanded={recsExpanded}
              className="w-full flex items-center justify-between text-left"
            >
              <h3 className="font-semibold text-sm flex items-center gap-2">
                {recsExpanded ? (
                  <ChevronDown className="h-4 w-4 text-muted-foreground" />
                ) : (
                  <ChevronRight className="h-4 w-4 text-muted-foreground" />
                )}
                <Zap className="h-4 w-4 text-primary" />
                <span>Recommendations</span>
                <Badge variant="outline" className="text-2xs ml-1">
                  {recs.length}
                </Badge>
              </h3>
              <span className="text-xs text-muted-foreground">
                {recsExpanded ? "Click to collapse" : "Click to expand"}
              </span>
            </button>
            {recsExpanded && (
              <div className="space-y-3 mt-4">
                {recs.map((rec) => (
                  <div
                    key={rec.id}
                    className="flex items-start justify-between gap-3 p-3 rounded-lg border border-border bg-muted/50"
                  >
                    <div>
                      <div className="flex items-center gap-2 mb-1">
                        <span className="text-sm font-medium">{rec.title}</span>
                        <Badge variant="outline" className="text-2xs">
                          {rec.severity}
                        </Badge>
                      </div>
                      <p className="text-xs text-muted-foreground">
                        {rec.description}
                      </p>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      })()}

      {/* Health Detail Cards Grid — sorted by severity */}
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        {componentCards.map((card) => (
          <HealthDetailCard
            key={card.name}
            name={card.name}
            severity={card.severity}
            summary={card.summary}
            explanation={card.explanation}
            podDetails={card.podDetails}
            remediationActions={card.remediationActions}
            namespaces={card.namespaces}
            zones={card.zones}
            nodes={card.nodes}
            clusterId={clusterId}
            onViewLogs={handleViewLogs}
            onDescribe={handleDescribe}
          >
            {card.children}
          </HealthDetailCard>
        ))}
      </div>

      {/* Pod Logs Viewer Dialog */}
      <PodLogsViewer
        open={logsDialogOpen}
        onOpenChange={setLogsDialogOpen}
        pod={
          logsPod
            ? ({
                metadata: { name: logsPod.name, namespace: logsPod.namespace },
              } as never)
            : null
        }
        clusterId={clusterId}
        namespace={logsPod?.namespace || ""}
      />

      {/* Resource Describe Viewer Dialog */}
      <ResourceDescribeViewer
        open={describeDialogOpen}
        onOpenChange={setDescribeDialogOpen}
        resource={
          describePod
            ? ({
                name: describePod.name,
                kind: "Pod",
                apiVersion: "v1",
                metadata: {
                  name: describePod.name,
                  namespace: describePod.namespace,
                },
              } as K8sResource)
            : null
        }
        clusterId={clusterId}
        namespace={describePod?.namespace}
      />
    </div>
  );
}

// ---- Drift Status Banner ----

function DriftStatusBanner({
  driftStatus,
}: {
  driftStatus: ClusterDriftStatus;
}) {
  const hasDrift = driftStatus.modules_with_drift > 0;
  const allUnchecked = driftStatus.overall_status === "unchecked";

  const bannerConfig = hasDrift
    ? {
        bg: "bg-warning/10",
        border: "border-warning/30",
        icon: AlertTriangle,
        color: "text-warning",
        badgeVariant: "warning" as const,
        label: "Drift Detected",
      }
    : allUnchecked
      ? {
          bg: "bg-muted",
          border: "border-border",
          icon: GitCompareArrows,
          color: "text-muted-foreground",
          badgeVariant: "muted" as const,
          label: "Not Checked",
        }
      : {
          bg: "bg-success/10",
          border: "border-success/30",
          icon: CheckCircle2,
          color: "text-success",
          badgeVariant: "success" as const,
          label: "No Drift",
        };

  const Icon = bannerConfig.icon;

  return (
    <div
      className={cn(
        "rounded-lg border p-4",
        bannerConfig.bg,
        bannerConfig.border,
      )}
    >
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Icon className={cn("h-5 w-5", bannerConfig.color)} />
          <div>
            <h3 className="font-semibold text-sm flex items-center gap-2">
              Configuration Drift
              <Badge variant={bannerConfig.badgeVariant} className="text-xs">
                {bannerConfig.label}
              </Badge>
            </h3>
            <p className="text-xs mt-0.5 text-muted-foreground">
              {hasDrift
                ? `${driftStatus.modules_with_drift} of ${driftStatus.total_modules} module(s) drifted from desired state`
                : allUnchecked
                  ? `${driftStatus.total_modules} module(s) — enable drift detection in project settings`
                  : `${driftStatus.modules_ok} of ${driftStatus.total_modules} module(s) match desired state`}
              {driftStatus.modules_unchecked > 0 && !allUnchecked && (
                <> · {driftStatus.modules_unchecked} unchecked</>
              )}
            </p>
          </div>
        </div>
        {!driftStatus.drift_enabled && (
          <Badge variant="outline" className="text-xs">
            Scheduled checks disabled
          </Badge>
        )}
      </div>

      {/* Show drifted modules */}
      {hasDrift &&
        driftStatus.module_statuses
          .filter((m) => m.status === "drift")
          .map((m) => (
            <div
              key={m.module_id}
              className="flex items-center justify-between mt-2 pl-8 text-xs text-muted-foreground"
            >
              <div className="flex items-center gap-2">
                <AlertTriangle className="h-3 w-3 text-warning" />
                <span className="font-medium">{m.module_name}</span>
                <Badge variant="outline" className="text-2xs px-1.5 py-0">
                  {m.engine_type === "kubernetes"
                    ? "K8s"
                    : m.engine_type === "container"
                      ? "Container"
                      : "OpenTofu"}
                </Badge>
              </div>
              <span className="text-muted-foreground truncate max-w-[300px]">
                {m.drift_summary}
              </span>
            </div>
          ))}
    </div>
  );
}
