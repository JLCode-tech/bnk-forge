"""Benchmark agent host provisioning service.

SSH-provisions a Forge-managed benchmark agent host by:
1. Waiting for SSH to be available.
2. Installing Python 3.10+, build-essential (needed for aiperf's crick C-extension),
   and aiperf + dependencies in a venv at /opt/forge/venv.
3. Uploading scripts/forge_agent.py → /opt/forge/forge_agent.py.
4. Minting a long-lived per-agent JWT token.
5. Writing /etc/forge/agent.env (EnvironmentFile, mode 600) with FORGE_URL,
   AGENT_NAME, AGENT_TOKEN, AGENT_ADVERTISE_IP.
6. Installing and starting a systemd unit forge-agent.service (falling back to
   nohup when systemctl is absent).

After the agent boots it self-registers via POST /api/benchmarks/agents (upsert by
name → same row) and connects via WebSocket — provision_status flips to "connected"
via the existing WS lifecycle.
"""

import logging
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from core.config import settings
from core.errors import AppError, BadRequestError, NotFoundError
from models.benchmark import BenchmarkAgent
from models.enums import BenchmarkAgentStatus
from services.bare_metal.ssh_session import SSHSession

logger = logging.getLogger(__name__)


def _default_benchmark_agent_image() -> str:
    registry = (os.environ.get("BNK_FORGE_REGISTRY") or "ghcr.io/f5devcentral").strip().rstrip("/")
    tag = (getattr(settings, "VERSION", None) or "latest").strip()
    return f"{registry}/bnk-forge-agent:{tag}"


DEFAULT_BENCHMARK_AGENT_IMAGE = _default_benchmark_agent_image()
INCLUSTER_AGENT_NAMESPACE = "forge-benchmarks"
INCLUSTER_AGENT_DEPLOYMENT = "f5-benchmark-agent"
INCLUSTER_AGENT_SECRET = "f5-benchmark-agent-secret"
INCLUSTER_AGENT_CONFIGMAP = "f5-benchmark-agent-script"
AIPERF_PINNED_VERSION = "0.13.0"
_SAFE_MULTUS_RE = re.compile(r"^[A-Za-z0-9._/-]{1,253}$")
_SAFE_SECRET_NAME_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$")

# --------------------------------------------------------------------------
# Path to the agent bootstrap script relative to the repo root / backend
# --------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).parent.parent.parent  # worktree root
_AGENT_SCRIPT_CANDIDATES = [
    _REPO_ROOT / "scripts" / "forge_agent.py",
    Path("/app/scripts/forge_agent.py"),  # container path
]


def _find_agent_script() -> str:
    """Return the path to forge_agent.py, raising if not found."""
    for candidate in _AGENT_SCRIPT_CANDIDATES:
        if candidate.exists():
            return str(candidate)
    # Last resort: raise with paths tried so the operator knows what to fix.
    tried = ", ".join(str(p) for p in _AGENT_SCRIPT_CANDIDATES)
    raise FileNotFoundError(f"forge_agent.py not found. Tried: {tried}")


# --------------------------------------------------------------------------
# OS detection helper
# --------------------------------------------------------------------------


def _is_debian_family(readiness: dict | None) -> bool:
    """Return True if readiness data indicates a Debian/Ubuntu host."""
    if not readiness:
        return True  # Assume debian-family (most common for agent hosts)
    os_type = (readiness.get("os") or {}).get("os_type", "").lower()
    return os_type in ("ubuntu", "debian", "linuxmint", "pop", "raspbian")


# --------------------------------------------------------------------------
# Provision steps
# --------------------------------------------------------------------------


def _step(agent: BenchmarkAgent, db: Session, message: str) -> None:
    """Stream a status message to the BenchmarkAgent row."""
    logger.info("Provision [host=%d]: %s", agent.id, message)
    agent.provision_message = message
    db.commit()


