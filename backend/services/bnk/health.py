"""
BNK health analysis — builds the health dashboard response.

Analyses platform components (FLO, controller, CRD installer, analyzer),
data plane (TMM pods, CNE features), networking (gateways, VLANs,
listeners), security (firewall policies, iRules), and AI/intelligent LB.

Pure data transformation: takes the dict from ``fetch_all_bnk_data``
and returns a structured health dashboard dict.

Connectivity and integration context can be injected by the caller via the
``connectivity`` and ``integration`` keys in the input dict.  When absent,
defaults are derived from the fact that fetch_all_bnk_data succeeded.
"""

from datetime import UTC, datetime
from typing import Any

# Components whose absence (zero pods) is not a failure — they're optional or
# one-shot. Centralised here so FE-visible "show" logic and rollup exclusions
# stay in sync.
_OPTIONAL_COMPONENTS: frozenset[str] = frozenset({"analyzer", "crdInstaller", "aigatewayConsole"})

from services.bnk.helpers import (
    calc_severity,
    get_condition_message,
    has_condition,
    resource_name,
    rollup_severity,
    safe_get,
)
from services.bnk_pod_discovery import (
    detect_install_shape,
    pod_has_llm_gw_plugin,
    pod_is_completed,
    pod_is_healthy,
    pod_llm_gw_plugin_ready,
)

# ---------------------------------------------------------------------------
# Component explanations (user-facing)
# ---------------------------------------------------------------------------

COMPONENT_EXPLANATIONS: dict[str, str] = {
    "flo": "Manages network function lifecycle. Without it, no BNK pods can be created or updated.",
    "controller": "Translates Gateway API resources into data-plane configuration. If unhealthy, config changes won't reach TMM.",
    "crdInstaller": "Installs Custom Resource Definitions required by BNK. If incomplete, some resource types may be unavailable.",
    "analyzer": "Runs traffic analysis for intelligent load balancing. If unhealthy, AI-based traffic distribution is unavailable.",
    "aigatewayConsole": "Provides the AI Gateway management console (f5-aigateway-console). Optional unless CNEInstance spec.aiGateway.console is enabled.",
    "llmGwPlugin": "Runs the LLM Gateway sidecar plugin (llm-gw-plugin) inside f5-tmm data-plane pods.",
    "tmm": "Processes all network traffic (Traffic Management Microkernel). If unhealthy, traffic routing stops.",
    "gateways": "Kubernetes Gateway API entry point. If unhealthy, no ingress traffic is processed.",
    "vlans": "Provides L2 network segmentation for BNK traffic. If unhealthy, network isolation is broken.",
    "infra": "Underlay network & IPAM infrastructure. If unhealthy, TMM has no external network interfaces or self-IPs.",
    "irules": "Programmable traffic steering rules. If not accepted, custom traffic logic won't execute.",
}


# ---------------------------------------------------------------------------
# Internal helpers (promoted from nested functions for testability)
# ---------------------------------------------------------------------------


def _feature_enabled(spec_dict: Any, key: str) -> bool:
    """Check if a CNE feature flag is enabled in a spec dict."""
    if not isinstance(spec_dict, dict):
        return False
    val = spec_dict.get(key)
    if isinstance(val, dict):
        return bool(val.get("enabled"))
    return bool(val)


def _pod_issue_summary(pod: dict) -> str:
    """Return a human-readable issue string for an unhealthy pod."""
    phase = pod.get("phase", "Unknown")
    for c in pod.get("containers", []):
        state = c.get("state", "unknown")
        name = c.get("name", "?")
        if state == "waiting":
            return f"Container '{name}' waiting"
        if state == "terminated":
            return f"Container '{name}' terminated"
        if not c.get("ready"):
            restarts = c.get("restartCount", 0)
            if restarts > 5:
                return f"CrashLoopBackOff — {restarts} restarts"
            return f"Container '{name}' not ready"
    if phase != "Running":
        return f"Pod phase: {phase}"
    return ""


