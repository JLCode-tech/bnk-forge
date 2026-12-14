"""
Authentication routes for BNK-Forge.
Handles login, user management, and token refresh.
"""
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from core.auth_context import effective_role  # re-exported: routes import it from here
from core.errors import ForbiddenError, NotFoundError, UnauthorizedError, handle_route_errors
from database import get_db
from models import KubernetesCluster, Project, ProjectModule, User
from schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    MeResponse,
    UserCreateRequest,
    UserCreateResponse,
    UserDeleteResponse,
    UserListWithCountsResponse,
    UserUpdateRequest,
    UserUpdateResponse,
)
from schemas.projects import SuccessResponse
from services.auth_service import (
    authenticate_user,
    change_password,
    create_access_token,
    create_user,
    get_user_from_token,
    holds_known_default_password,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _login_exception_response(request: Request, exc: Exception) -> JSONResponse:
    from core.errors import AppError

    if isinstance(exc, AppError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "path": request.url.path,
                }
            },
        )

    logger.exception("Unhandled login exception", extra={"path": request.url.path})
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred",
                "details": {"error_type": type(exc).__name__},
                "path": request.url.path,
            }
        },
    )


# Schemas imported from schemas/auth.py


# --- Role constants ---

ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
ROLE_VIEWER = "viewer"
ALL_ROLES = {ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER}


# --- Auth dependencies ---

def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """FastAPI dependency: extract and validate the Authorization header.

    Accepts either:
    - JWT (issued by /api/auth/login) — the interactive web flow.
    - Long-lived API token of form ``bnk_<base32>`` — the non-interactive
      CLI / CI/CD flow. Verified via ApiTokenService; updates last_used_at
      on every successful request.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise UnauthorizedError("Missing or invalid Authorization header")

    token = auth_header.split(" ", 1)[1]

    # API token path — fast-rejected by prefix before the hash compare.
    if token.startswith("bnk_"):
        from services.api_token_service import ApiTokenService, clamp_role
        user, api_token = ApiTokenService(db).verify(token)
        # An API token may grant LESS than its owner's account role (a CI token
        # issued with --role viewer must stay viewer even on an admin account).
        # Re-clamp to the owner's *current* role too, so demoting a user
        # immediately narrows every token they already issued.
        user.request_role = clamp_role(api_token.role, user.role)
        tok_proj_id = getattr(api_token, "project_id", None)
        tok_proj_ids = getattr(api_token, "project_ids", None)
        if tok_proj_id is not None:
            user.request_project_ids = frozenset({int(tok_proj_id)})
        elif isinstance(tok_proj_ids, (list, tuple, set)):
            user.request_project_ids = frozenset(int(pid) for pid in tok_proj_ids)
        else:
            user.request_project_ids = None
        _enforce_password_change(request, user)
        request.state.user = user
        return user

    user = get_user_from_token(db, token)
    _enforce_password_change(request, user)
    request.state.user = user
    return user


# The gate now lives in services.auth_service so AuthMiddleware and this
# dependency enforce it from ONE place -- a dependency-less route was bypassing
# the dependency-only version (see enforce_password_change).
from services.auth_service import enforce_password_change  # noqa: E402


def _enforce_password_change(request: Request, user: User) -> None:
    """#184: gate a must-change user at the get_current_user dependency."""
    enforce_password_change(request.url.path, user)


def require_role(*allowed_roles: str):
    """
    FastAPI dependency factory: require user to have one of the specified roles.

    Usage:
        @router.get("/admin-only", dependencies=[Depends(require_role("admin"))])
        @router.post("/mutate", dependencies=[Depends(require_role("admin", "operator"))])

    Or inject user:
        def my_route(user: User = Depends(require_role("admin", "operator"))):
    """
    def _check_role(user: User = Depends(get_current_user)) -> User:
        role = effective_role(user)
        if role not in allowed_roles:
            raise ForbiddenError(
                f"Requires role: {' or '.join(allowed_roles)}. You have: {role}"
            )
        return user
    return _check_role


