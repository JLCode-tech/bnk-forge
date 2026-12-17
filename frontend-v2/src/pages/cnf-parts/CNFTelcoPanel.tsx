/**
 * CNF Telco Network Functions Panel — Dedicated dashboard for CGNAT & Diameter.
 *
 * Manages and displays:
 * - F5BigCnatPolicy: Carrier-Grade NAT (NAT44, NAT64, PBA)
 * - F5DiameterEndpoint: 4G/5G mobile signaling routing (Gx, Gy, S6a)
 * - F5BigIpsPolicy: Intrusion Prevention System inspection profiles
 */

import { useState, useMemo } from "react";
import { cn } from "@/lib/utils";
import { Cpu, Eye, Plus, Pencil, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SkeletonTable } from "@/components/ui/skeleton-table";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatAge } from "@/lib/time-utils";
import { getSeverityConfig } from "@/lib/health-severity";
import { severityFromConditions } from "./severity";
import type { K8sResource, K8sCondition } from "@/types/kubernetes";

interface CNFTelcoPanelProps {
  cnatPolicies: K8sResource[];
  diameterEndpoints: K8sResource[];
  ipamPools?: K8sResource[];
  /** @deprecated Legacy alias kept for backward compatibility */
  ipsPolicies?: K8sResource[];
  isLoading: boolean;
  selectedResource: K8sResource | null;
  onSelectResource: (resource: K8sResource) => void;
  onDescribe: (resource: K8sResource) => void;
  onCreateResource?: (resourceType: string) => void;
  onEditResource?: (resource: K8sResource, resourceType: string) => void;
  onDeleteResource?: (resource: K8sResource, resourceType: string) => void;
  searchQuery: string;
  onSearchChange?: (query: string) => void;
  borderDefault: string;
}

type TelcoFilter = "all" | "cnat" | "diameter" | "ipam";

const TELCO_CATEGORY_RESOURCE_TYPE: Record<
  "cnat" | "diameter" | "ipam",
  string
> = {
  cnat: "f5bigcgnats",
  diameter: "f5bigdiameters",
  ipam: "f5bigipam",
};

