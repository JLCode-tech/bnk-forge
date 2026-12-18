"""
Benchmark Service — DB and business logic for LLM inference load testing.

Phase 2: Forge Dashboard — stores results from aiperf/llm-bench, provides
proxy-vs-proxy comparison, and manages test client agents.

⚠️  TERMINOLOGY: BenchmarkRun = load test, BenchmarkAgent = test client machine.
"""

import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, desc, func, or_
from sqlalchemy.orm import aliased, joinedload

from core.errors import BadRequestError, ConflictError, NotFoundError
from models.benchmark import (
    BenchmarkAgent,
    BenchmarkConfig,
    BenchmarkRun,
    BenchmarkRunGroup,
    BenchmarkTarget,
    ProxyDeployment,
)
from models.enums import BenchmarkAgentStatus, BenchmarkRunStatus
from services import model_server_stats
from services.base_service import BaseService
from services.benchmark_scenarios import expand_scenario, get_scenario
from services.proxy_deploy_service import merge_proxy_request_settings

logger = logging.getLogger(__name__)

NO_REQUESTS_ERROR = "No requests were recorded (0 total): nothing was measured"

# Reaper thresholds (reap_stale_state). Agents heartbeat every 15s.
AGENT_STALE_SECONDS = 90
RUN_MAX_SECONDS = 12 * 3600
PENDING_MAX_SECONDS = 6 * 3600

# Sortable run-list columns (API name → model attribute); anything else sorts by created_at.
RUN_SORT_COLUMNS = {
    "created_at": "created_at",
    "latency_p50": "latency_p50",
    "latency_p99": "latency_p99",
    "overall_rps": "overall_rps",
    "tokens_per_sec": "tokens_per_sec",
    "success_rate_pct": "success_rate_pct",
    "total_requests": "total_requests",
}


