/**
 * BenchmarkConfigsTab — Cluster-Agnostic Benchmark Blueprints Catalog + Saved Profiles.
 *
 * Surfaces GET /api/benchmarks/blueprints (curated seeded F5 BNK, F5EPP,
 * AIGateway, AgentX, Picker A/B, and Open-Loop Poisson blueprints) alongside
 * user-saved cluster-agnostic RunConfig profiles, with 1-click "Run on Any Cluster".
 */
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { TimeAgo } from "@/components/ui/TimeAgo";
import { SectionCard } from "@/components/ui/section-card";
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
  Plus,
  Pencil,
  Download,
  Trash2,
  FileJson,
  Loader2,
  ArrowRight,
  Copy,
  Sparkles,
  GitCompare,
  KeyRound,
} from "lucide-react";
import { cn } from "@/lib/utils";
import {
  useBenchmarkBlueprints,
  useBenchmarkConfigs,
  useDeleteBenchmarkConfig,
  useCreateBenchmarkConfig,
  useUpdateBenchmarkConfig,
} from "@/hooks/useBenchmarks";
import { useRole } from "@/hooks/useRole";
import {
  downloadJson,
  checkBnkVersionSupport,
} from "./benchmark-constants";
import { ProxyBadge } from "./benchmark-utils";
import {
  AiperfSettingsEditor,
  type AiperfSettings,
} from "./AiperfSettingsEditor";
import type { BenchmarkBlueprintItem } from "@/types";

const DEFAULT_RUN_CONFIG: Record<string, unknown> = {
  endpoint_type: "chat",
  endpoint: "/v1/chat/completions",
  streaming: true,
  request_count: 100,
  concurrency: 10,
  warmup_request_count: 5,
  request_timeout_seconds: 600,
  isl: 550,
  osl: 150,
};

