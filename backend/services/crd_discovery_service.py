"""
Live CRD discovery service (D-018, P1).

Queries the cluster's apiextensions.k8s.io/v1 API for installed
CustomResourceDefinitions, merges results with the static resource
registry for curated metadata, and caches per-cluster with a short TTL.

Reach: direct kubeconfig only (same set as the generic resource route).
Operator-relayed CRD discovery is deferred (see D-018 Out of Scope).
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

from kubernetes import client
from sqlalchemy.orm import Session

from core.cache import cache
from core.errors import AppError, BadRequestError, NotFoundError
from core.k8s_resource_registry import get_resource_type, list_resource_types
from core.k8s_types import K8sResourceType
from schemas.k8s import CRDInfo, CrdListEnvelope, CrdPrinterColumn, CrdSchemaResponse
from services.kubernetes._base import KubernetesServiceBase
from services.kubernetes._hardened import translate_k8s_exception
from services.reachability import with_breaker

logger = logging.getLogger(__name__)

CRD_CACHE_TTL_SECONDS = 120
CRD_SCHEMA_CACHE_TTL_SECONDS = 600

# Built-in Kubernetes core/standard API groups excluded from custom-resource discovery
_BUILTIN_K8S_API_GROUPS: frozenset[str] = frozenset(
    {
        "admissionregistration.k8s.io",
        "apiextensions.k8s.io",
        "apiregistration.k8s.io",
        "apps",
        "authentication.k8s.io",
        "authorization.k8s.io",
        "autoscaling",
        "batch",
        "certificates.k8s.io",
        "coordination.k8s.io",
        "discovery.k8s.io",
        "events.k8s.io",
        "flowcontrol.apiserver.k8s.io",
        "internal.apiserver.k8s.io",
        "metrics.k8s.io",
        "networking.k8s.io",
        "node.k8s.io",
        "policy",
        "rbac.authorization.k8s.io",
        "resource.k8s.io",
        "scheduling.k8s.io",
        "storage.k8s.io",
        "storagemigration.k8s.io",
    }
)


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    """Attribute accessor that handles both plain dicts and attribute-bearing objects.

    Kubernetes client objects use real attributes; the cache path stores/restores
    plain dicts (via ``to_dict()`` → JSON). This helper makes ``_pick_version``
    work correctly in both cases.
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _strip_none(obj: Any) -> Any:
    """Recursively strip None values from dicts/lists produced by kubernetes .to_dict()."""
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(item) for item in obj if item is not None]
    return obj


def _served_version_names(versions: list[Any] | None) -> set[str]:
    """Return the set of version names marked ``served: true`` on the CRD."""
    if not versions:
        return set()
    return {
        str(_get_attr(v, "name"))
        for v in versions
        if _get_attr(v, "served", False) and _get_attr(v, "name")
    }


def _pick_version(versions: list[Any]) -> str | None:
    """Return the served version, preferring storage=true, then first served.

    Works for both Kubernetes client objects and plain dicts (from cache).
    """
    if not versions:
        return None
    # Prefer storage+served
    for v in versions:
        if _get_attr(v, "served") and _get_attr(v, "storage"):
            return _get_attr(v, "name")
    # Fall back to first served
    for v in versions:
        if _get_attr(v, "served", False):
            return _get_attr(v, "name")
    # Last resort: first entry
    return _get_attr(versions[0], "name")


def _select_served_version(
    versions: list[Any] | None,
    preferred_version: str | None = None,
) -> str | None:
    """Prefer ``preferred_version`` only when it is actively ``served: true`` on the CRD."""
    if preferred_version and preferred_version in _served_version_names(versions):
        return preferred_version
    return _pick_version(versions or [])


def _lookup_registry_entry(
    registry_index: dict[tuple[str, str], K8sResourceType],
    group: str,
    kind: str,
) -> K8sResourceType | None:
    """Match (group, kind) exactly first, then case-insensitively (e.g. F5Epp vs F5EPP)."""
    entry = registry_index.get((group, kind))
    if entry is not None:
        return entry
    group_lower = group.lower()
    kind_lower = kind.lower()
    for (idx_group, idx_kind), rt in registry_index.items():
        if idx_group.lower() == group_lower and idx_kind.lower() == kind_lower:
            return rt
    return None


