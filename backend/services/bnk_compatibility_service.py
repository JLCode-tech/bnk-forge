"""
Declarative BNK Compatibility Matrix Service.

Stores and serves per-track Kubernetes compatibility bounds, worker node
sizing baselines, and per-patch release notes ingested dynamically from
external catalog repositories (`catalog/bnk-compatibility.json`).

Contains NO hardcoded F5 component/chart/build version pins — chart BOMs and
GA tags come exclusively from F5 Artifact Registry (FAR) OCI manifests.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from typing import Any

from sqlalchemy.orm import Session

from models import ApplicationSetting

logger = logging.getLogger(__name__)

COMPATIBILITY_SETTING_KEY = "bnk.compatibility_matrix"

# Structural per-minor fallback when no external catalog has synced yet.
# Intentionally contains ZERO chart/image/build version pins.
MINIMAL_DEFAULT_MATRIX: dict[str, Any] = {
    "schema_version": 1,
    "default_track": "2.4",
    "tracks": {
        "2.4": {
            "label": "BNK 2.4",
            "k8s_min": "1.32",
            "k8s_max": "1.35",
            "recommended_k8s": "1.33",
            "min_worker_vcpu": 4,
            "min_worker_memory_gb": 8,
            "hugepages_2mi_min_mb": 2048,
            "min_tmm_enis": 3,
            "dssm_quorum_nodes": 3,
            "network_model": "gateway-infra",
            "supported_status": "supported",
        },
        "2.3": {
            "label": "BNK 2.3",
            "k8s_min": "1.29",
            "k8s_max": "1.32",
            "recommended_k8s": "1.31",
            "min_worker_vcpu": 4,
            "min_worker_memory_gb": 8,
            "hugepages_2mi_min_mb": 2048,
            "min_tmm_enis": 3,
            "dssm_quorum_nodes": 3,
            "network_model": "legacy-spk",
            "supported_status": "supported",
        },
        "2.2": {
            "label": "BNK 2.2",
            "k8s_min": "1.27",
            "k8s_max": "1.30",
            "recommended_k8s": "1.29",
            "min_worker_vcpu": 4,
            "min_worker_memory_gb": 8,
            "hugepages_2mi_min_mb": 2048,
            "min_tmm_enis": 3,
            "dssm_quorum_nodes": 3,
            "network_model": "legacy-spk",
            "supported_status": "limited",
        },
    },
    "release_notes": {
        "2.4.1": {
            "track": "2.4",
            "summary": "BNK 2.4.1 GA release adding LLM Gateway / AI Inference CRDs and CNE HA enhancements.",
            "upgrade_recommended": True,
        },
        "2.4.3": {
            "track": "2.4",
            "summary": "Latest BNK 2.4 GA maintenance and security update integrating cumulative dataplane/TMM, FLO, CWC, f5ingress, and cert-manager fixes.",
            "upgrade_recommended": False,
        },
    },
}

_MINOR_TRACK_RE = re.compile(r"(?:^|/|v|\s)(\d+\.\d+)(?:\.\d+)?")
_BASE_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+)")


class BnkCompatibilityService:
    """Read, resolve, and ingest declarative BNK compatibility matrices."""

    @staticmethod
    def extract_minor_track(version: str | None) -> str | None:
        """Extract `<major>.<minor>` track from strings like `2.4.3`, `2.4`, `release/2.4.1`."""
        if not version:
            return None
        cleaned = str(version).strip()
        if not cleaned or cleaned.lower() in {"latest", "auto", "default"}:
            return None
        match = _MINOR_TRACK_RE.search(cleaned)
        if not match:
            return None
        return match.group(1)

    @staticmethod
    def strip_build_suffix(version: str | None) -> str | None:
        """Normalize `2.4.3-3.3175.0-0.0.671` -> `2.4.3` when extracting patch labels."""
        if not version:
            return None
        cleaned = str(version).strip()
        match = _BASE_VERSION_RE.match(cleaned)
        return match.group(1) if match else cleaned

    @classmethod
    def _merge_matrices(cls, base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(base)
        if not isinstance(overlay, dict):
            return merged
        if overlay.get("default_track"):
            merged["default_track"] = str(overlay["default_track"]).strip()
        if isinstance(overlay.get("tracks"), dict):
            merged_tracks = merged.setdefault("tracks", {})
            for track_key, track_val in overlay["tracks"].items():
                if not isinstance(track_val, dict):
                    continue
                existing = merged_tracks.get(track_key, {})
                merged_tracks[str(track_key)] = {**existing, **track_val}
        if isinstance(overlay.get("release_notes"), dict):
            merged_notes = merged.setdefault("release_notes", {})
            for ver_key, note_val in overlay["release_notes"].items():
                if isinstance(note_val, dict):
                    existing_note = merged_notes.get(ver_key, {})
                    merged_notes[str(ver_key)] = {**existing_note, **note_val}
        if overlay.get("source_name"):
            merged["source_name"] = overlay["source_name"]
        return merged

    @classmethod
    def load_matrix(cls, db: Session | None = None) -> dict[str, Any]:
        """Return merged compatibility matrix from ApplicationSetting + minimal fallback."""
        base = copy.deepcopy(MINIMAL_DEFAULT_MATRIX)
        if db is None:
            return base
        try:
            setting = (
                db.query(ApplicationSetting)
                .filter(ApplicationSetting.key == COMPATIBILITY_SETTING_KEY)
                .first()
            )
            if not setting or not setting.value:
                return base
            parsed = json.loads(setting.value)
            if isinstance(parsed, dict):
                return cls._merge_matrices(base, parsed)
        except Exception as exc:
            logger.warning("Failed to load %s from DB, using structural fallback: %s", COMPATIBILITY_SETTING_KEY, exc)
        return base

    @classmethod
    def resolve_track(cls, db: Session | None = None, selector: str | None = None) -> str:
        """Resolve a selector (`2.4`, `2.4.1`, `latest`, `None`) into a minor track."""
        track = cls.extract_minor_track(selector)
        if track:
            return track
        matrix = cls.load_matrix(db)
        return str(matrix.get("default_track") or "2.4")

    @classmethod
    def get_track_compatibility(
        cls,
        db: Session | None = None,
        track_or_version: str | None = None,
    ) -> dict[str, Any]:
        """Return compatibility rules dictionary for the requested BNK version/track."""
        matrix = cls.load_matrix(db)
        tracks = matrix.get("tracks") or {}
        track = cls.extract_minor_track(track_or_version) or str(matrix.get("default_track") or "2.4")
        entry = tracks.get(track)
        if not isinstance(entry, dict):
            return {}
        return {"track": track, **entry}

    @classmethod
    def get_release_note(
        cls,
        db: Session | None = None,
        version: str | None = None,
    ) -> dict[str, Any] | None:
        """Return release note metadata for an exact or build-tagged BNK version."""
        if not version:
            return None
        matrix = cls.load_matrix(db)
        notes = matrix.get("release_notes") or {}
        cleaned = str(version).strip()
        if cleaned in notes and isinstance(notes[cleaned], dict):
            return {"version": cleaned, **notes[cleaned]}
        base_ver = cls.strip_build_suffix(cleaned)
        if base_ver and base_ver in notes and isinstance(notes[base_ver], dict):
            return {"version": base_ver, **notes[base_ver]}
        return None

    @classmethod
    def list_supported_tracks(cls, db: Session | None = None) -> dict[str, dict[str, Any]]:
        """Return all known tracks keyed by minor version (e.g. `2.4`)."""
        matrix = cls.load_matrix(db)
        tracks = matrix.get("tracks") or {}
        return {str(k): dict(v) for k, v in tracks.items() if isinstance(v, dict)}

    @classmethod
    def ingest_compatibility_dict(
        cls,
        db: Session,
        payload: dict[str, Any],
        *,
        source_name: str = "external-catalog",
        auto_commit: bool = False,
    ) -> bool:
        """Validate and persist a `bnk-compatibility.json` payload into ApplicationSetting."""
        if not isinstance(payload, dict):
            logger.warning("Ignoring non-dict BNK compatibility payload from %s", source_name)
            return False
        tracks = payload.get("tracks")
        if not isinstance(tracks, dict) or not tracks:
            logger.warning("Ignoring BNK compatibility payload from %s without 'tracks'", source_name)
            return False

        from utils.catalog_lifecycle import lock_catalog_identity

        lock_catalog_identity(db, COMPATIBILITY_SETTING_KEY)
        setting = (
            db.query(ApplicationSetting)
            .filter(ApplicationSetting.key == COMPATIBILITY_SETTING_KEY)
            .first()
        )
        existing_payload: dict[str, Any] = {}
        if setting and setting.value:
            try:
                loaded = json.loads(setting.value)
                if isinstance(loaded, dict):
                    existing_payload = loaded
            except Exception:
                existing_payload = {}

        merged = cls._merge_matrices(existing_payload or MINIMAL_DEFAULT_MATRIX, {**payload, "source_name": source_name})
        serialized = json.dumps(merged, sort_keys=True)

        if setting is None:
            setting = ApplicationSetting(
                key=COMPATIBILITY_SETTING_KEY,
                value=serialized,
                value_type="json",
                description="Declarative BNK minor-track K8s & hardware compatibility matrix synced from external catalogs",
                category="release_management",
            )
            from sqlalchemy.exc import IntegrityError

            try:
                with db.begin_nested():
                    db.add(setting)
                    db.flush()
            except IntegrityError:
                # A writer not using our advisory lock may have won the insert.
                if db.query(ApplicationSetting.id).filter(ApplicationSetting.key == COMPATIBILITY_SETTING_KEY).first() is None:
                    raise
                return cls.ingest_compatibility_dict(db, payload, source_name=source_name, auto_commit=auto_commit)
        else:
            setting.value = serialized
            setting.value_type = "json"
            if not setting.category:
                setting.category = "release_management"

        if auto_commit:
            db.commit()
        else:
            db.flush()
        logger.info(
            "Ingested BNK compatibility matrix from %s (%d tracks, default=%s)",
            source_name,
            len(merged.get("tracks", {})),
            merged.get("default_track"),
        )
        return True

    @classmethod
    def ingest_from_directory(
        cls,
        db: Session,
        root_dir: str,
        *,
        source_name: str = "external-catalog",
        auto_commit: bool = False,
    ) -> bool:
        """Load `catalog/bnk-compatibility.json` (if present) from a cloned repo."""
        candidate = os.path.join(root_dir, "catalog", "bnk-compatibility.json")
        if not os.path.exists(candidate) or not os.path.isfile(candidate):
            return False
        try:
            with open(candidate, encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            logger.warning("Failed to parse %s from %s: %s", candidate, source_name, exc)
            return False
        return cls.ingest_compatibility_dict(
            db,
            payload,
            source_name=source_name,
            auto_commit=auto_commit,
        )
