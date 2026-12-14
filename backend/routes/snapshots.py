"""
Config Snapshot API routes (UX-011).

Endpoints:
  - GET    /api/projects/{project_id}/snapshots         — List snapshots for a project
  - POST   /api/projects/{project_id}/snapshots         — Create manual snapshot
  - GET    /api/snapshots/{id}                          — Get snapshot detail
  - POST   /api/snapshots/{id}/restore                  — Restore from snapshot
  - POST   /api/snapshots/diff                          — Diff two snapshots
  - DELETE /api/snapshots/{id}                          — Delete a snapshot
"""

import logging

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.errors import BadRequestError, ForbiddenError, NotFoundError, handle_route_errors
from database import get_db
from models import ConfigSnapshot, KubernetesCluster, Project, User
from routes.auth import (
    ROLE_ADMIN,
    _check_project_token_scope,
    check_cluster_mutable,
    check_cluster_read_access,
    check_project_mutable,
    check_project_read_access,
    effective_role,
    require_operator,
    require_project_owner,
    require_project_read_access,
    require_viewer,
)
from services.secret_containment import redact_snapshot_config_data
from services.snapshot_service import SnapshotService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["snapshots"])


# ============================================================================
# Request/Response Models
# ============================================================================

class CreateSnapshotRequest(BaseModel):
    label: str | None = None
    cluster_id: int | None = None


class DiffSnapshotsRequest(BaseModel):
    snapshot_a_id: int
    snapshot_b_id: int


# ============================================================================
# Project-Scoped Endpoints
# ============================================================================

