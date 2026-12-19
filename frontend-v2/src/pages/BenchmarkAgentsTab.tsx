/**
 * BenchmarkAgentsTab — In-Cluster Zero-SSH Agents, Remote SSH Hosts, and Scoped Agent Tokens.
 *
 * Replaces legacy admin-credential / localStorage curl instructions with scoped
 * /api/benchmarks/agents/{id}/token tokens, 1-click In-Cluster Agent deploy,
 * explicit 403 error surfacing on host candidates, and strict canWrite gating.
 */
import { useState, useCallback, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { TimeAgo } from "@/components/ui/TimeAgo";
import { SectionCard } from "@/components/ui/section-card";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  Collapsible,
  CollapsibleTrigger,
  CollapsibleContent,
} from "@/components/ui/collapsible";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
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
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Server,
  Wifi,
  WifiOff,
  Loader2,
  Trash2,
  Copy,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Terminal,
  AlertCircle,
  Cpu,
  Plus,
  ScanLine,
  Wrench,
  XCircle,
  CheckCircle,
  MemoryStick,
  List,
  PenLine,
  KeyRound,
  Rocket,
} from "lucide-react";
import {
  useAgentHostCandidates,
  useBenchmarkAgents,
  useBenchmarkAgentHosts,
  useCreateBenchmarkAgentHost,
  useDeleteBenchmarkAgent,
  useDeleteBenchmarkAgentHost,
  useDeployInClusterAgent,
  useUndeployInClusterAgent,
  useImportAwsJumphost,
  useMintBenchmarkAgentToken,
  useProvisionBenchmarkAgentHost,
  useRegisterBenchmarkAgent,
  useScanBenchmarkAgentHost,
} from "@/hooks/useBenchmarks";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useProjects } from "@/hooks/useProjects";
import { useRole } from "@/hooks/useRole";
import { parseApiError } from "@/lib/error-handler";
import { sshCredentialsApi } from "@/lib/api/ssh-credentials";
import type {
  AgentHostCandidate,
  AgentHostCandidateSource,
  AgentHostReadiness,
  BenchmarkAgent,
  BenchmarkAgentHost,
  BenchmarkAgentHostCreate,
} from "@/types/benchmarks";

function isBuiltinAgent(agent: BenchmarkAgent): boolean {
  const tags = agent.tags as Record<string, unknown> | null;
  return (
    tags?.builtin === true ||
    tags?.builtin === "true" ||
    agent.name === "forge-local"
  );
}

function CodeBlock({
  children,
  className,
}: {
  children: string;
  className?: string;
}) {
  const [copied, setCopied] = useState(false);
  const copy = useCallback(() => {
    navigator.clipboard.writeText(children);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }, [children]);

  return (
    <div className={cn("relative group", className)}>
      <pre className="bg-muted/60 border border-border text-foreground/90 rounded-md px-3 py-2.5 text-xs font-mono overflow-x-auto leading-relaxed">
        {children}
      </pre>
      <Button
        size="icon"
        variant="ghost"
        className="absolute top-1.5 right-1.5 h-7 w-7 opacity-0 group-hover:opacity-100 transition-opacity text-muted-foreground hover:text-foreground"
        onClick={copy}
        title="Copy to clipboard"
      >
        {copied ? (
          <CheckCircle2 className="h-3.5 w-3.5 text-success" />
        ) : (
          <Copy className="h-3.5 w-3.5" />
        )}
      </Button>
    </div>
  );
}

const SOURCE_LABELS: Record<AgentHostCandidateSource, string> = {
  aws_jumphost: "AWS jumphosts",
  bare_metal: "Bare-metal hosts",
  cluster_bastion: "Cluster bastions",
  ssh_credential: "SSH credentials",
};

const SOURCE_ORDER: AgentHostCandidateSource[] = [
  "aws_jumphost",
  "cluster_bastion",
  "bare_metal",
  "ssh_credential",
];