def _build_registry_index(resource_types: dict[str, K8sResourceType]) -> dict[tuple[str, str], K8sResourceType]:
    """Build a (api_group, kind) → K8sResourceType reverse index.

    Keying on (api_group, kind) avoids kind collisions across API groups
    (e.g., 'Gateway' in gateway.networking.k8s.io vs. a vendor group).
    """
    index: dict[tuple[str, str], K8sResourceType] = {}
    for rt in resource_types.values():
        key = (rt.api_group, rt.kind)
        index[key] = rt
    return index


@lru_cache(maxsize=1)
def _get_registry_index() -> dict[tuple[str, str], K8sResourceType]:
    """Return the memoised (api_group, kind) registry index.

    Built once from list_resource_types() and cached for the process lifetime.
    The static registry never changes at runtime, so a single build is correct.

    Call ``_get_registry_index.cache_clear()`` in tests that monkeypatch
    list_resource_types or the registry contents.
    """
    return _build_registry_index(list_resource_types())


def merge_crd_with_registry(
    discovered: dict[str, Any],
    registry_index: dict[tuple[str, str], K8sResourceType],
) -> CRDInfo:
    """Pure function: build a CRDInfo from a raw CRD object dict, enriched
    from the static registry when a matching (api_group, kind) entry exists.

    ``discovered`` is the dict form of a V1CustomResourceDefinition:
      - spec.group
      - spec.names.kind
      - spec.names.plural
      - spec.scope ("Namespaced" | "Cluster")
      - spec.versions (list)
      - metadata.name
    """
    spec = discovered.get("spec") or {}
    names = spec.get("names") or {}
    versions_raw = spec.get("versions") or []

    group = spec.get("group") or ""
    kind = names.get("kind") or ""
    plural = names.get("plural") or ""
    namespaced = spec.get("scope") == "Namespaced"
    name = discovered.get("metadata", {}).get("name") or f"{plural}.{group}"

    version = _pick_version(versions_raw)

    registry_entry = _lookup_registry_entry(registry_index, group, kind)
    if registry_entry:
        return CRDInfo(
            name=name,
            kind=kind,
            plural=plural,
            group=group,
            version=version,
            namespaced=namespaced,
            display_name=registry_entry.display_name,
            category=registry_entry.category,
            source="registry-enriched",
        )

    return CRDInfo(
        name=name,
        kind=kind,
        plural=plural,
        group=group,
        version=version,
        namespaced=namespaced,
        display_name=None,
        category=None,
        source="discovered",
    )


