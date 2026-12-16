import { apiClient } from "./client";

export type DataplaneMode =
  | "dpu_bf3_zerotrust"
  | "dpu_bf3_trusted"
  | "multus_dpdk"
  | "standard";

export type SecurityVerdict =
  | "403_TOOL_RBAC"
  | "403_EGRESS_DLP"
  | "429_LOOP_GUARD"
  | "401_UNAUTH"
  | "ARGUS_QUARANTINE"
  | "200_GOVERNED";

export interface SecurityPostureSummary {
  protected_agents_count: number;
  active_guardrails_count: number;
  blocked_calls_24h: number;
  loop_throttles_24h: number;
  isolated_clusters_count: number;
  active_argus_quarantines: number;
}

export interface ClusterSecurityPosture {
  id: number;
  name: string;
  provider: string;
  reachable: boolean;
  dataplane_mode: DataplaneMode;
  multus_nads: number;
  multus_nad_names: string[];
  vlans_count: number;
  fw_policies: number;
  net_policies: number;
  irules: number;
  persistence_profiles: number;
  mcp_persistence_profiles: number;
  ddos_enabled: boolean;
  egress_snat_count: number;
  discovered_agents_count: number;
}

export interface SecurityDecisionEvent {
  id: string;
  timestamp: string;
  cluster_id: number | null;
  cluster_name: string;
  verdict: SecurityVerdict;
  http_status: number;
  layer: string;
  caller_identity: string;
  target: string;
  session_id: string;
  raw_payload: Record<string, unknown>;
}

export interface SecurityPostureResponse {
  summary: SecurityPostureSummary;
  clusters: ClusterSecurityPosture[];
  recent_decisions: SecurityDecisionEvent[];
  updated_at: string;
}

export interface ArgusContainmentStep {
  key: "step1_detect" | "step2_correlate" | "step3_quarantine" | "step4_sever";
  title: string;
  detail: string;
  status: "completed" | "pending" | "simulated";
  timestamp: string;
}

export interface ArgusQuarantineRecord {
  event_id: string;
  timestamp: string;
  cluster_id: number | null;
  cluster_name: string;
  namespace: string;
  pod_name: string;
  node_name: string;
  dpu_id: string;
  detection_type: string;
  severity: "critical" | "high" | "warning";
  process_cmd: string;
  pool_name: string;
  active_sessions_reset: number;
  simulation: boolean;
  triggered_by: string;
  steps: ArgusContainmentStep[];
}

export interface ArgusStatusResponse {
  integration_status: "healthy" | "quarantine_active";
  posture: "nominal" | "containment_active";
  webhook_endpoint: string;
  webhook_auth: string;
  ttl_seconds: number;
  active_quarantines_count: number;
  quarantined_workloads: ArgusQuarantineRecord[];
  timeline_events: ArgusQuarantineRecord[];
  updated_at: string;
}

export interface ArgusAlertRequest {
  cluster_id?: number | null;
  cluster_name?: string;
  namespace?: string;
  pod_name: string;
  node_name?: string;
  dpu_id?: string;
  detection_type: string;
  severity?: "critical" | "high" | "warning";
  process_cmd?: string;
  pool_name?: string;
  active_sessions_reset?: number;
  simulation?: boolean;
}

export const securityApi = {
  getPosture: (clusterId?: number | null) =>
    apiClient
      .get<SecurityPostureResponse>("/api/security/posture", {
        params: clusterId != null ? { cluster_id: clusterId } : undefined,
      })
      .then((r) => r.data),

  getArgusStatus: (clusterId?: number | null) =>
    apiClient
      .get<ArgusStatusResponse>("/api/security/argus/status", {
        params: clusterId != null ? { cluster_id: clusterId } : undefined,
      })
      .then((r) => r.data),

  triggerArgusEvent: (payload: ArgusAlertRequest) =>
    apiClient
      .post<ArgusQuarantineRecord>("/api/security/argus/events", payload)
      .then((r) => r.data),

  resetArgus: (payload?: { cluster_id?: number | null; pod_name?: string }) =>
    apiClient
      .post<ArgusStatusResponse>("/api/security/argus/reset", payload ?? {})
      .then((r) => r.data),
};
