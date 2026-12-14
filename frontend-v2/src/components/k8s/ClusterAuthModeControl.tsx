import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { RoleGuard } from "@/components/layout/RoleGuard";
import { useRole } from "@/hooks/useRole";
import {
  useBootstrapServiceAccount,
  useRotateServiceAccount,
} from "@/hooks/k8s/useClusterCRUD";
import { cn } from "@/lib/utils";
import type {
  K8sCluster,
  SteadyStateAuthMode,
  SteadyStateMode,
} from "@/types";
import {
  AlertTriangle,
  KeyRound,
  Loader2,
  Radio,
  RefreshCw,
  ShieldCheck,
  FileKey2,
} from "lucide-react";

/**
 * Inspect base64-encoded or raw kubeconfig text in-memory (never logging secrets)
 * to detect ephemeral CLI exec plugins or short-lived OAuth session tokens.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function detectEphemeralKubeconfigExec(
  kubeconfigInput: string | null | undefined,
): string | null {
  if (!kubeconfigInput) return null;
  let yamlText = kubeconfigInput;
  if (!yamlText.includes("apiVersion:")) {
    try {
      const bin = atob(yamlText.trim());
      const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
      yamlText = new TextDecoder().decode(bytes);
    } catch {
      return null;
    }
  }

  const execMatch = yamlText.match(
    /\bcommand:\s*["']?([^\s"'\r\n]+)["']?/i,
  );
  if (execMatch?.[1]) {
    const bin = execMatch[1].split(/[/\\]/).pop() || "exec-plugin";
    if (/^aws$/i.test(bin) && /\bget-token\b/i.test(yamlText)) {
      return "aws eks get-token";
    }
    if (/^kubelogin$/i.test(bin)) {
      return "kubelogin get-token";
    }
    return bin;
  }
  if (/\btoken:\s*["']?sha256~/i.test(yamlText)) {
    return "oc oauth-token";
  }
  if (/\bauth-provider:\s*\r?\n\s*name:\s*["']?([a-z0-9_-]+)/i.test(yamlText)) {
    return "auth-provider";
  }
  return null;
}

const STEADY_STATE_OPTIONS: Array<{
  value: SteadyStateMode;
  title: string;
  badge?: string;
  description: string;
}> = [
  {
    value: "service_account",
    title: "Auto-Mint 24/7 K8s ServiceAccount Token",
    badge: "Default",
    description:
      "Default for reachable APIs — uses your SSO/admin session once to mint a cluster-scoped K8s token (bnk-forge-sa); survives 8h cloud SSO expiry with zero cloud IAM blast radius.",
  },
  {
    value: "outbound_agent",
    title: "Outbound Forge Agent (WSS :443)",
    badge: "Private / On-Prem",
    description:
      "Recommended for private VPCs, firewalled on-prem OpenShift & bare metal — uses kubelet-rotated in-cluster SA tokens, zero inbound :6443 ports or stored cluster tokens.",
  },
  {
    value: "keep_kubeconfig",
    title: "Keep Kubeconfig As-Is",
    description:
      "Stores supplied kubeconfig verbatim; warns if ephemeral CLI exec: auth (aws, kubelogin, gke-gcloud-auth-plugin, oc) is detected.",
  },
];

interface SteadyStateAuthSelectorProps {
  value: SteadyStateMode;
  onChange: (value: SteadyStateMode) => void;
  detectedEphemeralCommand?: string | null;
  compact?: boolean;
}

export function SteadyStateAuthSelector({
  value,
  onChange,
  detectedEphemeralCommand,
  compact = false,
}: SteadyStateAuthSelectorProps) {
  return (
    <div className="space-y-2" role="radiogroup" aria-label="Steady-State 24/7 Connection Mode">
      <div className="grid gap-2">
        {STEADY_STATE_OPTIONS.map((opt) => {
          const selected = value === opt.value;
          return (
            <button
              key={opt.value}
              type="button"
              role="radio"
              aria-checked={selected}
              data-testid={`steady-state-option-${opt.value}`}
              onClick={() => onChange(opt.value)}
              className={cn(
                "w-full text-left rounded-lg border transition-colors",
                compact ? "p-2.5" : "p-3",
                selected
                  ? "border-primary bg-primary/5 ring-1 ring-primary"
                  : "border-border hover:border-primary/40 hover:bg-muted/40",
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className={cn(
                      "h-3.5 w-3.5 rounded-full border flex items-center justify-center shrink-0",
                      selected ? "border-primary" : "border-muted-foreground/50",
                    )}
                  >
                    {selected && (
                      <span className="h-2 w-2 rounded-full bg-primary" />
                    )}
                  </span>
                  <span className="text-xs sm:text-sm font-medium text-foreground truncate">
                    {opt.title}
                  </span>
                </div>
                {opt.badge && (
                  <Badge
                    variant="outline"
                    className={cn(
                      "text-2xs px-1.5 py-0 shrink-0",
                      opt.value === "service_account"
                        ? "border-success/40 text-success bg-success/10"
                        : "border-info/40 text-info bg-info/10",
                    )}
                  >
                    {opt.badge}
                  </Badge>
                )}
              </div>
              <p className="text-xs text-muted-foreground mt-1 pl-5 leading-relaxed">
                {opt.description}
              </p>
            </button>
          );
        })}
      </div>

      {value === "keep_kubeconfig" && detectedEphemeralCommand && (
        <div
          data-testid="ephemeral-exec-warning"
          className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning"
        >
          <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
          <div>
            <span className="font-semibold">
              Ephemeral CLI auth detected ({detectedEphemeralCommand}):
            </span>{" "}
            this kubeconfig relies on short-lived session tokens that expire when
            your cloud SSO or CLI login ends. Select{" "}
            <strong>Auto-Mint 24/7 K8s ServiceAccount Token</strong> or{" "}
            <strong>Outbound Forge Agent</strong> for uninterrupted 24/7 access.
          </div>
        </div>
      )}
    </div>
  );
}

export type ClusterAuthSummaryLike = Pick<
  K8sCluster,
  | "id"
  | "name"
  | "is_protected"
  | "steady_state_auth_mode"
  | "ephemeral_exec_command"
  | "access_method"
  | "integration_status"
>;

function resolveAuthMode(cluster: ClusterAuthSummaryLike): SteadyStateAuthMode {
  if (cluster.steady_state_auth_mode) {
    return cluster.steady_state_auth_mode;
  }
  if (
    cluster.access_method === "outbound_agent" ||
    cluster.access_method === "operator" ||
    cluster.integration_status === "agent_connected" ||
    cluster.integration_status === "agent_disconnected"
  ) {
    return "outbound_agent";
  }
  return "static_kubeconfig";
}

interface ClusterAuthModeBadgeProps {
  cluster?: ClusterAuthSummaryLike | null;
  showActions?: boolean;
  className?: string;
}

export function ClusterAuthModeBadge({
  cluster,
  showActions = false,
  className,
}: ClusterAuthModeBadgeProps) {
  const { isAdmin } = useRole();
  const bootstrapMutation = useBootstrapServiceAccount();
  const rotateMutation = useRotateServiceAccount();

  if (!cluster) return null;

  const mode = resolveAuthMode(cluster);
  const canMutateThisCluster = !cluster.is_protected || isAdmin;

  const pillConfig: Record<
    SteadyStateAuthMode,
    {
      label: string;
      tooltip: string;
      classes: string;
      Icon: typeof ShieldCheck;
    }
  > = {
    outbound_agent: {
      label: "Outbound Agent",
      tooltip:
        "24/7 Outbound Forge Agent over WSS :443 (in-cluster kubelet-rotated SA, zero stored cluster tokens)",
      classes: "border-info/40 text-info bg-info/10",
      Icon: Radio,
    },
    service_account: {
      label: "24/7 SA Token",
      tooltip:
        "Cluster-scoped Kubernetes ServiceAccount bearer token (bnk-forge-sa) — survives cloud SSO expiry",
      classes: "border-success/40 text-success bg-success/10",
      Icon: ShieldCheck,
    },
    static_kubeconfig: {
      label: "Static Kubeconfig",
      tooltip: "Static client certificate or bearer token stored in encrypted kubeconfig",
      classes: "border-border text-muted-foreground bg-muted/50",
      Icon: FileKey2,
    },
    ephemeral_exec: {
      label: "Ephemeral Exec",
      tooltip: cluster.ephemeral_exec_command
        ? `Ephemeral CLI/SSO credential (${cluster.ephemeral_exec_command}) — expires with cloud SSO session`
        : "Ephemeral CLI/SSO credential — expires with cloud SSO session",
      classes: "border-warning/40 text-warning bg-warning/10",
      Icon: AlertTriangle,
    },
  };

  const { label, tooltip, classes, Icon } = pillConfig[mode];

  return (
    <span className={cn("inline-flex items-center gap-1.5 flex-wrap", className)}>
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="inline-flex">
              <Badge
                variant="outline"
                data-testid={`cluster-auth-pill-${mode}`}
                className={cn(
                  "text-2xs px-1.5 py-0.5 font-medium inline-flex items-center gap-1",
                  classes,
                )}
              >
                <Icon className="h-3 w-3 shrink-0" />
                <span>{label}</span>
              </Badge>
            </span>
          </TooltipTrigger>
          <TooltipContent className="max-w-xs text-xs">{tooltip}</TooltipContent>
        </Tooltip>
      </TooltipProvider>

      {showActions && canMutateThisCluster && (
        <RoleGuard require="operator">
          {mode === "ephemeral_exec" && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid={`upgrade-sa-btn-${cluster.id}`}
              disabled={bootstrapMutation.isPending}
              onClick={(e) => {
                e.stopPropagation();
                bootstrapMutation.mutate(cluster.id);
              }}
              className="h-6 px-2 text-2xs border-warning/40 text-warning hover:bg-warning/10"
              title="Mint a 24/7 cluster-scoped K8s ServiceAccount token (bnk-forge-sa) so access survives SSO expiry"
            >
              {bootstrapMutation.isPending ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <KeyRound className="h-3 w-3 mr-1" />
              )}
              Upgrade to 24/7 SA
            </Button>
          )}
          {mode === "service_account" && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              data-testid={`rotate-sa-btn-${cluster.id}`}
              disabled={rotateMutation.isPending}
              onClick={(e) => {
                e.stopPropagation();
                rotateMutation.mutate(cluster.id);
              }}
              className="h-6 px-2 text-2xs text-muted-foreground hover:text-foreground"
              title="Zero-downtime rotate the bnk-forge-sa ServiceAccount token"
            >
              {rotateMutation.isPending ? (
                <Loader2 className="h-3 w-3 mr-1 animate-spin" />
              ) : (
                <RefreshCw className="h-3 w-3 mr-1" />
              )}
              Rotate SA Token
            </Button>
          )}
        </RoleGuard>
      )}
    </span>
  );
}