def _sanitize_env_value(value: str) -> str:
    """Strip CR/LF/NUL and safely quote systemd EnvironmentFile values if needed."""
    cleaned = (value or "").replace("\r", "").replace("\n", "").replace("\x00", "")
    if any(ch.isspace() or ch in ('"', "'", "\\", "$", ";", "#") for ch in cleaned):
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def build_safe_nohup_agent_cmd(
    python_bin: str = "/opt/forge/venv/bin/python",
    script_path: str = "/opt/forge/forge_agent.py",
    env_file: str = "/etc/forge/agent.env",
    log_file: str = "/var/log/forge-agent.log",
) -> str:
    """Build a shell-safe background launch command that parses env_file in Python without xargs."""
    py_loader = (
        "import os\n"
        f"env = dict(os.environ)\n"
        f"p = {env_file!r}\n"
        "if os.path.exists(p):\n"
        "    for raw in open(p, encoding='utf-8'):\n"
        "        line = raw.strip()\n"
        "        if not line or line.startswith('#') or '=' not in line:\n"
        "            continue\n"
        "        k, v = line.split('=', 1)\n"
        "        v = v.strip()\n"
        "        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('\"', \"'\"):\n"
        "            v = v[1:-1]\n"
        "        env[k.strip()] = v\n"
        f"os.execve({python_bin!r}, [{python_bin!r}, {script_path!r}], env)\n"
    )
    return f"nohup {shlex.quote(python_bin)} -c {shlex.quote(py_loader)} > {shlex.quote(log_file)} 2>&1 &"


def _install_deps(ssh: SSHSession, agent: BenchmarkAgent, db: Session, has_sudo: bool) -> None:
    """Install build tools (Debian/Ubuntu or RHEL/AL2023/Rocky), create venv, pip install aiperf."""
    sudo = "sudo " if has_sudo else ""

    _step(agent, db, "Checking Python version…")
    py_version_result = ssh.execute("python3 --version 2>&1", timeout=15)
    py_ok = py_version_result.exit_code == 0 and "Python 3." in py_version_result.stdout
    if not py_ok:
        raise RuntimeError("python3 not found on host. Install Python 3.10+ and re-run provision.")

    # Ensure C/C++ compiler + Python headers across Debian/Ubuntu and RHEL/AL2023/Rocky
    _step(agent, db, "Installing build dependencies (build-essential / gcc)…")
    build_cmd = (
        f"if command -v apt-get >/dev/null 2>&1; then "
        f"{sudo}DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
        f"{sudo}DEBIAN_FRONTEND=noninteractive apt-get install -y build-essential python3-dev python3-venv; "
        f"elif command -v dnf >/dev/null 2>&1; then "
        f"{sudo}dnf install -y gcc gcc-c++ python3-devel; "
        f"elif command -v yum >/dev/null 2>&1; then "
        f"{sudo}yum install -y gcc gcc-c++ python3-devel; "
        f"fi 2>&1"
    )
    for line in ssh.execute_streaming(build_cmd, timeout=300):
        if isinstance(line, str):
            logger.debug("install-deps: %s", line.rstrip())

    # Create /opt/forge directory
    _step(agent, db, "Creating /opt/forge directory…")
    for line in ssh.execute_streaming(
        f"{sudo}mkdir -p /opt/forge /etc/forge && {sudo}chmod 755 /opt/forge", timeout=30
    ):
        if isinstance(line, str):
            logger.debug("mkdir: %s", line.rstrip())

    # Create venv
    _step(agent, db, "Creating Python venv at /opt/forge/venv…")
    for line in ssh.execute_streaming(f"{sudo}python3 -m venv /opt/forge/venv 2>&1", timeout=120):
        if isinstance(line, str):
            logger.debug("venv: %s", line.rstrip())

    # Install pinned aiperf + dependencies (honoring optional PIP_INDEX_URL for air-gapped mirrors)
    _step(agent, db, f"Installing aiperf=={AIPERF_PINNED_VERSION}, websockets, requests (may take several minutes)…")
    pip_index = (os.environ.get("PIP_INDEX_URL") or getattr(settings, "PIP_INDEX_URL", "") or "").strip()
    index_arg = f"--index-url {shlex.quote(pip_index)} " if pip_index else ""
    pip_cmd = (
        f"{sudo}/opt/forge/venv/bin/pip install {index_arg}--upgrade pip "
        f"aiperf=={AIPERF_PINNED_VERSION} websockets requests 2>&1"
    )
    for line in ssh.execute_streaming(pip_cmd, timeout=600):
        if isinstance(line, str):
            logger.debug("pip: %s", line.rstrip())

    # Verify aiperf installed
    verify_result = ssh.execute("/opt/forge/venv/bin/python -c 'import aiperf; print(\"ok\")' 2>&1", timeout=30)
    if verify_result.exit_code != 0 or "ok" not in verify_result.stdout:
        raise RuntimeError(
            f"aiperf import verification failed: {verify_result.stdout[:300]} {verify_result.stderr[:200]}"
        )
    _step(agent, db, "aiperf installed successfully.")