# Convenience shortcuts
require_admin = require_role(ROLE_ADMIN)
require_operator = require_role(ROLE_ADMIN, ROLE_OPERATOR)
require_viewer = require_role(ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER)  # any authenticated user


# --- Ownership & Read-Boundary Enforcement (MU-002 / Package A) ---

def _check_project_token_scope(user: User, project_id: int) -> None:
    """Enforce optional project-ID restrictions on scoped tokens before role/admin checks."""
    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None and project_id not in scoped_ids:
        raise ForbiddenError("Token is not authorized to access this project")


def is_project_readable(
    user: User,
    project_or_id: Project | int,
    owner_user_id: int | None = None,
    visibility: str | None = "private",
    *,
    is_protected: bool = False,
) -> bool:
    """Return True if *user* is permitted to read project metadata/redacted config.

    Rules:
    - Scoped tokens with ``request_project_ids`` are strictly restricted to those IDs.
    - Admins (effective role) can read all projects within token scope.
    - Protected flagship workspaces (``is_protected``) are readable by all roles.
    - Projects marked ``visibility in ("public", "team")`` are readable by all roles.
    - Project owners (``owner_user_id == user.id``) can read their own projects.
    """
    if isinstance(project_or_id, Project):
        project_id = project_or_id.id
        owner_user_id = project_or_id.user_id
        visibility = getattr(project_or_id, "visibility", "private")
        is_protected = bool(getattr(project_or_id, "is_protected", False))
    else:
        project_id = project_or_id

    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None and project_id not in scoped_ids:
        return False
    if effective_role(user) == ROLE_ADMIN:
        return True
    if is_protected:
        return True
    if owner_user_id is None:
        return True
    if (visibility or "private") in ("public", "team"):
        return True
    if owner_user_id == user.id:
        return True
    return False


def check_project_read_access(user: User, project: Project) -> None:
    """Raise ForbiddenError if *user* is not authorized to read *project*."""
    _check_project_token_scope(user, project.id)
    if not is_project_readable(user, project):
        raise ForbiddenError("You do not have permission to view this project")


def is_project_mutable(user: User, project: Project) -> bool:
    """Return True if *user* may mutate *project*."""
    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None and project.id not in scoped_ids:
        return False
    role = effective_role(user)
    if role == ROLE_ADMIN:
        return True
    if getattr(project, "is_protected", False):
        return False
    return role == ROLE_OPERATOR and project.user_id is not None and project.user_id == user.id


def check_project_mutable(user: User, project: Project) -> None:
    """Raise ForbiddenError if *user* may not mutate *project*."""
    _check_project_token_scope(user, project.id)
    role = effective_role(user)
    if role == ROLE_ADMIN:
        return
    if getattr(project, "is_protected", False):
        raise ForbiddenError("Protected flagship workspace — Platform Admin required")
    if role == ROLE_OPERATOR and project.user_id is not None and project.user_id == user.id:
        return
    owner_label = project.user.username if getattr(project, "user", None) else "platform"
    raise ForbiddenError(f"You don't have permission to modify this project. Owned by: {owner_label}")


# Backward-compatible alias used by older callers
_check_ownership = check_project_mutable


def is_cluster_readable(user: User, cluster: KubernetesCluster, db: Session) -> bool:
    """Return True if *user* may read *cluster*."""
    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None:
        if cluster.project_id is None or cluster.project_id not in scoped_ids:
            return False
    if effective_role(user) == ROLE_ADMIN:
        return True
    if getattr(cluster, "is_protected", False):
        return True
    if cluster.project_id is None:
        return True
    project = db.query(Project).filter(Project.id == cluster.project_id).first()
    if not project:
        return False
    return is_project_readable(user, project)


def check_cluster_read_access(user: User, cluster: KubernetesCluster, db: Session) -> None:
    """Raise ForbiddenError if *user* may not read *cluster*."""
    if not is_cluster_readable(user, cluster, db):
        raise ForbiddenError("You do not have permission to view this cluster")