function ConfigDialog({
  mode,
  config,
  open,
  onOpenChange,
  projectId,
  clusterId,
}: {
  mode: "create" | "edit";
  config?: {
    id?: number;
    name: string;
    description: string | null;
    tool: string;
    config_json: Record<string, unknown>;
  };
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectId?: number | null;
  clusterId?: number;
}) {
  const createConfig = useCreateBenchmarkConfig();
  const updateConfig = useUpdateBenchmarkConfig();

  const [name, setName] = useState(config?.name || "");
  const [description, setDescription] = useState(config?.description || "");
  const [settings, setSettings] = useState<AiperfSettings>(
    (config?.config_json as AiperfSettings) ?? DEFAULT_RUN_CONFIG,
  );

  const resetKey = `${mode}:${config?.id ?? config?.name ?? "new"}`;
  const [lastResetKey, setLastResetKey] = useState(resetKey);
  if (resetKey !== lastResetKey) {
    setLastResetKey(resetKey);
    setName(config?.name || "");
    setDescription(config?.description || "");
    setSettings((config?.config_json as AiperfSettings) ?? DEFAULT_RUN_CONFIG);
  }

  const handleSave = () => {
    if (!name.trim()) return;
    if (mode === "create") {
      createConfig.mutate(
        {
          name: name.trim(),
          description: description.trim() || undefined,
          tool: "aiperf",
          project_id: projectId ?? undefined,
          cluster_id: clusterId,
          config_json: settings,
        },
        {
          onSuccess: () => {
            onOpenChange(false);
            setName("");
            setDescription("");
            setSettings(DEFAULT_RUN_CONFIG);
          },
        },
      );
    } else if (config?.id != null) {
      updateConfig.mutate(
        {
          configId: config.id,
          data: {
            name: name.trim(),
            description: description.trim() || undefined,
            tool: "aiperf",
            config_json: settings,
          },
        },
        { onSuccess: () => onOpenChange(false) },
      );
    }
  };

  const isPending = createConfig.isPending || updateConfig.isPending;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>
            {mode === "create"
              ? "Save Custom Profile"
              : "Edit Custom Profile"}
          </DialogTitle>
          <DialogDescription>
            Save portable aiperf workload settings that can run against any
            cluster, Gateway VIP, AIGateway, or GPU simulator.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 py-2">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="config-name">Profile Name</Label>
              <Input
                id="config-name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="e.g. prefix-cache-burst-32rps"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="config-desc">Description</Label>
              <Input
                id="config-desc"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Optional workload summary"
              />
            </div>
          </div>

          <div className="space-y-2">
            <Label>aiperf Workload Settings</Label>
            <AiperfSettingsEditor
              value={settings}
              onChange={setSettings}
              lockedNote="Target URL, model, and endpoint are bound dynamically at launch."
            />
          </div>
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button onClick={handleSave} disabled={!name.trim() || isPending}>
            {isPending ? (
              <Loader2 className="h-4 w-4 animate-spin mr-1" />
            ) : null}
            {mode === "create" ? "Save Custom Profile" : "Save Changes"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export interface BenchmarkConfigsTabProps {
  projectId?: number | null;
  selectedClusterId?: number;
  bnkVersionTarget?: string;
  detectedBnkVersion?: string | null;
  onRunBlueprint?: (blueprintKey: string) => void;
}

export function BenchmarkConfigsTab({
  projectId,
  selectedClusterId,
  bnkVersionTarget = "auto",
  detectedBnkVersion,
  onRunBlueprint,
}: BenchmarkConfigsTabProps = {}) {
  const { isOperator: canWrite } = useRole();

  const scopeParams = useMemo(() => {
    const p: { project_id?: number; cluster_id?: number } = {};
    if (projectId != null) p.project_id = projectId;
    if (selectedClusterId != null) p.cluster_id = selectedClusterId;
    return Object.keys(p).length > 0 ? p : undefined;
  }, [projectId, selectedClusterId]);

  const { data: blueprintsResp, isLoading: blueprintsLoading } =
    useBenchmarkBlueprints(scopeParams);
  const { data: configs, isLoading: configsLoading } =
    useBenchmarkConfigs(scopeParams);
  const deleteConfig = useDeleteBenchmarkConfig();

  const [filterTab, setFilterTab] = useState<"all" | "curated" | "custom">(
    "all",
  );
  const [createOpen, setCreateOpen] = useState(false);
  const [cloneDraft, setCloneDraft] = useState<{
    name: string;
    description: string | null;
    tool: string;
    config_json: Record<string, unknown>;
  } | null>(null);
  const [editConfig, setEditConfig] = useState<{
    id: number;
    name: string;
    description: string | null;
    tool: string;
    config_json: Record<string, unknown>;
  } | null>(null);

  const curatedBlueprints = useMemo(
    () =>
      (blueprintsResp?.blueprints ?? []).filter((b) => b.source === "builtin"),
    [blueprintsResp?.blueprints],
  );
  const customCount = configs?.length ?? 0;

  if (configsLoading && blueprintsLoading) {
    return <Skeleton className="h-48 w-full" />;
  }

  return (
    <div className="space-y-6">
      {/* Header + /catalog-style Segmented Filter Pills */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="inline-flex rounded-lg border border-border p-0.5 bg-muted/40">
          {(
            [
              ["all", `All (${curatedBlueprints.length + customCount})`],
              ["curated", `Curated (${curatedBlueprints.length})`],
              ["custom", `Custom Profiles (${customCount})`],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setFilterTab(key)}
              className={cn(
                "px-2.5 py-1 text-xs font-medium rounded-md transition-all",
                filterTab === key
                  ? "bg-background text-foreground shadow-xs font-semibold"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {label}
            </button>
          ))}
        </div>
        {canWrite && (
          <Button
            size="sm"
            onClick={() => {
              setCloneDraft(null);
              setCreateOpen(true);
            }}
            className="gap-1.5"
          >
            <Plus className="h-3.5 w-3.5" />
            New Custom Profile
          </Button>
        )}
      </div>

      {/* Curated Seeded Blueprints Catalog */}
      {filterTab !== "custom" && curatedBlueprints.length > 0 && (
        <SectionCard
          title={`Curated Blueprints (${curatedBlueprints.length})`}
          compact
        >
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {curatedBlueprints.map((bp: BenchmarkBlueprintItem) => {
              const capCheck = checkBnkVersionSupport(
                bnkVersionTarget,
                detectedBnkVersion,
                {
                  requiresEpp: bp.requires_epp,
                  requiresVirtualKey: bp.requires_virtual_key,
                  pickerAb: bp.picker_ab,
                  minBnkVersion: bp.min_bnk_version,
                },
              );
              return (
                <div
                  key={bp.key}
                  data-testid={`blueprint-card-${bp.key}`}
                  className="rounded-lg border border-border bg-card/60 p-3.5 flex flex-col justify-between gap-3"
                >
                  <div className="space-y-1.5">
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                        <Sparkles className="h-3.5 w-3.5 text-primary shrink-0" />
                        {bp.name}
                      </span>
                      <Badge variant="outline" className="text-2xs shrink-0">
                        {bp.category}
                      </Badge>
                    </div>
                    <p className="text-xs text-muted-foreground leading-relaxed">
                      {bp.description}
                    </p>
                    <div className="flex flex-wrap items-center gap-1 pt-1">
                      {bp.picker_ab && (
                        <Badge
                          variant="outline"
                          className="text-2xs border-info/40 bg-info/10 text-info gap-1"
                        >
                          <GitCompare className="h-2.5 w-2.5" />
                          HCL vs Linear Picker A/B
                        </Badge>
                      )}
                      {bp.recommended_ab && !bp.picker_ab && (
                        <Badge
                          variant="outline"
                          className="text-2xs border-primary/40 bg-primary/10 text-primary gap-1"
                        >
                          <GitCompare className="h-2.5 w-2.5" />
                          Paired A/B Ready
                        </Badge>
                      )}
                      {bp.requires_epp && (
                        <Badge variant="info" className="text-2xs">
                          F5EPP
                        </Badge>
                      )}
                      {bp.requires_virtual_key && (
                        <Badge variant="outline" className="text-2xs gap-1">
                          <KeyRound className="h-2.5 w-2.5" />
                          Virtual Key
                        </Badge>
                      )}
                      {bp.min_bnk_version && (
                        <Badge
                          variant="outline"
                          className="text-2xs font-mono"
                        >
                          BNK {bp.min_bnk_version}+
                        </Badge>
                      )}
                      {(bp.tags ?? []).slice(0, 3).map((tag) => (
                        <Badge key={tag} variant="muted" className="text-2xs">
                          {tag}
                        </Badge>
                      ))}
                    </div>
                    {!capCheck.supported && capCheck.reason && (
                      <p className="text-2xs text-warning pt-1">
                        {capCheck.reason}
                      </p>
                    )}
                  </div>

                  {canWrite && (
                    <div className="pt-2 border-t border-border/60 flex items-center justify-between gap-2">
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-7 text-xs gap-1 text-muted-foreground hover:text-foreground px-2"
                        onClick={() => {
                          setCloneDraft({
                            name: `${bp.key}-custom`,
                            description: bp.description,
                            tool: "aiperf",
                            config_json: {
                              ...DEFAULT_RUN_CONFIG,
                              ...((bp.default_overrides as Record<
                                string,
                                unknown
                              >) ?? {}),
                            },
                          });
                          setCreateOpen(true);
                        }}
                      >
                        <Copy className="h-3 w-3" />
                        Clone Settings
                      </Button>
                      {onRunBlueprint && (
                        <Button
                          size="sm"
                          variant="default"
                          className="h-7 text-xs gap-1"
                          disabled={!capCheck.supported}
                          title={capCheck.reason}
                          onClick={() => onRunBlueprint(bp.key)}
                        >
                          Configure &amp; Launch
                          <ArrowRight className="h-3 w-3" />
                        </Button>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </SectionCard>
      )}

      {/* User-Saved Custom Profiles */}
      {filterTab !== "curated" &&
        (!configs || configs.length === 0 ? (
          <SectionCard>
            <div className="text-center py-8">
              <FileJson className="h-10 w-10 mx-auto text-muted-foreground mb-2" />
              <p className="text-sm text-foreground font-medium">
                No Custom Profiles yet
              </p>
              <p className="text-xs text-muted-foreground mt-1">
                Launch any curated blueprint directly, or click Clone Settings /
                + New Custom Profile to save reusable aiperf overrides.
              </p>
            </div>
          </SectionCard>
        ) : (
          <SectionCard
            title={`Custom Profiles (${configs.length})`}
            compact
          >
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead>Scope</TableHead>
                    <TableHead>Tool</TableHead>
                    <TableHead>Default Proxy</TableHead>
                    <TableHead>Created</TableHead>
                    <TableHead className="text-right">Actions</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {configs.map((config) => {
                    const cj = config.config_json as Record<string, unknown>;
                    const scopeLabel =
                      config.cluster_name ||
                      config.project_name ||
                      "All Clusters";
                    return (
                      <TableRow key={config.id}>
                        <TableCell>
                          <div>
                            <span className="font-medium text-foreground">
                              {config.name}
                            </span>
                            {config.description && (
                              <p className="text-xs text-muted-foreground truncate max-w-[260px]">
                                {config.description}
                              </p>
                            )}
                          </div>
                        </TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {scopeLabel}
                        </TableCell>
                        <TableCell>
                          <Badge variant="outline" className="text-xs">
                            {config.tool}
                          </Badge>
                        </TableCell>
                        <TableCell>
                          {(cj?._proxy_type ?? cj?.proxy) ? (
                            <ProxyBadge
                              proxy={String(cj._proxy_type ?? cj.proxy)}
                            />
                          ) : (
                            <span className="text-xs text-muted-foreground">
                              Any
                            </span>
                          )}
                        </TableCell>
                        <TableCell className="text-sm text-muted-foreground">
                          <TimeAgo dateStr={config.created_at} />
                        </TableCell>
                        <TableCell className="text-right">
                          <div className="flex items-center justify-end gap-1">
                            {canWrite && onRunBlueprint && (
                              <Button
                                size="sm"
                                variant="outline"
                                className="h-7 text-xs gap-1 mr-1"
                                onClick={() =>
                                  onRunBlueprint(`config:${config.id}`)
                                }
                              >
                                Configure &amp; Launch
                                <ArrowRight className="h-3 w-3" />
                              </Button>
                            )}
                            {canWrite && (
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7"
                                onClick={() => setEditConfig(config)}
                                title="Edit"
                              >
                                <Pencil className="h-3.5 w-3.5" />
                              </Button>
                            )}
                            <Button
                              size="icon"
                              variant="ghost"
                              className="h-7 w-7"
                              onClick={() =>
                                downloadJson(
                                  config.config_json as object,
                                  `${config.name}.json`,
                                )
                              }
                              title="Download JSON"
                            >
                              <Download className="h-3.5 w-3.5" />
                            </Button>
                            {canWrite && (
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-destructive"
                                onClick={() => deleteConfig.mutate(config.id)}
                                title="Delete"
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
            </div>
          </SectionCard>
        ))}

      {canWrite && (
        <ConfigDialog
          mode="create"
          config={cloneDraft ?? undefined}
          open={createOpen}
          onOpenChange={(open) => {
            setCreateOpen(open);
            if (!open) setCloneDraft(null);
          }}
          projectId={projectId}
          clusterId={selectedClusterId}
        />
      )}

      {canWrite && editConfig && (
        <ConfigDialog
          mode="edit"
          config={editConfig}
          open={!!editConfig}
          onOpenChange={(open) => {
            if (!open) setEditConfig(null);
          }}
          projectId={projectId}
          clusterId={selectedClusterId}
        />
      )}
    </div>
  );
}