def _upload_agent_script(ssh: SSHSession, agent: BenchmarkAgent, db: Session, has_sudo: bool) -> None:
    """Upload forge_agent.py to /opt/forge/forge_agent.py."""
    sudo = "sudo " if has_sudo else ""

    _step(agent, db, "Uploading forge_agent.py…")
    script_path = _find_agent_script()
    script_content = Path(script_path).read_text()

    # Upload to a temp path then move (SFTP may not honour sudo for /opt paths)
    tmp_path = "/tmp/forge_agent.py"
    ssh.upload_content(script_content, tmp_path, mode="644")
    for line in ssh.execute_streaming(
        f"{sudo}mv {tmp_path} /opt/forge/forge_agent.py && {sudo}chmod 755 /opt/forge/forge_agent.py 2>&1", timeout=30
    ):
        if isinstance(line, str):
            logger.debug("upload: %s", line.rstrip())
    _step(agent, db, "forge_agent.py uploaded.")


def _mint_agent_token(agent: BenchmarkAgent) -> str:
    """Mint the agent-bound JWT written to the host (see auth_service.mint_agent_token)."""
    from services.auth_service import mint_agent_token

    token, _expires_at = mint_agent_token(agent.id, token_version=agent.token_version)
    return token


def _write_env_and_service(
    ssh: SSHSession,
    agent: BenchmarkAgent,
    db: Session,
    has_sudo: bool,
    token: str,
    has_systemctl: bool,
    *,
    forge_url: str | None = None,
) -> None:
    """Write EnvironmentFile + systemd unit and start the agent."""
    sudo = "sudo " if has_sudo else ""

    resolved_forge_url = (forge_url or settings.FORGE_EXTERNAL_URL or "").strip().rstrip("/")
    advertise_ip = agent.host_ip or ""

    _step(agent, db, "Writing /etc/forge/agent.env…")

    env_content = (
        f"FORGE_URL={_sanitize_env_value(resolved_forge_url)}\n"
        f"AGENT_NAME={_sanitize_env_value(agent.name)}\n"
        f"AGENT_TOKEN={_sanitize_env_value(token)}\n"
        f"AGENT_ADVERTISE_IP={_sanitize_env_value(advertise_ip)}\n"
    )

    # Write to tmp then sudo move — upload_content with mode 600 is fine when user owns /tmp
    tmp_env = "/tmp/forge_agent.env"
    ssh.upload_content(env_content, tmp_env, mode="600")
    for line in ssh.execute_streaming(
        f"{sudo}mkdir -p /etc/forge && {sudo}mv {tmp_env} /etc/forge/agent.env && {sudo}chmod 600 /etc/forge/agent.env 2>&1",
        timeout=30,
    ):
        if isinstance(line, str):
            logger.debug("env-file: %s", line.rstrip())

    if has_systemctl:
        _step(agent, db, "Installing forge-agent.service…")
        service_unit = (
            "[Unit]\n"
            "Description=Forge Benchmark Agent\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "EnvironmentFile=/etc/forge/agent.env\n"
            "ExecStart=/opt/forge/venv/bin/python /opt/forge/forge_agent.py\n"
            "Restart=always\n"
            "RestartSec=10\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        tmp_svc = "/tmp/forge-agent.service"
        ssh.upload_content(service_unit, tmp_svc, mode="644")
        for line in ssh.execute_streaming(
            f"{sudo}mv {tmp_svc} /etc/systemd/system/forge-agent.service && "
            f"{sudo}systemctl daemon-reload && "
            f"{sudo}systemctl enable --now forge-agent 2>&1",
            timeout=60,
        ):
            if isinstance(line, str):
                logger.debug("systemd: %s", line.rstrip())
        _step(agent, db, "forge-agent.service enabled and started via systemd.")
    else:
        # Fallback: shell-safe nohup launch in the background (no xargs word-splitting)
        _step(agent, db, "systemctl not available — starting agent via nohup…")
        nohup_cmd = build_safe_nohup_agent_cmd()
        r = ssh.execute(nohup_cmd, timeout=30)
        if r.exit_code != 0:
            logger.warning("nohup launch stderr: %s", r.stderr[:300])
        _step(agent, db, "Agent started via nohup (no systemd). Log: /var/log/forge-agent.log.")


def _has_sudo(ssh: SSHSession) -> bool:
    """Return True when the session credential can sudo (password or NOPASSWD)."""
    # Try a harmless sudo command
    r = ssh.execute("sudo -n true 2>/dev/null && echo ok || echo no", timeout=10)
    if r.exit_code == 0 and "ok" in r.stdout:
        return True
    # If we have a password, sudo -S will read it from stdin
    return bool(ssh.password)


def _has_systemctl(readiness: dict | None) -> bool:
    """Return True if the readiness scan says systemctl is present."""
    if not readiness:
        return True  # Optimistic default
    return bool((readiness.get("tools") or {}).get("systemctl", False))


# --------------------------------------------------------------------------
# Main provision entry point
# --------------------------------------------------------------------------


class BenchmarkAgentProvisionService:
    """Orchestrate SSH provisioning of a Forge-managed benchmark agent host."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def provision(self, host_id: int, *, forge_url: str | None = None) -> dict:
        """Run all provision steps and persist status to the BenchmarkAgent row.

        Returns a dict with {"host_id": ..., "status": "provisioned"|"failed"}.
        """
        from services.bare_metal.ssh_provision import build_ssh_session_from_credential

        agent = (
            self.db.query(BenchmarkAgent)
            .filter(
                BenchmarkAgent.id == host_id,
            )
            .first()
        )
        if not agent:
            raise NotFoundError("agent host", host_id)

        tags = agent.tags if isinstance(agent.tags, dict) else {}
        if (
            not agent.managed
            or agent.provision_status == "self_managed"
            or not agent.ssh_credential_id
            or tags.get("agent_mode") == "outbound"
            or tags.get("managed_by") in ("awsbnkctl", "azrbnkctl", "gkebnkctl")
        ):
            raise BadRequestError(
                f"Agent host '{agent.name}' is an outbound self-managed agent and cannot be provisioned via SSH",
                code="AGENT_NOT_SSH_MANAGED",
            )

        effective_forge_url = (
            forge_url or settings.FORGE_EXTERNAL_URL or str(tags.get("_derived_forge_url") or "")
        ).strip().rstrip("/")
        if not effective_forge_url:
            raise BadRequestError(
                "Set FORGE_EXTERNAL_URL (the address remote agents reach Forge at) before provisioning.",
                code="FORGE_EXTERNAL_URL_UNSET",
            )

        if not agent.host_ip:
            raise BadRequestError("agent host has no host_ip configured", code="NO_HOST_IP")

        # Mark provisioning in progress
        agent.provision_status = "provisioning"
        agent.provision_message = "Starting SSH provisioning…"
        self.db.commit()

        ssh = None
        try:
            ssh = build_ssh_session_from_credential(
                self.db,
                agent.ssh_credential_id,
                agent.host_ip,
                agent.ssh_port,
                agent.jumphost_chain,
            )

            _step(agent, self.db, "Waiting for SSH…")
            if not ssh.wait_for_ssh(timeout=120, interval=10):
                raise RuntimeError("SSH did not become available within 120 seconds")

            has_sudo = _has_sudo(ssh)
            has_systemctl = _has_systemctl(agent.readiness)

            _install_deps(ssh, agent, self.db, has_sudo)
            _upload_agent_script(ssh, agent, self.db, has_sudo)

            token = _mint_agent_token(agent)
            _write_env_and_service(ssh, agent, self.db, has_sudo, token, has_systemctl, forge_url=effective_forge_url)

            agent.provision_status = "provisioned"
            agent.provision_message = "Provisioned — agent is starting. It will connect via WebSocket shortly."
            self.db.commit()
            logger.info("Provision complete for agent host %d", host_id)
            return {"host_id": host_id, "status": "provisioned"}

        except Exception as exc:
            logger.exception("Provision failed for agent host %d: %s", host_id, exc)
            try:
                self.db.rollback()
                agent = self.db.query(BenchmarkAgent).filter_by(id=host_id).first()
                if agent:
                    agent.provision_status = "failed"
                    agent.provision_message = f"Provision failed: {exc!s}"[:1000]
                    self.db.commit()
            except Exception:
                logger.exception("Could not persist failure state for host %d", host_id)
            raise
        finally:
            # Deterministically remove decrypted key tempfiles on the success path
            if ssh is not None:
                ssh.close()

    # Alias for compatibility with external references
    provision_host = provision

    def deploy_incluster_agent(
        self,
        cluster_id: int,
        *,
        image: str | None = None,
        image_pull_secrets: list[str] | None = None,
        multus_network: str | None = None,
        forge_url: str | None = None,
    ) -> dict[str, Any]:
        """Deploy a zero-SSH in-cluster benchmark agent Deployment into forge-benchmarks."""
        from services.kubernetes_service import KubernetesService

        cluster = KubernetesService(self.db).get_cluster(cluster_id)
        effective_forge_url = (forge_url or settings.FORGE_EXTERNAL_URL or "").strip().rstrip("/")
        if not effective_forge_url:
            raise BadRequestError(
                "FORGE_EXTERNAL_URL must be configured (or forge_url supplied) so the in-cluster agent can reach Forge.",
                code="FORGE_EXTERNAL_URL_UNSET",
            )

        if multus_network and not _SAFE_MULTUS_RE.match(multus_network):
            raise BadRequestError(f"Invalid multus_network attachment name: {multus_network!r}")
        merged_pull_secrets: list[str] = []
        for raw_sec in image_pull_secrets or []:
            sec_name = str(raw_sec or "").strip()
            if sec_name and sec_name not in merged_pull_secrets:
                if not _SAFE_SECRET_NAME_RE.match(sec_name):
                    raise BadRequestError(f"Invalid imagePullSecret name: {sec_name!r}")
                merged_pull_secrets.append(sec_name)

        effective_image = (
            image or os.environ.get("BENCHMARK_AGENT_IMAGE") or _default_benchmark_agent_image()
        ).strip()
        agent_name = f"incluster-cluster-{cluster.id}"

        agent = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.name == agent_name).first()
        tags = {
            "agent_mode": "incluster",
            "cluster_id": cluster.id,
            "cluster_name": cluster.name,
            "namespace": INCLUSTER_AGENT_NAMESPACE,
            "deployment": INCLUSTER_AGENT_DEPLOYMENT,
            "multus_network": multus_network,
            "infra": "In-Cluster K8s",
        }
        if not agent:
            agent = BenchmarkAgent(
                name=agent_name,
                project_id=cluster.project_id,
                managed=False,
                provision_status="incluster",
                provision_message=f"Deploying in-cluster agent to {cluster.name}/{INCLUSTER_AGENT_NAMESPACE}",
                status=BenchmarkAgentStatus.DISCONNECTED,
                tags=tags,
                capabilities={"engines": ["aiperf"], "mode": "incluster"},
            )
            self.db.add(agent)
            self.db.flush()
        else:
            agent.project_id = cluster.project_id
            agent.provision_status = "incluster"
            agent.tags = {**(agent.tags if isinstance(agent.tags, dict) else {}), **tags}
            self.db.flush()

        token = _mint_agent_token(agent)
        script_content = Path(_find_agent_script()).read_text(encoding="utf-8")
        openshift = is_openshift_cluster(self.db, cluster)

        manifests = build_incluster_agent_manifests(
            agent_name=agent_name,
            forge_url=effective_forge_url,
            token=token,
            script_content=script_content,
            image=effective_image,
            openshift=openshift,
            image_pull_secrets=merged_pull_secrets or None,
            multus_network=multus_network,
        )
        apply_cluster_manifests(self.db, cluster, manifests, namespace=INCLUSTER_AGENT_NAMESPACE)

        agent.provision_message = (
            f"Deployed {INCLUSTER_AGENT_DEPLOYMENT} in {INCLUSTER_AGENT_NAMESPACE} on {cluster.name}"
        )
        self.db.commit()
        self.db.refresh(agent)

        return {
            "agent_id": agent.id,
            "agent_name": agent.name,
            "cluster_id": cluster.id,
            "cluster_name": cluster.name,
            "namespace": INCLUSTER_AGENT_NAMESPACE,
            "deployment_name": INCLUSTER_AGENT_DEPLOYMENT,
            "image": effective_image,
            "status": agent.status,
            "openshift_compatible": True,
            "multus_network": multus_network,
            "message": agent.provision_message,
        }

    def undeploy_incluster_agent(self, cluster_id: int) -> dict[str, Any]:
        """Remove the in-cluster benchmark agent Deployment/ConfigMap/Secret from a cluster."""
        from services.kubernetes_service import KubernetesService

        cluster = KubernetesService(self.db).get_cluster(cluster_id)
        agent_name = f"incluster-cluster-{cluster.id}"

        manifests = [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": INCLUSTER_AGENT_DEPLOYMENT, "namespace": INCLUSTER_AGENT_NAMESPACE},
            },
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": INCLUSTER_AGENT_CONFIGMAP, "namespace": INCLUSTER_AGENT_NAMESPACE},
            },
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": INCLUSTER_AGENT_SECRET, "namespace": INCLUSTER_AGENT_NAMESPACE},
            },
        ]
        delete_cluster_manifests(self.db, cluster, manifests, namespace=INCLUSTER_AGENT_NAMESPACE)

        agent = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.name == agent_name).first()
        agent_id = agent.id if agent else None
        if agent:
            agent.status = BenchmarkAgentStatus.DISCONNECTED
            agent.provision_status = "undeployed"
            agent.provision_message = f"Undeployed from {cluster.name}/{INCLUSTER_AGENT_NAMESPACE}"
            self.db.commit()

        return {
            "agent_id": agent_id,
            "agent_name": agent_name,
            "cluster_id": cluster.id,
            "cluster_name": cluster.name,
            "namespace": INCLUSTER_AGENT_NAMESPACE,
            "deployment_name": INCLUSTER_AGENT_DEPLOYMENT,
            "image": None,
            "status": "undeployed",
            "openshift_compatible": True,
            "multus_network": None,
            "message": f"Removed {INCLUSTER_AGENT_DEPLOYMENT} from {cluster.name}/{INCLUSTER_AGENT_NAMESPACE}",
        }

    def wait_for_incluster_agent_ready(
        self,
        cluster_id: int,
        *,
        timeout_sec: float = 45.0,
        poll_interval: float = 1.0,
        is_ws_connected: Callable[[int], bool] | None = None,
    ) -> BenchmarkAgent:
        """Poll up to timeout_sec for incluster-cluster-{id} to connect, failing fast on K8s pod pull/crash errors."""
        from services.kubernetes_service import KubernetesService

        cluster = KubernetesService(self.db).get_cluster(cluster_id)
        agent_name = f"incluster-cluster-{cluster.id}"
        fatal_reasons = {
            "ImagePullBackOff",
            "ErrImagePull",
            "CrashLoopBackOff",
            "CreateContainerConfigError",
            "InvalidImageName",
        }
        core_api = None
        try:
            from kubernetes import client as k8s_client

            core_api = k8s_client.CoreV1Api(KubernetesService(self.db).load_kubeconfig(cluster))
        except Exception:
            core_api = None

        deadline = time.monotonic() + max(timeout_sec, 0.1)
        while True:
            self.db.expire_all()
            agent = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.name == agent_name).first()
            if agent is not None:
                ws_ok = bool(is_ws_connected and is_ws_connected(agent.id))
                if agent.status in (BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING) or ws_ok:
                    if agent.status == BenchmarkAgentStatus.DISCONNECTED and ws_ok:
                        agent.status = BenchmarkAgentStatus.CONNECTED
                        self.db.commit()
                    return agent

            if core_api is not None:
                try:
                    pods = core_api.list_namespaced_pod(
                        INCLUSTER_AGENT_NAMESPACE,
                        label_selector=f"app.kubernetes.io/name={INCLUSTER_AGENT_DEPLOYMENT}",
                        _request_timeout=6,
                    ).items or []
                    for pod in pods:
                        for cstat in (getattr(pod.status, "container_statuses", None) or []):
                            waiting = getattr(getattr(cstat, "state", None), "waiting", None)
                            reason = str(getattr(waiting, "reason", "") or "")
                            if reason in fatal_reasons:
                                detail = str(getattr(waiting, "message", "") or "").strip()[:240]
                                raise AppError(
                                    code="INCLUSTER_AGENT_POD_ERROR",
                                    status_code=502,
                                    message=(
                                        f"In-cluster agent pod '{pod.metadata.name}' failed to start ({reason})"
                                        + (f": {detail}" if detail else "")
                                    ),
                                )
                except AppError:
                    raise
                except Exception:
                    pass

            if time.monotonic() >= deadline:
                raise AppError(
                    code="INCLUSTER_AGENT_TIMEOUT",
                    status_code=504,
                    message=(
                        f"In-cluster agent '{agent_name}' did not connect within {int(timeout_sec)}s; "
                        "verify cluster pods can reach FORGE_EXTERNAL_URL and pull the agent image."
                    ),
                )
            time.sleep(poll_interval)


def is_openshift_cluster(db: Session, cluster: Any) -> bool:
    """Detect Red Hat OpenShift via cluster metadata or security.openshift.io API group."""
    provider = (getattr(cluster, "cloud_provider", None) or "").lower()
    distro = (getattr(cluster, "distribution", None) or "").lower()
    if "openshift" in provider or "openshift" in distro or provider == "ocp":
        return True
    try:
        from kubernetes import client as k8s_client

        from services.kubernetes_service import KubernetesService

        api_client = KubernetesService(db).load_kubeconfig(cluster)
        groups = k8s_client.ApisApi(api_client).get_api_versions().groups or []
        return any(getattr(g, "name", "") == "security.openshift.io" for g in groups)
    except Exception:
        return False


def build_incluster_agent_manifests(
    *,
    agent_name: str,
    forge_url: str,
    token: str,
    script_content: str,
    image: str,
    openshift: bool = False,
    image_pull_secrets: list[str] | None = None,
    multus_network: str | None = None,
) -> list[dict[str, Any]]:
    """Build OpenShift restricted-v2 & vanilla K8s PodSecurity restricted manifests for forge-agent."""
    pod_sec_ctx: dict[str, Any] = {
        "runAsNonRoot": True,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    if not openshift:
        # Non-OpenShift clusters require a numeric UID when image metadata uses a named USER
        pod_sec_ctx["runAsUser"] = 10001

    annotations: dict[str, str] = {}
    if multus_network:
        annotations["k8s.v1.cni.cncf.io/networks"] = multus_network

    pod_spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "securityContext": pod_sec_ctx,
        "containers": [
            {
                "name": "forge-agent",
                "image": image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["python3", "/opt/forge-agent/forge_agent.py"],
                "env": [
                    {"name": "FORGE_URL", "value": forge_url},
                    {"name": "AGENT_NAME", "value": agent_name},
                    {
                        "name": "AGENT_TOKEN",
                        "valueFrom": {
                            "secretKeyRef": {"name": INCLUSTER_AGENT_SECRET, "key": "AGENT_TOKEN"}
                        },
                    },
                    {"name": "HOME", "value": "/tmp"},
                    {"name": "HF_HOME", "value": "/tmp/.cache"},
                    {"name": "FORGE_AGENT_AUTO_REGISTER", "value": "true"},
                ],
                "resources": {
                    "requests": {"cpu": "250m", "memory": "512Mi"},
                    "limits": {"cpu": "2", "memory": "2Gi"},
                },
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "volumeMounts": [
                    {"name": "agent-script", "mountPath": "/opt/forge-agent", "readOnly": True},
                    {"name": "tmp", "mountPath": "/tmp"},
                    {"name": "dshm", "mountPath": "/dev/shm"},
                ],
            }
        ],
        "volumes": [
            {"name": "agent-script", "configMap": {"name": INCLUSTER_AGENT_CONFIGMAP, "defaultMode": 0o555}},
            {"name": "tmp", "emptyDir": {}},
            {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}},
        ],
    }
    if image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": s} for s in image_pull_secrets]

    return [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": INCLUSTER_AGENT_NAMESPACE,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": INCLUSTER_AGENT_SECRET, "namespace": INCLUSTER_AGENT_NAMESPACE},
            "type": "Opaque",
            "stringData": {"AGENT_TOKEN": token},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": INCLUSTER_AGENT_CONFIGMAP, "namespace": INCLUSTER_AGENT_NAMESPACE},
            "data": {"forge_agent.py": script_content},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": INCLUSTER_AGENT_DEPLOYMENT,
                "namespace": INCLUSTER_AGENT_NAMESPACE,
                "labels": {"app.kubernetes.io/name": INCLUSTER_AGENT_DEPLOYMENT, "app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app.kubernetes.io/name": INCLUSTER_AGENT_DEPLOYMENT}},
                "template": {
                    "metadata": {
                        "labels": {"app.kubernetes.io/name": INCLUSTER_AGENT_DEPLOYMENT},
                        **({"annotations": annotations} if annotations else {}),
                    },
                    "spec": pod_spec,
                },
            },
        },
    ]


def apply_cluster_manifests(
    db: Session,
    cluster: Any,
    manifests: list[dict[str, Any]],
    *,
    namespace: str = INCLUSTER_AGENT_NAMESPACE,
    timeout: int = 120,
) -> None:
    """Apply K8s manifest dicts via Outbound OperatorEngine if connected without kubeconfig, else kubectl."""
    from services.cluster_utils import kubeconfig_for_cluster
    from services.execution.operator_engine import OperatorEngine
    from services.operator_registry import get_operator_for_cluster

    has_kubeconfig = bool(getattr(cluster, "kubeconfig_encrypted", None) or getattr(cluster, "kubeconfig_path", None))
    conn_mode = (getattr(cluster, "connection_mode", None) or "").lower()
    op = get_operator_for_cluster(db, cluster.id, connected_only=True)
    if op and (conn_mode == "outbound_agent" or not has_kubeconfig):
        engine = OperatorEngine(op.operator_id, connectivity_mode=op.connectivity_mode or "direct_ws")
        yaml_docs = [yaml.safe_dump(m, sort_keys=False) for m in manifests]
        res = engine._send_command(
            action="apply_manifests",
            payload={"manifests": yaml_docs, "namespace": namespace, "wait_for_ready": False, "timeout": timeout},
            timeout=timeout + 30,
        )
        if not res.get("success", False):
            raise RuntimeError(res.get("error_message") or "Operator apply_manifests failed")
        return

    combined_yaml = "\n---\n".join(yaml.safe_dump(m, sort_keys=False) for m in manifests)
    with kubeconfig_for_cluster(cluster, db) as kubeconfig_path:
        cmd = ["kubectl", "--kubeconfig", kubeconfig_path]
        if getattr(cluster, "context", None):
            cmd.extend(["--context", cluster.context])
        cmd.extend(["apply", "-f", "-"])
        proc = subprocess.run(cmd, input=combined_yaml, text=True, capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout).replace(kubeconfig_path, "<kubeconfig>").strip()[:400]
            raise RuntimeError(f"kubectl apply failed: {raw_err}")


def delete_cluster_manifests(
    db: Session,
    cluster: Any,
    manifests: list[dict[str, Any]],
    *,
    namespace: str = INCLUSTER_AGENT_NAMESPACE,
    timeout: int = 90,
) -> None:
    """Best-effort delete of K8s manifest dicts via OperatorEngine or kubectl."""
    from services.cluster_utils import kubeconfig_for_cluster
    from services.execution.operator_engine import OperatorEngine
    from services.operator_registry import get_operator_for_cluster

    has_kubeconfig = bool(getattr(cluster, "kubeconfig_encrypted", None) or getattr(cluster, "kubeconfig_path", None))
    conn_mode = (getattr(cluster, "connection_mode", None) or "").lower()
    op = get_operator_for_cluster(db, cluster.id, connected_only=True)
    if op and (conn_mode == "outbound_agent" or not has_kubeconfig):
        engine = OperatorEngine(op.operator_id, connectivity_mode=op.connectivity_mode or "direct_ws")
        yaml_docs = [yaml.safe_dump(m, sort_keys=False) for m in manifests]
        engine._send_command(
            action="destroy_manifests",
            payload={"manifests": yaml_docs, "namespace": namespace},
            timeout=timeout,
        )
        return

    combined_yaml = "\n---\n".join(yaml.safe_dump(m, sort_keys=False) for m in manifests)
    with kubeconfig_for_cluster(cluster, db) as kubeconfig_path:
        cmd = ["kubectl", "--kubeconfig", kubeconfig_path]
        if getattr(cluster, "context", None):
            cmd.extend(["--context", cluster.context])
        cmd.extend(["delete", "--ignore-not-found=true", "-f", "-"])
        subprocess.run(cmd, input=combined_yaml, text=True, capture_output=True, timeout=timeout)


AgentProvisionService = BenchmarkAgentProvisionService