def is_cluster_mutable(user: User, cluster: KubernetesCluster, db: Session) -> bool:
    """Return True if *user* may mutate *cluster*."""
    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None and (cluster.project_id is None or cluster.project_id not in scoped_ids):
        return False
    role = effective_role(user)
    if role == ROLE_ADMIN:
        return True
    if getattr(cluster, "is_protected", False) or cluster.project_id is None:
        return False
    project = db.query(Project).filter(Project.id == cluster.project_id).first()
    if not project:
        return False
    return is_project_mutable(user, project)


def check_cluster_mutable(user: User, cluster: KubernetesCluster, db: Session) -> None:
    """Raise ForbiddenError if *user* may not mutate *cluster*."""
    scoped_ids = getattr(user, "request_project_ids", None)
    if scoped_ids is not None and (cluster.project_id is None or cluster.project_id not in scoped_ids):
        raise ForbiddenError("Token is not authorized to access this cluster")
    role = effective_role(user)
    if role == ROLE_ADMIN:
        return
    if getattr(cluster, "is_protected", False):
        raise ForbiddenError("Protected shared cluster — Platform Admin required")
    if cluster.project_id is None:
        raise ForbiddenError("Platform Admin required to modify unowned cluster")
    project = db.query(Project).filter(Project.id == cluster.project_id).first()
    if not project:
        raise NotFoundError("project", cluster.project_id)
    check_project_mutable(user, project)