def _pod_details(
    pod: dict,
    nodes_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract display-friendly details from a pod dict."""
    containers = pod.get("containers", [])
    total_restarts = sum(c.get("restartCount", 0) for c in containers)
    ready_count = sum(1 for c in containers if c.get("ready"))
    node_name = pod.get("nodeName")
    node_info = nodes_by_name.get(node_name) if nodes_by_name and node_name else None
    return {
        "podName": pod.get("name", ""),
        "namespace": pod.get("namespace", ""),
        "nodeName": node_name,
        "nodeZone": node_info.get("zone") if node_info else None,
        "nodeInstanceType": node_info.get("instance_type") if node_info else None,
        "hostIP": pod.get("hostIP"),
        "phase": pod.get("phase", "Unknown"),
        "restartCount": total_restarts,
        "containersReady": f"{ready_count}/{len(containers)}",
        "issue": _pod_issue_summary(pod),
    }


def _build_component_health(
    component_key: str,
    pods: list[dict],
    healthy_pods: list[dict],
    severity: str,
    nodes_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build enriched component health with explanation, pod details, and actions."""
    explanation = COMPONENT_EXPLANATIONS.get(component_key, "")
    pod_detail_list = [_pod_details(p, nodes_by_name) for p in pods]

    # Use set of ids for O(1) membership test instead of O(n) list scan
    healthy_ids = {id(p) for p in healthy_pods}
    unhealthy = [p for p in pods if id(p) not in healthy_ids]

    # Build remediation actions based on severity
    actions: list[dict[str, str]] = []
    target_pod = unhealthy[0] if (severity in ("warning", "critical") and unhealthy) else (pods[0] if pods else None)
    if target_pod:
        pod_name = target_pod.get("name", "")
        pod_ns = target_pod.get("namespace", "")
        actions.append({"label": "View Logs", "action": "view_logs", "target": pod_name, "namespace": pod_ns})
        if severity in ("warning", "critical") and unhealthy:
            actions.append({"label": "Restart Pod", "action": "restart_pod", "target": pod_name, "namespace": pod_ns})
        actions.append({"label": "Describe", "action": "describe", "target": pod_name, "namespace": pod_ns})

    # Placement context: namespaces, nodes, and availability zones the
    # component's pods run in. Empty when RBAC hides nodes or pods lack
    # node assignment — the UI degrades gracefully.
    namespaces = sorted({p.get("namespace") for p in pods if p.get("namespace")})
    nodes = sorted({p.get("nodeName") for p in pods if p.get("nodeName")})
    zones = sorted(
        {(nodes_by_name or {}).get(p.get("nodeName"), {}).get("zone") for p in pods if p.get("nodeName")} - {None}
    )

    return {
        "explanation": explanation,
        "podDetails": pod_detail_list,
        "remediationActions": actions,
        "namespaces": namespaces,
        "nodes": nodes,
        "zones": zones,
    }


def _derive_spec_feature_flags(spec: dict) -> dict[str, bool]:
    """Derive feature flags from a CNEInstance spec by inspecting live keys.

    A key is treated as a feature flag when its value is a dict that contains
    an 'enabled' sub-key. This is the authoritative derivation — it surfaces
    any feature present in the live spec, including coreCollection and
    envDiscovery which were previously dropped by hardcoded key lists.
    """
    return {key: bool(val.get("enabled")) for key, val in spec.items() if isinstance(val, dict) and "enabled" in val}


def _extract_cne_features(cneinstances: list[dict]) -> dict[str, Any]:
    """Extract CNE feature flags from the first CNEInstance (if any)."""
    if not cneinstances:
        return {}
    cne = cneinstances[0]
    spec = cne.get("spec") if isinstance(cne.get("spec"), dict) else {}
    features: dict[str, Any] = {
        "name": safe_get(cne, "metadata", "name", default=""),
        **_derive_spec_feature_flags(spec),
    }
    ai_gw = spec.get("aiGateway")
    if isinstance(ai_gw, dict):
        console = ai_gw.get("console")
        if isinstance(console, dict) and "enabled" in console:
            features["aiGatewayConsole"] = bool(console.get("enabled"))
    return features


# ---------------------------------------------------------------------------
# Section builders (keep analyze_health readable)
# ---------------------------------------------------------------------------


def _crd_installer_severity(
    pods: list[dict],
    job: dict | None,
) -> tuple[str, bool]:
    """
    Determine CRD installer severity and whether it should enter the rollup.

    Three states:
    - Never installed: no Job + no pods → severity "unknown", exclude from rollup.
    - Succeeded (steady state): Job.succeeded > 0 OR pods present and completed →
      severity "healthy", exclude from rollup (one-shot, GC'd pods are normal).
    - Installing (transient): Job.active > 0, succeeded == 0 → severity "unknown"
      (pending), exclude from rollup but mark pending so FE can show a card.
    - Failed: Job.failed > 0, succeeded == 0 → severity "critical", INCLUDE in rollup.

    Returns (severity, include_in_rollup).
    """
    has_completed_pods = any(pod_is_completed(p) for p in pods)
    has_healthy_pods = any(pod_is_healthy(p) for p in pods)

    if job is None:
        # No Job resource exists — truly never installed, or namespace not visible.
        if has_completed_pods or has_healthy_pods:
            # Pods visible without a Job: treat as succeeded (legacy/operator-managed).
            return "healthy", False
        return "unknown", False

    succeeded = job.get("succeeded", 0)
    failed = job.get("failed", 0)
    active = job.get("active", 0)

    if succeeded > 0 or has_completed_pods:
        # Job completed successfully; pods may be GC'd.
        return "healthy", False

    if failed > 0:
        # Job exists but has recorded failures and no success — real failure.
        return "critical", True

    if active > 0:
        # Job is actively running — install in progress.
        return "unknown", False

    # Job exists but all counters are 0 (very brief post-create window or
    # completed before kube controller wrote status). Treat as pending.
    return "unknown", False


def _build_platform_health(
    classified: dict[str, list],
    crd_installer_job: dict | None = None,
    install_shape: str = "unknown",
    nodes_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the platform health section (FLO, controller, CRD installer, analyzer, AI gateway console)."""
    sections = {
        "flo": ("flo", pod_is_healthy),
        "controller": ("controller", pod_is_healthy),
        "crdInstaller": ("crd_installer", lambda p: pod_is_completed(p) or pod_is_healthy(p)),
        "analyzer": ("analyzer", pod_is_healthy),
        "aigatewayConsole": ("aigateway_console", pod_is_healthy),
    }
    platform: dict[str, Any] = {"severity": "unknown"}
    rollup_inputs: list[str] = []
    for key, (pod_key, health_fn) in sections.items():
        pods = classified.get(pod_key, [])
        healthy = [p for p in pods if health_fn(p)]
        count_key = "completed" if key == "crdInstaller" else "running"

        if key == "crdInstaller":
            sev, include_in_rollup = _crd_installer_severity(pods, crd_installer_job)
            platform[key] = {
                "total": len(pods),
                count_key: len(healthy),
                "severity": sev,
                **_build_component_health(key, pods, healthy, sev, nodes_by_name),
            }
            if include_in_rollup:
                rollup_inputs.append(sev)
            continue

        sev = calc_severity(len(healthy), len(pods))
        platform[key] = {
            "total": len(pods),
            count_key: len(healthy),
            "severity": sev,
            **_build_component_health(key, pods, healthy, sev, nodes_by_name),
        }

        # Analyzer and AI Gateway console are optional; their absence shouldn't degrade rollup.
        if key in _OPTIONAL_COMPONENTS and len(pods) == 0:
            continue
        # FLO is optional when the install shape isn't FLO-based (e.g. direct
        # helm install) — a genuinely absent FLO isn't a failure there, mirror
        # the analyzer/crdInstaller optional-when-absent guard above.
        if key == "flo" and install_shape != "flo" and len(pods) == 0:
            continue
        rollup_inputs.append(sev)

    platform["severity"] = rollup_severity(rollup_inputs) if rollup_inputs else "unknown"
    return platform


def _build_data_plane_health(
    classified: dict[str, list],
    cneinstances: list[dict],
    nodes_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the data plane health section (TMM pods, llm-gw-plugin sidecars, CNE features)."""
    tmm_pods = classified.get("tmm", [])
    tmm_running = [p for p in tmm_pods if pod_is_healthy(p)]
    tmm_containers_total = sum(len(p.get("containers", [])) for p in tmm_pods)
    tmm_containers_ready = sum(sum(1 for c in p.get("containers", []) if c.get("ready")) for p in tmm_pods)
    tmm_restarts = sum(sum(c.get("restartCount", 0) for c in p.get("containers", [])) for p in tmm_pods)

    llm_gw_pods = [p for p in tmm_pods if pod_has_llm_gw_plugin(p)]
    llm_gw_ready = [p for p in llm_gw_pods if pod_llm_gw_plugin_ready(p)]
    llm_gw_sev = calc_severity(len(llm_gw_ready), len(llm_gw_pods)) if llm_gw_pods else "unknown"

    tmm_sev = calc_severity(len(tmm_running), len(tmm_pods))
    return {
        "severity": tmm_sev,
        "tmm": {
            "pods": len(tmm_pods),
            "running": len(tmm_running),
            "containersTotal": tmm_containers_total,
            "containersReady": tmm_containers_ready,
            "totalRestarts": tmm_restarts,
            "severity": tmm_sev,
            "llmGwPlugin": {
                "podsWithPlugin": len(llm_gw_pods),
                "ready": len(llm_gw_ready),
                "severity": llm_gw_sev,
                "explanation": COMPONENT_EXPLANATIONS.get("llmGwPlugin", ""),
            },
            **_build_component_health("tmm", tmm_pods, tmm_running, tmm_sev, nodes_by_name),
        },
        "cneInstance": _extract_cne_features(cneinstances),
    }


def _gateway_ext_healthy(resource: dict) -> bool:
    """Evaluate Accepted/Programmed/Ready conditions on GatewaySettings or EgressGateway."""
    conds = safe_get(resource, "status", "conditions", default=None)
    if not isinstance(conds, list) or not conds:
        return True
    if (
        has_condition(resource, "Accepted", "False")
        or has_condition(resource, "Programmed", "False")
        or has_condition(resource, "Ready", "False")
    ):
        return False
    return has_condition(resource, "Programmed") or has_condition(resource, "Accepted") or has_condition(resource, "Ready")


def _build_networking_health(resources: dict[str, list]) -> dict[str, Any]:
    """Build the networking health section (gateways, VLANs/Infra, listeners, routes)."""
    gateways = resources.get("gateway", [])
    vlans = resources.get("f5spkvlan", [])
    infras = resources.get("infra", [])
    gatewaysettings = resources.get("gatewaysettings", [])
    egressgateways = resources.get("egressgateway", [])

    gw_programmed = [g for g in gateways if has_condition(g, "Programmed")]
    gw_accepted = [g for g in gateways if has_condition(g, "Accepted")]
    vlans_programmed = [v for v in vlans if has_condition(v, "Programmed")]
    infras_programmed = [i for i in infras if has_condition(i, "Programmed") or has_condition(i, "Ready")]
    gs_healthy = [gs for gs in gatewaysettings if _gateway_ext_healthy(gs)]
    eg_healthy = [eg for eg in egressgateways if _gateway_ext_healthy(eg)]

    total_listeners = sum(len(safe_get(g, "spec", "listeners", default=[]) or []) for g in gateways)

    gw_sev = calc_severity(len(gw_programmed), len(gateways))
    vlan_sev = calc_severity(len(vlans_programmed), len(vlans))
    infra_sev = calc_severity(len(infras_programmed), len(infras)) if infras else "unknown"
    gs_sev = calc_severity(len(gs_healthy), len(gatewaysettings)) if gatewaysettings else "unknown"
    eg_sev = calc_severity(len(eg_healthy), len(egressgateways)) if egressgateways else "unknown"

    infra_vrfs = sum(len(safe_get(i, "spec", "vrfs", default=[]) or []) for i in infras)
    infra_vxlans = sum(
        (len(safe_get(i, "spec", "vxlans", default=[]) or []) or (1 if safe_get(i, "spec", "vxlan") else 0))
        for i in infras
    )
    infra_routes = sum(len(safe_get(i, "spec", "staticRoutes", default=[]) or []) for i in infras)
    infra_attachments = sum(len(safe_get(i, "spec", "networkAttachments", default=[]) or []) for i in infras)
    gs_snat_pools = sum(
        len(safe_get(gs, "spec", "sourceNATPools", default=[]) or [])
        + len(safe_get(gs, "spec", "snatPools", default=[]) or [])
        for gs in gatewaysettings
    )
    gs_egress_configs = sum(len(safe_get(gs, "spec", "egressConfigs", default=[]) or []) for gs in gatewaysettings)

    networking: dict[str, Any] = {
        "severity": "unknown",
        "gateways": {
            "total": len(gateways),
            "programmed": len(gw_programmed),
            "accepted": len(gw_accepted),
            "severity": gw_sev,
            "explanation": COMPONENT_EXPLANATIONS.get("gateways", ""),
            "addresses": [
                a.get("value", "") if isinstance(a, dict) else str(a)
                for g in gateways
                for a in (safe_get(g, "status", "addresses", default=[]) or [])
            ],
        },
        "vlans": {
            "total": len(vlans),
            "programmed": len(vlans_programmed),
            "severity": vlan_sev,
            "explanation": COMPONENT_EXPLANATIONS.get("vlans", ""),
            "details": [
                {
                    "name": resource_name(v),
                    "programmed": has_condition(v, "Programmed"),
                    "interfaces": safe_get(v, "spec", "interfaces", default=[]) or [],
                    "selfIPs": safe_get(v, "spec", "selfip_v4s", default=[]) or [],
                    "mtu": safe_get(v, "spec", "mtu"),
                }
                for v in vlans
            ],
        },
        "infra": {
            "total": len(infras),
            "programmed": len(infras_programmed),
            "severity": infra_sev,
            "explanation": COMPONENT_EXPLANATIONS.get("infra", ""),
            "details": [
                {
                    "name": resource_name(i),
                    "programmed": has_condition(i, "Programmed") or has_condition(i, "Ready"),
                    "networks": len(safe_get(i, "spec", "networks", default=[]) or []),
                    "ipams": len(safe_get(i, "spec", "ipams", default=[]) or []),
                    "vrfs": len(safe_get(i, "spec", "vrfs", default=[]) or []),
                    "vxlan": (
                        len(safe_get(i, "spec", "vxlans", default=[]) or [])
                        or (1 if safe_get(i, "spec", "vxlan") else 0)
                    ),
                    "staticRoutes": len(safe_get(i, "spec", "staticRoutes", default=[]) or []),
                    "networkAttachments": len(safe_get(i, "spec", "networkAttachments", default=[]) or []),
                }
                for i in infras
            ],
        },
        "gatewaySettings": len(gatewaysettings),
        "gatewaySettingsHealth": {
            "total": len(gatewaysettings),
            "healthy": len(gs_healthy),
            "accepted": sum(1 for gs in gatewaysettings if has_condition(gs, "Accepted")),
            "programmed": sum(1 for gs in gatewaysettings if has_condition(gs, "Programmed")),
            "severity": gs_sev,
            "details": [
                {
                    "name": resource_name(gs),
                    "accepted": has_condition(gs, "Accepted"),
                    "programmed": has_condition(gs, "Programmed"),
                    "healthy": _gateway_ext_healthy(gs),
                    "sourceNATPools": len(safe_get(gs, "spec", "sourceNATPools", default=[]) or []),
                    "egressConfigs": len(safe_get(gs, "spec", "egressConfigs", default=[]) or []),
                    "error": get_condition_message(gs, "Accepted") or get_condition_message(gs, "Programmed") or None,
                }
                for gs in gatewaysettings
            ],
        },
        "egressGateways": len(egressgateways),
        "egressGatewaysHealth": {
            "total": len(egressgateways),
            "healthy": len(eg_healthy),
            "accepted": sum(1 for eg in egressgateways if has_condition(eg, "Accepted")),
            "programmed": sum(1 for eg in egressgateways if has_condition(eg, "Programmed")),
            "severity": eg_sev,
            "details": [
                {
                    "name": resource_name(eg),
                    "accepted": has_condition(eg, "Accepted"),
                    "programmed": has_condition(eg, "Programmed"),
                    "healthy": _gateway_ext_healthy(eg),
                    "error": get_condition_message(eg, "Accepted") or get_condition_message(eg, "Programmed") or None,
                }
                for eg in egressgateways
            ],
        },
        "listeners": total_listeners,
        "httpRoutes": len(resources.get("httproute", [])),
        "vrfs": len(resources.get("vrf", [])) + infra_vrfs,
        "vxlans": len(resources.get("vxlan", [])) + infra_vxlans,
        "networkAttachments": infra_attachments,
        "staticRoutes": len(resources.get("f5spkstaticroute", [])) + infra_routes,
        "snatPools": len(resources.get("f5spksnatpool", [])) + gs_snat_pools,
        "egressConfigs": len(resources.get("f5spkegress", [])) + gs_egress_configs,
    }
    rollup_inputs: list[str] = []
    if gateways:
        rollup_inputs.append(gw_sev)
    if vlans:
        rollup_inputs.append(vlan_sev)
    elif infras:
        rollup_inputs.append(infra_sev)
    if gatewaysettings:
        rollup_inputs.append(gs_sev)
    if egressgateways:
        rollup_inputs.append(eg_sev)
    networking["severity"] = rollup_severity(rollup_inputs) if rollup_inputs else "healthy"
    return networking


def _build_security_health(resources: dict[str, list]) -> dict[str, Any]:
    """Build the security health section (firewall, iRules, policies, AppPolicy)."""
    irules = resources.get("f5bigcneirule", [])
    fwpolicies = resources.get("f5bigfwpolicy", [])
    secpolicies = resources.get("secpolicy", []) + resources.get("bnksecpolicy", [])
    netpolicies = resources.get("netpolicy", []) + resources.get("bnknetpolicy", [])
    apppolicies = resources.get("apppolicy", [])

    irules_accepted = [ir for ir in irules if has_condition(ir, "Accepted")]
    irules_programmed = [ir for ir in irules if has_condition(ir, "Programmed")]

    security_h: dict[str, Any] = {
        "severity": "unknown",
        "firewallPolicies": len(fwpolicies),
        "securityPolicies": len(secpolicies),
        "networkPolicies": len(netpolicies),
        "appPolicies": len(apppolicies),
        "addressLists": len(resources.get("f5bigcneaddresslist", [])),
        "portLists": len(resources.get("f5bigcneportlist", [])),
        "irules": {
            "total": len(irules),
            "accepted": len(irules_accepted),
            "programmed": len(irules_programmed),
            "severity": calc_severity(len(irules_accepted), len(irules)),
            "explanation": COMPONENT_EXPLANATIONS.get("irules", ""),
            "details": [
                {
                    "name": resource_name(ir),
                    "accepted": has_condition(ir, "Accepted"),
                    "programmed": has_condition(ir, "Programmed"),
                    "error": get_condition_message(ir, "Accepted") if not has_condition(ir, "Accepted") else None,
                }
                for ir in irules
            ],
        },
    }
    if irules:
        security_h["severity"] = security_h["irules"]["severity"]
    elif fwpolicies or secpolicies or netpolicies or apppolicies:
        security_h["severity"] = "healthy"

    return security_h


def _build_ai_health(
    resources: dict[str, list],
    _cne_features: dict[str, Any],
    classified: dict[str, list] | None = None,
) -> dict[str, Any]:
    """Build the AI / intelligent LB and BNK 2.4.1 LLM Gateway health section."""
    analyzers = resources.get("f5biganalyzer", [])
    f5epps = resources.get("f5epp", [])
    inferencepools = resources.get("inferencepool", [])

    # BNK 2.4.1 AI Governance & LLM Gateway CRDs
    apppolicies = resources.get("apppolicy", [])
    aigatewayprofiles = resources.get("aigatewayprofile", [])
    aimodels = resources.get("aimodel", [])
    aiproviders = resources.get("aiprovider", [])
    aitenants = resources.get("aitenant", [])
    aicredentials = resources.get("aicredential", [])
    aigateways = resources.get("aigateway", [])

    tmm_pods = (classified or {}).get("tmm", [])
    console_pods = (classified or {}).get("aigateway_console", [])
    llm_gw_pods = [p for p in tmm_pods if pod_has_llm_gw_plugin(p)]
    llm_gw_ready = [p for p in llm_gw_pods if pod_llm_gw_plugin_ready(p)]
    console_running = [p for p in console_pods if pod_is_healthy(p)]

    ai_health: dict[str, Any] = {
        # Informational-only section. Optional AI config presence must not drive severity.
        "severity": "unknown",
        "analyzers": len(analyzers),
        "f5epps": len(f5epps),
        "inferencePools": len(inferencepools),
        "appPolicies": len(apppolicies),
        "aiGatewayProfiles": len(aigatewayprofiles),
        "aiModels": len(aimodels),
        "aiProviders": len(aiproviders),
        "aiTenants": len(aitenants),
        "aiCredentials": len(aicredentials),
        "aiGateways": len(aigateways),
        "llmGatewayEnabled": bool(_cne_features.get("aiGateway")),
        "llmGatewayConsoleEnabled": bool(_cne_features.get("aiGatewayConsole")),
        "llmGwPluginPods": len(llm_gw_pods),
        "llmGwPluginReady": len(llm_gw_ready),
        "aigatewayConsolePods": len(console_pods),
        "aigatewayConsoleRunning": len(console_running),
        "analyzerDetails": [
            {
                "name": safe_get(a, "metadata", "name", default=""),
                "namespace": safe_get(a, "metadata", "namespace", default=""),
                "schedule": safe_get(a, "spec", "schedule", "every", default=""),
            }
            for a in analyzers
        ],
        "inferencePoolDetails": [
            {
                "name": safe_get(ip, "metadata", "name", default=""),
                "namespace": safe_get(ip, "metadata", "namespace", default=""),
                "targetPorts": [
                    p["number"]
                    for p in safe_get(ip, "spec", "targetPorts", default=[]) or []
                    if isinstance(p, dict) and isinstance(p.get("number"), int)
                ],
                "endpointPicker": safe_get(ip, "spec", "endpointPickerRef", "name", default=""),
            }
            for ip in inferencepools
        ],
        "aiGatewayProfileDetails": [
            {
                "name": safe_get(p, "metadata", "name", default=""),
                "namespace": safe_get(p, "metadata", "namespace", default=""),
                "programmed": has_condition(p, "Programmed")
                or has_condition(p, "Accepted")
                or has_condition(p, "Ready"),
            }
            for p in aigatewayprofiles
        ],
        "aiModelDetails": [
            {
                "name": safe_get(m, "metadata", "name", default=""),
                "namespace": safe_get(m, "metadata", "namespace", default=""),
                "modelName": safe_get(m, "spec", "modelName", default=safe_get(m, "spec", "model", default="")),
                "provider": (
                    safe_get(m, "spec", "providerRef", "name", default="")
                    if isinstance(safe_get(m, "spec", "providerRef"), dict)
                    else str(safe_get(m, "spec", "provider", default="") or "")
                ),
            }
            for m in aimodels
        ],
        "aiProviderDetails": [
            {
                "name": safe_get(pr, "metadata", "name", default=""),
                "namespace": safe_get(pr, "metadata", "namespace", default=""),
                "type": safe_get(pr, "spec", "type", default=safe_get(pr, "spec", "providerType", default="")),
                "endpoint": safe_get(pr, "spec", "endpoint", default=safe_get(pr, "spec", "baseUrl", default="")),
            }
            for pr in aiproviders
        ],
        "aiTenantDetails": [
            {
                "name": safe_get(t, "metadata", "name", default=""),
                "namespace": safe_get(t, "metadata", "namespace", default=""),
            }
            for t in aitenants
        ],
    }
    return ai_health


# ---------------------------------------------------------------------------
# Connectivity / integration status
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_connectivity_status(data: dict[str, Any]) -> dict[str, Any]:
    """Build cluster connectivity status.

    Callers that already performed a reachability probe should pass the
    result in ``data["connectivity"]``.  Otherwise we infer "connected"
    from the fact that ``fetch_all_bnk_data`` succeeded and produced data.
    """
    injected = data.get("connectivity")
    if isinstance(injected, dict):
        return {
            "status": injected.get("status", "connected"),
            "message": injected.get("message", "Kubernetes API is accessible"),
            "checkedAt": injected.get("checkedAt") or _utc_now_iso(),
        }
    return {
        "status": "connected",
        "message": "Kubernetes API is accessible",
        "checkedAt": _utc_now_iso(),
    }


def _build_integration_status(data: dict[str, Any]) -> dict[str, Any]:
    """Build BNK integration status (operator / CWC / license context).

    Callers should pass a pre-computed ``data["integration"]`` dict built
    from the linked ``ConnectedOperator`` record.  When absent we return a
    kubeconfig-mode default (healthy, because the dashboard is reachable via
    kubeconfig and that is a supported operational mode).
    """
    injected = data.get("integration")
    if isinstance(injected, dict):
        return {
            "status": injected.get("status", "unknown"),
            "operatorConnected": injected.get("operatorConnected", False),
            "operatorMode": injected.get("operatorMode", "kubeconfig"),
            "operatorVersion": injected.get("operatorVersion"),
            "lastSeen": injected.get("lastSeen"),
            "message": injected.get("message", ""),
        }
    return {
        "status": "healthy",
        "operatorConnected": False,
        "operatorMode": "kubeconfig",
        "operatorVersion": None,
        "lastSeen": None,
        "message": "Cluster managed via kubeconfig",
    }


# ---------------------------------------------------------------------------
# Main analysis
# ---------------------------------------------------------------------------


def _collect_env_map(pods: list[dict], cne_env: Any) -> tuple[dict[str, str], bool]:
    """Extract env var map from CNEInstance spec env and/or pod/container dicts."""
    merged: dict[str, str] = {}
    inspected = False

    def _ingest(raw_env: Any) -> None:
        nonlocal inspected
        if isinstance(raw_env, dict):
            inspected = True
            for k, v in raw_env.items():
                if v is not None:
                    merged[str(k)] = str(v)
        elif isinstance(raw_env, list):
            inspected = True
            for item in raw_env:
                if isinstance(item, dict) and item.get("name"):
                    merged[str(item["name"])] = str(item.get("value") or "")

    if cne_env is not None:
        _ingest(cne_env)
    for pod in pods:
        if not isinstance(pod, dict):
            continue
        if "env" in pod:
            _ingest(pod.get("env"))
        for ctr in pod.get("containers") or []:
            if isinstance(ctr, dict) and "env" in ctr:
                _ingest(ctr.get("env"))
    return merged, inspected


def _build_quirk_diagnostics(
    resources: dict[str, list],
    classified: dict[str, list],
    cneinstances: list[dict],
) -> list[dict[str, str]]:
    """Surface BNK 2.4.3 controller/TMM env-var configuration quirks."""
    cne_spec = cneinstances[0].get("spec") if cneinstances and isinstance(cneinstances[0].get("spec"), dict) else {}
    ctrl_cne_env = safe_get(cne_spec, "advanced", "cneController", "env")
    tmm_cne_env = safe_get(cne_spec, "advanced", "tmm", "env")

    ctrl_env, ctrl_inspected = _collect_env_map(classified.get("controller", []), ctrl_cne_env)
    tmm_env, tmm_inspected = _collect_env_map(classified.get("tmm", []), tmm_cne_env)

    diagnostics: list[dict[str, str]] = []
    has_f5_gw_crs = any(
        resources.get(k)
        for k in ("infra", "gatewaysettings", "egressgateway", "secpolicy", "netpolicy", "apppolicy", "l4route_24")
    )
    if has_f5_gw_crs and (ctrl_inspected or bool(cneinstances)):
        if ctrl_env.get("USE_GATEWAY_SETTINGS", "").strip().lower() != "true":
            diagnostics.append(
                {
                    "code": "missing_use_gateway_settings",
                    "severity": "warning",
                    "component": "controller",
                    "message": (
                        "gateway.k8s.f5.com CRs exist without USE_GATEWAY_SETTINGS=true on f5-cne-controller; "
                        "BNK 2.4+ GatewaySettings/Infra policies will not be reconciled."
                    ),
                }
            )

    has_routes_or_bgp = bool(
        resources.get("f5spkstaticroute")
        or any(safe_get(i, "spec", "staticRoutes") for i in resources.get("infra", []))
        or resources.get("globalroutingconfig")
        or resources.get("routingconfig")
        or resources.get("routingtemplate")
    )
    if has_routes_or_bgp and (tmm_inspected or bool(cneinstances)):
        tmm_routes_val = tmm_env.get("TMM_K8S_ROUTES", "").strip().lower()
        if not tmm_routes_val or tmm_routes_val in ("false", "0", "disabled", "no", "none", "null"):
            diagnostics.append(
                {
                    "code": "missing_tmm_k8s_routes",
                    "severity": "warning",
                    "component": "tmm",
                    "message": (
                        "Static routes or BGP routing CRs exist without TMM_K8S_ROUTES enabled on f5-tmm; "
                        "route programming into TMM/ZebOS may be skipped."
                    ),
                }
            )
    return diagnostics


def _extract_cne_manifest_summary(cnemanifests: list[dict], cneinstances: list[dict]) -> dict[str, Any] | None:
    """Summarize CNEManifest BOM (version, chart/image counts, key component versions) if present."""
    valid = [m for m in cnemanifests if isinstance(m, dict)]
    if not valid:
        return None
    desired_ver = safe_get(cneinstances[0], "spec", "manifestVersion", default="") if cneinstances else ""
    chosen = next(
        (m for m in valid if desired_ver and str(safe_get(m, "spec", "version", default="")) == str(desired_ver)),
        valid[-1],
    )
    spec = chosen.get("spec") if isinstance(chosen.get("spec"), dict) else {}
    charts = spec.get("charts") or spec.get("helmCharts") or spec.get("helm_charts") or []
    images = spec.get("images") or spec.get("dockerImages") or spec.get("docker_images") or []
    key_versions: dict[str, str] = {}
    for entry in [*(charts if isinstance(charts, list) else []), *(images if isinstance(images, list) else [])]:
        if not isinstance(entry, dict):
            continue
        ename = str(entry.get("name") or "")
        ever = str(entry.get("version") or "")
        short_name = ename.rsplit("/", 1)[-1]
        if short_name in ("f5-lifecycle-operator", "f5ingress", "f5-tmm", "tmm-img", "f5-ipam-controller") and ever:
            key_versions[short_name] = ever
    return {
        "name": resource_name(chosen),
        "version": str(spec.get("version") or ""),
        "chartsCount": len(charts) if isinstance(charts, list) else 0,
        "imagesCount": len(images) if isinstance(images, list) else 0,
        "keyVersions": key_versions,
    }


def analyze_health(data: dict[str, Any]) -> dict[str, Any]:
    """Build the health dashboard response from raw BNK data."""
    resources = data["resources"]
    classified = data["classified_pods"]
    cneinstances = resources.get("cneinstance", [])
    cnemanifests = resources.get("cnemanifest", [])
    crd_installer_job: dict | None = data.get("crd_installer_job")
    nodes_by_name: dict[str, dict[str, Any]] = data.get("nodes") or {}
    install_shape = detect_install_shape(classified)

    platform = _build_platform_health(classified, crd_installer_job, install_shape, nodes_by_name)
    data_plane = _build_data_plane_health(classified, cneinstances, nodes_by_name)
    networking = _build_networking_health(resources)
    security = _build_security_health(resources)
    cne_features = data_plane["cneInstance"]
    ai = _build_ai_health(resources, cne_features, classified)
    diagnostics = _build_quirk_diagnostics(resources, classified, cneinstances)
    cne_manifest = _extract_cne_manifest_summary(cnemanifests, cneinstances)

    # Readiness-aware overall severity:
    # - Always include platform + data-plane readiness.
    # - Include networking/security only when those resources are present.
    # This keeps optional/absent config from surfacing healthy reachable clusters
    # as "unknown" on Fleet/Command surfaces.
    overall_inputs: list[str] = [platform["severity"], data_plane["severity"]]

    has_networking_resources = any(
        len(resources.get(key, [])) > 0
        for key in (
            "gateway",
            "f5spkvlan",
            "infra",
            "gatewaysettings",
            "egressgateway",
            "httproute",
            "f5spkstaticroute",
            "f5spksnatpool",
        )
    )
    if has_networking_resources:
        overall_inputs.append(networking["severity"])

    has_security_resources = any(
        len(resources.get(key, [])) > 0
        for key in (
            "f5bigcneirule",
            "f5bigfwpolicy",
            "secpolicy",
            "netpolicy",
            "bnksecpolicy",
            "bnknetpolicy",
            "apppolicy",
        )
    )
    if has_security_resources:
        overall_inputs.append(security["severity"])

    overall = rollup_severity(overall_inputs)

    # Summary counts
    gateways = resources.get("gateway", [])
    tmm_pods = classified.get("tmm", [])
    tmm_running = [p for p in tmm_pods if pod_is_healthy(p)]
    tmm_containers_total = sum(len(p.get("containers", [])) for p in tmm_pods)
    tmm_containers_ready = sum(sum(1 for c in p.get("containers", []) if c.get("ready")) for p in tmm_pods)
    total_listeners = sum(len(safe_get(g, "spec", "listeners", default=[]) or []) for g in gateways)

    connectivity = _build_connectivity_status(data)
    integration = _build_integration_status(data)

    return {
        "overall": overall,
        "partial": bool(data.get("partial", False)),
        "installShape": install_shape,
        "installMethod": {
            "flo": "FLO deploy flow",
            "helm": "Helm / manual",
            "unknown": "Unknown",
        }[install_shape],
        "connectivity": connectivity,
        "integration": integration,
        "platform": platform,
        "dataPlane": data_plane,
        "networking": networking,
        "networkingDetails": {
            "vrfs": networking["vrfs"],
            "vxlans": networking["vxlans"],
            "networkAttachments": networking["networkAttachments"],
            "egressConfigs": networking["egressConfigs"],
            "infraDetails": networking["infra"]["details"],
            "gatewaySettingsHealth": networking["gatewaySettingsHealth"],
            "egressGatewaysHealth": networking["egressGatewaysHealth"],
        },
        "security": security,
        "ai": ai,
        "diagnostics": diagnostics,
        "cneManifest": cne_manifest,
        "counts": {
            "gateways": len(gateways),
            "listeners": total_listeners,
            "httpRoutes": len(resources.get("httproute", [])),
            # Legacy F5SPKVlans, else the networks BNK 2.4 Infra CRs carry (same rule as topology)
            "vlans": len(resources.get("f5spkvlan", []))
            or sum(len(safe_get(i, "spec", "networks", default=[]) or []) for i in resources.get("infra", [])),
            "firewallPolicies": len(resources.get("f5bigfwpolicy", [])),
            "appPolicies": len(resources.get("apppolicy", [])),
            "irules": len(resources.get("f5bigcneirule", [])),
            "analyzers": len(resources.get("f5biganalyzer", [])),
            "aiGatewayProfiles": len(resources.get("aigatewayprofile", [])),
            "aiModels": len(resources.get("aimodel", [])),
            "aiProviders": len(resources.get("aiprovider", [])),
            "aiTenants": len(resources.get("aitenant", [])),
            "aiCredentials": len(resources.get("aicredential", [])),
            "cneInstances": len(cneinstances),
            "tmm_pods": len(tmm_pods),
            "tmm_running": len(tmm_running),
            "tmm_containers": f"{tmm_containers_ready}/{tmm_containers_total}",
        },
    }