export function CNFTelcoPanel({
  cnatPolicies,
  diameterEndpoints,
  ipamPools,
  ipsPolicies,
  isLoading,
  selectedResource,
  onSelectResource,
  onDescribe,
  onCreateResource,
  onEditResource,
  onDeleteResource,
  searchQuery,
  borderDefault,
}: CNFTelcoPanelProps) {
  const [activeFilter, setActiveFilter] = useState<TelcoFilter>("all");
  const resolvedIpamPools = useMemo(
    () => ipamPools ?? ipsPolicies ?? [],
    [ipamPools, ipsPolicies],
  );

  const allTelcoResources = useMemo(() => {
    let list: {
      item: K8sResource;
      kindCategory: "cnat" | "diameter" | "ipam";
    }[] = [];
    if (activeFilter === "all" || activeFilter === "cnat") {
      list = list.concat(
        cnatPolicies.map((c) => ({ item: c, kindCategory: "cnat" })),
      );
    }
    if (activeFilter === "all" || activeFilter === "diameter") {
      list = list.concat(
        diameterEndpoints.map((d) => ({ item: d, kindCategory: "diameter" })),
      );
    }
    if (activeFilter === "all" || activeFilter === "ipam") {
      list = list.concat(
        resolvedIpamPools.map((i) => ({ item: i, kindCategory: "ipam" })),
      );
    }

    if (!searchQuery) return list;
    const q = searchQuery.toLowerCase();
    return list.filter(
      (entry) =>
        entry.item.metadata?.name?.toLowerCase().includes(q) ||
        entry.item.metadata?.namespace?.toLowerCase().includes(q) ||
        entry.item.kind?.toLowerCase().includes(q),
    );
  }, [
    cnatPolicies,
    diameterEndpoints,
    resolvedIpamPools,
    activeFilter,
    searchQuery,
  ]);

  return (
    <div className="flex flex-col h-full overflow-hidden">
      {/* Telco Subheader & Filter Bar */}
      <div
        className={cn(
          "p-4 border-b flex flex-wrap items-center justify-between gap-3 bg-card/60",
          borderDefault,
        )}
      >
        <div className="flex items-center gap-1 bg-muted/60 p-1 rounded-lg border border-border/50">
          <button
            onClick={() => setActiveFilter("all")}
            className={cn(
              "px-3 py-1.5 rounded-md text-xs font-medium transition-colors",
              activeFilter === "all"
                ? "bg-card text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            All Functions (
            {cnatPolicies.length +
              diameterEndpoints.length +
              resolvedIpamPools.length}
            )
          </button>
          <button
            onClick={() => setActiveFilter("cnat")}
            className={cn(
              "px-3 py-1.5 rounded-md text-xs font-medium transition-colors flex items-center gap-1.5",
              activeFilter === "cnat"
                ? "bg-card text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <span className="h-1.5 w-1.5 rounded-full bg-warning" />
            CGNAT Policies ({cnatPolicies.length})
          </button>
          <button
            onClick={() => setActiveFilter("diameter")}
            className={cn(
              "px-3 py-1.5 rounded-md text-xs font-medium transition-colors flex items-center gap-1.5",
              activeFilter === "diameter"
                ? "bg-card text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <span className="h-1.5 w-1.5 rounded-full bg-primary" />
            Diameter Signaling ({diameterEndpoints.length})
          </button>
          <button
            onClick={() => setActiveFilter("ipam")}
            className={cn(
              "px-3 py-1.5 rounded-md text-xs font-medium transition-colors flex items-center gap-1.5",
              activeFilter === "ipam"
                ? "bg-card text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <span className="h-1.5 w-1.5 rounded-full bg-success" />
            IPAM Pools ({resolvedIpamPools.length})
          </button>
        </div>

        {onCreateResource && (
          <div className="flex items-center gap-1.5">
            {(activeFilter === "all" || activeFilter === "cnat") && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 px-2.5 text-xs gap-1"
                onClick={() => onCreateResource("f5bigcgnats")}
              >
                <Plus className="h-3.5 w-3.5" />
                CGNAT
              </Button>
            )}
            {(activeFilter === "all" || activeFilter === "diameter") && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 px-2.5 text-xs gap-1"
                onClick={() => onCreateResource("f5bigdiameters")}
              >
                <Plus className="h-3.5 w-3.5" />
                Diameter
              </Button>
            )}
            {(activeFilter === "all" || activeFilter === "ipam") && (
              <Button
                variant="outline"
                size="sm"
                className="h-7 px-2.5 text-xs gap-1"
                onClick={() => onCreateResource("ipam")}
              >
                <Plus className="h-3.5 w-3.5" />
                IPAM
              </Button>
            )}
          </div>
        )}
      </div>

      {/* Content Area */}
      <div className="flex-1 overflow-y-auto">
        {isLoading ? (
          <div className="p-4">
            <SkeletonTable rows={5} columns={5} />
          </div>
        ) : allTelcoResources.length === 0 ? (
          <div className="p-8 text-center max-w-lg mx-auto my-12 space-y-4">
            <div className="h-12 w-12 rounded-full bg-primary/10 text-primary flex items-center justify-center mx-auto">
              <Cpu className="h-6 w-6" />
            </div>
            <div className="space-y-1">
              <h3 className="text-base font-semibold text-foreground">
                No Telco Resources Found
              </h3>
              <p className="text-xs text-muted-foreground">
                No F5BigNatPolicy, F5BigDiameterEndpoint, or IPAM instances were
                discovered in the selected namespace.
              </p>
            </div>
            <div className="p-3 bg-muted/40 rounded-lg text-left text-xs text-muted-foreground font-mono space-y-2 border border-border/50">
              <p className="font-semibold text-foreground">
                Quick Deployment Sample:
              </p>
              <pre className="text-2xs overflow-x-auto p-2 bg-card rounded border border-border/40">
                {`apiVersion: k8s.f5net.com/v1
kind: F5BigCnatPolicy
metadata:
  name: cgnat-subscribers
  namespace: default
spec:
  translation:
    type: nat44
    pool: 198.51.100.0/24
    portBlockAllocation:
      blockSize: 512`}
              </pre>
            </div>
          </div>
        ) : (
          <Table className="w-full">
            <TableHeader className="sticky top-0 z-10 bg-card">
              <TableRow
                className={cn(
                  "text-xs border-b text-muted-foreground",
                  borderDefault,
                )}
              >
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Name
                </TableHead>
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Function
                </TableHead>
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Namespace
                </TableHead>
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Configuration Details
                </TableHead>
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Status
                </TableHead>
                <TableHead className="py-3 px-4 font-medium text-muted-foreground">
                  Age
                </TableHead>
                <TableHead className="text-right py-3 px-4 font-medium w-32 text-muted-foreground">
                  Actions
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {allTelcoResources.map(({ item: resource, kindCategory }) => {
                const conditions = resource.status?.conditions as
                  | K8sCondition[]
                  | undefined;
                const severity = severityFromConditions(conditions);
                const severityConfig = getSeverityConfig(severity);
                const SeverityIcon = severityConfig.icon;
                const resourceType = TELCO_CATEGORY_RESOURCE_TYPE[kindCategory];

                // Extract friendly details based on kind
                const spec = (resource as { spec?: Record<string, unknown> })
                  .spec;
                let detailsSummary = "";
                if (kindCategory === "cnat") {
                  const pool =
                    (spec?.translation as { pool?: string })?.pool ||
                    (spec?.pool as string);
                  const natType =
                    (spec?.translation as { type?: string })?.type || "NAT44";
                  detailsSummary = pool
                    ? `${natType} • Pool: ${pool}`
                    : natType;
                } else if (kindCategory === "diameter") {
                  const realm =
                    (spec?.realm as string) ||
                    (spec?.destinationRealm as string) ||
                    "Mobile Core";
                  const transport = (spec?.transport as string) || "SCTP";
                  detailsSummary = `Realm: ${realm} (${transport})`;
                } else if (kindCategory === "ipam") {
                  const cidr = spec?.cidr as string | undefined;
                  const hostSpecs = Array.isArray(spec?.hostSpecs)
                    ? (spec.hostSpecs as Array<{ host?: string; ipamLabel?: string }>)
                    : [];
                  const ranges = Array.isArray(spec?.ipRanges)
                    ? (spec.ipRanges as Array<{ start?: string; end?: string }>)
                    : [];
                  if (cidr) {
                    detailsSummary =
                      ranges.length > 0
                        ? `CIDR: ${cidr} (${ranges.length} range${ranges.length === 1 ? "" : "s"})`
                        : `CIDR: ${cidr}`;
                  } else if (hostSpecs.length > 0) {
                    detailsSummary = `Host Specs: ${hostSpecs.length} (${hostSpecs[0]?.host || hostSpecs[0]?.ipamLabel || "pool"})`;
                  } else {
                    detailsSummary = (spec?.provider as string) || "IPAM Pool";
                  }
                }

                return (
                  <TableRow
                    key={resource.metadata?.uid ?? resource.metadata?.name}
                    className={cn(
                      "border-b cursor-pointer transition-colors hover:bg-muted/50",
                      borderDefault,
                      selectedResource?.metadata?.uid ===
                        resource.metadata?.uid && "bg-primary/10",
                    )}
                    onClick={() => onSelectResource(resource)}
                  >
                    <TableCell className="py-3 px-4">
                      <code className="text-sm font-mono text-foreground font-medium">
                        {resource.metadata?.name}
                      </code>
                    </TableCell>
                    <TableCell className="py-3 px-4">
                      <Badge
                        variant={
                          kindCategory === "cnat"
                            ? "warning"
                            : kindCategory === "diameter"
                              ? "default"
                              : "secondary"
                        }
                        className="text-2xs font-normal"
                      >
                        {resource.kind}
                      </Badge>
                    </TableCell>
                    <TableCell className="py-3 px-4">
                      <Badge variant="outline" className="text-xs">
                        {resource.metadata?.namespace || "cluster-wide"}
                      </Badge>
                    </TableCell>
                    <TableCell className="py-3 px-4">
                      <span className="text-xs text-muted-foreground truncate max-w-xs block font-mono">
                        {detailsSummary}
                      </span>
                    </TableCell>
                    <TableCell className="py-3 px-4">
                      <div
                        className={cn(
                          "flex items-center gap-1.5 text-xs font-medium",
                          severityConfig.color,
                        )}
                      >
                        <SeverityIcon className="h-3.5 w-3.5" />
                        {severityConfig.label}
                      </div>
                    </TableCell>
                    <TableCell className="py-3 px-4">
                      <span className="text-xs text-muted-foreground">
                        {formatAge(resource.metadata?.creationTimestamp)}
                      </span>
                    </TableCell>
                    <TableCell className="py-3 px-4 text-right">
                      <div className="inline-flex items-center justify-end gap-1">
                        <Button
                          variant="outline"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          aria-label="View details"
                          onClick={(e) => {
                            e.stopPropagation();
                            onDescribe(resource);
                          }}
                        >
                          <Eye className="h-3.5 w-3.5" />
                        </Button>
                        {onEditResource && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 px-2 text-xs"
                            aria-label={`Edit ${resource.metadata?.name ?? "resource"}`}
                            onClick={(e) => {
                              e.stopPropagation();
                              onEditResource(resource, resourceType);
                            }}
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </Button>
                        )}
                        {onDeleteResource && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 px-2 text-xs text-destructive hover:text-destructive"
                            aria-label={`Delete ${resource.metadata?.name ?? "resource"}`}
                            onClick={(e) => {
                              e.stopPropagation();
                              onDeleteResource(resource, resourceType);
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        )}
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
  );
}