def require_project_read_access(
    project_id: int,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require authorized read access to *project_id*."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise NotFoundError("project", project_id)
    check_project_read_access(user, project)
    return user


def require_module_read_access(
    module_id: int,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require authorized read access to the project owning *module_id*."""
    module = db.query(ProjectModule).filter(ProjectModule.id == module_id).first()
    if not module:
        raise NotFoundError("project module", module_id)
    project = db.query(Project).filter(Project.id == module.project_id).first()
    if not project:
        raise NotFoundError("project", module.project_id)
    check_project_read_access(user, project)
    return user


def require_cluster_read_access(
    cluster_id: int,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require viewer/operator/admin + readable cluster."""
    cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
    if not cluster:
        raise NotFoundError("cluster", cluster_id)
    check_cluster_read_access(user, cluster, db)
    return user


def require_cluster_explore(
    cluster_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require operator/admin + readable cluster (non-destructive scans/probes)."""
    cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
    if not cluster:
        raise NotFoundError("cluster", cluster_id)
    check_cluster_read_access(user, cluster, db)
    return user


def require_project_mutable(
    project_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require admin or non-protected project owner."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise NotFoundError("project", project_id)
    check_project_mutable(user, project)
    return user


def require_module_mutable(
    module_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require admin or non-protected owning project owner."""
    module = db.query(ProjectModule).filter(ProjectModule.id == module_id).first()
    if not module:
        raise NotFoundError("module", module_id)
    project = db.query(Project).filter(Project.id == module.project_id).first()
    if not project:
        raise NotFoundError("project", module.project_id)
    check_project_mutable(user, project)
    return user


def require_cluster_mutable(
    cluster_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: require admin or non-protected cluster/project owner."""
    cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
    if not cluster:
        raise NotFoundError("cluster", cluster_id)
    check_cluster_mutable(user, cluster, db)
    return user


# Backward-compatible aliases so existing route imports inherit estate protection
require_project_owner = require_project_mutable
require_module_owner = require_module_mutable
require_cluster_owner = require_cluster_mutable


# --- Username extraction (shared by execution / orchestration / deployment routes) ---

def get_username_from_request(request: Request) -> str:
    """Extract username from JWT token in request. Returns 'user' if not available."""
    try:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            from services.auth_service import decode_token
            payload = decode_token(auth_header.split(" ", 1)[1])
            return payload.get("sub", "user")
    except Exception as e:
        logger.debug(f"Could not extract username from JWT: {e}")
    return "user"


# --- Helper ---

def _user_to_dict(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        # Report the role in force, so `/me` under a downscoped API token shows
        # what the caller can actually do. Only the authenticated principal ever
        # carries a request_role, so admin user listings are unaffected.
        "role": effective_role(user),
        "is_active": user.is_active,
        # bonnyr-f5 #188: surface provenance so the UI can distinguish a service
        # account (whose re-enable is guarded) from a human account.
        "is_service_account": bool(user.is_service_account),
        "must_change_password": user.must_change_password,
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


# --- Routes ---

@router.post("/login", response_model=LoginResponse)
def login(request: Request, body: LoginRequest, db: Session = Depends(get_db)):
    """Authenticate and return a JWT token."""
    try:
        user = authenticate_user(db, body.username, body.password)
        db.commit()  # ENG-006: Route owns the transaction

        token = create_access_token(data={"sub": user.username, "role": user.role})

        logger.info(f"User logged in: {user.username}")
        return {
            "token": token,
            "user": _user_to_dict(user),
            "must_change_password": user.must_change_password,
        }
    except Exception as exc:
        return _login_exception_response(request, exc)


@router.get("/me", response_model=MeResponse)
@handle_route_errors("get current user")
def get_me(user: User = Depends(get_current_user)):
    """Get the current authenticated user."""
    return {"user": _user_to_dict(user)}


@router.post("/change-password", response_model=SuccessResponse)
@handle_route_errors("change password")
def change_user_password(
    request: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change the current user's password."""
    change_password(db, user, request.current_password, request.new_password)
    db.commit()  # ENG-006: Route owns the transaction
    return {"success": True, "message": "Password changed successfully"}


@router.post("/users", dependencies=[Depends(require_admin)], response_model=UserCreateResponse)
@handle_route_errors("create user")
def create_new_user(
    request: UserCreateRequest,
    db: Session = Depends(get_db),
):
    """Create a new user (admin only)."""
    user = create_user(
        db=db,
        username=request.username,
        email=request.email,
        password=request.password,
        role=request.role,
        must_change_password=request.must_change_password,
    )
    db.commit()  # ENG-006: Route owns the transaction
    return {"success": True, "user": _user_to_dict(user)}


@router.get("/users", dependencies=[Depends(require_admin)], response_model=UserListWithCountsResponse)
@handle_route_errors("list users")
def list_users(db: Session = Depends(get_db)):
    """List all users with project ownership counts (admin only)."""
    # MU-006: Join users with project counts in a single query
    results = (
        db.query(User, sa_func.count(Project.id).label("project_count"))
        .outerjoin(Project, Project.user_id == User.id)
        .group_by(User.id)
        .order_by(User.created_at)
        .all()
    )
    users = []
    for user_row, project_count in results:
        user_dict = _user_to_dict(user_row)
        user_dict["project_count"] = project_count
        users.append(user_dict)
    return {"users": users, "total": len(users)}


@router.put("/users/{user_id}", dependencies=[Depends(require_admin)], response_model=UserUpdateResponse)
@handle_route_errors("update user")
def update_user(
    user_id: int,
    request: UserUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update a user's role, email, or active status (admin only).

    Cannot demote yourself from admin. Cannot deactivate yourself.
    """
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise NotFoundError("user", user_id)

    # Safety: prevent self-demotion from admin
    if user.id == user_id and request.role and request.role != "admin":
        raise ForbiddenError("Cannot change your own role from admin")

    # Safety: prevent self-deactivation
    if user.id == user_id and request.is_active is False:
        raise ForbiddenError("Cannot deactivate your own account")

    # Validate role if provided
    if request.role is not None:
        if request.role not in ALL_ROLES:
            from core.errors import BadRequestError
            raise BadRequestError(f"Invalid role: {request.role}. Must be one of: {', '.join(ALL_ROLES)}")
        target.role = request.role

    if request.email is not None:
        # Check for duplicate email
        existing = db.query(User).filter(User.email == request.email, User.id != user_id).first()
        if existing:
            from core.errors import ConflictError
            raise ConflictError("user", f"Email '{request.email}' is already in use")
        target.email = request.email

    if request.is_active is not None:
        # bonnyr-f5 #188: re-enabling a service account that still holds a shipped
        # default password would resurrect the published default credential. This is
        # defence-in-depth for a row taken inactive by a path that LEAVES the
        # credential intact — e.g. a manual operator PUT is_active=false.
        # (disable_stale_service_user itself now scrubs the hash on the upgrade path,
        # #193, so this guard covers the other disable paths.) Refuse the re-enable
        # until the secret is rotated; the operator sets MCP_SERVICE_PASSWORD
        # (startup re-seeds and re-activates the row with a real hash) or changes
        # the password explicitly. Never restore a known default.
        if (
            request.is_active
            and not target.is_active
            and target.is_service_account
            and holds_known_default_password(target)
        ):
            from core.errors import BadRequestError
            raise BadRequestError(
                f"Cannot re-enable service account '{target.username}': it still "
                "holds a known default password. Rotate the credential first — set "
                "MCP_SERVICE_PASSWORD to a strong secret and restart the backend "
                "(it re-seeds and re-activates the account with a real hash)."
            )
        target.is_active = request.is_active

    db.commit()
    db.refresh(target)

    logger.info(f"User updated: {target.username} (by {user.username})")
    return {"success": True, "user": _user_to_dict(target)}


@router.delete("/users/{user_id}", dependencies=[Depends(require_admin)], response_model=UserDeleteResponse)
@handle_route_errors("delete user")
def delete_user(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a user (admin only). Cannot delete yourself."""
    if user.id == user_id:
        raise ForbiddenError("Cannot delete your own account")

    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise NotFoundError("user", user_id)

    db.delete(target)
    db.commit()

    logger.info(f"User deleted: {target.username} (by {user.username})")
    return {"success": True, "message": f"User '{target.username}' deleted"}


# ---------------------------------------------------------------------------
# API tokens for non-interactive (CLI / CI/CD) access
# ---------------------------------------------------------------------------

from pydantic import BaseModel as _PydanticBaseModel
from pydantic import Field as _PydanticField


class ApiTokenCreateRequest(_PydanticBaseModel):
    name: str = _PydanticField(..., min_length=1, max_length=255)
    role: str | None = _PydanticField(default=None, description="viewer | operator | admin (defaults to caller's role)")
    expires_in_days: int | None = _PydanticField(default=None, ge=1, le=3650)


@router.post("/tokens")
@handle_route_errors("create api token")
def create_api_token(
    body: ApiTokenCreateRequest,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Issue a long-lived API token. Plaintext is returned exactly once."""
    from services.api_token_service import ApiTokenService
    issued = ApiTokenService(db).create(
        user=user, name=body.name, role=body.role, expires_in_days=body.expires_in_days,
        # Ceiling is the role in force, not the account role — a downscoped
        # token must not be able to mint a more privileged one.
        max_role=effective_role(user),
    )
    db.commit()
    return {
        "id": issued.id,
        "name": issued.name,
        "role": issued.role,
        "token": issued.plaintext,  # only present at creation
        "expires_at": issued.expires_at,
        "created_at": issued.created_at,
    }


@router.get("/tokens")
@handle_route_errors("list api tokens")
def list_api_tokens(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List the current user's API tokens (plaintext is never returned)."""
    from services.api_token_service import ApiTokenService
    return {"tokens": ApiTokenService(db).list_for_user(user)}


@router.delete("/tokens/{token_id}")
@handle_route_errors("revoke api token")
def revoke_api_token(
    token_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke an API token by ID."""
    from services.api_token_service import ApiTokenService
    ApiTokenService(db).revoke(user=user, token_id=token_id)
    db.commit()
    return {"success": True, "message": f"API token {token_id} revoked"}