class CrdDiscoveryService(KubernetesServiceBase):
    """Discover CRDs installed in a cluster and merge with the static registry."""

    def __init__(self, db: Session | None = None):
        super().__init__(db)
        self._raw_crds_by_cluster: dict[int, list[dict[str, Any]]] = {}

    @with_breaker("cluster", target_id_arg="cluster_id")
    def list_crds(
        self,
        cluster_id: int,
        group_filter: list[str] | None = None,
    ) -> CrdListEnvelope:
        """Return all CRDs installed in the cluster, optionally filtered by API group.

        Cache key: crd_discovery:{cluster_id} (unfiltered discovery result).
        group_filter is applied in Python after the cache read to avoid the
        @cached list-arg key-drop footgun.

        Raises NetworkUnreachableError (503) when the cluster is unreachable.
        Returns 200 with empty crds + non-null info when reachable but no CRDs
        match the filter.
        """
        cluster = self.get_cluster(cluster_id)

        # --- Cache check (unfiltered) ---
        cache_key = f"crd_discovery:{cluster_id}"
        cached_raw: list[dict[str, Any]] | None = cache.get(cache_key)

        if cached_raw is None:
            raw_crds = self._discover(cluster)
            # Silently skip if Redis is unavailable (set returns False)
            cache.set(cache_key, raw_crds, CRD_CACHE_TTL_SECONDS)
        else:
            raw_crds = cached_raw

        raw_map = getattr(self, "_raw_crds_by_cluster", None)
        if raw_map is None:
            raw_map = {}
            self._raw_crds_by_cluster = raw_map
        if isinstance(raw_crds, list):
            raw_map[cluster_id] = raw_crds

        # --- Build registry index for enrichment ---
        registry_index = _get_registry_index()

        # --- Merge ---
        all_infos = [merge_crd_with_registry(raw, registry_index) for raw in raw_crds]

        # --- Apply group filter (post-cache) ---
        if group_filter:
            filtered = [c for c in all_infos if c.group in group_filter]
        else:
            filtered = all_infos

        info_msg: str | None = None
        if not filtered:
            if group_filter:
                info_msg = f"No CRDs found in group(s): {', '.join(group_filter)}"
            else:
                info_msg = "No CRDs installed in this cluster"

        return CrdListEnvelope(
            crds=filtered,
            count=len(filtered),
            cluster_id=cluster_id,
            group_filter=group_filter,
            info=info_msg,
        )

    def _apply_registry_version_guard(self, cluster_id: int, crd: CRDInfo) -> CRDInfo:
        """Apply registry api_version only when served on the cluster CRD; preserve plural & scope."""
        registry_entry = _lookup_registry_entry(_get_registry_index(), crd.group, crd.kind)
        if not registry_entry:
            return crd

        raw_crds = (getattr(self, "_raw_crds_by_cluster", None) or {}).get(cluster_id)
        if isinstance(raw_crds, list):
            for raw in raw_crds:
                spec = raw.get("spec") or {}
                names = spec.get("names") or {}
                raw_group = spec.get("group") or ""
                raw_plural = names.get("plural") or ""
                raw_name = (raw.get("metadata") or {}).get("name") or f"{raw_plural}.{raw_group}"
                if raw_name == crd.name or (raw_group == crd.group and raw_plural == crd.plural):
                    selected = _select_served_version(spec.get("versions"), registry_entry.api_version)
                    return crd.model_copy(update={"version": selected or crd.version})
            return crd

        return crd.model_copy(update={"version": registry_entry.api_version})

    def resolve_fallback_for_registered_type(
        self,
        cluster_id: int,
        static_rt: K8sResourceType,
        group: str | None = None,
        alias_kinds: tuple[str, ...] = (),
    ) -> CRDInfo | None:
        """Resolve an installed CRD by (group, kind) when a static registry GVR 404s."""
        envelope = self.list_crds(cluster_id)
        candidate_kinds = {static_rt.kind.lower(), *(k.lower() for k in alias_kinds)}
        target_group = (group or static_rt.api_group or "").lower()

        matched: CRDInfo | None = None
        for crd in envelope.crds:
            if crd.group.lower() == target_group and crd.kind.lower() in candidate_kinds:
                matched = crd
                break

        if matched is None and group is None:
            cross_group = [c for c in envelope.crds if c.kind.lower() in candidate_kinds]
            if len(cross_group) == 1:
                matched = cross_group[0]

        if matched is None:
            return None

        resolved = self._apply_registry_version_guard(cluster_id, matched)
        if (
            resolved.group == static_rt.api_group
            and resolved.version == static_rt.api_version
            and resolved.plural == static_rt.plural
            and resolved.namespaced == static_rt.namespaced
        ):
            return None
        return resolved

    def resolve_crd(
        self,
        cluster_id: int,
        resource_type: str,
        group: str | None = None,
    ) -> CRDInfo:
        """Resolve a resource_type string to a discovered CRDInfo.

        Precedence ladder (matches architect-pinned decisions):
          1. Registry-key exact match — raises ValueError.
             Callers MUST resolve registered kinds via the registry before invoking
             this method. Calling resolve_crd for a registered kind is a programming
             error; this loud guard prevents silent misbehaviour.
          2. Dotted FQ name (<plural>.<group>) → match CRDInfo.name.
             If the matched CRD's (group, kind) is curated in the static registry
             and that api_version is served on the cluster CRD, use it; otherwise
             select the cluster's storage+served (or first served) version.
          3. Bare plural → match CRDInfo.plural; exactly one → resolve;
             optional ``group`` narrows; >1 match without group → BadRequestError.

        Raises ValueError if called for a resource_type that is a registered kind
        (callers registry-check first; this is a loud guard against misuse).
        Raises BadRequestError (400) for ambiguous bare plural without group.
        Raises NotFoundError (404) when CRD is not installed.

        Never constructs a fresh ApiextensionsV1Api; reuses list_crds cache.
        """
        # Step 1: registry-key exact — callers must NOT reach here for registered kinds.
        try:
            get_resource_type(resource_type)
        except ValueError:
            pass  # not in registry — continue to discovery
        else:
            raise ValueError(
                f"resolve_crd called for registered kind '{resource_type}'; "
                "callers must resolve registered kinds via the registry before invoking discovery."
            )

        # Step 2 & 3: discovery via cached list_crds
        envelope = self.list_crds(cluster_id)
        crds = envelope.crds

        # Step 2: dotted FQ name — exact match on CRDInfo.name (<plural>.<group>)
        if "." in resource_type:
            for crd in crds:
                if crd.name == resource_type:
                    return self._apply_registry_version_guard(cluster_id, crd)
            raise NotFoundError("CRD", resource_type)

        # Step 3: bare plural match
        matches = [c for c in crds if c.plural == resource_type]

        if not matches:
            raise NotFoundError("CRD", resource_type)

        # Narrow by group if provided
        if group:
            matches = [c for c in matches if c.group == group]
            if not matches:
                raise NotFoundError("CRD", f"{resource_type} (group={group})")
            crd = matches[0]
        elif len(matches) == 1:
            crd = matches[0]
        else:
            # Ambiguous: >1 match with no group provided
            candidates = [c.name for c in matches]
            raise BadRequestError(
                f"Ambiguous resource type '{resource_type}': found in multiple API groups. "
                f"Use a fully-qualified name (<plural>.<group>) or add ?group=. "
                f"Candidates: {', '.join(candidates)}",
                code="AMBIGUOUS_RESOURCE_TYPE",
                details={"candidates": candidates},
            )

        return self._apply_registry_version_guard(cluster_id, crd)

    @with_breaker("cluster", target_id_arg="cluster_id")
    def get_crd_schema(
        self,
        cluster_id: int,
        crd_name: str,
        version: str | None = None,
    ) -> CrdSchemaResponse:
        """Return the openAPIV3Schema, additionalPrinterColumns, shortNames, and status.conditions for a CRD."""
        cluster = self.get_cluster(cluster_id)

        cache_key = f"crd_discovery:{cluster_id}"
        cached_raw: list[dict[str, Any]] | None = cache.get(cache_key)
        if cached_raw is None:
            raw_crds = self._discover(cluster)
            cache.set(cache_key, raw_crds, CRD_CACHE_TTL_SECONDS)
        else:
            raw_crds = cached_raw

        target_raw: dict[str, Any] | None = None
        needle = crd_name.strip().lower()
        for raw in raw_crds:
            meta_name = (raw.get("metadata") or {}).get("name") or ""
            spec = raw.get("spec") or {}
            names = spec.get("names") or {}
            plural = names.get("plural") or ""
            kind = names.get("kind") or ""
            group = spec.get("group") or ""
            fq_name = meta_name or f"{plural}.{group}"
            if fq_name.lower() == needle or plural.lower() == needle or kind.lower() == needle:
                target_raw = raw
                break

        if target_raw is None:
            raise NotFoundError("CRD", crd_name)

        spec = target_raw.get("spec") or {}
        names = spec.get("names") or {}
        group = spec.get("group") or ""
        plural = names.get("plural") or ""
        fq_name = (target_raw.get("metadata") or {}).get("name") or f"{plural}.{group}"

        # Lightweight /apis discovery omits openAPIV3Schema; fetch the single CRD definition
        # on demand and cache it under crd_schema:{cluster_id}:{fq_name} for 600s.
        versions_probe = spec.get("versions") or []
        has_inline_schema = any(
            isinstance(v, dict) and "schema" in v
            or hasattr(v, "schema") and getattr(v, "schema", None) is not None
            for v in versions_probe
        )
        if not has_inline_schema and fq_name:
            schema_cache_key = f"crd_schema:{cluster_id}:{fq_name}"
            cached_full = cache.get(schema_cache_key)
            if isinstance(cached_full, dict):
                target_raw = cached_full
            else:
                target_raw = self._read_crd_definition(cluster, fq_name)
                cache.set(schema_cache_key, target_raw, CRD_SCHEMA_CACHE_TTL_SECONDS)

        spec = target_raw.get("spec") or {}
        names = spec.get("names") or {}
        group = spec.get("group") or ""
        kind = names.get("kind") or ""
        plural = names.get("plural") or ""
        singular = names.get("singular") or None
        short_names = list(names.get("short_names") or names.get("shortNames") or [])
        scope = spec.get("scope") or "Namespaced"
        fq_name = (target_raw.get("metadata") or {}).get("name") or f"{plural}.{group}"

        versions_raw = spec.get("versions") or []
        all_version_names = [str(_get_attr(v, "name")) for v in versions_raw if _get_attr(v, "name")]
        selected_version = version or _pick_version(versions_raw)

        ver_obj: dict[str, Any] = {}
        for v in versions_raw:
            v_dict = v.to_dict() if hasattr(v, "to_dict") else (v if isinstance(v, dict) else {})
            if v_dict.get("name") == selected_version:
                ver_obj = v_dict
                break
        if not ver_obj and versions_raw:
            if version is not None:
                raise NotFoundError("CRD version", f"{crd_name}@{version}")
            first_v = versions_raw[0]
            ver_obj = (
                first_v.to_dict() if hasattr(first_v, "to_dict") else (first_v if isinstance(first_v, dict) else {})
            )

        schema_wrapper = ver_obj.get("schema") or {}
        if hasattr(schema_wrapper, "to_dict"):
            schema_wrapper = schema_wrapper.to_dict()
        raw_openapi = schema_wrapper.get("open_apiv3_schema") or schema_wrapper.get("openAPIV3Schema") or {}
        if hasattr(raw_openapi, "to_dict"):
            raw_openapi = raw_openapi.to_dict()
        cleaned_openapi = _strip_none(raw_openapi) if isinstance(raw_openapi, dict) else {}

        raw_cols = ver_obj.get("additional_printer_columns") or ver_obj.get("additionalPrinterColumns") or []
        printer_columns: list[CrdPrinterColumn] = []
        for col in raw_cols:
            col_dict = col.to_dict() if hasattr(col, "to_dict") else (col if isinstance(col, dict) else {})
            col_name = col_dict.get("name")
            if not col_name:
                continue
            printer_columns.append(
                CrdPrinterColumn(
                    name=str(col_name),
                    type=str(col_dict.get("type") or "string"),
                    json_path=str(col_dict.get("json_path") or col_dict.get("jsonPath") or ""),
                    description=col_dict.get("description"),
                )
            )

        status_obj = target_raw.get("status") or {}
        if hasattr(status_obj, "to_dict"):
            status_obj = status_obj.to_dict()
        raw_conditions = status_obj.get("conditions") or []
        conditions: list[dict[str, Any]] = []
        for cond in raw_conditions:
            cond_dict = cond.to_dict() if hasattr(cond, "to_dict") else (cond if isinstance(cond, dict) else {})
            cleaned_cond = _strip_none(cond_dict)
            if isinstance(cleaned_cond, dict) and cleaned_cond:
                conditions.append(cleaned_cond)

        return CrdSchemaResponse(
            name=fq_name,
            kind=kind,
            plural=plural,
            singular=singular,
            group=group,
            version=selected_version,
            scope=scope,
            short_names=short_names,
            versions=all_version_names,
            open_apiv3_schema=cleaned_openapi,
            additional_printer_columns=printer_columns,
            conditions=conditions,
        )

    def _read_crd_definition(self, cluster: Any, fq_name: str) -> dict[str, Any]:
        """Fetch a single full V1CustomResourceDefinition (including openAPIV3Schema) by name."""
        try:
            api_client = self.load_kubeconfig(cluster)
            ext_api = client.ApiextensionsV1Api(api_client)
            item = ext_api.read_custom_resource_definition(fq_name, _request_timeout=(3, 8))
            if hasattr(item, "to_dict"):
                return item.to_dict()
            if isinstance(item, dict):
                return item
            raise NotFoundError("CRD", fq_name)
        except client.ApiException as exc:
            if exc.status == 404:
                raise NotFoundError("CRD", fq_name) from exc
            raise translate_k8s_exception(
                exc,
                target_id=cluster.id,
                target_name=cluster.name,
            ) from exc
        except Exception as exc:
            if isinstance(exc, AppError):
                raise
            raise translate_k8s_exception(
                exc,
                target_id=cluster.id,
                target_name=cluster.name,
            ) from exc

    def _discover(self, cluster: Any, *, api_client: Any = None) -> list[dict[str, Any]]:
        """Discover installed CRDs via lightweight `/apis` + `/apis/<group>/<version>` (~32 KB vs 12.5 MiB).

        Enumerates all versions of each custom API group so CRDs served only in
        non-preferred versions (e.g. v1alpha2 alongside preferred v1) are retained
        with their actual per-resource served versions. Broken aggregated API
        groups (503 / timeout) are logged and skipped without failing the cluster.

        This is the I/O mock point for component tests.
        Raises NetworkUnreachableError (via translate_k8s_exception) on core `/apis` failure.
        """
        try:
            if api_client is None:
                api_client = self.load_kubeconfig(cluster)
            apis_resp = client.ApisApi(api_client).get_api_versions(_request_timeout=(3, 5))
            group_specs: list[tuple[str, str, list[str]]] = []
            for grp in apis_resp.groups or []:
                gname = getattr(grp, "name", None) or ""
                if not gname or gname in _BUILTIN_K8S_API_GROUPS:
                    continue
                pref_obj = getattr(grp, "preferred_version", None)
                pref_ver = getattr(pref_obj, "version", None) if pref_obj else None
                all_vers = [
                    v.version
                    for v in (getattr(grp, "versions", None) or [])
                    if getattr(v, "version", None)
                ]
                if not pref_ver and all_vers:
                    pref_ver = all_vers[0]
                if pref_ver:
                    ordered_vers = list(dict.fromkeys([pref_ver, *all_vers]))
                    group_specs.append((gname, pref_ver, ordered_vers))
        except Exception as exc:
            if isinstance(exc, AppError):
                raise  # let load_kubeconfig's AppError propagate with its original message
            raise translate_k8s_exception(
                exc,
                target_id=cluster.id,
                target_name=cluster.name,
            ) from exc

        if not group_specs:
            return []

        def _fetch_group(spec_tuple: tuple[str, str, list[str]]) -> list[dict[str, Any]]:
            group_name, preferred_ver, version_names = spec_tuple
            by_plural: dict[str, dict[str, Any]] = {}
            for ver_name in version_names:
                try:
                    res_list, status_code, _ = api_client.call_api(
                        f"/apis/{group_name}/{ver_name}",
                        "GET",
                        auth_settings=["BearerToken"],
                        response_type="object",
                        _return_http_data_only=False,
                        _request_timeout=(2, 5),
                    )
                    if status_code >= 400 or not isinstance(res_list, dict):
                        continue
                except Exception as grp_exc:
                    logger.warning(
                        "CRD discovery: skipping unavailable group version %s/%s on cluster %s: %s",
                        group_name,
                        ver_name,
                        getattr(cluster, "name", cluster.id),
                        grp_exc,
                    )
                    continue

                for res in res_list.get("resources") or []:
                    plural = res.get("name") or ""
                    if not plural or "/" in plural:
                        continue
                    entry = by_plural.get(plural)
                    if entry is None:
                        entry = {
                            "metadata": {"name": f"{plural}.{group_name}"},
                            "spec": {
                                "group": group_name,
                                "names": {
                                    "kind": res.get("kind") or "",
                                    "plural": plural,
                                    "singular": res.get("singularName") or None,
                                    "shortNames": list(res.get("shortNames") or []),
                                },
                                "scope": "Namespaced" if res.get("namespaced", True) else "Cluster",
                                "versions": [],
                            },
                        }
                        by_plural[plural] = entry
                    entry["spec"]["versions"].append(
                        {
                            "name": ver_name,
                            "served": True,
                            "storage": ver_name == preferred_ver,
                        }
                    )
            return list(by_plural.values())

        raw: list[dict[str, Any]] = []
        pool = ThreadPoolExecutor(max_workers=min(8, len(group_specs)))
        try:
            futures = [(gs[0], pool.submit(_fetch_group, gs)) for gs in group_specs]
            for gname, fut in futures:
                try:
                    raw.extend(fut.result(timeout=8))
                except Exception as fut_exc:
                    logger.warning(
                        "CRD discovery: skipping failed API group %s on cluster %s: %s",
                        gname,
                        getattr(cluster, "name", cluster.id),
                        fut_exc,
                    )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return raw