@router.get("/projects/{project_id}/snapshots", dependencies=[Depends(require_project_read_access)])
@handle_route_errors("list project snapshots")
def list_project_snapshots(
    project_id: int,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """List config snapshots for a project, newest first."""
    service = SnapshotService(db)
    snapshots, total = service.list_snapshots(project_id, limit=limit, offset=offset)
    return {
        "snapshots": [
            {
                "id": s.id,
                "project_id": s.project_id,
                "cluster_id": s.cluster_id,
                "trigger": s.trigger,
                "label": s.label,
                "created_by": s.created_by,
                "resource_count": s.resource_count,
                "module_count": s.module_count,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in snapshots
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/projects/{project_id}/snapshots")
@handle_route_errors("create snapshot")
def create_snapshot(
    project_id: int,
    request: CreateSnapshotRequest,
    current_user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """Create a manual config snapshot for a project."""
    if request.cluster_id is not None:
        cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == request.cluster_id).first()
        if not cluster:
            raise NotFoundError("cluster", request.cluster_id)
        check_cluster_mutable(current_user, cluster, db)
    try:
        service = SnapshotService(db)
        username = current_user.username if hasattr(current_user, "username") else current_user.get("sub", "unknown")
        snapshot = service.create_snapshot(
            project_id=project_id,
            trigger="manual",
            label=request.label,
            username=username,
            cluster_id=request.cluster_id,
        )
    except ValueError:
        raise NotFoundError("project", project_id)

    db.commit()
    return {
        "id": snapshot.id,
        "project_id": snapshot.project_id,
        "cluster_id": snapshot.cluster_id,
        "trigger": snapshot.trigger,
        "label": snapshot.label,
        "created_by": snapshot.created_by,
        "resource_count": snapshot.resource_count,
        "module_count": snapshot.module_count,
        "created_at": snapshot.created_at.isoformat() if snapshot.created_at else None,
        "message": "Snapshot created successfully",
    }


# ============================================================================
# Snapshot-Scoped Endpoints
# ============================================================================

@router.get("/snapshots/{snapshot_id}")
@handle_route_errors("get snapshot")
def get_snapshot(
    snapshot_id: int,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Get full snapshot detail including config data."""
    service = SnapshotService(db)
    snapshot = service.get_snapshot(snapshot_id)
    if not snapshot:
        raise NotFoundError("snapshot", snapshot_id)

    project = db.query(Project).filter(Project.id == snapshot.project_id).first()
    if project is not None:
        check_project_read_access(user, project)
    elif isinstance(getattr(snapshot, "project_id", None), int):
        _check_project_token_scope(user, snapshot.project_id)
    if isinstance(getattr(snapshot, "cluster_id", None), int):
        cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == snapshot.cluster_id).first()
        if cluster is not None:
            check_cluster_read_access(user, cluster, db)

    return {
        "id": snapshot.id,
        "project_id": snapshot.project_id,
        "cluster_id": snapshot.cluster_id,
        "trigger": snapshot.trigger,
        "label": snapshot.label,
        "created_by": snapshot.created_by,
        "resource_count": snapshot.resource_count,
        "module_count": snapshot.module_count,
        "config_data": redact_snapshot_config_data(
            db,
            snapshot.project_id if isinstance(getattr(snapshot, "project_id", None), int) else None,
            snapshot.config_data,
        ),
        "created_at": snapshot.created_at.isoformat() if snapshot.created_at else None,
    }


def _check_snapshot_mutable(user: User, snapshot_id: int, db: Session) -> None:
    db_snap = db.query(ConfigSnapshot).filter(ConfigSnapshot.id == snapshot_id).first()
    if db_snap is not None:
        _check_project_token_scope(user, db_snap.project_id)
    elif getattr(user, "request_project_ids", None) is not None:
        raise NotFoundError("snapshot", snapshot_id)
    if effective_role(user) == ROLE_ADMIN:
        return
    if db_snap is None or db_snap.project_id is None:
        raise ForbiddenError("Platform Admin required to modify this snapshot")
    project = db.query(Project).filter(Project.id == db_snap.project_id).first()
    if not project:
        raise ForbiddenError("Platform Admin required to modify this snapshot")
    check_project_mutable(user, project)
    if db_snap.cluster_id is not None:
        cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == db_snap.cluster_id).first()
        if cluster is not None:
            check_cluster_mutable(user, cluster, db)


@router.post("/snapshots/{snapshot_id}/restore")
@handle_route_errors("restore snapshot")
def restore_snapshot(
    snapshot_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Restore cluster config from a snapshot (owner on mutable workspace or admin)."""
    _check_snapshot_mutable(user, snapshot_id, db)

    try:
        service = SnapshotService(db)
        result = service.restore_snapshot(snapshot_id)
        return result
    except ValueError as e:
        if "not found" in str(e).lower():
            raise NotFoundError("snapshot", snapshot_id)
        raise BadRequestError(str(e), code="RESTORE_ERROR")


@router.post("/snapshots/diff")
@handle_route_errors("diff snapshots")
def diff_snapshots(
    request: DiffSnapshotsRequest,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Compare two snapshots and return differences."""
    service = SnapshotService(db)
    for sid in (request.snapshot_a_id, request.snapshot_b_id):
        snap = service.get_snapshot(sid)
        if not snap:
            raise BadRequestError(f"Snapshot {sid} not found", code="DIFF_ERROR")
        proj = db.query(Project).filter(Project.id == snap.project_id).first()
        if proj is not None:
            check_project_read_access(user, proj)
        elif isinstance(getattr(snap, "project_id", None), int):
            _check_project_token_scope(user, snap.project_id)
        if isinstance(getattr(snap, "cluster_id", None), int):
            cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == snap.cluster_id).first()
            if cluster is not None:
                check_cluster_read_access(user, cluster, db)

    try:
        result = service.diff_snapshots(request.snapshot_a_id, request.snapshot_b_id)
        return result
    except ValueError as e:
        raise BadRequestError(str(e), code="DIFF_ERROR")


@router.delete("/snapshots/{snapshot_id}")
@handle_route_errors("delete snapshot")
def delete_snapshot(
    snapshot_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Delete a config snapshot (owner on mutable workspace or admin)."""
    _check_snapshot_mutable(user, snapshot_id, db)

    service = SnapshotService(db)
    deleted = service.delete_snapshot(snapshot_id)
    if not deleted:
        raise NotFoundError("snapshot", snapshot_id)

    db.commit()
    return {"message": f"Snapshot {snapshot_id} deleted", "id": snapshot_id}
