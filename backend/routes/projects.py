"""
Project routes — thin controller layer (IMP-002).

All business logic lives in services.project_service.ProjectService.
Each route handler instantiates the service with the current db session,
delegates to a single service method, and returns the result.
"""


# Database
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

# Error handling decorator
from core.cache import invalidate_cache
from core.errors import handle_route_errors
from database import get_db

# Models (only needed for get_active_project which stays inline)
from models import Project, User

# Auth dependencies
from routes.auth import (
    is_project_readable,
    require_operator,
    require_project_owner,
    require_project_read_access,
    require_viewer,
)

# Pydantic schemas
from schemas.models import ProjectCreate, ProjectUpdate
from schemas.projects import (
    ActiveProjectResponse,
    ProjectDependenciesResponse,
    ProjectDependencyItem,
    ProjectDetailResponse,
    ProjectListResponse,
    ProjectMutationResponse,
    SuccessResponse,
    TransferOwnershipRequest,
    TransferOwnershipResponse,
)

# Service
from services.project_service import ProjectService

# ============================================================
# FastAPI Router Setup
# ============================================================

router = APIRouter(prefix="/api/projects", tags=["projects"])

# ============================================================
# Route Handlers
# ============================================================

@router.get("", response_model=ProjectListResponse)
@handle_route_errors("list projects")
def list_projects(user: User = Depends(require_viewer), db: Session = Depends(get_db)):
    """List all projects"""
    svc = ProjectService(db)
    result = svc.list_projects()
    protected_ids = {
        row[0]
        for row in db.query(Project.id).filter(Project.is_protected.is_(True)).all()
    }
    visible = []
    for item in result.get("projects", []):
        is_prot = bool(item.get("is_protected") or item["id"] in protected_ids)
        if is_project_readable(
            user,
            item["id"],
            item.get("user_id"),
            item.get("visibility"),
            is_protected=is_prot,
        ):
            visible.append({**item, "is_protected": is_prot})
    return {"projects": visible, "total": len(visible)}


@router.post("", response_model=ProjectMutationResponse)
@handle_route_errors("create project")
def create_project(
    project_data: ProjectCreate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Create a new project (v2 - no git integration). Owner set to current user."""
    svc = ProjectService(db)
    res = svc.create_project(project_data, user_id=user.id)
    project = db.get(Project, res.get("project_id")) if isinstance(res, dict) and res.get("project_id") else None
    if project is not None:
        dirty = False
        if project.user_id is None and user.id is not None:
            project.user_id = user.id
            dirty = True
        desired_vis = getattr(project_data, "visibility", None)
        if desired_vis in ("private", "team", "public") and project.visibility != desired_vis:
            project.visibility = desired_vis
            dirty = True
        if dirty:
            db.commit()
            invalidate_cache("projects:*")
    return res


@router.get("/active", response_model=ActiveProjectResponse)
@handle_route_errors("get active project")
def get_active_project(user: User = Depends(require_viewer), db: Session = Depends(get_db)):
    """Get currently active project"""
    project = db.query(Project).filter(Project.is_active).first()

    if not project or not is_project_readable(
        user,
        project.id,
        project.user_id,
        project.visibility,
        is_protected=bool(project.is_protected),
    ):
        return {
            "active": False,
            "project": None,
            "message": "No active project"
        }

    return {
        "active": True,
        "project": {
            "id": project.id,
            "name": project.name,
            "color": project.color,
            "icon": project.icon
        }
    }


@router.get("/{project_id}", dependencies=[Depends(require_project_read_access)], response_model=ProjectDetailResponse)
@handle_route_errors("get project")
def get_project(project_id: int, db: Session = Depends(get_db)):
    """Get project details"""
    svc = ProjectService(db)
    detail = svc.get_project_detail(project_id)
    if isinstance(detail, dict) and "is_protected" not in detail:
        project = db.get(Project, project_id)
        detail = {**detail, "is_protected": bool(project.is_protected) if project else False}
    return detail


@router.put("/{project_id}", response_model=ProjectMutationResponse)
@handle_route_errors("update project")
def update_project(project_id: int, project_data: ProjectUpdate, user: User = Depends(require_project_owner), db: Session = Depends(get_db)):
    """Update project (owner or admin only)."""
    svc = ProjectService(db)
    res = svc.update_project(project_id, project_data)
    fields_set = getattr(project_data, "model_fields_set", set())
    if "visibility" in fields_set and getattr(project_data, "visibility", None) in ("private", "team", "public"):
        project = db.get(Project, project_id)
        if project is not None and project.visibility != project_data.visibility:
            project.visibility = project_data.visibility
            db.commit()
            invalidate_cache("projects:*")
    return res


@router.put("/{project_id}/dependencies", response_model=ProjectDependenciesResponse)
@handle_route_errors("update project dependencies")
def update_project_dependencies(
    project_id: int,
    dependencies: list[ProjectDependencyItem],
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """
    Update cross-project dependencies for a project.

    This allows one project to depend on outputs from another project.
    Example: A BNK application project depends on outputs from a base infrastructure project.

    Request body format:
    [
        {
            "project_id": 1,
            "outputs": ["eks_cluster_endpoint", "eks_cluster_name", "kubeconfig"]
        }
    ]
    """
    svc = ProjectService(db)
    return svc.update_dependencies(project_id, dependencies)


@router.delete("/{project_id}", response_model=SuccessResponse)
@handle_route_errors("delete project")
def delete_project(project_id: int, force: bool = False, user: User = Depends(require_project_owner), db: Session = Depends(get_db)):
    """Delete project

    Args:
        project_id: ID of project to delete
        force: Force delete even if it's the active/only project (use with caution)
    """
    svc = ProjectService(db)
    return svc.delete_project(project_id, force=force)


@router.post("/{project_id}/activate", response_model=ProjectMutationResponse)
@handle_route_errors("activate project")
def activate_project(project_id: int, user: User = Depends(require_project_owner), db: Session = Depends(get_db)):
    """Set project as active"""
    svc = ProjectService(db)
    return svc.set_active_project(project_id)


@router.post("/{project_id}/transfer", response_model=TransferOwnershipResponse)
@handle_route_errors("transfer project ownership")
def transfer_project_ownership(
    project_id: int,
    body: TransferOwnershipRequest,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """MU-009: Transfer project ownership to another user.

    Only the current owner or an admin can transfer ownership.
    """
    svc = ProjectService(db)
    return svc.transfer_ownership(project_id, body.new_owner_id)