function RegisterRemoteHostDialog({
  open,
  onClose,
  defaultProjectId,
}: {
  open: boolean;
  onClose: () => void;
  defaultProjectId?: number | null;
}) {
  const { isOperator: canWrite } = useRole();
  const { data: projects } = useProjects();
  const { data: sshCreds } = useQuery({
    queryKey: ["ssh-credentials", "list"],
    queryFn: sshCredentialsApi.listSSHCredentials,
    enabled: open && canWrite,
  });
  const createHost = useCreateBenchmarkAgentHost();
  const importJumphost = useImportAwsJumphost();

  const [form, setForm] = useState<{
    name: string;
    project_id: string;
    host_ip: string;
    ssh_credential_id: string;
    ssh_port: string;
  }>({
    name: "",
    project_id: defaultProjectId != null ? String(defaultProjectId) : "",
    host_ip: "",
    ssh_credential_id: "",
    ssh_port: "22",
  });

  const [pickerMode, setPickerMode] = useState(true);
  const projectIdNum = form.project_id
    ? parseInt(form.project_id, 10)
    : undefined;

  const {
    data: candidatesResp,
    isLoading: candidatesLoading,
    isError: candidatesIsError,
    error: candidatesError,
  } = useAgentHostCandidates(open ? projectIdNum : undefined);
  const candidates = candidatesResp?.candidates ?? [];
  const parsedCandErr = candidatesIsError
    ? parseApiError(candidatesError)
    : null;
  const errHttpStatus = (
    candidatesError as { response?: { status?: number }; status?: number } | null
  )?.response?.status ?? (candidatesError as { status?: number } | null)?.status;
  const isCandidatesForbidden =
    errHttpStatus === 403 ||
    (parsedCandErr?.title ?? "").toLowerCase().includes("permission") ||
    (parsedCandErr?.title ?? "").toLowerCase().includes("access denied") ||
    (parsedCandErr?.message ?? "").toLowerCase().includes("403") ||
    (parsedCandErr?.message ?? "").toLowerCase().includes("forbidden");

  const grouped = SOURCE_ORDER.reduce<Record<string, AgentHostCandidate[]>>(
    (acc, src) => {
      const group = candidates.filter((c) => c.source === src);
      if (group.length > 0) acc[src] = group;
      return acc;
    },
    {},
  );

  function applyCandidate(candidate: AgentHostCandidate) {
    setForm((f) => ({
      ...f,
      host_ip: candidate.host_ip,
      ssh_credential_id:
        candidate.ssh_credential_id != null
          ? String(candidate.ssh_credential_id)
          : "",
      ssh_port: String(candidate.ssh_port ?? 22),
      name:
        f.name ||
        candidate.label
          .split(" (")[0]
          .replace(/^.* — /, "")
          .trim()
          .toLowerCase()
          .replace(/\s+/g, "-"),
    }));
    setPickerMode(false);
  }

  function handleImportJumphost(candidate: AgentHostCandidate) {
    if (!candidate.module_id || !projectIdNum) return;
    importJumphost.mutate(
      { projectId: projectIdNum, moduleId: candidate.module_id },
      {
        onSuccess: (result) => {
          setForm((f) => ({
            ...f,
            ssh_credential_id: String(result.ssh_credential_id),
          }));
        },
      },
    );
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (
      !form.name ||
      !form.project_id ||
      !form.host_ip ||
      !form.ssh_credential_id
    )
      return;

    const payload: BenchmarkAgentHostCreate = {
      name: form.name.trim(),
      project_id: parseInt(form.project_id, 10),
      host_ip: form.host_ip.trim(),
      ssh_credential_id: parseInt(form.ssh_credential_id, 10),
      ssh_port: parseInt(form.ssh_port, 10) || 22,
    };

    createHost.mutate(payload, {
      onSuccess: () => {
        setForm({
          name: "",
          project_id: "",
          host_ip: "",
          ssh_credential_id: "",
          ssh_port: "22",
        });
        setPickerMode(true);
        onClose();
      },
    });
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>Register remote agent host</DialogTitle>
          <DialogDescription>
            Register an external Linux host (Ubuntu apt or RHEL/AL2023 dnf) for
            SSH-managed aiperf + forge_agent provisioning.
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="host-name">Name</Label>
            <Input
              id="host-name"
              placeholder="loadgen-01"
              value={form.name}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              required
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="host-project">Project</Label>
            <Select
              value={form.project_id}
              onValueChange={(v) => {
                setForm((f) => ({
                  ...f,
                  project_id: v,
                  host_ip: "",
                  ssh_credential_id: "",
                }));
                setPickerMode(true);
              }}
            >
              <SelectTrigger id="host-project">
                <SelectValue placeholder="Select a project…" />
              </SelectTrigger>
              <SelectContent>
                {(projects ?? []).map((p) => (
                  <SelectItem key={p.id} value={String(p.id)}>
                    {p.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {form.project_id && (
            <div className="space-y-2">
              <div className="flex items-center gap-2">
                <span className="text-sm font-medium text-foreground">
                  Host
                </span>
                <div className="ml-auto flex items-center gap-1">
                  <Button
                    type="button"
                    size="sm"
                    variant={pickerMode ? "secondary" : "ghost"}
                    className="h-6 px-2 text-xs"
                    onClick={() => setPickerMode(true)}
                  >
                    <List className="h-3 w-3 mr-1" />
                    Pick from project
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={!pickerMode ? "secondary" : "ghost"}
                    className="h-6 px-2 text-xs"
                    onClick={() => setPickerMode(false)}
                  >
                    <PenLine className="h-3 w-3 mr-1" />
                    Enter manually
                  </Button>
                </div>
              </div>

              {pickerMode ? (
                <div className="rounded-md border border-border bg-muted/20 max-h-56 overflow-y-auto">
                  {candidatesLoading ? (
                    <div className="flex items-center gap-2 p-3 text-xs text-muted-foreground">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      Loading project hosts…
                    </div>
                  ) : candidatesIsError ? (
                    <Alert variant="destructive" className="m-2">
                      <AlertCircle className="h-4 w-4" />
                      <AlertDescription className="text-xs">
                        {isCandidatesForbidden
                          ? parsedCandErr?.message ||
                            "403 Forbidden: Select a workspace you own or ask a Platform Admin to list SSH host candidates."
                          : parsedCandErr?.message ||
                            "Failed to load host candidates."}
                      </AlertDescription>
                    </Alert>
                  ) : candidates.length === 0 ? (
                    <p className="p-3 text-xs text-muted-foreground">
                      No hosts found for this project. Use &quot;Enter
                      manually&quot; to type an IP.
                    </p>
                  ) : (
                    <div className="divide-y divide-border">
                      {SOURCE_ORDER.filter((src) => grouped[src]).map((src) => (
                        <div key={src}>
                          <p className="px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground bg-muted/40">
                            {SOURCE_LABELS[src]}
                          </p>
                          {grouped[src].map((c, i) => (
                            <div
                              key={i}
                              className="flex items-center gap-2 px-3 py-2 hover:bg-accent/50 cursor-pointer group"
                              onClick={() =>
                                !c.needs_credential_import && applyCandidate(c)
                              }
                            >
                              <div className="flex-1 min-w-0">
                                <p className="text-xs font-medium text-foreground truncate">
                                  {c.label}
                                </p>
                                <p className="text-[10px] text-muted-foreground font-mono">
                                  {c.host_ip}
                                </p>
                              </div>
                              {c.needs_credential_import ? (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  className="h-6 px-2 text-xs shrink-0"
                                  disabled={importJumphost.isPending}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleImportJumphost(c);
                                  }}
                                >
                                  {importJumphost.isPending ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    "Import credential"
                                  )}
                                </Button>
                              ) : (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="ghost"
                                  className="h-6 px-2 text-xs shrink-0 opacity-0 group-hover:opacity-100"
                                  onClick={() => applyCandidate(c)}
                                >
                                  Select
                                </Button>
                              )}
                            </div>
                          ))}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="space-y-1.5">
                    <Label htmlFor="host-ip">Host IP</Label>
                    <Input
                      id="host-ip"
                      placeholder="10.0.1.100"
                      value={form.host_ip}
                      onChange={(e) =>
                        setForm((f) => ({ ...f, host_ip: e.target.value }))
                      }
                      required
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="host-ssh-cred">SSH credential</Label>
                    <Select
                      value={form.ssh_credential_id}
                      onValueChange={(v) =>
                        setForm((f) => ({ ...f, ssh_credential_id: v }))
                      }
                    >
                      <SelectTrigger id="host-ssh-cred">
                        <SelectValue placeholder="Select SSH credential…" />
                      </SelectTrigger>
                      <SelectContent>
                        {(sshCreds ?? []).map((c) => (
                          <SelectItem key={c.id} value={String(c.id)}>
                            {c.name} ({c.username}@{c.host})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="host-ssh-port">SSH port</Label>
                    <Input
                      id="host-ssh-port"
                      type="number"
                      min={1}
                      max={65535}
                      value={form.ssh_port}
                      onChange={(e) =>
                        setForm((f) => ({ ...f, ssh_port: e.target.value }))
                      }
                    />
                  </div>
                </div>
              )}
            </div>
          )}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={
                createHost.isPending ||
                !form.name ||
                !form.project_id ||
                !form.host_ip ||
                !form.ssh_credential_id
              }
            >
              {createHost.isPending && (
                <Loader2 className="h-4 w-4 animate-spin mr-2" />
              )}
              Register host
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

const VERDICT_LABELS: Record<
  string,
  { label: string; variant: "success" | "warning" | "destructive" | "muted" }
> = {
  ready: { label: "Ready", variant: "success" },
  needs_provision: { label: "Needs provisioning", variant: "warning" },
  unreachable_to_targets: {
    label: "Targets unreachable",
    variant: "destructive",
  },
  ssh_unreachable: { label: "SSH unreachable", variant: "destructive" },
};

function ReadinessCard({ readiness }: { readiness: AgentHostReadiness }) {
  const verdict = VERDICT_LABELS[readiness.verdict] ?? {
    label: readiness.verdict,
    variant: "muted" as const,
  };
  const tools = readiness.tools;

  return (
    <div className="rounded-md border border-border bg-muted/20 p-3 mt-2 space-y-2 text-xs">
      <div className="flex items-center gap-2">
        <span className="text-muted-foreground font-medium">Readiness:</span>
        <Badge variant={verdict.variant}>{verdict.label}</Badge>
      </div>

      {(readiness.os.os_pretty_name || readiness.cpu || readiness.mem_gb) && (
        <div className="flex flex-wrap gap-3 text-muted-foreground">
          {readiness.os.os_pretty_name && (
            <span className="flex items-center gap-1">
              <Server className="h-3 w-3" />
              {readiness.os.os_pretty_name}
              {readiness.os.architecture && ` (${readiness.os.architecture})`}
            </span>
          )}
          {readiness.cpu != null && (
            <span className="flex items-center gap-1">
              <Cpu className="h-3 w-3" />
              {readiness.cpu} CPU
            </span>
          )}
          {readiness.mem_gb != null && (
            <span className="flex items-center gap-1">
              <MemoryStick className="h-3 w-3" />
              {readiness.mem_gb} GB
            </span>
          )}
        </div>
      )}

      <div className="flex flex-wrap gap-2">
        {(["python3", "pip", "aiperf", "systemctl"] as const).map((tool) => {
          const present = (tools as unknown as Record<string, boolean>)[tool];
          return (
            <span key={tool} className="flex items-center gap-1">
              {present ? (
                <CheckCircle className="h-3 w-3 text-success" />
              ) : (
                <XCircle className="h-3 w-3 text-destructive" />
              )}
              <span
                className={`font-mono ${present ? "text-foreground/80" : "text-muted-foreground line-through"}`}
              >
                {tool}
              </span>
            </span>
          );
        })}
        {tools.python3_version && (
          <span className="text-muted-foreground">
            ({tools.python3_version})
          </span>
        )}
      </div>

      {readiness.reachable_targets.length > 0 && (
        <div>
          <p className="text-muted-foreground font-medium mb-1">
            Target reachability from host:
          </p>
          <div className="space-y-0.5">
            {readiness.reachable_targets.map((t) => (
              <div key={t.target_id} className="flex items-center gap-2">
                {t.ok ? (
                  <CheckCircle className="h-3 w-3 text-success shrink-0" />
                ) : (
                  <XCircle className="h-3 w-3 text-destructive shrink-0" />
                )}
                <span
                  className={
                    t.ok ? "text-foreground/80" : "text-muted-foreground"
                  }
                >
                  {t.name}
                </span>
                <span className="font-mono text-muted-foreground text-[10px]">
                  {t.llm_base_url}
                </span>
                {t.http_code != null && (
                  <span className="text-muted-foreground text-[10px]">
                    HTTP {t.http_code}
                  </span>
                )}
                {t.error && (
                  <span className="text-destructive text-[10px] truncate max-w-[200px]">
                    {t.error}
                  </span>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function RemoteHostRow({
  host,
  canWrite,
}: {
  host: BenchmarkAgentHost;
  canWrite: boolean;
}) {
  const scanHost = useScanBenchmarkAgentHost();
  const provisionHost = useProvisionBenchmarkAgentHost();
  const deleteHost = useDeleteBenchmarkAgentHost();
  const isScanning = host.provision_status === "scanning" || scanHost.isPending;
  const isProvisioning =
    host.provision_status === "provisioning" || provisionHost.isPending;

  const readiness = host.readiness as AgentHostReadiness | null;
  const [showReadiness, setShowReadiness] = useState(false);
  const [showProvisionLog, setShowProvisionLog] = useState(false);

  const isOutboundOnly =
    host.provision_status === "self_managed" ||
    !host.host_ip ||
    !host.ssh_credential_id;

  const readinessVerdict = readiness?.verdict;
  const canProvision =
    canWrite &&
    !isOutboundOnly &&
    !isScanning &&
    !isProvisioning &&
    host.provision_status !== "provisioned" &&
    (readinessVerdict === "ready" || readinessVerdict === "needs_provision");

  const showLog =
    isProvisioning || (showProvisionLog && !!host.provision_message);

  return (
    <>
      <TableRow key={host.id}>
        <TableCell>
          <div className="flex items-center gap-2">
            <Server className="h-4 w-4 text-muted-foreground shrink-0" />
            <span className="font-medium text-foreground">{host.name}</span>
            <Badge variant="info" className="text-[10px] px-1.5 py-0">
              Managed remote
            </Badge>
          </div>
        </TableCell>
        <TableCell className="text-xs text-muted-foreground">
          {host.project_name ||
            (host.project_id != null ? `Project #${host.project_id}` : "—")}
        </TableCell>
        <TableCell className="font-mono text-xs text-muted-foreground">
          {host.host_ip || "—"}
        </TableCell>
        <TableCell>
          <Badge
            variant={
              host.status === "connected"
                ? "success"
                : host.status === "running"
                  ? "info"
                  : "muted"
            }
          >
            {host.status}
          </Badge>
        </TableCell>
        <TableCell>
          <Badge
            variant={
              host.provision_status === "provisioned"
                ? "success"
                : host.provision_status === "provisioning" ||
                    host.provision_status === "scanning"
                  ? "info"
                  : host.provision_status === "failed"
                    ? "destructive"
                    : "muted"
            }
          >
            {host.provision_status ?? "unprovisioned"}
          </Badge>
        </TableCell>
        <TableCell className="text-right">
          <div className="flex items-center justify-end gap-1">
            {readiness && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-7 w-7 text-muted-foreground"
                    title={
                      showReadiness
                        ? "Hide readiness details"
                        : "Show readiness details"
                    }
                    onClick={() => setShowReadiness((v) => !v)}
                  >
                    <CheckCircle2 className="h-3.5 w-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  {showReadiness ? "Hide" : "Show"} readiness details
                </TooltipContent>
              </Tooltip>
            )}
            {host.provision_message && !isProvisioning && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-7 w-7 text-muted-foreground"
                    title={
                      showProvisionLog
                        ? "Hide provision log"
                        : "Show provision log"
                    }
                    onClick={() => setShowProvisionLog((v) => !v)}
                  >
                    <Terminal className="h-3.5 w-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  {showProvisionLog ? "Hide" : "Show"} provision log
                </TooltipContent>
              </Tooltip>
            )}
            {canWrite && (
              <>
                {!isOutboundOnly && (
                  <>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 text-muted-foreground"
                          disabled={isScanning}
                          title={
                            isScanning ? "Scanning…" : "Run SSH suitability scan"
                          }
                          onClick={() => scanHost.mutate({ hostId: host.id })}
                        >
                          {isScanning ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          ) : (
                            <ScanLine className="h-3.5 w-3.5" />
                          )}
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>
                        {isScanning ? "Scanning…" : "Run SSH suitability scan"}
                      </TooltipContent>
                    </Tooltip>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <span>
                          <Button
                            variant="ghost"
                            size="icon"
                            className={cn(
                              "h-7 w-7",
                              canProvision
                                ? "text-muted-foreground hover:text-primary"
                                : "text-muted-foreground/40",
                            )}
                            disabled={!canProvision}
                            title={
                              isProvisioning
                                ? "Provisioning in progress…"
                                : canProvision
                                  ? "SSH-provision host (install aiperf + forge_agent)"
                                  : host.provision_status === "provisioned"
                                    ? "Already provisioned"
                                    : "Run a scan first to check host readiness"
                            }
                            onClick={() => {
                              if (canProvision) {
                                setShowProvisionLog(true);
                                provisionHost.mutate(host.id);
                              }
                            }}
                          >
                            {isProvisioning ? (
                              <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            ) : (
                              <Wrench className="h-3.5 w-3.5" />
                            )}
                          </Button>
                        </span>
                      </TooltipTrigger>
                      <TooltipContent>
                        {isProvisioning
                          ? "Provisioning in progress…"
                          : canProvision
                            ? "SSH-provision: install aiperf + forge_agent + systemd"
                            : host.provision_status === "provisioned"
                              ? "Already provisioned"
                              : "Scan the host first"}
                      </TooltipContent>
                    </Tooltip>
                  </>
                )}
                <Button
                  variant="ghost"
                  size="icon"
                  className="h-7 w-7 text-muted-foreground hover:text-destructive"
                  onClick={() => {
                    if (confirm(`Remove remote host "${host.name}"?`)) {
                      deleteHost.mutate(host.id);
                    }
                  }}
                  title="Remove host"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              </>
            )}
          </div>
        </TableCell>
      </TableRow>
      {showLog && host.provision_message && (
        <TableRow>
          <TableCell colSpan={6} className="pb-3 pt-0">
            <div className="rounded-md border border-border bg-muted/30 p-2 mt-1">
              <div className="flex items-center gap-1.5 mb-1.5">
                {isProvisioning && (
                  <Loader2 className="h-3 w-3 animate-spin text-info" />
                )}
                <span className="text-[10px] font-medium text-muted-foreground uppercase tracking-wide">
                  {isProvisioning ? "Installing…" : "Provision log"}
                </span>
              </div>
              <pre className="text-xs font-mono text-foreground/80 whitespace-pre-wrap leading-relaxed">
                {host.provision_message}
              </pre>
            </div>
          </TableCell>
        </TableRow>
      )}
      {readiness && showReadiness && (
        <TableRow>
          <TableCell colSpan={6} className="pb-3 pt-0">
            <ReadinessCard readiness={readiness} />
          </TableCell>
        </TableRow>
      )}
    </>
  );
}

function RemoteHostsCard({
  projectId,
  canWrite,
}: {
  projectId?: number | null;
  canWrite: boolean;
}) {
  const { data: hosts, isLoading } = useBenchmarkAgentHosts(
    projectId ?? undefined,
  );

  const remoteHosts = useMemo(
    () =>
      (hosts ?? []).filter((a) => {
        const tags = a.tags as Record<string, unknown> | null;
        const status = a.provision_status as string | null;
        return (
          !(a as { builtin?: boolean }).builtin &&
          !isBuiltinAgent(a as unknown as BenchmarkAgent) &&
          !a.name.startsWith("incluster-") &&
          tags?.agent_mode !== "incluster" &&
          tags?.mode !== "incluster" &&
          status !== "incluster" &&
          status !== "undeployed"
        );
      }),
    [hosts],
  );

  if (isLoading) {
    return (
      <SectionCard title="Remote agent hosts" compact>
        <div className="space-y-2">
          {[1, 2].map((i) => (
            <Skeleton key={i} className="h-10 w-full" />
          ))}
        </div>
      </SectionCard>
    );
  }

  if (remoteHosts.length === 0) return null;

  return (
    <SectionCard
      title={`${remoteHosts.length} remote ${remoteHosts.length === 1 ? "host" : "hosts"}`}
      compact
    >
      <div className="overflow-x-auto">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Project</TableHead>
              <TableHead>Host IP</TableHead>
              <TableHead>Status</TableHead>
              <TableHead>Provision</TableHead>
              <TableHead className="text-right">Actions</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {remoteHosts.map((host) => (
              <RemoteHostRow key={host.id} host={host} canWrite={canWrite} />
            ))}
          </TableBody>
        </Table>
      </div>
    </SectionCard>
  );
}

export interface BenchmarkAgentsTabProps {
  projectId?: number | null;
  selectedClusterId?: number;
}

export function BenchmarkAgentsTab({
  projectId,
  selectedClusterId,
}: BenchmarkAgentsTabProps = {}) {
  const { isOperator: canWrite } = useRole();
  const scopeParams = useMemo(() => {
    const p: { project_id?: number; cluster_id?: number } = {};
    if (projectId != null) p.project_id = projectId;
    if (selectedClusterId != null) p.cluster_id = selectedClusterId;
    return Object.keys(p).length > 0 ? p : undefined;
  }, [projectId, selectedClusterId]);

  const { data: agents, isLoading } = useBenchmarkAgents(scopeParams);
  const deleteAgent = useDeleteBenchmarkAgent();
  const registerSelfAgent = useRegisterBenchmarkAgent();
  const mintToken = useMintBenchmarkAgentToken();
  const deployInCluster = useDeployInClusterAgent();
  const undeployInCluster = useUndeployInClusterAgent();
  const { states: connectivityStates } = useConnectivity();

  const forgeUrl =
    typeof window !== "undefined" ? window.location.origin : "https://forge";
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [registerOpen, setRegisterOpen] = useState(false);
  const [selfAgentName, setSelfAgentName] = useState("loadgen-01");
  const [multusNet, setMultusNet] = useState("");
  const [showMultusInput, setShowMultusInput] = useState(false);
  const [mintedTokenInfo, setMintedTokenInfo] = useState<{
    agentName: string;
    token: string;
    expiresAt: string;
  } | null>(null);

  const activeAgents = useMemo(
    () => (agents ?? []).filter((a) => a.provision_status !== "undeployed"),
    [agents],
  );
  const sortedAgents = useMemo(
    () =>
      [...activeAgents].sort(
        (a, b) => (isBuiltinAgent(a) ? 0 : 1) - (isBuiltinAgent(b) ? 0 : 1),
      ),
    [activeAgents],
  );

  const targetClusterId = selectedClusterId ?? null;
  const targetClusterOffline =
    targetClusterId != null &&
    connectivityStates[reachabilityKey("cluster", targetClusterId)]?.state ===
      "unreachable";

  return (
    <TooltipProvider>
      <div className="space-y-6">
        {/* Zero-SSH In-Cluster Agent + Remote SSH Host Bar */}
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div>
            <h3 className="text-sm font-semibold text-foreground">
              Benchmark Load Agents
            </h3>
            <p className="text-xs text-muted-foreground mt-0.5">
              Deploy a zero-SSH In-Cluster Agent pod directly inside any K8s /
              OpenShift cluster, or register an external Linux host.
            </p>
          </div>
          {canWrite && (
            <div className="flex items-center gap-2 flex-wrap">
              {targetClusterId != null && (
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="h-8 text-xs text-muted-foreground"
                  onClick={() => setShowMultusInput((v) => !v)}
                >
                  {showMultusInput ? (
                    <ChevronDown className="h-3.5 w-3.5 mr-1" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 mr-1" />
                  )}
                  Advanced networking (Multus VLAN)
                </Button>
              )}
              {targetClusterId != null && showMultusInput && (
                <Input
                  value={multusNet}
                  onChange={(e) => setMultusNet(e.target.value)}
                  placeholder="Multus net (e.g. f5-utils/ext-vlan)"
                  className="h-8 w-56 text-xs font-mono"
                />
              )}
              <Button
                size="sm"
                variant="default"
                className="h-8 text-xs gap-1.5"
                disabled={
                  targetClusterId == null ||
                  targetClusterOffline ||
                  deployInCluster.isPending
                }
                title={
                  targetClusterId == null
                    ? "Select a cluster in the top bar first"
                    : targetClusterOffline
                      ? "Selected cluster is unreachable"
                      : undefined
                }
                onClick={() => {
                  if (targetClusterId == null) return;
                  deployInCluster.mutate({
                    clusterId: targetClusterId,
                    data: {
                      forge_url: forgeUrl,
                      ...(multusNet.trim()
                        ? { multus_network: multusNet.trim() }
                        : {}),
                    },
                  });
                }}
              >
                {deployInCluster.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Rocket className="h-3.5 w-3.5" />
                )}
                Deploy In-Cluster Agent
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="h-8 text-xs gap-1.5"
                onClick={() => setRegisterOpen(true)}
              >
                <Plus className="h-3.5 w-3.5" />
                Register remote host
              </Button>
            </div>
          )}
        </div>

        {canWrite && (
          <RegisterRemoteHostDialog
            open={registerOpen}
            onClose={() => setRegisterOpen(false)}
            defaultProjectId={projectId}
          />
        )}

        {mintedTokenInfo && (
          <SectionCard
            title={`Scoped Agent Token — ${mintedTokenInfo.agentName}`}
            compact
            className="border-primary/40 bg-primary/5"
          >
            <div className="space-y-2 text-xs">
              <div className="flex items-center justify-between text-muted-foreground">
                <span>
                  Scoped{" "}
                  <code className="font-mono text-foreground">role=agent</code>{" "}
                  JWT (expires {mintedTokenInfo.expiresAt})
                </span>
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 text-xs"
                  onClick={() => setMintedTokenInfo(null)}
                >
                  Dismiss
                </Button>
              </div>
              <CodeBlock>{`FORGE_URL="${forgeUrl}" AGENT_TOKEN="${mintedTokenInfo.token}" AGENT_NAME="${mintedTokenInfo.agentName}" python3 forge_agent.py`}</CodeBlock>
            </div>
          </SectionCard>
        )}

        <RemoteHostsCard projectId={projectId} canWrite={canWrite} />

        {/* Agent list */}
        {isLoading ? (
          <SectionCard title="Registered test clients" compact>
            <div className="space-y-2">
              {[1, 2, 3].map((i) => (
                <Skeleton key={i} className="h-12 w-full" />
              ))}
            </div>
          </SectionCard>
        ) : activeAgents.length === 0 ? (
          <SectionCard title="Registered test clients">
            <div className="flex items-start gap-3">
              <Server className="h-5 w-5 text-muted-foreground mt-0.5 shrink-0" />
              <div className="flex-1">
                <p className="text-sm font-medium text-foreground mb-1">
                  No test clients registered
                </p>
                <p className="text-xs text-muted-foreground">
                  Deploy an In-Cluster Agent above (zero SSH) or register an
                  external Linux host.
                </p>
              </div>
            </div>
          </SectionCard>
        ) : (
          <SectionCard
            title={`${activeAgents.length} test ${activeAgents.length === 1 ? "client" : "clients"}`}
            compact
          >
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead>Status</TableHead>
                    <TableHead>Scope</TableHead>
                    <TableHead>Hostname</TableHead>
                    <TableHead>IP</TableHead>
                    <TableHead>Last heartbeat</TableHead>
                    <TableHead>Capabilities</TableHead>
                    <TableHead className="text-right">Actions</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {sortedAgents.map((agent) => {
                    const builtin = isBuiltinAgent(agent);
                    const tags = agent.tags as Record<string, unknown> | null;
                    const isInCluster =
                      tags?.mode === "incluster" ||
                      tags?.agent_mode === "incluster" ||
                      agent.infra === "kubernetes";
                    const scopeLabel =
                      agent.cluster_name ||
                      agent.project_name ||
                      (builtin ? "Local container" : "Global");

                    return (
                      <TableRow key={agent.id}>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            {builtin ? (
                              <Cpu className="h-4 w-4 text-info shrink-0" />
                            ) : agent.status === "connected" ? (
                              <Wifi className="h-4 w-4 text-success" />
                            ) : agent.status === "running" ? (
                              <Loader2 className="h-4 w-4 text-info animate-spin" />
                            ) : (
                              <WifiOff className="h-4 w-4 text-muted-foreground" />
                            )}
                            <span className="font-medium text-foreground">
                              {agent.name}
                            </span>
                            {builtin && (
                              <Badge
                                variant="info"
                                className="text-[10px] px-1.5 py-0"
                              >
                                Built-in • control/demo only
                              </Badge>
                            )}
                            {isInCluster && (
                              <Badge
                                variant="outline"
                                className="text-[10px] px-1.5 py-0 border-primary/40 text-primary"
                              >
                                In-Cluster
                              </Badge>
                            )}
                          </div>
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              agent.status === "connected"
                                ? "success"
                                : agent.status === "running"
                                  ? "info"
                                  : "muted"
                            }
                          >
                            {agent.status}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {scopeLabel}
                        </TableCell>
                        <TableCell className="font-mono text-xs text-muted-foreground">
                          {agent.hostname || "—"}
                        </TableCell>
                        <TableCell className="font-mono text-xs text-muted-foreground">
                          {agent.ip_address || "—"}
                        </TableCell>
                        <TableCell className="text-xs text-muted-foreground">
                          {agent.last_heartbeat ? (
                            <TimeAgo dateStr={agent.last_heartbeat} />
                          ) : (
                            "—"
                          )}
                        </TableCell>
                        <TableCell>
                          {agent.capabilities ? (
                            <div className="flex flex-wrap gap-1 max-w-[200px]">
                              {Object.entries(
                                agent.capabilities as Record<string, unknown>,
                              ).map(([k, v]) => (
                                <span
                                  key={k}
                                  className="px-1.5 py-0.5 bg-muted/60 border border-border rounded text-muted-foreground text-[10px]"
                                >
                                  {k}: {String(v)}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <span className="text-xs text-muted-foreground">
                              —
                            </span>
                          )}
                        </TableCell>
                        <TableCell className="text-right">
                          {canWrite && (
                            <div className="flex items-center justify-end gap-1">
                              {!builtin && (
                                <Button
                                  variant="ghost"
                                  size="icon"
                                  className="h-7 w-7 text-muted-foreground hover:text-primary"
                                  title="Mint scoped agent token"
                                  onClick={() =>
                                    mintToken.mutate(agent.id, {
                                      onSuccess: (res) =>
                                        setMintedTokenInfo({
                                          agentName: res.agent_name,
                                          token: res.token,
                                          expiresAt: res.expires_at,
                                        }),
                                    })
                                  }
                                >
                                  <KeyRound className="h-3.5 w-3.5" />
                                </Button>
                              )}
                              {isInCluster && agent.cluster_id != null ? (
                                <Button
                                  variant="ghost"
                                  size="icon"
                                  className="h-7 w-7 text-muted-foreground hover:text-destructive"
                                  title="Undeploy in-cluster agent"
                                  onClick={() => {
                                    if (
                                      confirm(
                                        `Undeploy in-cluster agent "${agent.name}"?`,
                                      )
                                    ) {
                                      undeployInCluster.mutate(
                                        agent.cluster_id!,
                                      );
                                    }
                                  }}
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </Button>
                              ) : (
                                <Button
                                  variant="ghost"
                                  size="icon"
                                  className="h-7 w-7 text-muted-foreground hover:text-destructive"
                                  disabled={builtin}
                                  onClick={() => {
                                    if (
                                      !builtin &&
                                      confirm(
                                        `Deregister agent "${agent.name}"?`,
                                      )
                                    ) {
                                      deleteAgent.mutate(agent.id);
                                    }
                                  }}
                                  title={
                                    builtin
                                      ? "Built-in agent cannot be deregistered"
                                      : "Deregister agent"
                                  }
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </Button>
                              )}
                            </div>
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

        {/* Concise Scoped-Token Reference (replaces legacy admin/localStorage prose) */}
        <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
          <div className="rounded-xl border border-border bg-card">
            <CollapsibleTrigger asChild>
              <button
                className="w-full flex items-center gap-2 px-6 py-4 text-sm font-semibold text-left text-foreground"
                aria-expanded={advancedOpen}
                data-testid="advanced-agent-accordion"
              >
                <Server className="h-4 w-4 text-muted-foreground shrink-0" />
                Advanced — connect a self-managed external agent
                <span className="text-xs text-muted-foreground font-normal ml-2">
                  Scoped agent tokens via /api/benchmarks/agents/&#123;id&#125;/token
                </span>
                <span className="ml-auto">
                  {advancedOpen ? (
                    <ChevronDown className="h-4 w-4 text-muted-foreground" />
                  ) : (
                    <ChevronRight className="h-4 w-4 text-muted-foreground" />
                  )}
                </span>
              </button>
            </CollapsibleTrigger>

            <CollapsibleContent>
              <div className="px-6 pb-5 space-y-3 text-xs text-muted-foreground">
                <div>
                  <p className="font-medium text-foreground mb-1">
                    Step 0 — Register Self-Managed Agent &amp; Mint Scoped Token
                  </p>
                  <p className="mb-2">
                    Never use user session tokens on load generators. Register a
                    self-managed agent below to mint a least-privilege{" "}
                    <code className="font-mono text-foreground">
                      role=agent
                    </code>{" "}
                    JWT restricted to heartbeats and result ingestion.
                  </p>
                  {canWrite && (
                    <div className="flex items-center gap-2 flex-wrap pt-1">
                      <Input
                        value={selfAgentName}
                        onChange={(e) => setSelfAgentName(e.target.value)}
                        placeholder="loadgen-01"
                        className="h-8 w-52 text-xs font-mono"
                      />
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-8 text-xs gap-1.5"
                        disabled={
                          !selfAgentName.trim() ||
                          registerSelfAgent.isPending ||
                          mintToken.isPending
                        }
                        onClick={async () => {
                          const created = await registerSelfAgent.mutateAsync({
                            name: selfAgentName.trim(),
                            project_id: projectId ?? undefined,
                            tags: { mode: "self_managed" },
                          });
                          const minted = await mintToken.mutateAsync(created.id);
                          setMintedTokenInfo({
                            agentName: minted.agent_name,
                            token: minted.token,
                            expiresAt: minted.expires_at,
                          });
                        }}
                      >
                        {registerSelfAgent.isPending || mintToken.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <KeyRound className="h-3.5 w-3.5" />
                        )}
                        Register &amp; Mint Token
                      </Button>
                    </div>
                  )}
                </div>
                <div>
                  <p className="font-medium text-foreground mb-1">
                    Step 1 — Launch forge_agent with Scoped Token
                  </p>
                  <CodeBlock>{`python3 -m pip install "aiperf==0.13.0" websockets requests\nFORGE_URL="${forgeUrl}" AGENT_TOKEN="${mintedTokenInfo?.token ?? "<scoped-agent-token>"}" AGENT_NAME="${mintedTokenInfo?.agentName ?? (selfAgentName.trim() || "loadgen-01")}" python3 forge_agent.py`}</CodeBlock>
                </div>
              </div>
            </CollapsibleContent>
          </div>
        </Collapsible>
      </div>
    </TooltipProvider>
  );
}
