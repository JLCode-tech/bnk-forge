"""Benchmark scenario registry — faithful reproduction of the f5-epp benchmark methodology.

A SCENARIO is a named, opinionated load-test recipe (e.g. ``prefix-cache``). The backend
EXPANDS a scenario into one parent RUN-GROUP plus N child runs — one per concurrency point
and/or phase. Each child run is still a single aiperf invocation dispatched to the external
agent over the existing WebSocket protocol, so the agent stays one-run-one-call.

This module is PURE and easily unit-testable: ``expand_scenario(key, base_url, model, ...)``
returns a list of per-child aiperf config dicts. There is no DB or I/O here.

Config dict keys map directly to ``forge_agent._build_aiperf_command()`` flag handling:
the keys are aiperf flag names with dashes replaced by underscores (e.g. ``synthetic_input_tokens_mean``
→ ``--synthetic-input-tokens-mean``). Keys prefixed with ``_`` are Forge metadata, not aiperf flags.

Reference: f5-epp/benchmarks (analyzed). All synthetic scenarios target
``meta-llama/Llama-3.1-70B-Instruct`` with ``--streaming`` and ``--extra-inputs ignore_eos:true``.
The mooncake scenario is the production trace: open-loop, trace-driven, no concurrency sweep.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field

# Default synthetic model + sweep used by most scenarios (ungated public HF tokenizer).
SYNTHETIC_MODEL = "NousResearch/Meta-Llama-3-8B-Instruct"
DEFAULT_SWEEP: tuple[int, ...] = (50, 100, 150, 200)

# Heavy (concurrency, ISL) pairs from the real comparison harness
# (~/go/src/benchmarks/scripts/run-{prefix-cache,high-concurrency}.sh). High
# concurrency paired with large prompts is what actually exercises prefix-cache
# routing and separates prefix-cache-aware backends (GAIE EPP vs F5-epp); the
# small DEFAULT_SWEEP barely loads the gateways and hides the difference.
HEAVY_CONC_ISL: tuple[tuple[int, int], ...] = ((150, 5000), (200, 7000), (250, 9000), (300, 10000))


@dataclass(frozen=True)
class ScenarioPreset:
    """A scenario recipe: metadata + a pure variant-expansion function.

    ``build_variants`` returns a list of per-child config dicts (the variant-specific
    aiperf flags + Forge ``_variant_label``). The base flags (url/model/endpoint/etc.)
    are merged in by ``expand_scenario``. Presets with a ``sweep_param`` take the
    load steps as an argument, so a launch can replace ``default_steps``.
    """

    key: str
    name: str
    description: str
    base_flags: dict
    build_variants: Callable[..., list[dict]]
    trace_driven: bool = False
    tags: list[str] = field(default_factory=list)
    sweep_param: str | None = None
    default_steps: tuple[float, ...] = ()

    def variants(self, steps: list[float] | None = None) -> list[dict]:
        if self.sweep_param:
            return self.build_variants(tuple(steps or self.default_steps))
        return self.build_variants()


# ---------------------------------------------------------------------------
# Shared base-flag builders
# ---------------------------------------------------------------------------


def _synthetic_base(endpoint_type: str = "chat") -> dict:
    """Common base flags for all synthetic (non-trace) scenarios."""
    return {
        "model": SYNTHETIC_MODEL,
        "endpoint_type": endpoint_type,
        "streaming": True,
        "extra_inputs": ["ignore_eos:true"],
        "ui": "none",
    }


def _rc_min(c: int, mult: int = 5, floor: int = 20) -> int:
    """Request-count formula: max(c*mult, floor)."""
    return max(c * mult, floor)


# ---------------------------------------------------------------------------
# Variant builders (one per scenario) — pure functions returning child configs
# ---------------------------------------------------------------------------


def _baseline_variants() -> list[dict]:
    return [
        {
            "_variant_label": f"c{c}",
            "concurrency": c,
            "request_count": _rc_min(c),
            "synthetic_input_tokens_mean": 500,
            "output_tokens_mean": 128,
        }
        for c in DEFAULT_SWEEP
    ]


def _high_concurrency_variants() -> list[dict]:
    """High concurrency (150-300) paired with large prompts (ISL 5k-10k), no
    prefix sharing. From run-high-concurrency.sh."""
    return [
        {
            "_variant_label": f"c{c}-isl{isl}",
            "concurrency": c,
            "request_count": c * 5,
            "synthetic_input_tokens_mean": isl,
            "output_tokens_mean": 128,
        }
        for c, isl in HEAVY_CONC_ISL
    ]


def _mixed_workload_variants() -> list[dict]:
    """Three phases per concurrency: warmup (fixed c=50), short (sweep), long (sweep)."""
    variants: list[dict] = [
        {
            "_variant_label": "warmup",
            "_phase": "warmup",
            "concurrency": 50,
            "request_count": 150,
            "synthetic_input_tokens_mean": 500,
            "output_tokens_mean": 128,
        }
    ]
    for c in DEFAULT_SWEEP:
        variants.append(
            {
                "_variant_label": f"short-c{c}",
                "_phase": "short",
                "concurrency": c,
                "request_count": c * 5,
                "synthetic_input_tokens_mean": 500,
                "output_tokens_mean": 64,
            }
        )
    for c in DEFAULT_SWEEP:
        variants.append(
            {
                "_variant_label": f"long-c{c}",
                "_phase": "long",
                "concurrency": c,
                "request_count": c * 5,
                "synthetic_input_tokens_mean": 600,
                "output_tokens_mean": 128,
                "prefix_prompt_length": 1400,
                "num_prefix_prompts": 10,
            }
        )
    return variants


def _multi_turn_variants() -> list[dict]:
    """Turn 1 has no prefix; turns 2-4 add growing prefix-prompt-length (500/1000/1500)."""
    variants: list[dict] = [
        {
            "_variant_label": f"turn1-c{c}",
            "_turn": 1,
            "concurrency": c,
            "request_count": c * 5,
            "synthetic_input_tokens_mean": 500,
            "output_tokens_mean": 128,
        }
        for c in DEFAULT_SWEEP
    ]
    for turn, prefix_len in ((2, 500), (3, 1000), (4, 1500)):
        for c in DEFAULT_SWEEP:
            variants.append(
                {
                    "_variant_label": f"turn{turn}-c{c}",
                    "_turn": turn,
                    "concurrency": c,
                    "request_count": c * 5,
                    "synthetic_input_tokens_mean": 500,
                    "output_tokens_mean": 128,
                    "prefix_prompt_length": prefix_len,
                    "num_prefix_prompts": 10,
                }
            )
    return variants


def _prefix_cache_variants() -> list[dict]:
    """High-concurrency, large-prompt prefix sharing — the workload that actually
    differentiates prefix-cache-aware routing. From run-prefix-cache.sh: per
    (concurrency, ISL) pair, 80% of the prompt is a shared prefix
    (prefix=ISL*0.8, unique=ISL*0.2) drawn from 20 prefix groups."""
    variants: list[dict] = []
    for c, isl in HEAVY_CONC_ISL:
        prefix_len = isl * 8 // 10
        unique_len = isl - prefix_len
        variants.append(
            {
                "_variant_label": f"isl{isl}-c{c}",
                "concurrency": c,
                "request_count": c * 5,
                "synthetic_input_tokens_mean": unique_len,
                "synthetic_input_tokens_stddev": unique_len // 10,
                "output_tokens_mean": 128,
                "num_prefix_prompts": 20,
                "prefix_prompt_length": prefix_len,
            }
        )
    return variants


def _bimodal_variants() -> list[dict]:
    seq_dist = "300|100,64|16:70;4000|500,256|64:30"
    return [
        {
            "_variant_label": f"c{c}",
            "concurrency": c,
            "request_count": _rc_min(c),
            "seq_dist": seq_dist,
        }
        for c in DEFAULT_SWEEP
    ]


def _sustained_load_variants() -> list[dict]:
    sweep = (50, 100, 150, 200, 250)
    return [
        {
            "_variant_label": f"c{c}",
            "concurrency": c,
            "request_count": c * 10,
            "synthetic_input_tokens_mean": 1500,
            "synthetic_input_tokens_stddev": 300,
            "output_tokens_mean": 128,
        }
        for c in sweep
    ]


def _burst_recovery_variants() -> list[dict]:
    """5 rounds, each = burst phase (c=200, seq-dist) + probe phase (c=25)."""
    burst_seq_dist = "300|100,64|16:50;3000|400,200|50:50"
    variants: list[dict] = []
    for rnd in range(1, 6):
        variants.append(
            {
                "_variant_label": f"round{rnd}-burst",
                "_round": rnd,
                "_phase": "burst",
                "concurrency": 200,
                "request_count": 400,
                "seq_dist": burst_seq_dist,
            }
        )
        variants.append(
            {
                "_variant_label": f"round{rnd}-probe",
                "_round": rnd,
                "_phase": "probe",
                "concurrency": 25,
                "request_count": 50,
                "synthetic_input_tokens_mean": 256,
                "synthetic_input_tokens_stddev": 50,
                "output_tokens_mean": 64,
            }
        )
    return variants


# Open-loop Poisson request-rate sweeps — the gateway-comparison standard
# (MLPerf Server, GAIE / llm-d QPS sweeps). Requests arrive on a schedule no
# matter how fast the proxy answers, so a slower proxy shows up as queueing
# (higher TTFT) instead of hiding behind fewer requests as in a closed loop.
POISSON_RATES: tuple[float, ...] = (2, 4, 8, 16, 32)
POISSON_PREFIX_RATES: tuple[float, ...] = (1, 2, 4, 8, 16)
POISSON_AGENTIC_RATES: tuple[float, ...] = (8, 16, 24, 32)
# MLPerf Server-style per-request targets (Llama-2-70B: TTFT 2 s, TPOT 200 ms).
DEFAULT_GOODPUT = "time_to_first_token:2000 inter_token_latency:200"
# Every step warms up, then measures for at least STEP_DURATION_FLOOR_S, and long
# enough to collect STEP_MIN_REQUESTS so p99 rests on a few hundred samples.
STEP_WARMUP_S = 30
STEP_DURATION_FLOOR_S = 120
STEP_MIN_REQUESTS = 300
MAX_STEPS = 12


def step_duration_s(rate: float) -> int:
    """Measured seconds for one rate step: the floor, longer at low rates."""
    return max(STEP_DURATION_FLOOR_S, math.ceil(STEP_MIN_REQUESTS / rate))


def _rate_label(rate: float) -> str:
    return f"{rate:g}rps"


def _poisson_step(rate: float, workload: dict, index: int = 0) -> dict:
    duration = step_duration_s(rate)
    return {
        "_variant_label": _rate_label(rate),
        "request_rate": rate,
        "arrival_pattern": "poisson",
        "warmup_duration": STEP_WARMUP_S,
        "benchmark_duration": duration,
        "goodput": DEFAULT_GOODPUT,
        # A distinct prompt for every request the step sends: aiperf otherwise cycles
        # through 100, which a KV cache holds whole and every request then hits.
        "num_dataset_entries": math.ceil(rate * (STEP_WARMUP_S + duration)),
        # Same prompts for every proxy, so sweeps compare like for like; a new seed per
        # step so each step brings new sessions instead of replaying the last step's.
        "random_seed": 42 + index,
        **workload,
    }


def _poisson_rate_variants(rates: tuple[float, ...]) -> list[dict]:
    """Chat 1k in / 128 out (ISL random ±10%), one step per request rate."""
    workload = {
        "synthetic_input_tokens_mean": 1000,
        "synthetic_input_tokens_stddev": 100,
        "output_tokens_mean": 128,
    }
    return [_poisson_step(r, workload, i) for i, r in enumerate(rates)]


def _poisson_prefix_variants(rates: tuple[float, ...]) -> list[dict]:
    """KV-aware routing workload: 5k prompts, 80% shared prefix over 20 groups."""
    workload = {
        "synthetic_input_tokens_mean": 1000,
        "synthetic_input_tokens_stddev": 100,
        "prefix_prompt_length": 4000,
        "num_prefix_prompts": 20,
        "output_tokens_mean": 128,
    }
    return [_poisson_step(r, workload, i) for i, r in enumerate(rates)]


def _poisson_agentic_variants(rates: tuple[float, ...]) -> list[dict]:
    """Agentic long context: 300 sessions sharing a 16k-token context, 1k new tokens / 64 out.

    The shared contexts (~4.8M tokens) exceed the KV cache of four 70B replicas, as with
    real agent traffic, so replicas evict: cache-aware routing keeps a session's context on
    one replica and must track evictions; round robin re-prefills it everywhere. Short
    outputs (tool calls) make prefill the larger share of each request.
    """
    workload = {
        "synthetic_input_tokens_mean": 1000,
        "synthetic_input_tokens_stddev": 100,
        "prefix_prompt_length": 16000,
        "num_prefix_prompts": 300,
        "output_tokens_mean": 64,
    }
    return [_poisson_step(r, workload, i) for i, r in enumerate(rates)]


# Mooncake production trace — open-loop, single variant, no sweep.
MOONCAKE_MODEL = "Qwen/Qwen3-32B"
MOONCAKE_TRACE_URL = (
    "https://raw.githubusercontent.com/kvcache-ai/Mooncake/refs/heads/main/FAST25-release/traces/toolagent_trace.jsonl"
)
MOONCAKE_DILATION = 0.80


def _mooncake_variants() -> list[dict]:
    """Single open-loop trace variant — the agent downloads + time-dilates the trace."""
    return [
        {
            "_variant_label": "trace",
            "_trace_dilation": MOONCAKE_DILATION,
            "trace_url": MOONCAKE_TRACE_URL,
            "custom_dataset_type": "mooncake_trace",
            "fixed_schedule": True,
            "random_seed": 42,
            "workers_max": 200,
            "request_timeout_seconds": 1000,
            "profile_export_level": "summary",
            "record_processors": 8,
            "goodput": "time_to_first_token:5000 inter_token_latency:100",
        }
    ]


# NVIDIA AIPerf InferenceX AgentX MVP benchmark — Claude Code session traces
# with subagent trees, 128k context, and session affinity.
AGENTX_CONCURRENCY_LADDER: tuple[float, ...] = (8, 16, 32, 64)
AGENTX_DATASET = "semianalysis_cc_traces_weka_with_subagents"
AGENTX_DURATION = 900
AGENTX_SEED = 20260707
DEFAULT_SCENARIO_KEY = "inferencex-agentx-mvp"


def _agentx_mvp_variants(concurrencies: tuple[float, ...] = AGENTX_CONCURRENCY_LADDER) -> list[dict]:
    """InferenceX AgentX MVP session concurrency ladder (8, 16, 32, 64 concurrent session trees)."""
    return [
        {
            "_variant_label": f"c{int(c)}",
            "concurrency": int(c),
        }
        for c in concurrencies
    ]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

SCENARIO_PRESETS: dict[str, ScenarioPreset] = {
    "inferencex-agentx-mvp": ScenarioPreset(
        key="inferencex-agentx-mvp",
        name="InferenceX AgentX MVP",
        description="SemiAnalysis AgentX MVP benchmark: multi-turn Claude Code agentic traces with subagent trees, 128k context, and realistic inter-turn timing.",
        base_flags={
            "scenario": "inferencex-agentx-mvp",
            "endpoint_type": "chat",
            "public_dataset": AGENTX_DATASET,
            "streaming": True,
            "use_server_token_count": True,
            "ui": "none",
            "benchmark_duration": AGENTX_DURATION,
            "random_seed": AGENTX_SEED,
            "tokenizer": "NousResearch/Meta-Llama-3-8B-Instruct",
        },
        build_variants=_agentx_mvp_variants,
        trace_driven=True,
        tags=["trace", "agentic", "subagents", "prefix-cache"],
        sweep_param="concurrency",
        default_steps=AGENTX_CONCURRENCY_LADDER,
    ),
    "baseline": ScenarioPreset(
        key="baseline",
        name="Baseline",
        description="ISL 500 / OSL 128, concurrency sweep {50,100,150,200}, rc=max(c*5,20).",
        base_flags=_synthetic_base(),
        build_variants=_baseline_variants,
        tags=["synthetic"],
    ),
    "high-concurrency": ScenarioPreset(
        key="high-concurrency",
        name="High Concurrency",
        description="Large prompts (ISL 5000-10000) / OSL 128, no prefix sharing, "
        "(concurrency,ISL) pairs (150,5000)(200,7000)(250,9000)(300,10000), rc=c*5.",
        base_flags=_synthetic_base(),
        build_variants=_high_concurrency_variants,
        tags=["synthetic"],
    ),
    "mixed-workload": ScenarioPreset(
        key="mixed-workload",
        name="Mixed Workload",
        description="Warmup + short + long phases per concurrency; long phase uses prefix prompts.",
        base_flags=_synthetic_base(),
        build_variants=_mixed_workload_variants,
        tags=["synthetic", "multi-phase"],
    ),
    "multi-turn": ScenarioPreset(
        key="multi-turn",
        name="Multi-Turn",
        description="Turn 1 no-prefix, turns 2-4 with growing prefix-prompt-length (500/1000/1500).",
        base_flags=_synthetic_base(),
        build_variants=_multi_turn_variants,
        tags=["synthetic", "prefix-cache"],
    ),
    "prefix-cache": ScenarioPreset(
        key="prefix-cache",
        name="Prefix Cache (chat)",
        description="80% shared prefix on large prompts / OSL 128, 20 prefix prompts, "
        "prefix-prompt-length 4000-8000 (unique-token mean 1000-2000), "
        "(concurrency,ISL) pairs (150,5000)(200,7000)(250,9000)(300,10000).",
        base_flags=_synthetic_base("chat"),
        build_variants=_prefix_cache_variants,
        tags=["synthetic", "prefix-cache"],
    ),
    "prefix-cache-completions": ScenarioPreset(
        key="prefix-cache-completions",
        name="Prefix Cache (completions)",
        description="Same as prefix-cache but --endpoint-type completions with FP8 tokenizer.",
        base_flags={
            **_synthetic_base("completions"),
            "tokenizer": "neuralmagic/Meta-Llama-3.1-70B-Instruct-FP8",
            "_env": {"HF_HOME": "/model-store"},
        },
        build_variants=_prefix_cache_variants,
        tags=["synthetic", "prefix-cache", "completions"],
    ),
    "bimodal": ScenarioPreset(
        key="bimodal",
        name="Bimodal",
        description="Two-mode seq-dist (short 70% / long 30%), rc=max(c*5,20), sweep.",
        base_flags=_synthetic_base(),
        build_variants=_bimodal_variants,
        tags=["synthetic"],
    ),
    "sustained-load": ScenarioPreset(
        key="sustained-load",
        name="Sustained Load",
        description="ISL 1500±300 / OSL 128, rc=c*10, sweep {50,100,150,200,250}.",
        base_flags=_synthetic_base(),
        build_variants=_sustained_load_variants,
        tags=["synthetic"],
    ),
    "burst-recovery": ScenarioPreset(
        key="burst-recovery",
        name="Burst Recovery",
        description="5 rounds of burst (c=200) + probe (c=25) phases.",
        base_flags=_synthetic_base(),
        build_variants=_burst_recovery_variants,
        tags=["synthetic", "multi-phase"],
    ),
    "poisson-rate": ScenarioPreset(
        key="poisson-rate",
        name="Poisson Rate Sweep (chat)",
        description="Open-loop Poisson arrivals, one step per request rate. ISL 1000±100 / OSL 128. "
        f"Each step: {STEP_WARMUP_S} s warmup, then at least {STEP_DURATION_FLOOR_S} s and "
        f"{STEP_MIN_REQUESTS} requests measured. Goodput targets TTFT 2000 ms, ITL 200 ms.",
        base_flags=_synthetic_base(),
        build_variants=_poisson_rate_variants,
        tags=["synthetic", "open-loop"],
        sweep_param="request_rate",
        default_steps=POISSON_RATES,
    ),
    "poisson-rate-prefix": ScenarioPreset(
        key="poisson-rate-prefix",
        name="Poisson Rate Sweep (shared prefix)",
        description="Open-loop Poisson arrivals for KV-aware routing: 5000-token prompts with an 80% "
        "shared prefix (20 groups) / OSL 128, one step per request rate. "
        f"Each step: {STEP_WARMUP_S} s warmup, then at least {STEP_DURATION_FLOOR_S} s and "
        f"{STEP_MIN_REQUESTS} requests measured. Goodput targets TTFT 2000 ms, ITL 200 ms.",
        base_flags=_synthetic_base(),
        build_variants=_poisson_prefix_variants,
        tags=["synthetic", "open-loop", "prefix-cache"],
        sweep_param="request_rate",
        default_steps=POISSON_PREFIX_RATES,
    ),
    "poisson-rate-agentic": ScenarioPreset(
        key="poisson-rate-agentic",
        name="Poisson Rate Sweep (agentic long context)",
        description="Open-loop Poisson arrivals for cache-aware routing on agent traffic: 300 sessions "
        "sharing a 16000-token context, 1000 new tokens / OSL 64 per request, one step per request rate. "
        "The shared contexts exceed the KV cache of several replicas, so run it against several replicas. "
        f"Each step: {STEP_WARMUP_S} s warmup, then at least {STEP_DURATION_FLOOR_S} s and "
        f"{STEP_MIN_REQUESTS} requests measured. Goodput targets TTFT 2000 ms, ITL 200 ms.",
        base_flags=_synthetic_base(),
        build_variants=_poisson_agentic_variants,
        tags=["synthetic", "open-loop", "prefix-cache", "agentic"],
        sweep_param="request_rate",
        default_steps=POISSON_AGENTIC_RATES,
    ),
    "mooncake": ScenarioPreset(
        key="mooncake",
        name="Mooncake Trace (production)",
        description="Open-loop, trace-driven Qwen3-32B run with 0.80x time-dilation. No concurrency sweep.",
        base_flags={
            "model": MOONCAKE_MODEL,
            "tokenizer": MOONCAKE_MODEL,
            "streaming": True,
            "ui": "none",
        },
        build_variants=_mooncake_variants,
        trace_driven=True,
        tags=["trace", "production"],
    ),
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_RATE_STEP_INFO = {
    "step_warmup_s": STEP_WARMUP_S,
    "step_duration_floor_s": STEP_DURATION_FLOOR_S,
    "step_min_requests": STEP_MIN_REQUESTS,
}


def list_scenarios() -> list[dict]:
    """Return catalog metadata for every scenario (for the catalog endpoint)."""
    return [
        {
            "key": p.key,
            "name": p.name,
            "description": p.description,
            "trace_driven": p.trace_driven,
            "child_run_count": len(p.variants()),
            "tags": p.tags,
            "sweep_param": p.sweep_param,
            "default_steps": list(p.default_steps),
            "is_default": (p.key == DEFAULT_SCENARIO_KEY),
            **(_RATE_STEP_INFO if p.sweep_param == "request_rate" else {}),
        }
        for p in SCENARIO_PRESETS.values()
    ]


def get_scenario(scenario_key: str) -> ScenarioPreset:
    """Return a scenario preset by key (supporting legacy blueprint/scenario aliases), or raise KeyError."""
    if scenario_key in SCENARIO_PRESETS:
        return SCENARIO_PRESETS[scenario_key]
    canonical = LEGACY_SCENARIO_ALIASES.get(scenario_key, scenario_key)
    if canonical in SCENARIO_PRESETS:
        return SCENARIO_PRESETS[canonical]
    for bp in BENCHMARK_BLUEPRINTS:
        if bp.slug == canonical and bp.scenario_key in SCENARIO_PRESETS:
            return SCENARIO_PRESETS[bp.scenario_key]
    raise KeyError(scenario_key)


def _check_steps(preset: ScenarioPreset, steps: list[float]) -> list[float]:
    if not preset.sweep_param:
        raise ValueError(f"Scenario '{preset.key}' has a fixed sweep; load steps cannot be changed")
    clean = sorted({float(s) for s in steps})
    if not clean or len(clean) > MAX_STEPS or clean[0] <= 0:
        raise ValueError(f"Give 1-{MAX_STEPS} load steps, each above 0")
    return clean


def expand_scenario(
    scenario_key: str,
    *,
    base_url: str,
    endpoint: str,
    model: str | None = None,
    overrides: dict | None = None,
    steps: list[float] | None = None,
) -> list[dict]:
    """Expand a scenario into a list of per-child aiperf config dicts.

    Each child config = scenario ``base_flags`` ∪ variant flags, with ``url``/``endpoint``
    injected and an optional ``model`` override (e.g. the target's deployed model). The
    caller's ``overrides`` are applied LAST so users can tune a single run-group.
    ``steps`` replaces the load steps of a sweep preset (ValueError otherwise).

    Immutable: returns fresh dicts; never mutates the registry presets.
    """
    preset = get_scenario(scenario_key)
    overrides = overrides or {}
    if steps is not None:
        steps = _check_steps(preset, steps)

    # Belt-and-suspenders SSRF guard: strip keys that select or affect the
    # fetched dataset (trace_url, public_dataset, scenario, filesystem paths) and any _-prefixed
    # internal keys before merging caller-supplied overrides.
    _FORBIDDEN = frozenset(
        {"trace_url", "input_file", "artifact_dir", "output_artifact_dir", "public_dataset", "scenario"}
    )
    safe_overrides = {k: v for k, v in overrides.items() if k not in _FORBIDDEN and not k.startswith("_")}

    child_configs: list[dict] = []
    for variant in preset.variants(steps):
        if variant.get("trace_url"):
            from schemas.benchmarks import validate_benchmark_target_url

            validate_benchmark_target_url(str(variant["trace_url"]))
        config = {
            **preset.base_flags,
            **variant,
            "url": base_url,
            "endpoint": endpoint,
            "_scenario_key": preset.key,
        }
        config.update(safe_overrides)
        # What is being tested comes from the target/proxy, never from overrides.
        config["url"] = base_url
        config["endpoint"] = endpoint
        if model:
            config["model"] = model
        if preset.sweep_param == "request_rate":
            # The step's rate, warmup and duration floor hold whatever the
            # overrides say; a request count would end the step early.
            rate = variant["request_rate"]
            config["request_rate"] = rate
            config["warmup_duration"] = max(config.get("warmup_duration") or 0, STEP_WARMUP_S)
            config["benchmark_duration"] = max(config.get("benchmark_duration") or 0, step_duration_s(rate))
            config.pop("request_count", None)
        elif preset.sweep_param == "concurrency":
            config["concurrency"] = variant["concurrency"]
            config.pop("request_count", None)
            config.pop("synthetic_input_tokens_mean", None)
            config.pop("synthetic_input_tokens_stddev", None)
            config.pop("output_tokens_mean", None)
        child_configs.append(config)

    return child_configs


# ---------------------------------------------------------------------------
# Curated Version-Neutral Benchmark Blueprints
# ---------------------------------------------------------------------------

LEGACY_SCENARIO_ALIASES: dict[str, str] = {
    "bnk-243-f5epp-prefix-cache-ab": "f5-bnk-epp-prefix-cache-ab",
    "bnk-243-f5epp-agentic-multiturn": "f5-bnk-epp-agentic-multiturn",
    "bnk-243-f5epp-poisson-sweep": "f5-bnk-epp-poisson-sweep",
    "bnk-243-aigateway-virtual-key": "f5-bnk-aigateway-virtual-key",
}


@dataclass(frozen=True)
class BlueprintPreset:
    slug: str
    name: str
    description: str
    category: str
    scenario_key: str
    recommended_ab: bool = False
    requires_epp: bool = False
    requires_virtual_key: bool = False
    picker_ab: bool = False
    min_bnk_version: str | None = None
    tags: tuple[str, ...] = ()
    default_overrides: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "key": self.slug,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "scenario_key": self.scenario_key,
            "source": "builtin",
            "recommended_ab": self.recommended_ab,
            "requires_epp": self.requires_epp,
            "requires_virtual_key": self.requires_virtual_key,
            "picker_ab": self.picker_ab,
            "min_bnk_version": self.min_bnk_version,
            "tags": list(self.tags),
            "default_overrides": dict(self.default_overrides),
        }


BENCHMARK_BLUEPRINTS: tuple[BlueprintPreset, ...] = (
    BlueprintPreset(
        slug="f5-bnk-epp-prefix-cache-ab",
        name="F5 BNK EPP Prefix-Cache A/B",
        description=(
            "Paired A/B benchmark (Baseline round-robin Service vs F5 BNK EPP InferencePool) "
            "with 80% shared system-prompt prefixes across 20 groups to measure TTFT reduction and KV-cache hit delta."
        ),
        category="f5-epp",
        scenario_key="prefix-cache",
        recommended_ab=True,
        requires_epp=True,
        min_bnk_version="2.4.0",
        tags=("f5-bnk", "f5-epp", "prefix-cache", "ab-compare"),
        default_overrides={"tokenizer": SYNTHETIC_MODEL},
    ),
    BlueprintPreset(
        slug="f5-bnk-epp-picker-ab",
        name="F5 BNK EPP Picker A/B: HCL vs Linear-Weighted",
        description=(
            "Sequential A/B benchmark on the same F5EPP route comparing default HCL picker (Generated) "
            "against Linear-Weighted Picker (prefix/queue/KV weights) with KV-cache reset and :9090/metrics verification."
        ),
        category="f5-epp",
        scenario_key="prefix-cache",
        recommended_ab=True,
        requires_epp=True,
        picker_ab=True,
        min_bnk_version="2.4.3",
        tags=("f5-bnk", "f5-epp", "picker-ab", "hcl-picker", "linear-weighted-picker"),
        default_overrides={"tokenizer": SYNTHETIC_MODEL},
    ),
    BlueprintPreset(
        slug="f5-bnk-epp-agentic-multiturn",
        name="F5 BNK EPP Agentic Multi-Turn KV Locality",
        description=(
            "4-turn conversational workload with growing shared context (500 -> 1500 prefix tokens) "
            "testing F5EPP replica locality and KV-cache retention vs baseline routing."
        ),
        category="f5-epp",
        scenario_key="multi-turn",
        recommended_ab=True,
        requires_epp=True,
        min_bnk_version="2.4.0",
        tags=("f5-bnk", "f5-epp", "multi-turn", "kv-locality"),
        default_overrides={"tokenizer": SYNTHETIC_MODEL},
    ),
    BlueprintPreset(
        slug="f5-bnk-epp-poisson-sweep",
        name="F5 BNK EPP Open-Loop Poisson Rate Sweep",
        description=(
            "MLPerf/GAIE-standard open-loop Poisson QPS sweep (1-16 req/s) with 80% shared prefix "
            "and TTFT<=2000ms / ITL<=200ms goodput SLAs."
        ),
        category="f5-epp",
        scenario_key="poisson-rate-prefix",
        recommended_ab=True,
        requires_epp=True,
        min_bnk_version="2.4.0",
        tags=("f5-bnk", "f5-epp", "open-loop", "goodput"),
        default_overrides={"tokenizer": SYNTHETIC_MODEL},
    ),
    BlueprintPreset(
        slug="f5-bnk-aigateway-virtual-key",
        name="F5 AI Gateway Virtual-Key Throughput",
        description=(
            "Validates F5 BNK AI Gateway / AppPolicy / AIModel governance, token-budget enforcement, "
            "and throughput using an AITenant virtual Bearer key."
        ),
        category="ai-gateway",
        scenario_key="baseline",
        requires_virtual_key=True,
        min_bnk_version="2.4.0",
        tags=("f5-bnk", "aigateway", "virtual-key", "governance"),
        default_overrides={"tokenizer": SYNTHETIC_MODEL},
    ),
    BlueprintPreset(
        slug="gateway-http-latency-smoke",
        name="Gateway HTTP Latency Smoke/Throughput",
        description=(
            "Fast 64-request concurrency=16 smoke benchmark for immediate end-to-end Gateway VIP, "
            "TLS/Host-header, and model-server health verification on any cloud or simulator."
        ),
        category="smoke",
        scenario_key="baseline",
        tags=("smoke", "quick", "multi-cloud"),
        default_overrides={
            "tokenizer": SYNTHETIC_MODEL,
            "concurrency": 16,
            "request_count": 64,
            "synthetic_input_tokens_mean": 128,
            "output_tokens_mean": 32,
        },
    ),
)


def list_blueprints(saved_configs: list | None = None) -> list[dict]:
    """Return built-in cluster-agnostic blueprints plus any user-saved BenchmarkConfig profiles."""
    items = [bp.to_dict() for bp in BENCHMARK_BLUEPRINTS]
    for cfg in saved_configs or []:
        cfg_json = getattr(cfg, "config_json", None) or {}
        cfg_tags = getattr(cfg, "tags", None)
        bnk_ver = cfg_tags.get("bnk_version_target") if isinstance(cfg_tags, dict) else None
        items.append(
            {
                "key": f"config:{cfg.id}",
                "name": cfg.name,
                "description": cfg.description or f"Saved {cfg.tool} profile #{cfg.id}",
                "category": "saved",
                "scenario_key": cfg_json.get("_scenario_key"),
                "config_id": cfg.id,
                "source": "saved_config",
                "recommended_ab": False,
                "requires_epp": cfg_json.get("_proxy_type") == "f5-bnk-epp",
                "requires_virtual_key": cfg_json.get("_proxy_type") == "f5-aigateway",
                "picker_ab": False,
                "min_bnk_version": bnk_ver,
                "tags": ["saved-profile"],
                "default_overrides": {},
            }
        )
    return items


def get_blueprint(blueprint_key: str, saved_configs: list | None = None) -> dict | None:
    """Resolve a blueprint by key (supporting legacy bnk-243-* aliases and 'config:<id>')."""
    canonical = LEGACY_SCENARIO_ALIASES.get(blueprint_key, blueprint_key)
    for item in list_blueprints(saved_configs):
        if item["key"] == canonical:
            return item
    return None