class BenchmarkService(BaseService):
    """Service layer for benchmark operations."""

    # ================================================================
    # Result Ingestion — POST /api/benchmarks/results
    # ================================================================

    def ingest_result(self, result_data: dict) -> BenchmarkRun:
        """Ingest a BenchmarkResult JSON pushed by aiperf CLI.

        Creates a BenchmarkRun row with status=COMPLETED and extracts
        denormalized metrics for quick querying.
        """
        labels = result_data.get("labels", {})
        config = result_data.get("config", {})
        latency = result_data.get("latency", {})
        throughput = result_data.get("throughput", {})
        proxy_detection = result_data.get("proxy_detection", {})

        # Determine proxy — prefer labels.proxy, fall back to proxy_detection
        proxy = labels.get("proxy", config.get("proxy", "nodeport"))
        if proxy == "nodeport" and proxy_detection:
            detected = proxy_detection.get("detected_type", "nodeport")
            if detected != "unknown":
                proxy = detected

        # Determine tool from config or default to aiperf
        tool = config.get("tool", "aiperf")

        # Look up agent if agent_name is provided
        agent_id = None
        agent_name = result_data.get("agent_name")
        if agent_name:
            agent = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.name == agent_name).first()
            if agent:
                agent_id = agent.id

        # Resolve optional linkage FKs defensively — only set if the row exists,
        # so a stale id from the CLI never breaks ingestion (mirrors agent lookup).
        target_id = result_data.get("target_id")
        target_obj = (
            self.db.query(BenchmarkTarget).filter(BenchmarkTarget.id == target_id).first()
            if target_id is not None
            else None
        )
        if target_obj is None:
            target_id = None
        config_id = result_data.get("config_id")
        if config_id is not None and not self.db.query(BenchmarkConfig).filter(BenchmarkConfig.id == config_id).first():
            config_id = None
        proxy_deployment_id = result_data.get("proxy_deployment_id")
        if (
            proxy_deployment_id is not None
            and not self.db.query(ProxyDeployment).filter(ProxyDeployment.id == proxy_deployment_id).first()
        ):
            proxy_deployment_id = None

        cluster_id, project_id = self._resolve_run_scope(
            target=target_obj,
            agent_id=agent_id,
            explicit_cluster_id=result_data.get("cluster_id"),
            explicit_project_id=result_data.get("project_id"),
            tags=result_data.get("tags"),
        )

        total_requests = result_data.get("total_requests")
        run = BenchmarkRun(
            tool=tool,
            proxy=proxy,
            model=labels.get("model", config.get("model", "unknown")),
            base_url=labels.get("base_url", config.get("base_url", "unknown")),
            run_label=labels.get("run_label"),
            tags=result_data.get("tags"),
            agent_id=agent_id,
            target_id=target_id,
            cluster_id=cluster_id,
            project_id=project_id,
            config_id=config_id,
            proxy_deployment_id=proxy_deployment_id,
            # A result with no requests measured nothing: keep it, but as failed.
            status=BenchmarkRunStatus.COMPLETED if total_requests else BenchmarkRunStatus.FAILED,
            error_message=None if total_requests else NO_REQUESTS_ERROR,
            config_snapshot=config,
            result_json=result_data,
            # Denormalized metrics
            duration_seconds=result_data.get("duration_seconds"),
            total_requests=total_requests,
            successful_requests=result_data.get("successful"),
            failed_requests=result_data.get("failed"),
            success_rate_pct=result_data.get("success_rate_pct") if total_requests else None,
            latency_p50=latency.get("p50"),
            latency_p99=latency.get("p99"),
            overall_rps=throughput.get("overall_rps"),
            peak_rps=throughput.get("peak_rps"),
            tokens_per_sec=throughput.get("gen_tokens_per_sec"),
            total_output_tokens=result_data.get("total_output_tokens"),
            # Timestamps from the result
            started_at=_parse_iso(result_data.get("run_start")),
            completed_at=_parse_iso(result_data.get("run_end")),
        )

        self.db.add(run)
        self.db.flush()
        logger.info(
            "Ingested benchmark result: run_id=%d proxy=%s model=%s p50=%.3fs rps=%.1f",
            run.id,
            proxy,
            run.model,
            run.latency_p50 or 0,
            run.overall_rps or 0,
        )
        return run

    # ================================================================
    # Complete an existing run with aiperf result (agent flow)
    # ================================================================

    def complete_run_with_aiperf_result(self, run_id: int, raw: dict) -> BenchmarkRun:
        """Update an existing running run with aiperf result data.

        Used when an agent completes a run triggered from Forge.
        Unlike ingest_aiperf_result(), this updates the existing run row
        rather than creating a new one.
        """
        run = self.db.query(BenchmarkRun).get(run_id)
        if not run:
            raise NotFoundError("benchmark_run", run_id)
        if run.status != BenchmarkRunStatus.RUNNING:
            # A late result must not overwrite a run already failed/cancelled/completed.
            raise ConflictError("benchmark_run", f"Run #{run_id} is {run.status}, not running")

        # Parse the raw aiperf JSON (same logic as ingest_aiperf_result)
        req_lat = raw.get("request_latency", {})
        req_thr = raw.get("request_throughput", {})
        out_thr = raw.get("output_token_throughput", {})
        req_count = raw.get("request_count", {})
        ttft = raw.get("time_to_first_token", {}) or raw.get("ttft", {})
        itl = raw.get("inter_token_latency", {}) or raw.get("itl", {})
        osl = raw.get("output_sequence_length", {})
        isl = raw.get("input_sequence_length", {})

        # aiperf's request_count is the count of SUCCESSFUL records; error_request_count
        # is responses that failed at the record level (truncated streams, 4xx/5xx).
        # Both must be counted — using request_count alone with failed=0 falsely
        # reports 100% success and hides real upstream errors.
        err_count = raw.get("error_request_count", {})
        successful_reqs = int(req_count.get("avg", 0)) if isinstance(req_count, dict) else int(req_count or 0)
        if not successful_reqs:
            successful_reqs = int(raw.get("requests_successful", raw.get("successful", 0)))
        failed_reqs = int(err_count.get("avg", 0)) if isinstance(err_count, dict) else int(err_count or 0)
        if not failed_reqs:
            failed_reqs = int(raw.get("requests_failed", raw.get("failed", 0)))
        total_reqs = successful_reqs + failed_reqs
        if not total_reqs:
            total_reqs = int(raw.get("requests_total", raw.get("total_requests", 0)))
            if not successful_reqs:
                successful_reqs = total_reqs
        # No requests means no measurement: leave success empty rather than claim 100%.
        success_rate = round(successful_reqs / total_reqs * 100, 2) if total_reqs else None
        avg_osl = osl.get("avg", 0) if isinstance(osl, dict) else float(osl or 0)
        avg_isl = isl.get("avg", 0) if isinstance(isl, dict) else float(isl or 0)

        duration = raw.get("benchmark_duration", {})
        if isinstance(duration, dict):
            duration_sec = duration.get("avg", 0)
        else:
            duration_sec = float(raw.get("duration_seconds", duration or 0))

        lat_scale = 1.0 if req_lat.get("unit") == "ms" else 0.001
        overall_rps = (
            req_thr.get("avg", 0)
            if isinstance(req_thr, dict) and req_thr
            else float(raw.get("request_throughput_rps", raw.get("request_throughput") or 0))
        )
        gen_tokens_sec = (
            out_thr.get("avg", 0)
            if isinstance(out_thr, dict) and out_thr
            else float(raw.get("output_token_throughput_tps", raw.get("output_token_throughput") or 0))
        )

        # Build result_json blob (same structure as ingest_aiperf_result)
        result_data = {
            "result_id": raw.get("benchmark_id", raw.get("schema_version", "unknown")),
            "run_start": raw.get("run_start", raw.get("start_time", "")),
            "run_end": raw.get("run_end", raw.get("end_time", "")),
            "duration_seconds": duration_sec,
            "total_requests": total_reqs,
            "successful": successful_reqs,
            "failed": failed_reqs,
            "success_rate_pct": success_rate,
            "total_input_tokens": int(avg_isl * successful_reqs),
            "total_output_tokens": int(avg_osl * successful_reqs),
            "avg_input_tokens": avg_isl,
            "avg_output_tokens": avg_osl,
            "latency": {
                "min": req_lat.get("min", 0) * lat_scale,
                "p25": req_lat.get("p25", 0) * lat_scale,
                "p50": req_lat.get("p50", 0) * lat_scale,
                "p75": req_lat.get("p75", 0) * lat_scale,
                "p90": req_lat.get("p90", 0) * lat_scale,
                "p95": req_lat.get("p95", 0) * lat_scale,
                "p99": req_lat.get("p99", 0) * lat_scale,
                "max": req_lat.get("max", 0) * lat_scale,
                "avg": req_lat.get("avg", 0) * lat_scale,
            },
            "throughput": {
                "overall_rps": overall_rps,
                # aiperf exports an average only; no per-second series to take a peak from.
                "peak_rps": None,
                "gen_tokens_per_sec": gen_tokens_sec,
            },
            "phases": {
                "profiling": {
                    "requests": total_reqs,
                    "successful": successful_reqs,
                    "failed": failed_reqs,
                    "duration_seconds": duration_sec,
                }
            },
            "aiperf_metrics": {
                "ttft": ttft,
                "itl": itl,
                "osl": osl,
                "isl": isl,
                "output_token_throughput_per_user": raw.get("output_token_throughput_per_user", {}),
                "time_to_second_token": raw.get("time_to_second_token", {}),
                **_aiperf_service_level_metrics(raw),
            },
        }

        stats = self._model_server_stats(run)
        if stats:
            result_data["model_server"] = stats
            hit_pct = (stats.get("totals") or {}).get("hit_pct")
            if hit_pct is not None:
                result_data["kv_cache_hit_rate_delta"] = hit_pct
        if isinstance(run.tags, dict) and run.tags.get("is_simulated_gpu"):
            result_data["is_simulated_gpu"] = True

        # Update the existing run
        run.status = BenchmarkRunStatus.COMPLETED if total_reqs else BenchmarkRunStatus.FAILED
        if not total_reqs:
            run.error_message = NO_REQUESTS_ERROR
        run.result_json = result_data
        run.duration_seconds = duration_sec
        run.total_requests = total_reqs
        run.successful_requests = successful_reqs
        run.failed_requests = failed_reqs
        run.success_rate_pct = success_rate
        run.latency_p50 = result_data["latency"]["p50"]
        run.latency_p99 = result_data["latency"]["p99"]
        run.overall_rps = result_data["throughput"]["overall_rps"]
        run.peak_rps = result_data["throughput"]["peak_rps"]
        run.tokens_per_sec = result_data["throughput"]["gen_tokens_per_sec"]
        run.total_output_tokens = int(avg_osl * successful_reqs)
        run.completed_at = _parse_iso(raw.get("run_end")) or datetime.now(UTC)

        self.db.flush()
        logger.info(
            "Completed run #%d with aiperf result: proxy=%s p50=%.3fs rps=%.1f",
            run.id,
            run.proxy,
            run.latency_p50 or 0,
            run.overall_rps or 0,
        )

        # Roll up the parent run-group aggregate once all children are terminal.
        if run.run_group_id:
            self.maybe_finalize_run_group(run.run_group_id)
        return run

    # ================================================================
    # Raw aiperf JSON Adapter
    # ================================================================

    def ingest_aiperf_result(
        self,
        raw: dict,
        *,
        proxy: str = "nodeport",
        model: str | None = None,
        url: str | None = None,
        agent_name: str | None = None,
        run_label: str | None = None,
        target_id: int | None = None,
        config_id: int | None = None,
        proxy_deployment_id: int | None = None,
        dataset_name: str | None = None,
        tags: dict | None = None,
    ) -> BenchmarkRun:
        """Transform raw aiperf profile_export_aiperf.json into Forge format and ingest.

        aiperf exports keys like `benchmark_id`, `request_latency`, `request_throughput`,
        `output_token_throughput`, etc.  This adapter maps them to Forge's schema so
        users can push results with a simple `curl -d @file.json`.

        aiperf 0.10.0 key mapping (with fallback to old keys for backward compat):
          config   → input_config  (raw.get("input_config") or raw.get("config"))
          run_start → start_time   (raw.get("start_time") or raw.get("run_start"))
          run_end   → end_time     (raw.get("end_time") or raw.get("run_end"))
        """
        # Extract aiperf metrics with safe defaults
        req_lat = raw.get("request_latency", {})
        req_thr = raw.get("request_throughput", {})
        out_thr = raw.get("output_token_throughput", {})
        req_count = raw.get("request_count", {})
        ttft = raw.get("time_to_first_token", {})
        itl = raw.get("inter_token_latency", {})
        osl = raw.get("output_sequence_length", {})
        isl = raw.get("input_sequence_length", {})

        # aiperf's request_count is the count of SUCCESSFUL records; error_request_count
        # is responses that failed at the record level (truncated streams, 4xx/5xx).
        # Both must be counted — using request_count alone with failed=0 falsely
        # reports 100% success and hides real upstream errors.
        err_count = raw.get("error_request_count", {})
        successful_reqs = int(req_count.get("avg", 0)) if isinstance(req_count, dict) else int(req_count or 0)
        failed_reqs = int(err_count.get("avg", 0)) if isinstance(err_count, dict) else int(err_count or 0)
        total_reqs = successful_reqs + failed_reqs
        # No requests means no measurement: leave success empty rather than claim 100%.
        success_rate = round(successful_reqs / total_reqs * 100, 2) if total_reqs else None
        avg_osl = osl.get("avg", 0) if isinstance(osl, dict) else float(osl or 0)
        avg_isl = isl.get("avg", 0) if isinstance(isl, dict) else float(isl or 0)

        # FIX: aiperf 0.10.0 uses "input_config" (not "config"), "start_time"/"end_time"
        # (not "run_start"/"run_end"). Fall back to old keys for backward compat.
        aiperf_config = raw.get("input_config") or raw.get("config") or {}
        run_start = raw.get("start_time") or raw.get("run_start") or datetime.now(UTC).isoformat()
        run_end = raw.get("end_time") or raw.get("run_end") or datetime.now(UTC).isoformat()

        # Resolve model: prefer explicit param, then input_config models list, then
        # top-level model_name, then legacy config.model, finally "unknown".
        if not model:
            models_list = (aiperf_config.get("models") or {}).get("items") or []
            if models_list and isinstance(models_list[0], dict):
                model = models_list[0].get("name")
            if not model:
                model = aiperf_config.get("model") or raw.get("model_name") or "unknown"

        # Resolve base URL: prefer explicit param, then input_config endpoint urls list,
        # then legacy config.url.
        if not url:
            endpoint_urls = (aiperf_config.get("endpoint") or {}).get("urls") or []
            if endpoint_urls:
                url = endpoint_urls[0]
            if not url:
                url = aiperf_config.get("url") or "unknown"

        # Build duration from benchmark_duration if available
        duration = raw.get("benchmark_duration", {})
        duration_sec = duration.get("avg", 0) if isinstance(duration, dict) else float(duration or 0)

        # Additional detail blocks (aiperf 0.10.0+) — guard each with .get() so
        # a missing key simply omits the block rather than raising.
        http_timing: dict | None = None
        _timing_keys = (
            "http_req_blocked",
            "http_req_dns_lookup",
            "http_req_connecting",
            "http_req_waiting",
            "http_req_sending",
        )
        _timing_data = {k: raw.get(k) for k in _timing_keys if raw.get(k) is not None}
        if _timing_data:
            http_timing = _timing_data

        telemetry = raw.get("telemetry_data") or None

        usage: dict | None = None
        _usage_prompt = raw.get("usage_prompt_tokens")
        _usage_completion = raw.get("usage_completion_tokens")
        if _usage_prompt is not None or _usage_completion is not None:
            usage = {}
            if _usage_prompt is not None:
                usage["prompt_tokens"] = _usage_prompt
            if _usage_completion is not None:
                usage["completion_tokens"] = _usage_completion

        # Build the canonical result_data that ingest_result() expects
        result_data: dict = {
            "result_id": raw.get("benchmark_id", raw.get("schema_version", "unknown")),
            "result_version": raw.get("schema_version", "1.0"),
            "labels": {
                "proxy": proxy,
                "model": model,
                "base_url": url,
                "endpoint": (aiperf_config.get("endpoint") or {}).get("type")
                or aiperf_config.get("endpoint_type", "chat"),
                "run_label": run_label or f"aiperf-{proxy}",
            },
            "tags": {
                **(tags or {}),
                "source": "aiperf-raw-push",
                "aiperf_version": raw.get("aiperf_version"),
            },
            "run_start": run_start,
            "run_end": run_end,
            "duration_seconds": duration_sec,
            "duration_minutes": duration_sec / 60,
            "config": {
                "tool": "aiperf",
                "url": url,
                "model": model,
                **{k: v for k, v in aiperf_config.items() if k not in ("model", "url", "models", "endpoint")},
            },
            "total_requests": total_reqs,
            "successful": successful_reqs,
            "failed": failed_reqs,  # aiperf error_request_count (truncated/4xx/5xx)
            "success_rate_pct": success_rate,
            "total_input_tokens": int(avg_isl * successful_reqs),
            "total_output_tokens": int(avg_osl * successful_reqs),
            "avg_input_tokens": avg_isl,
            "avg_output_tokens": avg_osl,
            "latency": {
                "min": (req_lat.get("min", 0)) / 1000,
                "p25": (req_lat.get("p25", 0)) / 1000,
                "p50": (req_lat.get("p50", 0)) / 1000,
                "p75": (req_lat.get("p75", 0)) / 1000,
                "p90": (req_lat.get("p90", 0)) / 1000,
                "p95": (req_lat.get("p95", 0)) / 1000,
                "p99": (req_lat.get("p99", 0)) / 1000,
                "max": (req_lat.get("max", 0)) / 1000,
                "avg": (req_lat.get("avg", 0)) / 1000,
            },
            "throughput": {
                "overall_rps": req_thr.get("avg", 0),
                # aiperf exports an average only; no per-second series to take a peak from.
                "peak_rps": None,
                "gen_tokens_per_sec": out_thr.get("avg", 0),
            },
            "phases": {
                "profiling": {
                    "requests": total_reqs,
                    "successful": successful_reqs,
                    "failed": failed_reqs,
                    "duration_seconds": duration_sec,
                }
            },
            # Extra aiperf-specific metrics preserved in result_json
            "aiperf_metrics": {
                "ttft": ttft,
                "itl": itl,
                "osl": osl,
                "isl": isl,
                "output_token_throughput_per_user": raw.get("output_token_throughput_per_user", {}),
                "time_to_second_token": raw.get("time_to_second_token", {}),
                **_aiperf_service_level_metrics(raw),
            },
            "agent_name": agent_name,
        }

        meta = raw.get("metadata", {})
        if isinstance(meta, dict):
            if "submission_valid" in meta:
                result_data["aiperf_metrics"]["submission_valid"] = meta["submission_valid"]
            if "submission_invalid_reasons" in meta:
                result_data["aiperf_metrics"]["submission_invalid_reasons"] = meta["submission_invalid_reasons"]
        if "context_overflow_count" in raw:
            result_data["aiperf_metrics"]["context_overflow_count"] = raw["context_overflow_count"]

        # Linkage fields — stored in result_json for traceability; ingest_result()
        # also reads these to set FK columns on the BenchmarkRun row.
        if target_id is not None:
            result_data["target_id"] = target_id
        if config_id is not None:
            result_data["config_id"] = config_id
        if proxy_deployment_id is not None:
            result_data["proxy_deployment_id"] = proxy_deployment_id
        if dataset_name is not None:
            result_data["dataset_name"] = dataset_name

        # Optional detail blocks — omitted when data absent (guard with is not None)
        if http_timing is not None:
            result_data["http_timing"] = http_timing
        if telemetry is not None:
            result_data["telemetry"] = telemetry
        if usage is not None:
            result_data["usage"] = usage

        return self.ingest_result(result_data)

    # ================================================================
    # Config CRUD
    # ================================================================

    def list_configs(
        self,
        tool: str | None = None,
        project_id: int | None = None,
        cluster_id: int | None = None,
    ) -> list[BenchmarkConfig]:
        """List all benchmark configs, optionally filtered by tool, project_id, or cluster_id."""
        query = self.db.query(BenchmarkConfig)
        if tool:
            query = query.filter(BenchmarkConfig.tool == tool)
        rows = query.order_by(BenchmarkConfig.name).all()
        if project_id is not None:
            rows = [c for c in rows if c.project_id in (None, project_id)]
        if cluster_id is not None:
            rows = [c for c in rows if c.cluster_id in (None, cluster_id)]
        return rows

    def get_config(self, config_id: int) -> BenchmarkConfig:
        """Get a benchmark config by ID."""
        config = self.db.query(BenchmarkConfig).filter(BenchmarkConfig.id == config_id).first()
        if not config:
            raise NotFoundError("benchmark_config", config_id)
        return config

    def create_config(self, data: dict) -> BenchmarkConfig:
        """Create a new benchmark config."""
        payload = dict(data)
        proj_id = payload.pop("project_id", None)
        clust_id = payload.pop("cluster_id", None)
        cfg_tags = payload.pop("tags", None)
        existing = self.db.query(BenchmarkConfig).filter(BenchmarkConfig.name == payload["name"]).first()
        if existing:
            raise ConflictError("benchmark_config", f"Config with name '{payload['name']}' already exists")

        config = BenchmarkConfig(**payload)
        if proj_id is not None:
            config.project_id = proj_id
        if clust_id is not None:
            config.cluster_id = clust_id
        if cfg_tags is not None:
            config.tags = cfg_tags
        self.db.add(config)
        self.db.flush()
        return config

    def update_config(self, config_id: int, data: dict) -> BenchmarkConfig:
        """Update a benchmark config."""
        config = self.get_config(config_id)
        payload = dict(data)
        proj_id = payload.pop("project_id", None)
        clust_id = payload.pop("cluster_id", None)
        cfg_tags = payload.pop("tags", None)

        if payload.get("name") and payload["name"] != config.name:
            existing = self.db.query(BenchmarkConfig).filter(BenchmarkConfig.name == payload["name"]).first()
            if existing:
                raise ConflictError("benchmark_config", f"Config with name '{payload['name']}' already exists")

        for key, value in payload.items():
            if value is not None:
                setattr(config, key, value)
        if proj_id is not None:
            config.project_id = proj_id
        if clust_id is not None:
            config.cluster_id = clust_id
        if cfg_tags is not None:
            config.tags = cfg_tags

        config.updated_at = datetime.now(UTC)
        self.db.flush()
        return config

    def delete_config(self, config_id: int) -> None:
        """Delete a benchmark config."""
        config = self.get_config(config_id)
        self.db.delete(config)
        self.db.flush()

    # ================================================================
    # Run Lifecycle
    # ================================================================

    def list_runs(
        self,
        proxy: str | None = None,
        tool: str | None = None,
        model: str | None = None,
        status: str | None = None,
        cluster_id: int | None = None,
        project_id: int | None = None,
        q: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[BenchmarkRun], int]:
        """List benchmark runs with optional filters, search and sort (nulls last)."""
        query = self.db.query(BenchmarkRun).options(
            joinedload(BenchmarkRun.target).joinedload(BenchmarkTarget.cluster),
            joinedload(BenchmarkRun.cluster),
            joinedload(BenchmarkRun.project),
            joinedload(BenchmarkRun.agent),
        )
        if proxy:
            query = query.filter(BenchmarkRun.proxy == proxy)
        if tool:
            query = query.filter(BenchmarkRun.tool == tool)
        if model:
            query = query.filter(BenchmarkRun.model == model)
        if status:
            query = query.filter(BenchmarkRun.status == status)
        if cluster_id or project_id is not None:
            from models.kubernetes import KubernetesCluster

            query = query.outerjoin(BenchmarkTarget, BenchmarkRun.target_id == BenchmarkTarget.id).outerjoin(
                KubernetesCluster, BenchmarkTarget.cluster_id == KubernetesCluster.id
            )
            if cluster_id:
                query = query.filter(
                    or_(
                        BenchmarkRun.cluster_id == cluster_id,
                        BenchmarkTarget.cluster_id == cluster_id,
                    )
                )
            if project_id is not None:
                query = query.outerjoin(BenchmarkAgent, BenchmarkRun.agent_id == BenchmarkAgent.id).filter(
                    or_(
                        BenchmarkRun.project_id == project_id,
                        KubernetesCluster.project_id == project_id,
                        BenchmarkAgent.project_id == project_id,
                    )
                )
        if q:
            like = f"%{q}%"
            query = query.filter(
                or_(
                    BenchmarkRun.run_label.ilike(like),
                    BenchmarkRun.model.ilike(like),
                    BenchmarkRun.proxy.ilike(like),
                )
            )

        total = query.count()
        column = getattr(BenchmarkRun, RUN_SORT_COLUMNS.get(sort, "created_at"))
        ordered = column.asc() if order == "asc" else column.desc()
        runs = query.order_by(ordered.nulls_last(), desc(BenchmarkRun.id)).limit(limit).offset(offset).all()
        self._attach_baseline_context(runs)
        return runs, total

    def get_run(self, run_id: int, with_details: bool = False) -> BenchmarkRun:
        """Get a benchmark run by ID."""
        query = self.db.query(BenchmarkRun).options(
            joinedload(BenchmarkRun.target).joinedload(BenchmarkTarget.cluster),
            joinedload(BenchmarkRun.cluster),
            joinedload(BenchmarkRun.project),
        )
        if with_details:
            query = query.options(
                joinedload(BenchmarkRun.config),
                joinedload(BenchmarkRun.agent),
            )
        run = query.filter(BenchmarkRun.id == run_id).first()
        if not run:
            raise NotFoundError("benchmark_run", run_id)
        self._attach_baseline_context([run])
        return run

    def _attach_baseline_context(self, runs: list[BenchmarkRun]) -> None:
        """Set transient baseline_latency_p99 / baseline_overall_rps on each run.

        These are not DB columns — computed here so BenchmarkRunResponse can carry
        the reference values the frontend regression badge diffs against. Left unset
        (None) when a run's (target_id, scenario_key, config_id, proxy, variant_label)
        context has no baseline, or when the run itself IS the baseline.
        """
        target_ids = {r.target_id for r in runs if r.target_id is not None}
        baselines: dict[tuple, BenchmarkRun] = {}
        if target_ids:
            candidates = (
                self.db.query(BenchmarkRun)
                .filter(BenchmarkRun.is_baseline.is_(True), BenchmarkRun.target_id.in_(target_ids))
                .all()
            )
            for b in candidates:
                baselines[(b.target_id, b.scenario_key, b.config_id, b.proxy, b.variant_label)] = b

        for r in runs:
            baseline = baselines.get((r.target_id, r.scenario_key, r.config_id, r.proxy, r.variant_label))
            has_reference = baseline is not None and baseline.id != r.id
            r.baseline_latency_p99 = baseline.latency_p99 if has_reference else None
            r.baseline_overall_rps = baseline.overall_rps if has_reference else None

    def set_baseline(self, run_id: int) -> BenchmarkRun:
        """Mark a completed run as the baseline for its (target_id, scenario_key,
        config_id, proxy, variant_label) context, clearing any previous baseline in
        that same context.

        Concurrency: locks every run row sharing the context with SELECT ... FOR
        UPDATE (ordered by id, so concurrent calls acquire locks in a consistent
        order and can't deadlock) before clearing + setting is_baseline. Locking
        is scoped to the context's identity columns (target_id/scenario_key/
        config_id/proxy/variant_label — immutable) rather than only rows currently
        flagged is_baseline=True (mutable): under READ COMMITTED, a lock query
        filtered on is_baseline=True can miss a just-committed flip from a concurrent
        transaction (Postgres re-checks the WHERE clause on the specific locked
        row, it doesn't re-scan for newly-matching rows), which would let two
        concurrent set_baseline calls each believe they cleared "the" prior
        baseline and both end up flagged — the exact bug this locking closes.
        No-op under SQLite (tests): SQLite has no row-level locking and every
        writer is already serialized.
        """
        target_run = self.get_run(run_id)
        if target_run.status != BenchmarkRunStatus.COMPLETED:
            raise BadRequestError("Only completed runs can be marked as baseline", code="RUN_NOT_COMPLETED")

        if target_run.target_id is None:
            raise BadRequestError("Cannot set baseline on a run without a target_id", code="MISSING_TARGET_ID")

        context_runs = (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.target_id == target_run.target_id,
                BenchmarkRun.scenario_key == target_run.scenario_key,
                BenchmarkRun.config_id == target_run.config_id,
                BenchmarkRun.proxy == target_run.proxy,
                BenchmarkRun.variant_label == target_run.variant_label,
            )
            .order_by(BenchmarkRun.id)
            .with_for_update()
            .all()
        )
        run = next(r for r in context_runs if r.id == run_id)

        for other in context_runs:
            if other.id != run.id and other.is_baseline:
                other.is_baseline = False

        run.is_baseline = True
        self.db.flush()
        self._attach_baseline_context([run])
        return run

    def unset_baseline(self, run_id: int) -> BenchmarkRun:
        """Clear the baseline flag on a run."""
        run = self.get_run(run_id)
        run.is_baseline = False
        self.db.flush()
        self._attach_baseline_context([run])
        return run

    def get_trends(
        self,
        target_id: int | None = None,
        proxy: str | None = None,
        scenario_key: str | None = None,
        config_id: int | None = None,
        limit: int = 50,
    ) -> dict:
        """Time-ordered (oldest-first) completed-run metrics for a target/proxy/scenario/
        config context. The current baseline for that context is always included, even
        when it falls outside the `limit` window."""

        def _base_query():
            query = self.db.query(BenchmarkRun).filter(BenchmarkRun.status == BenchmarkRunStatus.COMPLETED)
            if target_id is not None:
                query = query.filter(BenchmarkRun.target_id == target_id)
            if proxy:
                query = query.filter(BenchmarkRun.proxy == proxy)
            if scenario_key:
                query = query.filter(BenchmarkRun.scenario_key == scenario_key)
            if config_id is not None:
                query = query.filter(BenchmarkRun.config_id == config_id)
            return query

        runs = _base_query().order_by(desc(BenchmarkRun.created_at)).limit(limit).all()
        runs = list(reversed(runs))

        # Baseline only makes sense for single-context series. Baseline identity is the 5-tuple
        # (target_id, config_id, scenario_key, proxy, variant_label) — same as set_baseline locking.
        # If plotted series interleaves multiple contexts, do not return a cross-context baseline.
        contexts = {(r.target_id, r.config_id, r.scenario_key, r.proxy, r.variant_label) for r in runs}
        baseline_run = None
        if len(contexts) == 1 and runs:
            # Single-context series — pick baseline scoped to exactly this context
            context_tuple = contexts.pop()
            target_id_ctx, config_id_ctx, scenario_key_ctx, proxy_ctx, variant_label_ctx = context_tuple
            baseline_run = (
                self.db.query(BenchmarkRun)
                .filter(
                    BenchmarkRun.status == BenchmarkRunStatus.COMPLETED,
                    BenchmarkRun.is_baseline.is_(True),
                    BenchmarkRun.target_id == target_id_ctx,
                    BenchmarkRun.config_id == config_id_ctx,
                    BenchmarkRun.scenario_key == scenario_key_ctx,
                    BenchmarkRun.proxy == proxy_ctx,
                    BenchmarkRun.variant_label == variant_label_ctx,
                )
                .order_by(desc(BenchmarkRun.created_at))
                .first()
            )
            if baseline_run and not any(r.id == baseline_run.id for r in runs):
                runs.append(baseline_run)
                runs.sort(key=lambda r: r.created_at)

        return {
            "points": runs,
            "baseline_run_id": baseline_run.id if baseline_run else None,
        }

    def _resolve_run_scope(
        self,
        *,
        target: BenchmarkTarget | None = None,
        target_id: int | None = None,
        agent_id: int | None = None,
        explicit_cluster_id: int | None = None,
        explicit_project_id: int | None = None,
        tags: dict | None = None,
    ) -> tuple[int | None, int | None]:
        """Resolve validated (cluster_id, project_id) to persist on BenchmarkRun."""
        from models.kubernetes import KubernetesCluster
        from models.project import Project

        target_obj = target
        if target_obj is None and target_id is not None:
            target_obj = self.db.query(BenchmarkTarget).filter(BenchmarkTarget.id == target_id).first()

        cid: int | None = None
        if isinstance(explicit_cluster_id, int):
            cid = explicit_cluster_id
        elif target_obj is not None and target_obj.cluster_id is not None:
            cid = int(target_obj.cluster_id)
        elif isinstance(tags, dict) and str(tags.get("cluster_id", "")).isdigit():
            cid = int(tags["cluster_id"])

        agent_obj = (
            self.db.query(BenchmarkAgent).filter(BenchmarkAgent.id == agent_id).first()
            if agent_id is not None
            else None
        )
        if cid is None and agent_obj is not None and agent_obj.cluster_id is not None:
            cid = agent_obj.cluster_id

        cluster_obj = (
            self.db.query(KubernetesCluster).filter(KubernetesCluster.id == cid).first()
            if cid is not None
            else None
        )
        if cluster_obj is None:
            cid = None

        pid: int | None = None
        if isinstance(explicit_project_id, int):
            pid = explicit_project_id
        elif cluster_obj is not None and cluster_obj.project_id is not None:
            pid = int(cluster_obj.project_id)
        elif agent_obj is not None and agent_obj.project_id is not None:
            pid = int(agent_obj.project_id)

        if pid is not None and not self.db.query(Project.id).filter(Project.id == pid).first():
            pid = None
        return cid, pid

    def create_run(self, data: dict) -> BenchmarkRun:
        """Create a new benchmark run (triggered from UI)."""
        payload = dict(data)
        bnk_target = payload.pop("bnk_version_target", None)
        if payload.get("config_id"):
            config = self.get_config(payload["config_id"])
            if not payload.get("config_snapshot"):
                payload["config_snapshot"] = config.config_json
        if bnk_target and bnk_target != "auto":
            tags = dict(payload.get("tags") or {})
            tags.setdefault("bnk_version_target", bnk_target)
            payload["tags"] = tags

        cid, pid = self._resolve_run_scope(
            target_id=payload.get("target_id"),
            agent_id=payload.get("agent_id"),
            explicit_cluster_id=payload.get("cluster_id"),
            explicit_project_id=payload.get("project_id"),
            tags=payload.get("tags") if isinstance(payload.get("tags"), dict) else None,
        )
        payload["cluster_id"] = cid
        payload["project_id"] = pid

        run = BenchmarkRun(**payload)
        self.db.add(run)
        self.db.flush()
        return run

    def delete_run(self, run_id: int) -> None:
        """Delete a benchmark run."""
        run = self.get_run(run_id)
        if run.status == BenchmarkRunStatus.RUNNING:
            raise BadRequestError("Cannot delete a running benchmark — cancel it first", code="RUN_ACTIVE")
        group_id = run.run_group_id
        self.db.delete(run)
        self.db.flush()
        if group_id:
            self.recount_run_group(group_id)

    def recount_run_group(self, group_id: int) -> None:
        """Re-derive a group's counters from the children that still exist.

        A deleted child must not leave the group claiming runs it no longer has;
        a group with no children left holds nothing and is removed.
        """
        group = self.db.query(BenchmarkRunGroup).get(group_id)
        if not group:
            return
        remaining = self.db.query(BenchmarkRun).filter(BenchmarkRun.run_group_id == group_id).count()
        if remaining == 0:
            self.db.delete(group)
            self.db.flush()
            return
        group.total_runs = remaining
        self.maybe_finalize_run_group(group_id)

    def _cancel_single_run(self, run: BenchmarkRun, now: datetime) -> None:
        """Mark one run CANCELLED in place. No status-transition guard — callers
        that sweep a group must cancel non-terminal children unconditionally."""
        run.status = BenchmarkRunStatus.CANCELLED
        run.completed_at = now
        run.updated_at = now
        if run.started_at and run.duration_seconds is None:
            run.duration_seconds = (now - run.started_at).total_seconds()

    def cancel_run(self, run_id: int) -> BenchmarkRun:
        """Cancel a benchmark run.

        Standalone run (no run_group_id): cancel just this run.
        Group child: cancel-the-whole-group — every non-terminal sibling (PENDING
        and the RUNNING one) is cancelled and the group is finalized as CANCELLED.
        This prevents a single cancel from wedging the group in RUNNING forever
        with the sweep stalled. See cancel_run_group() for the running-child agent
        info the route uses to stop the live aiperf.
        """
        run = self.get_run(run_id)
        if run.status in BenchmarkRunStatus.terminal_states():
            raise BadRequestError(
                f"Cannot cancel run with terminal status '{run.status}'",
                code="INVALID_STATUS_TRANSITION",
            )
        now = datetime.now(UTC)
        self._cancel_single_run(run, now)
        if run.run_group_id:
            self._cancel_group_siblings(run.run_group_id, now, exclude_id=run.id)
            self._finalize_group_cancelled(run.run_group_id, now)
        self.db.flush()
        return run

    def _cancel_group_siblings(self, group_id: int, now: datetime, *, exclude_id: int) -> None:
        """Cancel every non-terminal sibling of a group (all PENDING + the RUNNING one)."""
        terminal = BenchmarkRunStatus.terminal_states()
        siblings = (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.run_group_id == group_id,
                BenchmarkRun.id != exclude_id,
                BenchmarkRun.status.notin_(list(terminal)),
            )
            .all()
        )
        for sib in siblings:
            self._cancel_single_run(sib, now)

    def _finalize_group_cancelled(self, group_id: int, now: datetime) -> None:
        """Finalize a group as CANCELLED after a cancel sweep, recomputing counts."""
        group = self.db.query(BenchmarkRunGroup).get(group_id)
        if not group:
            return
        children = self.db.query(BenchmarkRun).filter(BenchmarkRun.run_group_id == group_id).all()
        completed = [r for r in children if r.status == BenchmarkRunStatus.COMPLETED]
        failed = [r for r in children if r.status == BenchmarkRunStatus.FAILED]
        group.completed_runs = len(completed)
        group.failed_runs = len(failed)
        # A cancel sweep ends the group even if some children completed earlier:
        # the user asked to stop the whole sweep.
        group.status = BenchmarkRunStatus.CANCELLED
        group.completed_at = now
        group.aggregate_json = _aggregate_children(completed, children)
        if completed:
            self._roll_up_aggregate_metrics(group, completed)
        self.db.flush()

    def find_running_group_child(self, group_id: int) -> BenchmarkRun | None:
        """The currently-RUNNING child of a group, if any (used to stop live aiperf)."""
        return (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.run_group_id == group_id,
                BenchmarkRun.status == BenchmarkRunStatus.RUNNING,
            )
            .first()
        )

    # ================================================================
    # Run-Group Orchestration (Phase 6) — scenario → group + child runs
    # ================================================================

    def create_run_group_from_scenario(
        self,
        *,
        scenario_key: str,
        base_url: str,
        endpoint: str,
        model: str,
        target_id: int | None = None,
        proxy_id: int | None = None,
        proxy_type: str | None = None,
        agent_id: int | None = None,
        run_label: str | None = None,
        tags: dict | None = None,
        overrides: dict | None = None,
        steps: list[float] | None = None,
        extra_headers: list[str] | None = None,
    ) -> tuple[BenchmarkRunGroup, list[BenchmarkRun]]:
        """Expand a scenario into a parent run-group + N child runs (one per variant)."""
        try:
            preset = get_scenario(scenario_key)
        except KeyError as exc:
            raise BadRequestError(f"Unknown scenario '{scenario_key}'", code="UNKNOWN_SCENARIO") from exc

        try:
            child_configs = expand_scenario(
                scenario_key,
                base_url=base_url,
                endpoint=endpoint,
                model=model,
                overrides=overrides,
                steps=steps,
            )
        except ValueError as exc:
            raise BadRequestError(str(exc), code="INVALID_SCENARIO_STEPS") from exc
        deploy_obj = self.db.get(ProxyDeployment, proxy_id) if proxy_id else None
        if deploy_obj or extra_headers:
            child_configs = [
                merge_proxy_request_settings(cfg, deploy_obj, extra_headers=extra_headers)
                for cfg in child_configs
            ]

        group = BenchmarkRunGroup(
            scenario_key=scenario_key,
            scenario_name=preset.name,
            run_label=run_label or f"{scenario_key}-{proxy_type or 'run'}",
            target_id=target_id,
            proxy_id=proxy_id,
            agent_id=agent_id,
            proxy=proxy_type,
            model=model,
            base_url=base_url,
            tags=tags,
            status=BenchmarkRunStatus.PENDING,
            total_runs=len(child_configs),
            completed_runs=0,
            failed_runs=0,
        )
        self.db.add(group)
        self.db.flush()

        scope_cid, scope_pid = self._resolve_run_scope(
            target_id=target_id,
            agent_id=agent_id,
            tags=tags if isinstance(tags, dict) else None,
        )
        runs: list[BenchmarkRun] = []
        for config in child_configs:
            variant_label = config.get("_variant_label")
            run = BenchmarkRun(
                tool=config.get("tool", "aiperf"),
                proxy=proxy_type or "nodeport",
                model=model,
                base_url=base_url,
                run_label=variant_label,
                tags=tags,
                agent_id=agent_id,
                target_id=target_id,
                cluster_id=scope_cid,
                project_id=scope_pid,
                proxy_deployment_id=proxy_id,
                run_group_id=group.id,
                scenario_key=scenario_key,
                variant_label=variant_label,
                status=BenchmarkRunStatus.PENDING,
                config_snapshot=config,
            )
            self.db.add(run)
            runs.append(run)

        self.db.flush()
        logger.info(
            "Created run-group #%d scenario=%s with %d child runs",
            group.id,
            scenario_key,
            len(runs),
        )
        return group, runs

    def get_run_group(self, group_id: int) -> BenchmarkRunGroup:
        """Get a run-group by ID with its child runs eagerly loaded."""
        group = (
            self.db.query(BenchmarkRunGroup)
            .options(joinedload(BenchmarkRunGroup.runs))
            .filter(BenchmarkRunGroup.id == group_id)
            .first()
        )
        if not group:
            raise NotFoundError("benchmark_run_group", group_id)
        return group

    def list_run_groups(
        self,
        scenario_key: str | None = None,
        cluster_id: int | None = None,
        project_id: int | None = None,
        limit: int = 100,
    ) -> tuple[list[BenchmarkRunGroup], int]:
        """Run-groups (sweeps), newest first."""
        query = self.db.query(BenchmarkRunGroup).options(
            joinedload(BenchmarkRunGroup.target).joinedload(BenchmarkTarget.cluster),
        )
        if scenario_key:
            query = query.filter(BenchmarkRunGroup.scenario_key == scenario_key)
        if cluster_id or project_id is not None:
            from models.kubernetes import KubernetesCluster

            query = query.outerjoin(BenchmarkTarget, BenchmarkRunGroup.target_id == BenchmarkTarget.id).outerjoin(
                KubernetesCluster, BenchmarkTarget.cluster_id == KubernetesCluster.id
            )
            if cluster_id:
                query = query.filter(
                    or_(
                        BenchmarkTarget.cluster_id == cluster_id,
                        BenchmarkRunGroup.runs.any(BenchmarkRun.cluster_id == cluster_id),
                    )
                )
            if project_id is not None:
                query = query.filter(
                    or_(
                        KubernetesCluster.project_id == project_id,
                        BenchmarkRunGroup.runs.any(BenchmarkRun.project_id == project_id),
                    )
                )
        total = query.count()
        return query.order_by(desc(BenchmarkRunGroup.created_at)).limit(limit).all(), total

    def run_group_curves(self, group_ids: list[int]) -> dict:
        """Load curves: each group's completed children as points, in sweep order.

        Groups of the same scenario share variant labels, so points line up across
        proxies (one line per group). ``mismatch_reasons`` says why they may not.
        """
        groups = (
            self.db.query(BenchmarkRunGroup)
            .options(joinedload(BenchmarkRunGroup.runs))
            .filter(BenchmarkRunGroup.id.in_(group_ids))
            .all()
        )
        found = {g.id for g in groups}
        missing = [gid for gid in group_ids if gid not in found]
        if missing:
            raise NotFoundError("benchmark_run_groups", missing)
        by_id = {g.id: g for g in groups}

        out = []
        for gid in dict.fromkeys(group_ids):
            group = by_id[gid]
            runs = sorted(group.runs, key=lambda r: r.id)
            points = []
            for run in runs:
                if run.status != BenchmarkRunStatus.COMPLETED:
                    continue
                snap = run.config_snapshot if isinstance(run.config_snapshot, dict) else {}
                points.append(
                    {
                        "run_id": run.id,
                        "variant_label": run.variant_label,
                        "concurrency": snap.get("concurrency"),
                        "request_rate": snap.get("request_rate"),
                        "benchmark_duration": snap.get("benchmark_duration"),
                        "total_requests": run.total_requests,
                        "latency_p50": run.latency_p50,
                        "latency_p99": run.latency_p99,
                        "overall_rps": run.overall_rps,
                        "tokens_per_sec": run.tokens_per_sec,
                        "success_rate_pct": run.success_rate_pct,
                        **run_point_metrics(run),
                    }
                )
            first = next((r.config_snapshot for r in runs if isinstance(r.config_snapshot, dict)), {})
            out.append(
                {
                    **{
                        c: getattr(group, c)
                        for c in (
                            "id",
                            "scenario_key",
                            "scenario_name",
                            "run_label",
                            "status",
                            "target_id",
                            "proxy",
                            "model",
                            "total_runs",
                            "completed_runs",
                            "failed_runs",
                            "created_at",
                        )
                    },
                    "points": points,
                    # Open-loop sweeps step the request rate; the rest step concurrency.
                    "load_axis": "request_rate" if first.get("request_rate") is not None else "concurrency",
                    "goodput_targets": parse_goodput(first.get("goodput")),
                }
            )

        reasons = []
        for attr, label in (("scenario_key", "scenarios"), ("model", "models"), ("target_id", "targets")):
            if len({getattr(g, attr) for g in groups}) > 1:
                reasons.append(f"different {label}")
        return {"groups": out, "mismatch_reasons": reasons}

    def get_next_pending_group_run(self, group_id: int) -> BenchmarkRun | None:
        """Next not-yet-dispatched (pending) child of a run-group, lowest id first.

        Powers the gated dispatcher: child N+1 is sent only after N finishes, so
        benchmark runs execute strictly sequentially (never concurrently) and the
        group status reflects exactly one running run at a time.
        """
        return (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.run_group_id == group_id,
                BenchmarkRun.status == BenchmarkRunStatus.PENDING,
            )
            .order_by(BenchmarkRun.id)
            .first()
        )

    def get_first_pending_run_for_agent(self, agent_id: int) -> BenchmarkRun | None:
        """Find the earliest pending run assigned to an agent that has no sibling currently running."""
        running = (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.agent_id == agent_id,
                BenchmarkRun.status == BenchmarkRunStatus.RUNNING,
            )
            .first()
        )
        if running:
            return None
        return (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.agent_id == agent_id,
                BenchmarkRun.status == BenchmarkRunStatus.PENDING,
            )
            .order_by(BenchmarkRun.id)
            .first()
        )

    def fail_interrupted_runs_for_agent(
        self,
        agent_id: int,
        *,
        only: Collection[int] | None = None,
        keep: Collection[int] = (),
        reason: str = "agent reconnected; run interrupted",
    ) -> list[int]:
        """Mark an agent's RUNNING runs FAILED when their connection is gone.

        A run's result is reported over the WebSocket it was dispatched on, so a
        run whose connection is gone can never report back. Left RUNNING it
        blocks get_first_pending_run_for_agent (and the group claim guard)
        forever. ``only`` limits this to the given runs; ``keep`` spares runs
        whose dispatch is still in flight. Rolls up affected run-groups. Caller
        commits.
        """
        query = self.db.query(BenchmarkRun).filter(
            BenchmarkRun.agent_id == agent_id,
            BenchmarkRun.status == BenchmarkRunStatus.RUNNING,
        )
        if only is not None:
            query = query.filter(BenchmarkRun.id.in_(list(only)))
        runs = [r for r in query.all() if r.id not in keep]
        now = datetime.now(UTC)
        for run in runs:
            run.status = BenchmarkRunStatus.FAILED
            run.error_message = reason
            run.completed_at = now
        self.db.flush()
        for group_id in {r.run_group_id for r in runs if r.run_group_id}:
            self.maybe_finalize_run_group(group_id)
        return [r.id for r in runs]

    def reap_stale_state(
        self,
        live_agent_ids: Collection[int],
        in_flight_run_ids: Collection[int] = (),
        now: datetime | None = None,
    ) -> dict:
        """Reconcile agent/run status with reality (periodic job; caller commits).

        Status is only trustworthy while a WebSocket is open: a backend restart or
        an agent that vanished without closing leaves rows saying "connected" /
        "running" forever. Here:
          * an agent marked connected/running with no live WS and no heartbeat for
            AGENT_STALE_SECONDS is marked disconnected;
          * a RUNNING run whose agent has no live WS (after the same grace) can
            never report back, so it fails; one RUNNING past RUN_MAX_SECONDS fails;
          * a PENDING run never dispatched within PENDING_MAX_SECONDS fails.
        Affected run-groups are rolled up.
        """
        now = now or datetime.now(UTC)
        live = set(live_agent_ids)
        stale_before = now - timedelta(seconds=AGENT_STALE_SECONDS)

        def _older(ts: datetime | None, cutoff: datetime) -> bool:
            if ts is None:
                return True
            return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)) < cutoff

        disconnected = []
        for agent in self.db.query(BenchmarkAgent).filter(
            BenchmarkAgent.status.in_([BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING])
        ):
            if not _older(agent.last_heartbeat, stale_before):
                # Multi-worker uvicorn: an agent whose heartbeat is fresh is live on
                # whichever worker holds its WebSocket, even if not in this worker's map.
                live.add(agent.id)
            elif agent.id not in live:
                agent.status = BenchmarkAgentStatus.DISCONNECTED
                disconnected.append(agent.id)

        failed: dict[int, str] = {}
        active = (
            self.db.query(BenchmarkRun)
            .filter(BenchmarkRun.status.in_([BenchmarkRunStatus.RUNNING, BenchmarkRunStatus.PENDING]))
            .all()
        )
        # A sweep runs its children one at a time, so a pending child of a group
        # that is still progressing is queued, not stuck.
        progressing_groups = {
            r.run_group_id
            for r in active
            if r.run_group_id and r.status == BenchmarkRunStatus.RUNNING and r.agent_id in live
        }
        for run in active:
            if run.id in in_flight_run_ids:
                continue
            if run.status == BenchmarkRunStatus.PENDING and run.run_group_id in progressing_groups:
                continue
            if run.status == BenchmarkRunStatus.RUNNING:
                started = run.started_at or run.updated_at or run.created_at
                if run.agent_id not in live and _older(started, stale_before):
                    failed[run.id] = "agent not connected; run cannot report back"
                elif _older(started, now - timedelta(seconds=RUN_MAX_SECONDS)):
                    failed[run.id] = f"still running after {RUN_MAX_SECONDS // 3600}h; timed out"
            elif _older(run.created_at, now - timedelta(seconds=PENDING_MAX_SECONDS)):
                failed[run.id] = f"not dispatched within {PENDING_MAX_SECONDS // 3600}h"

        groups = set()
        for run in (r for r in active if r.id in failed):
            run.status = BenchmarkRunStatus.FAILED
            run.error_message = failed[run.id]
            run.completed_at = now
            if run.run_group_id:
                groups.add(run.run_group_id)
        self.db.flush()
        for group_id in groups:
            self.maybe_finalize_run_group(group_id)
        if disconnected or failed:
            logger.info("Benchmark reaper: agents disconnected %s, runs failed %s", disconnected, sorted(failed))
        return {"agents_disconnected": disconnected, "runs_failed": sorted(failed)}

    def claim_pending_run(self, run_id: int, group_id: int | None = None) -> bool:
        """Atomically transition a run PENDING→RUNNING. Returns True iff this call
        won the claim (rowcount == 1).

        Closes the gated-dispatch double-dispatch race: two near-simultaneous
        terminal WS messages can both select the same lowest-id PENDING child via
        get_next_pending_group_run. Guarding the transition with a conditional
        UPDATE (WHERE status='pending') means exactly one caller flips it to RUNNING
        and dispatches; the loser sees rowcount 0 and skips, so aiperf is invoked
        once. Caller commits the surrounding transaction.
        ``group_id`` adds the group-sequential guard (MAJOR-2 / MAJOR-A):
        Under PostgreSQL READ COMMITTED, evaluating NOT EXISTS without a lock can
        suffer write-skew if concurrent transactions claim different sibling rows.
        To guarantee mutual exclusion across transactions, we acquire an exclusive row
        lock on the group (``with_for_update()``) before evaluating the conditional
        UPDATE requiring that NO sibling of that group is currently RUNNING.
        This serializes all sibling claims within a group so two children can never
        both be claimed/RUNNING simultaneously. Standalone (group-less) runs omit
        ``group_id`` and rely on the single-row atomic guard.
        """
        now = datetime.now(UTC)
        filters = [
            BenchmarkRun.id == run_id,
            BenchmarkRun.status == BenchmarkRunStatus.PENDING,
        ]
        if group_id is not None:
            # Lock the group row to serialize sibling claims across concurrent transactions
            # under PostgreSQL READ COMMITTED (MAJOR-A / INV-8).
            # SQLite (test env) ignores with_for_update() and serializes via its database write lock.
            self.db.query(BenchmarkRunGroup).filter(BenchmarkRunGroup.id == group_id).with_for_update().first()
            sibling = aliased(BenchmarkRun)
            running_sibling = (
                self.db.query(sibling.id)
                .filter(
                    sibling.run_group_id == group_id,
                    sibling.status == BenchmarkRunStatus.RUNNING,
                )
                .exists()
            )
            filters.append(~running_sibling)
        result = (
            self.db.query(BenchmarkRun)
            .filter(*filters)
            .update(
                {
                    BenchmarkRun.status: BenchmarkRunStatus.RUNNING,
                    BenchmarkRun.started_at: now,
                    BenchmarkRun.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        if result == 1:
            from services.ws_worker_relay import register_dispatching_run

            register_dispatching_run(run_id)
            self._record_model_server_start(run_id)
        return result == 1

    def _record_model_server_start(self, run_id: int) -> None:
        """Snapshot the target's model-server counters as the run starts (see model_server_stats)."""
        run = self.db.get(BenchmarkRun, run_id)
        target = self.db.get(BenchmarkTarget, run.target_id) if run and run.target_id else None
        snap = model_server_stats.snapshot(self.db, target) if target else None
        if snap:
            run.result_json = {"model_server_before": snap}

    def _model_server_stats(self, run: BenchmarkRun) -> dict | None:
        """Counter deltas since the run started, or None when there is no start snapshot."""
        before = run.result_json.get("model_server_before") if isinstance(run.result_json, dict) else None
        target = self.db.get(BenchmarkTarget, run.target_id) if before and run.target_id else None
        return model_server_stats.delta(before, model_server_stats.snapshot(self.db, target)) if target else None

    def release_claimed_run(self, run_id: int) -> None:
        """Revert a claimed run RUNNING→PENDING (e.g. WS send failed after claim).

        Uses a conditional bulk UPDATE for the same reason claim_pending_run does:
        the claim was a synchronize_session=False UPDATE, so the in-session ORM
        object is stale and an attribute write would be a no-op. The WHERE guard
        keeps this safe — it only reverts a row still in RUNNING.
        """
        from services.ws_worker_relay import clear_dispatching_run

        clear_dispatching_run(run_id)
        self.db.query(BenchmarkRun).filter(
            BenchmarkRun.id == run_id,
            BenchmarkRun.status == BenchmarkRunStatus.RUNNING,
        ).update(
            {
                BenchmarkRun.status: BenchmarkRunStatus.PENDING,
                BenchmarkRun.started_at: None,
                BenchmarkRun.updated_at: datetime.now(UTC),
            },
            synchronize_session=False,
        )

    def mark_run_group_running_if_pending(self, group_id: int) -> bool:
        """Atomically transition a run-group PENDING→RUNNING if it has a running child.

        Returns True iff this call transitioned the row (rowcount == 1).
        """
        if not self.find_running_group_child(group_id):
            return False
        now = datetime.now(UTC)
        result = (
            self.db.query(BenchmarkRunGroup)
            .filter(
                BenchmarkRunGroup.id == group_id,
                BenchmarkRunGroup.status == BenchmarkRunStatus.PENDING,
            )
            .update(
                {
                    BenchmarkRunGroup.status: BenchmarkRunStatus.RUNNING,
                    BenchmarkRunGroup.started_at: now,
                    BenchmarkRunGroup.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        return result == 1

    def maybe_finalize_run_group(self, group_id: int) -> BenchmarkRunGroup | None:
        """Recompute group counts; roll up aggregate metrics when all children terminal.

        Idempotent. Updates completed/failed counts on every call, and only sets the
        group to a terminal status + writes the aggregate once no child is still
        pending/running.
        """
        group = self.db.query(BenchmarkRunGroup).get(group_id)
        if not group:
            return None

        children = self.db.query(BenchmarkRun).filter(BenchmarkRun.run_group_id == group_id).all()
        terminal = BenchmarkRunStatus.terminal_states()
        completed = [r for r in children if r.status == BenchmarkRunStatus.COMPLETED]
        failed = [r for r in children if r.status == BenchmarkRunStatus.FAILED]
        cancelled = [r for r in children if r.status == BenchmarkRunStatus.CANCELLED]

        group.completed_runs = len(completed)
        group.failed_runs = len(failed)

        all_terminal = all(r.status in terminal for r in children) and len(children) > 0
        if not all_terminal:
            if group.status == BenchmarkRunStatus.PENDING and any(
                r.status == BenchmarkRunStatus.RUNNING for r in children
            ):
                group.status = BenchmarkRunStatus.RUNNING
            self.db.flush()
            return group

        # All children terminal — finalize. CANCELLED is terminal too: count it
        # explicitly so completed + failed + cancelled == total. Status rule:
        # any COMPLETED → COMPLETED; else all-cancelled → CANCELLED; else FAILED.
        if completed:
            group.status = BenchmarkRunStatus.COMPLETED
        elif cancelled and not failed:
            group.status = BenchmarkRunStatus.CANCELLED
        else:
            group.status = BenchmarkRunStatus.FAILED
        group.completed_at = datetime.now(UTC)
        group.aggregate_json = _aggregate_children(completed, children)

        if completed:
            self._roll_up_aggregate_metrics(group, completed)

        self.db.flush()
        logger.info(
            "Finalized run-group #%d status=%s (%d completed, %d failed, %d cancelled / %d total)",
            group.id,
            group.status,
            group.completed_runs,
            group.failed_runs,
            len(cancelled),
            group.total_runs,
        )
        return group

    @staticmethod
    def _roll_up_aggregate_metrics(group: BenchmarkRunGroup, completed: list[BenchmarkRun]) -> None:
        """Write rolled-up aggregate metrics onto the group from its completed children."""
        p50s = [r.latency_p50 for r in completed if r.latency_p50 is not None]
        p99s = [r.latency_p99 for r in completed if r.latency_p99 is not None]
        # Peak across the sweep = the best child throughput (aiperf reports averages).
        rpss = [r.overall_rps for r in completed if r.overall_rps is not None]
        tok = [r.total_output_tokens for r in completed if r.total_output_tokens is not None]
        group.avg_latency_p50 = sum(p50s) / len(p50s) if p50s else None
        group.avg_latency_p99 = sum(p99s) / len(p99s) if p99s else None
        group.peak_rps = max(rpss) if rpss else None
        group.total_output_tokens = sum(tok) if tok else None

    # ================================================================
    # Agent Management
    # ================================================================

    def register_agent(self, data: dict) -> BenchmarkAgent:
        """Register a test client agent (called via curl or script)."""
        # Upsert — if agent with same name exists, update it
        existing = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.name == data["name"]).first()

        if existing:
            incoming_host = data.get("hostname")
            if incoming_host and incoming_host not in ("localhost", "127.0.0.1", ""):
                # If incoming hostname is a short docker container id but existing has an instance id, keep instance id
                if not (
                    len(incoming_host) == 12
                    and all(c in "0123456789abcdef" for c in incoming_host)
                    and existing.hostname
                    and existing.hostname.startswith("i-")
                ):
                    existing.hostname = incoming_host
            incoming_ip = data.get("ip_address")
            if incoming_ip and incoming_ip not in ("127.0.0.1", "::1", "localhost"):
                existing.ip_address = incoming_ip
            elif not existing.ip_address and incoming_ip:
                existing.ip_address = incoming_ip
            if existing.ip_address in (None, "", "127.0.0.1", "::1", "localhost") and existing.host_ip:
                existing.ip_address = existing.host_ip
            if data.get("tags"):
                merged = dict(existing.tags or {})
                merged.update(data["tags"])
                existing.tags = merged
            if data.get("infra"):
                tags_dict = dict(existing.tags or {})
                tags_dict["infra"] = data["infra"]
                existing.tags = tags_dict
            if data.get("project_id") and not existing.project_id:
                existing.project_id = data["project_id"]
            if data.get("host_ip") and not existing.host_ip:
                existing.host_ip = data["host_ip"]
            existing.capabilities = data.get("capabilities", existing.capabilities)
            # Status is left alone: only the agent WebSocket marks an agent connected.
            existing.last_heartbeat = datetime.now(UTC)
            existing.updated_at = datetime.now(UTC)
            self.db.flush()
            return existing

        payload = dict(data)
        infra = payload.pop("infra", None)
        if infra:
            tags_dict = dict(payload.get("tags") or {})
            tags_dict.setdefault("infra", infra)
            payload["tags"] = tags_dict

        agent = BenchmarkAgent(
            **payload,
            # Connected once its WebSocket opens; registering alone cannot take runs.
            status=BenchmarkAgentStatus.DISCONNECTED,
            last_heartbeat=datetime.now(UTC),
        )
        self.db.add(agent)
        self.db.flush()
        return agent

    def list_agents(
        self,
        project_id: int | None = None,
        cluster_id: int | None = None,
    ) -> list[BenchmarkAgent]:
        """List registered agents, optionally filtered by project_id or cluster_id."""
        query = self.db.query(BenchmarkAgent)
        if project_id is not None:
            query = query.filter(or_(BenchmarkAgent.project_id == project_id, BenchmarkAgent.project_id.is_(None)))
        rows = query.order_by(BenchmarkAgent.name).all()
        if cluster_id is not None:
            rows = [a for a in rows if a.cluster_id in (None, cluster_id)]
        return rows

    def get_agent(self, agent_id: int) -> BenchmarkAgent:
        """Get an agent by ID."""
        agent = self.db.query(BenchmarkAgent).filter(BenchmarkAgent.id == agent_id).first()
        if not agent:
            raise NotFoundError("benchmark_agent", agent_id)
        return agent

    def update_agent(self, agent_id: int, data: dict) -> BenchmarkAgent:
        """Update an agent's attributes (name, projects, tags, capabilities, etc.)."""
        agent = self.get_agent(agent_id)
        if "name" in data and data["name"] is not None:
            new_name = data["name"].strip()
            if not new_name:
                raise BadRequestError("Agent name cannot be empty")
            if new_name != agent.name:
                existing = (
                    self.db.query(BenchmarkAgent)
                    .filter(BenchmarkAgent.name == new_name, BenchmarkAgent.id != agent_id)
                    .first()
                )
                if existing:
                    raise ConflictError("agent", f"Agent with name '{new_name}' already exists")
                agent.name = new_name

        if "hostname" in data and data["hostname"] is not None:
            agent.hostname = data["hostname"]

        if "ip_address" in data:
            agent.ip_address = data["ip_address"]

        if "host_ip" in data:
            agent.host_ip = data["host_ip"]

        if "project_id" in data:
            agent.project_id = data["project_id"]

        tags = dict(agent.tags or {})
        if "connected_projects" in data and data["connected_projects"] is not None:
            tags["connected_projects"] = data["connected_projects"]

        if "infra" in data and data["infra"] is not None:
            tags["infra"] = data["infra"]

        if "tags" in data and data["tags"] is not None:
            tags.update(data["tags"])

        agent.tags = tags

        if "capabilities" in data and data["capabilities"] is not None:
            caps = dict(agent.capabilities or {})
            caps.update(data["capabilities"])
            agent.capabilities = caps

        agent.updated_at = datetime.now(UTC)
        self.db.flush()
        return agent

    def update_agent_status(self, agent_id: int, status: str) -> BenchmarkAgent:
        """Update agent connection status."""
        agent = self.get_agent(agent_id)
        agent.status = status
        agent.last_heartbeat = datetime.now(UTC)
        agent.updated_at = datetime.now(UTC)
        tags = agent.tags if isinstance(agent.tags, dict) else {}
        is_self_managed = not agent.managed or bool(tags.get("managed_by")) or not agent.ssh_credential_id
        if status == "connected" and is_self_managed and agent.provision_status in ("failed", "unprovisioned"):
            agent.provision_status = "self_managed"
            agent.provision_message = "Self-managed outbound agent connected via WebSocket"
        self.db.flush()
        return agent

    def update_agent_heartbeat(self, agent_id: int) -> BenchmarkAgent:
        """Update agent heartbeat timestamp."""
        agent = self.get_agent(agent_id)
        agent.last_heartbeat = datetime.now(UTC)
        self.db.flush()
        return agent

    def delete_agent(self, agent_id: int) -> None:
        """Deregister an agent."""
        agent = self.get_agent(agent_id)
        self.db.delete(agent)
        self.db.flush()

    # ================================================================
    # Comparison — proxy vs proxy
    # ================================================================

    def compare_runs(self, run_ids: list[int]) -> dict:
        """Compare multiple benchmark runs side-by-side (proxy comparison)."""
        runs = self.db.query(BenchmarkRun).filter(BenchmarkRun.id.in_(run_ids)).all()

        if len(runs) != len(run_ids):
            found_ids = {r.id for r in runs}
            missing = [rid for rid in run_ids if rid not in found_ids]
            raise NotFoundError("benchmark_runs", missing)

        # Build per-run metrics
        run_metrics = []
        for run in runs:
            run_metrics.append(
                {
                    "run_id": run.id,
                    "proxy": run.proxy,
                    "model": run.model,
                    "tool": run.tool,
                    "run_label": run.run_label,
                    "config_id": run.config_id,
                    "scenario_key": run.scenario_key,
                    "variant_label": run.variant_label,
                    "status": run.status,
                    "total_requests": run.total_requests,
                    "success_rate_pct": run.success_rate_pct,
                    "latency_p50": run.latency_p50,
                    "latency_p99": run.latency_p99,
                    "overall_rps": run.overall_rps,
                    "peak_rps": run.peak_rps,
                    "tokens_per_sec": run.tokens_per_sec,
                    "total_output_tokens": run.total_output_tokens,
                    "total_input_tokens": (run.result_json or {}).get("total_input_tokens")
                    if isinstance(run.result_json, dict)
                    else None,
                    "duration_seconds": run.duration_seconds,
                    "tags": run.tags,
                    "config_snapshot": run.config_snapshot,
                    "pods": ((run.result_json or {}).get("model_server") or {}).get("pods")
                    if isinstance(run.result_json, dict)
                    else None,
                    **run_point_metrics(run),
                }
            )

        # Determine winners per metric
        winners = {}
        completed_metrics = [m for m in run_metrics if m["status"] == "completed"]
        if completed_metrics:
            # Lower is better
            for metric in [
                "latency_p50",
                "latency_p99",
                "ttft_avg",
                "ttft_p10",
                "ttft_p25",
                "ttft_p50",
                "ttft_p90",
                "ttft_p99",
                "itl_avg",
                "itl_p99",
                "tst_avg",
                "error_rate_pct",
                "load_spread",
                "preemptions",
            ]:
                vals = [(m["run_id"], m.get(metric)) for m in completed_metrics if m.get(metric) is not None]
                if vals:
                    winners[metric] = min(vals, key=lambda x: x[1])[0]
            # Higher is better
            for metric in [
                "overall_rps",
                "peak_rps",
                "tokens_per_sec",
                "success_rate_pct",
                "per_user_throughput_avg",
                "per_user_throughput_p50",
                "goodput",
                "good_request_pct",
                "cache_hit_pct",
            ]:
                vals = [(m["run_id"], m.get(metric)) for m in completed_metrics if m.get(metric) is not None]
                if vals:
                    winners[metric] = max(vals, key=lambda x: x[1])[0]

        # Compute KV-cache hit-rate delta vs non-EPP baseline when both arms are present
        non_epp_hits = [
            m["cache_hit_pct"]
            for m in run_metrics
            if m.get("cache_hit_pct") is not None and m.get("proxy") in ("f5-bnk", "nodeport", "envoy", "nginx", "haproxy")
        ]
        baseline_hit = non_epp_hits[0] if non_epp_hits else None
        for m in run_metrics:
            if baseline_hit is not None and m.get("cache_hit_pct") is not None and m.get("proxy") not in ("f5-bnk", "nodeport"):
                m["kv_cache_hit_rate_delta"] = round(m["cache_hit_pct"] - baseline_hit, 1)

        # Mismatch warning — comparing runs built from different configs or scenarios can
        # silently mislead (e.g., "which proxy is faster" when the workloads differ too).
        # Proxies and variants are deliberately-varied comparison dimensions on the Compare tab.
        config_ids = {m["config_id"] for m in run_metrics}
        scenario_keys = {m["scenario_key"] for m in run_metrics}
        context_mismatch = len(config_ids) > 1 or len(scenario_keys) > 1
        # Simulated and real model servers (or different replica counts) are not comparable.
        server_mismatch = len({_model_server_key(r.tags) for r in runs}) > 1

        return {
            "runs": run_metrics,
            "winners": winners,
            "context_mismatch": context_mismatch,
            "server_mismatch": server_mismatch,
        }

    # ================================================================
    # Summary & Stats
    # ================================================================

    def get_summary(self, cluster_id: int | None = None, project_id: int | None = None) -> dict:
        """Get dashboard summary of benchmark activity."""
        from models.kubernetes import KubernetesCluster

        seven_days_ago = datetime.now(UTC) - timedelta(days=7)
        is_completed = BenchmarkRun.status == BenchmarkRunStatus.COMPLETED

        def _apply_scope(q):
            if cluster_id or project_id is not None:
                q = q.outerjoin(BenchmarkTarget, BenchmarkRun.target_id == BenchmarkTarget.id)
                if cluster_id:
                    q = q.filter(
                        or_(
                            BenchmarkRun.cluster_id == cluster_id,
                            BenchmarkTarget.cluster_id == cluster_id,
                        )
                    )
                if project_id is not None:
                    q = q.outerjoin(KubernetesCluster, BenchmarkTarget.cluster_id == KubernetesCluster.id).filter(
                        or_(
                            BenchmarkRun.project_id == project_id,
                            KubernetesCluster.project_id == project_id,
                        )
                    )
            return q

        agg_query = _apply_scope(
            self.db.query(
                func.count(BenchmarkRun.id).label("total_runs"),
                func.coalesce(func.sum(case((is_completed, 1), else_=0)), 0).label("completed_runs"),
                func.coalesce(
                    func.sum(case((BenchmarkRun.status == BenchmarkRunStatus.FAILED, 1), else_=0)), 0
                ).label("failed_runs"),
                func.coalesce(
                    func.sum(case((BenchmarkRun.status == BenchmarkRunStatus.RUNNING, 1), else_=0)), 0
                ).label("running_count"),
                func.avg(case((is_completed, BenchmarkRun.latency_p50), else_=None)).label("avg_p50"),
                func.avg(case((is_completed, BenchmarkRun.overall_rps), else_=None)).label("avg_rps"),
                func.avg(case((is_completed, BenchmarkRun.success_rate_pct), else_=None)).label("avg_success"),
                func.max(BenchmarkRun.created_at).label("last_run_at"),
                func.coalesce(func.sum(case((BenchmarkRun.created_at >= seven_days_ago, 1), else_=0)), 0).label(
                    "runs_last_7d"
                ),
            )
        )

        agg = agg_query.one()

        # Runs by proxy
        proxy_query = _apply_scope(
            self.db.query(
                BenchmarkRun.proxy,
                func.count(BenchmarkRun.id).label("count"),
                func.avg(BenchmarkRun.latency_p50).label("avg_p50"),
                func.avg(BenchmarkRun.overall_rps).label("avg_rps"),
            ).filter(BenchmarkRun.status == BenchmarkRunStatus.COMPLETED)
        )
        proxy_stats = proxy_query.group_by(BenchmarkRun.proxy).order_by(desc("count")).all()
        runs_by_proxy = [
            {
                "proxy": row.proxy,
                "count": row.count,
                "avg_p50": round(row.avg_p50, 4) if row.avg_p50 else None,
                "avg_rps": round(row.avg_rps, 2) if row.avg_rps else None,
            }
            for row in proxy_stats
        ]

        # Runs by tool
        tool_query = _apply_scope(
            self.db.query(
                BenchmarkRun.tool,
                func.count(BenchmarkRun.id).label("count"),
            )
        )
        tool_stats = tool_query.group_by(BenchmarkRun.tool).all()
        runs_by_tool = [{"tool": row.tool, "count": row.count} for row in tool_stats]

        return {
            "total_runs": int(agg.total_runs or 0),
            "completed_runs": int(agg.completed_runs or 0),
            "failed_runs": int(agg.failed_runs or 0),
            "running_count": int(agg.running_count or 0),
            "avg_latency_p50": round(agg.avg_p50, 4) if agg.avg_p50 else None,
            "avg_rps": round(agg.avg_rps, 2) if agg.avg_rps else None,
            "avg_success_rate": round(agg.avg_success, 2) if agg.avg_success else None,
            "last_run_at": agg.last_run_at,
            "runs_last_7d": int(agg.runs_last_7d or 0),
            "runs_by_proxy": runs_by_proxy,
            "runs_by_tool": runs_by_tool,
        }


# ================================================================
# Helpers
# ================================================================

# aiperf summary metrics kept verbatim (unit + stats) for service-level views:
# goodput (DistServe/MLPerf SLO attainment), error rate, output-length integrity,
# total token throughput. Absent keys (older aiperf, no --goodput) are skipped.
_SERVICE_LEVEL_KEYS = (
    "goodput",
    "good_request_count",
    "good_request_fraction",
    "request_error_rate",
    "osl_mismatch_count",
    "osl_mismatch_diff_pct",
    "total_token_throughput",
    "time_to_first_output_token",
    "prefill_throughput_per_user",
    "effective_concurrency",
)


def parse_goodput(value: object) -> dict[str, float]:
    """aiperf goodput string ("time_to_first_token:2000 inter_token_latency:200") → {metric: ms}."""
    out: dict[str, float] = {}
    if isinstance(value, str):
        for pair in value.split():
            key, _, num = pair.partition(":")
            try:
                out[key] = float(num)
            except ValueError:
                continue
    return out


def _stat(metric: object, *names: str) -> float | None:
    if not isinstance(metric, dict):
        return None
    for name in names:
        if metric.get(name) is not None:
            return metric[name]
    return None


def _model_server_key(tags: object) -> tuple:
    """What served a run (engine, simulated profile, replicas) — runs differing here are not comparable."""
    t = tags if isinstance(tags, dict) else {}
    return (t.get("model_server"), t.get("sim_profile"), t.get("model_server_replicas"))


def run_point_metrics(run: BenchmarkRun) -> dict:
    """Per-run tail-latency and service-level metrics (ms for latencies), from result_json.

    Percentiles rather than averages: industry comparisons (InferenceMAX, MLPerf)
    judge p50/p99 TTFT and inter-token latency, plus goodput / SLO attainment.
    """
    rj = run.result_json if isinstance(run.result_json, dict) else {}
    am = rj.get("aiperf_metrics") if isinstance(rj.get("aiperf_metrics"), dict) else {}
    ttft, itl, per_user = am.get("ttft"), am.get("itl"), am.get("output_token_throughput_per_user")
    good = _stat(am.get("good_request_fraction"), "avg")
    total = run.total_requests or 0
    snapshot = run.config_snapshot if isinstance(run.config_snapshot, dict) else {}
    served = (rj.get("model_server") or {}).get("totals") or {}
    return {
        # What the router did, from the model-server pods (model_server_stats).
        "cache_hit_pct": served.get("hit_pct"),
        "kv_cache_hit_rate_delta": run.kv_cache_hit_rate_delta,
        "is_simulated_gpu": run.is_simulated_gpu,
        "load_spread": served.get("load_spread"),
        "max_share_pct": served.get("max_share_pct"),
        "preemptions": served.get("preemptions"),
        "ttft_avg": _stat(ttft, "avg", "mean"),
        "ttft_p10": _stat(ttft, "p10"),
        "ttft_p25": _stat(ttft, "p25"),
        "ttft_p50": _stat(ttft, "p50"),
        "ttft_p90": _stat(ttft, "p90"),
        "ttft_p99": _stat(ttft, "p99"),
        "itl_avg": _stat(itl, "avg", "mean"),
        "itl_p50": _stat(itl, "p50"),
        "itl_p99": _stat(itl, "p99"),
        "tst_avg": _stat(am.get("time_to_second_token"), "avg", "mean"),
        "osl_avg": _stat(am.get("osl"), "avg", "mean"),
        "isl_avg": _stat(am.get("isl"), "avg", "mean"),
        "per_user_throughput_avg": _stat(per_user, "avg", "mean"),
        "per_user_throughput_p50": _stat(per_user, "p50"),
        "goodput": _stat(am.get("goodput"), "avg"),
        "good_request_pct": good * 100 if good is not None else None,
        "error_rate_pct": (run.failed_requests or 0) / total * 100 if total else None,
        "requested_osl": snapshot.get("output_tokens_mean") or snapshot.get("osl"),
        # Open loop: requests in flight on average; it climbs as the proxy queues.
        "effective_concurrency": _stat(am.get("effective_concurrency"), "avg", "mean"),
    }


def _aiperf_service_level_metrics(raw: dict) -> dict:
    out = {k: raw[k] for k in _SERVICE_LEVEL_KEYS if isinstance(raw.get(k), dict)}
    if isinstance(raw.get("error_summary"), list) and raw["error_summary"]:
        out["error_summary"] = raw["error_summary"][:20]
    return out


def _aggregate_children(
    completed: list[BenchmarkRun],
    all_children: list[BenchmarkRun] | None = None,
) -> dict:
    """Build a per-variant aggregate rollup from completed child runs.

    Only completed runs carry metrics, so the per-variant block lists those. But
    cancelled/failed children must not vanish from the accounting: when the full
    child list is supplied, emit a ``status_counts`` breakdown so a finalized group
    where some children were cancelled still reconciles (completed + failed +
    cancelled + pending/running == total).
    """
    agg: dict = {
        "variants": [
            {
                "run_id": r.id,
                "variant_label": r.variant_label,
                "concurrency": (r.config_snapshot or {}).get("concurrency"),
                "latency_p50": r.latency_p50,
                "latency_p99": r.latency_p99,
                "overall_rps": r.overall_rps,
                "peak_rps": r.peak_rps,
                "tokens_per_sec": r.tokens_per_sec,
                "total_output_tokens": r.total_output_tokens,
            }
            for r in completed
        ],
    }
    if all_children is not None:
        counts: dict[str, int] = {}
        for r in all_children:
            key = str(r.status)
            counts[key] = counts.get(key, 0) + 1
        agg["status_counts"] = counts
    hit_vals = [
        ((r.result_json or {}).get("model_server") or {}).get("totals", {}).get("hit_pct")
        for r in completed
        if isinstance(r.result_json, dict)
    ]
    hit_nums = [float(x) for x in hit_vals if x is not None]
    if hit_nums:
        agg["kv_cache_hit_rate_delta"] = round(sum(hit_nums) / len(hit_nums), 1)
    return agg


def validate_ab_proxy_pair(baseline_deploy: ProxyDeployment, epp_deploy: ProxyDeployment) -> None:
    """Reject A/B comparisons where the baseline arm routes through an EPP or equals the candidate arm."""
    if baseline_deploy.id == epp_deploy.id:
        raise BadRequestError(
            "A/B comparison requires distinct baseline and candidate proxy deployments",
            code="INVALID_EPP_BASELINE",
        )
    base_epp = str(((baseline_deploy.routing_info or {}).get("epp")) or "")
    if (
        baseline_deploy.proxy_type in ("f5-bnk-epp", "envoy-ai-gateway", "llm-d-router")
        or "F5 Endpoint Picker" in base_epp
        or ("InferencePool" in base_epp and "none" not in base_epp.lower())
    ):
        raise BadRequestError(
            f"Baseline proxy '{baseline_deploy.proxy_type}' (id={baseline_deploy.id}) routes through an Endpoint Picker "
            f"({base_epp}); select a non-EPP Service/Gateway baseline (f5-bnk, direct, or nodeport) for A/B comparison.",
            code="INVALID_EPP_BASELINE",
        )


def _parse_iso(iso_str: str | None) -> datetime | None:
    """Parse an ISO 8601 datetime string, returning None on failure."""
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
