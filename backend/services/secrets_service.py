"""
Project Secrets Service

Manages project-level secrets (files and values) for module inputs.
Handles encryption, storage, and runtime mounting/injection.
"""

import base64
import logging
import os
from datetime import UTC, datetime
from typing import Any

from fastapi import UploadFile
from sqlalchemy.orm import Session

from core.encryption import decrypt_value, encrypt_value
from models import ProjectSecret
from services.credential_normalization import (
    normalize_runtime_credential,
    normalize_special_credential,
    normalize_special_credential_upload,
)
from services.credential_normalization import special_credential_name as _special_credential_name

logger = logging.getLogger(__name__)

# Directory for mounting secrets at runtime
SECRETS_MOUNT_DIR = os.getenv("SECRETS_MOUNT_DIR", "/app/project_secrets")

# Sources that forge resolves itself — these inputs must NOT be reported as
# required user-provided project secrets.
#   credential_template — resolved from the bound credential template / TF_VAR
#                         (e.g. aws_access_key_id, aws_secret_access_key, aws_session_token)
#   project             — resolved from project-level settings, not user-supplied secrets
#   module              — wired between modules by the orchestrator
#   auto                — forge auto-injects at runtime (e.g. forge_kubeconfig_content)
CONTEXT_RESOLVED_SECRET_SOURCES: frozenset[str] = frozenset(
    {
        "credential_template",
        "project",
        "module",
        "auto",
    }
)

# Cloud credential variables injected at execution time from the project's bound
# CloudCredentialTemplate (SSO/Profile/Static keys). These must never be surfaced
# as required user-provided Project Secrets even if a legacy module manifest
# declares them with source="user" and sensitive=True.
CLOUD_CREDENTIAL_TEMPLATE_VARS: frozenset[str] = frozenset(
    {
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
    }
)


def _normalize_special_file_content(
    name: str | None, target_variable_name: str | None, filename: str | None, content: bytes
) -> bytes:
    special = _special_credential_name(name, target_variable_name)
    if special is None:
        return content
    return normalize_special_credential_upload(special, filename, content).encode("utf-8")


class SecretsService:
    """Service for managing project secrets."""

    def __init__(self, db: Session):
        self.db = db

    def list_secrets(self, project_id: int, include_values: bool = False) -> list[dict]:
        """
        List all secrets for a project.

        Args:
            project_id: Project ID
            include_values: If True, include decrypted values (use carefully!)

        Returns:
            List of secret metadata (without sensitive content by default)
        """
        secrets = (
            self.db.query(ProjectSecret)
            .filter(ProjectSecret.project_id == project_id, ProjectSecret.is_active)
            .order_by(ProjectSecret.name)
            .all()
        )

        result = []
        for secret in secrets:
            item = {
                "id": secret.id,
                "name": secret.name,
                "description": secret.description,
                "secret_type": secret.secret_type,
                "target_module_path": secret.target_module_path,
                "target_variable_name": secret.target_variable_name,
                "created_at": secret.created_at.isoformat() if secret.created_at else None,
                "updated_at": secret.updated_at.isoformat() if secret.updated_at else None,
                "last_used_at": secret.last_used_at.isoformat() if secret.last_used_at else None,
            }

            if secret.secret_type == "file":
                item["filename"] = secret.filename
                item["file_size"] = secret.file_size
                item["mime_type"] = secret.mime_type
            elif include_values and secret.secret_type == "value":
                item["value"] = decrypt_value(secret.value_encrypted)

            result.append(item)

        return result

    def get_secret(self, project_id: int, secret_id: int) -> ProjectSecret | None:
        """Get a specific secret by ID."""
        return (
            self.db.query(ProjectSecret)
            .filter(ProjectSecret.id == secret_id, ProjectSecret.project_id == project_id, ProjectSecret.is_active)
            .first()
        )

    def get_secret_by_name(self, project_id: int, name: str) -> ProjectSecret | None:
        """Get a secret by name."""
        return (
            self.db.query(ProjectSecret)
            .filter(ProjectSecret.project_id == project_id, ProjectSecret.name == name, ProjectSecret.is_active)
            .first()
        )

    def _upsert_secret(
        self,
        project_id: int,
        name: str,
        fields: dict,
    ) -> ProjectSecret:
        """
        Create or reactivate a secret.

        If an active secret with the same name exists, raises ValueError.
        If a soft-deleted secret with the same name exists, reactivates it.
        Otherwise creates a new record.

        Args:
            project_id: Project ID
            name: Secret reference name
            fields: Dict of column values to set on the secret

        Returns:
            Created or reactivated ProjectSecret
        """
        # Check for active duplicate
        existing = self.get_secret_by_name(project_id, name)
        if existing:
            raise ValueError(f"Secret with name '{name}' already exists")

        # Check for soft-deleted secret — reactivate it
        inactive = (
            self.db.query(ProjectSecret)
            .filter(
                ProjectSecret.project_id == project_id,
                ProjectSecret.name == name,
                ProjectSecret.is_active == False,  # noqa: E712 — must use == False, not `not col` (Python bool, not SQL)
            )
            .first()
        )

        if inactive:
            inactive.is_active = True
            for attr, val in fields.items():
                setattr(inactive, attr, val)
            self.db.flush()
            self.db.refresh(inactive)
            logger.info(f"Reactivated secret '{name}' for project {project_id}")
            return inactive

        secret = ProjectSecret(
            project_id=project_id,
            name=name,
            is_active=True,
            **fields,
        )
        self.db.add(secret)
        self.db.flush()
        self.db.refresh(secret)
        logger.info(f"Created secret '{name}' for project {project_id}")
        return secret

    async def create_file_secret(
        self,
        project_id: int,
        name: str,
        file: UploadFile,
        description: str | None = None,
        target_module_path: str | None = None,
        target_variable_name: str | None = None,
    ) -> ProjectSecret:
        """
        Create a file secret from an uploaded file.

        If a soft-deleted secret with the same name exists, it is reactivated
        and updated instead of inserting a new row (avoids unique constraint
        violation on the project_id+name index).
        """
        content = _normalize_special_file_content(name, target_variable_name, file.filename, await file.read())
        content_b64 = base64.b64encode(content).decode("utf-8")
        encrypted_content = encrypt_value(content_b64)

        secret = self._upsert_secret(
            project_id,
            name,
            {
                "secret_type": "file",
                "filename": file.filename,
                "file_content_encrypted": encrypted_content,
                "file_size": len(content),
                "mime_type": file.content_type or "application/octet-stream",
                "description": description,
                "target_module_path": target_module_path,
                "target_variable_name": target_variable_name,
                "value_encrypted": None,
            },
        )
        if _special_credential_name(name, target_variable_name) == "jwt_token":
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(self.db, project_id)
        return secret

    def create_value_secret(
        self,
        project_id: int,
        name: str,
        value: str,
        description: str | None = None,
        target_module_path: str | None = None,
        target_variable_name: str | None = None,
    ) -> ProjectSecret:
        """
        Create a value secret.

        If a soft-deleted secret with the same name exists, it is reactivated
        and updated instead of inserting a new row (avoids unique constraint
        violation on the project_id+name index).
        """
        from core.errors import BadRequestError
        from services.secret_containment import REDACTED_VALUE, encode_secret_value

        if isinstance(value, str) and value.strip() == REDACTED_VALUE:
            existing_active = self.get_secret_by_name(project_id, name)
            if existing_active is not None:
                return existing_active
            raise BadRequestError("Cannot store redaction marker '[REDACTED]' as a secret value")

        special = _special_credential_name(name, target_variable_name)
        value = normalize_special_credential(special, value)
        secret = self._upsert_secret(
            project_id,
            name,
            {
                "secret_type": "value",
                "value_encrypted": encrypt_value(encode_secret_value(value)),
                "description": description,
                "target_module_path": target_module_path,
                "target_variable_name": target_variable_name,
                "file_content_encrypted": None,
                "filename": None,
                "file_size": None,
                "mime_type": None,
            },
        )
        if special == "jwt_token":
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(self.db, project_id)
        return secret

    async def update_file_secret(
        self,
        project_id: int,
        secret_id: int,
        file: UploadFile | None = None,
        description: str | None = None,
        target_module_path: str | None = None,
        target_variable_name: str | None = None,
    ) -> ProjectSecret:
        """Update a file secret."""
        secret = self.get_secret(project_id, secret_id)
        if not secret:
            raise ValueError("Secret not found")
        if secret.secret_type != "file":
            raise ValueError("Secret is not a file secret")

        old_special = _special_credential_name(secret.name, secret.target_variable_name)
        mutated_payload = False
        if file:
            effective_target = secret.target_variable_name if target_variable_name is None else target_variable_name
            content = _normalize_special_file_content(secret.name, effective_target, file.filename, await file.read())
            content_b64 = base64.b64encode(content).decode("utf-8")
            secret.file_content_encrypted = encrypt_value(content_b64)
            secret.filename = file.filename
            secret.file_size = len(content)
            secret.mime_type = file.content_type or "application/octet-stream"
            mutated_payload = True
        elif target_variable_name is not None and _special_credential_name(secret.name, target_variable_name):
            # PKG-E-04: a metadata-only retarget onto a special credential re-validates the stored payload.
            content = _normalize_special_file_content(
                secret.name, target_variable_name, secret.filename, self.get_decrypted_file_content(secret)
            )
            secret.file_content_encrypted = encrypt_value(base64.b64encode(content).decode("utf-8"))
            secret.file_size = len(content)
            mutated_payload = True

        if description is not None:
            secret.description = description
        if target_module_path is not None:
            secret.target_module_path = target_module_path
        if target_variable_name is not None and target_variable_name != secret.target_variable_name:
            secret.target_variable_name = target_variable_name
            mutated_payload = True

        self.db.flush()
        self.db.refresh(secret)
        new_special = _special_credential_name(secret.name, secret.target_variable_name)
        if mutated_payload and ("jwt_token" in (old_special, new_special)):
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(self.db, project_id)
        return secret

    def update_value_secret(
        self,
        project_id: int,
        secret_id: int,
        value: str | None = None,
        description: str | None = None,
        target_module_path: str | None = None,
        target_variable_name: str | None = None,
    ) -> ProjectSecret:
        """Update a value secret."""
        from services.secret_containment import (
            REDACTED_VALUE,
            TEMPLATE_REF_SECRET_TYPE,
            decode_secret_value,
            encode_secret_value,
        )

        secret = self.get_secret(project_id, secret_id)
        if not secret:
            raise ValueError("Secret not found")
        if secret.secret_type not in ("value", TEMPLATE_REF_SECRET_TYPE):
            raise ValueError("Secret is not a value secret")

        old_special = _special_credential_name(secret.name, secret.target_variable_name)
        mutated_payload = False
        has_concrete_value = value is not None and not (
            isinstance(value, str) and value.strip() == REDACTED_VALUE
        )
        effective_target = secret.target_variable_name if target_variable_name is None else target_variable_name
        retarget_special = target_variable_name is not None and _special_credential_name(secret.name, target_variable_name)
        if has_concrete_value:
            value = normalize_special_credential(_special_credential_name(secret.name, effective_target), value)
            secret.secret_type = "value"
            secret.value_encrypted = encrypt_value(encode_secret_value(value))
            secret.is_active = True
            mutated_payload = True
        elif secret.secret_type == TEMPLATE_REF_SECRET_TYPE:
            cur_mod = (secret.target_module_path or "").strip().strip("/")
            new_mod = cur_mod if target_module_path is None else target_module_path.strip().strip("/")
            cur_var = (secret.target_variable_name or secret.name or "").strip()
            new_var = (
                cur_var
                if target_variable_name is None
                else (target_variable_name.strip() or (secret.name or "").strip())
            )
            if (target_module_path is not None and new_mod != cur_mod) or (
                target_variable_name is not None and new_var != cur_var
            ):
                # Metadata-only retargeting of a template_ref row must never redirect an admin
                # cloud credential into an arbitrary variable — demote and deactivate cleanly.
                secret.secret_type = "value"
                secret.value_encrypted = ""
                secret.is_active = False
                mutated_payload = True
        elif retarget_special and secret.value_encrypted:
            # PKG-E-04: metadata-only / [REDACTED] retarget onto jwt_token / cne_pull_secret.
            current = decode_secret_value(decrypt_value(secret.value_encrypted))
            secret.value_encrypted = encrypt_value(encode_secret_value(normalize_special_credential(retarget_special, current)))
            mutated_payload = True

        if description is not None:
            secret.description = description
        if target_module_path is not None:
            secret.target_module_path = target_module_path
        if target_variable_name is not None and target_variable_name != secret.target_variable_name:
            secret.target_variable_name = target_variable_name
            mutated_payload = True

        self.db.flush()
        self.db.refresh(secret)
        new_special = _special_credential_name(secret.name, secret.target_variable_name)
        if mutated_payload and ("jwt_token" in (old_special, new_special)):
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(self.db, project_id)
        return secret

    def delete_secret(self, project_id: int, secret_id: int) -> bool:
        """Soft delete a secret."""
        secret = self.get_secret(project_id, secret_id)
        if not secret:
            return False

        was_jwt = _special_credential_name(secret.name, secret.target_variable_name) == "jwt_token"
        secret.is_active = False
        self.db.flush()
        if was_jwt:
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(self.db, project_id)
        logger.info(f"Deleted secret '{secret.name}' (ID: {secret_id}) from project {project_id}")
        return True

    def get_decrypted_file_content(self, secret: ProjectSecret) -> bytes:
        """
        Get decrypted file content.

        Args:
            secret: ProjectSecret (must be file type)

        Returns:
            Decrypted file content as bytes
        """
        if secret.secret_type != "file":
            raise ValueError("Secret is not a file secret")

        decrypted_b64 = decrypt_value(secret.file_content_encrypted)
        return base64.b64decode(decrypted_b64)

    def get_decrypted_value(self, secret: ProjectSecret) -> str:
        """
        Get decrypted value.

        Args:
            secret: ProjectSecret (must be value or template_ref type)

        Returns:
            Decrypted string value
        """
        from services.secret_containment import TEMPLATE_REF_SECRET_TYPE

        if secret.secret_type not in ("value", TEMPLATE_REF_SECRET_TYPE):
            raise ValueError("Secret is not a value secret")

        return decrypt_value(secret.value_encrypted)

    @staticmethod
    def _normalize_inline_secret_value(var_name: str, raw_value: str) -> str:
        """Canonicalize inline BNK credentials (cne_pull_secret / jwt_token) at execution time."""
        return normalize_runtime_credential(var_name, raw_value)

    def _select_secrets_for_module(
        self,
        project_id: int,
        module_path: str | None = None,
        path_in_project: str | None = None,
    ) -> list[tuple[int, ProjectSecret]]:
        """Return active secrets matching the execution scope ordered low->high specificity."""
        from services.secret_containment import module_target_specificity

        secrets = (
            self.db.query(ProjectSecret)
            .filter(ProjectSecret.project_id == project_id, ProjectSecret.is_active.is_(True))
            .order_by(ProjectSecret.id.asc())
            .all()
        )
        if not isinstance(secrets, list):
            return []
        inline_content_secret_names = {"cne_pull_secret", "jwt_token"}
        unscoped_call = module_path is None and path_in_project is None
        matched: list[tuple[int, int, ProjectSecret]] = []

        for idx, secret in enumerate(secrets):
            if not isinstance(secret, ProjectSecret):
                continue
            var_key = secret.target_variable_name or secret.name
            sec_name = secret.name or ""
            is_explicit_module_secret = sec_name.startswith("module:")
            is_global_bnk_secret = (
                not is_explicit_module_secret
                and (var_key in inline_content_secret_names or sec_name in inline_content_secret_names)
            )

            if unscoped_call:
                # Unscoped callers receive global secrets plus legacy targeted secrets,
                # with non-module-prefixed secrets preferred if a collision exists.
                spec = 1 if is_explicit_module_secret else 2
                matched.append((spec, idx, secret))
                continue

            spec = module_target_specificity(
                secret.target_module_path,
                module_path=module_path,
                path_in_project=path_in_project,
            )
            if spec == 0:
                if is_global_bnk_secret:
                    spec = 1
                else:
                    logger.debug(
                        "Skipping secret '%s' - targets %s, not %s/%s",
                        secret.name,
                        secret.target_module_path,
                        module_path,
                        path_in_project,
                    )
                    continue

            matched.append((spec, idx, secret))

        matched.sort(key=lambda item: (item[0], item[1]))
        return [(spec, sec) for spec, _, sec in matched]

    def _resolve_value_secret_for_execution(
        self,
        project_id: int,
        secret: ProjectSecret,
        *,
        module_path: str | None = None,
        path_in_project: str | None = None,
    ) -> Any:
        """Decrypt a value secret (or resolve an authenticated out-of-band credential_template ref), failing closed on error."""
        from models import CloudCredentialTemplate, Project
        from services.credential_template_service import CredentialTemplateService
        from services.secret_containment import (
            TEMPLATE_REF_SECRET_TYPE,
            SecretResolutionError,
            decode_secret_value,
            extract_credential_template_ref,
            is_authorized_template_ref_target,
        )

        var_label = secret.target_variable_name or secret.name or f"id={secret.id}"
        if not secret.value_encrypted:
            raise SecretResolutionError(
                f"Active secret '{var_label}' (id={secret.id}) in project {project_id} has empty ciphertext"
            )
        try:
            decrypted_raw = self.get_decrypted_value(secret)
        except Exception as exc:
            raise SecretResolutionError(
                f"Failed to decrypt active secret '{var_label}' (id={secret.id}) in project {project_id}"
            ) from exc

        if secret.secret_type == TEMPLATE_REF_SECRET_TYPE:
            ref_field = extract_credential_template_ref(
                decrypted_raw,
                secret_type=secret.secret_type,
                project_id=project_id,
                secret_name=secret.name,
                target_variable_name=secret.target_variable_name,
                target_module_path=secret.target_module_path,
                require_authenticated=True,
            )
            if ref_field is None or not is_authorized_template_ref_target(
                self.db,
                project_id,
                secret,
                ref_field,
                module_path=module_path,
                path_in_project=path_in_project,
            ):
                raise SecretResolutionError(
                    f"Unauthorized or malformed credential_template reference for secret '{var_label}' in project {project_id}"
                )
            project = self.db.query(Project).filter(Project.id == project_id).first()
            tpl = getattr(project, "credential_template", None) if project is not None else None
            if tpl is None and project is not None and project.credential_template_id:
                tpl = (
                    self.db.query(CloudCredentialTemplate)
                    .filter(CloudCredentialTemplate.id == project.credential_template_id)
                    .first()
                )
            if tpl is None:
                raise SecretResolutionError(
                    f"Active inherited secret '{var_label}' in project {project_id} has no bound credential_template"
                )
            try:
                val, _is_sec = CredentialTemplateService.resolve_source_field(tpl, ref_field)
            except Exception as exc:
                raise SecretResolutionError(
                    f"Failed to decrypt credential_template field '{ref_field}' for project {project_id}"
                ) from exc
            if val in (None, ""):
                raise SecretResolutionError(
                    f"Bound credential_template field '{ref_field}' is empty for secret '{var_label}' in project {project_id}"
                )
            return val

        return decode_secret_value(decrypted_raw)

    def _resolve_file_secret_for_execution(self, project_id: int, secret: ProjectSecret) -> bytes:
        """Decrypt a file secret, failing closed with safe metadata on error."""
        from services.secret_containment import SecretResolutionError

        var_label = secret.target_variable_name or secret.name or f"id={secret.id}"
        try:
            return self.get_decrypted_file_content(secret)
        except Exception as exc:
            raise SecretResolutionError(
                f"Failed to decrypt active file secret '{var_label}' (id={secret.id}) in project {project_id}"
            ) from exc

    def get_secrets_for_execution(
        self,
        project_id: int,
        module_path: str | None = None,
        path_in_project: str | None = None,
    ) -> dict[str, Any]:
        """Resolve decrypted value secrets (including module-scoped & nested) in memory."""
        from services.secret_containment import (
            TEMPLATE_REF_SECRET_TYPE,
            is_nested_secret_record,
            set_nested_path,
        )

        matched = self._select_secrets_for_module(
            project_id,
            module_path=module_path,
            path_in_project=path_in_project,
        )
        value_secrets: dict[str, Any] = {}
        explicit_value_keys: set[str] = set()
        inline_content_secret_names = {"cne_pull_secret", "jwt_token"}

        for _spec, secret in matched:
            var_key = secret.target_variable_name or secret.name
            if not var_key:
                continue

            if secret.secret_type == "file":
                if var_key in inline_content_secret_names or secret.name in inline_content_secret_names:
                    target_key = var_key if var_key in inline_content_secret_names else secret.name
                    if target_key not in explicit_value_keys:
                        content = self._resolve_file_secret_for_execution(project_id, secret)
                        decoded_text = content.decode("utf-8", errors="replace")
                        value_secrets[target_key] = self._normalize_inline_secret_value(target_key, decoded_text)
            elif secret.secret_type in ("value", TEMPLATE_REF_SECRET_TYPE):
                raw_val = self._resolve_value_secret_for_execution(
                    project_id,
                    secret,
                    module_path=module_path,
                    path_in_project=path_in_project,
                )
                normalized = (
                    self._normalize_inline_secret_value(var_key, raw_val)
                    if isinstance(raw_val, str)
                    else raw_val
                )
                if is_nested_secret_record(secret) and "." in var_key:
                    set_nested_path(value_secrets, var_key, normalized)
                else:
                    value_secrets[var_key] = normalized
                explicit_value_keys.add(var_key)

        return value_secrets

    def prepare_secrets_for_execution(
        self,
        project_id: int,
        work_dir: str,
        module_path: str | None = None,
        path_in_project: str | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """
        Prepare secrets for module execution.

        1. Writes file secrets to work_dir/secrets/
        2. Returns dict of value secrets for variable injection (global < module_path < path_in_project)
        3. Returns list of file paths for file secrets
        """
        from services.secret_containment import (
            TEMPLATE_REF_SECRET_TYPE,
            is_nested_secret_record,
            set_nested_path,
        )

        matched = self._select_secrets_for_module(
            project_id,
            module_path=module_path,
            path_in_project=path_in_project,
        )

        value_secrets: dict[str, Any] = {}
        explicit_value_keys: set[str] = set()
        file_paths: list[str] = []
        inline_content_secret_names = {"cne_pull_secret", "jwt_token"}

        # Create secrets directory in workspace
        secrets_dir = os.path.join(work_dir, "secrets")
        os.makedirs(secrets_dir, exist_ok=True)

        for _spec, secret in matched:
            var_key = secret.target_variable_name or secret.name

            if secret.secret_type == "file":
                safe_fname = os.path.basename(secret.filename or secret.name or f"secret_{secret.id}")
                file_path = os.path.join(secrets_dir, safe_fname)
                content = self._resolve_file_secret_for_execution(project_id, secret)
                with open(file_path, "wb") as f:
                    f.write(content)
                os.chmod(file_path, 0o600)

                file_paths.append(file_path)

                if var_key in inline_content_secret_names or secret.name in inline_content_secret_names:
                    target_key = var_key if var_key in inline_content_secret_names else secret.name
                    if target_key not in explicit_value_keys:
                        decoded_text = content.decode("utf-8", errors="replace")
                        value_secrets[target_key] = self._normalize_inline_secret_value(target_key, decoded_text)
                elif secret.target_variable_name:
                    value_secrets[secret.target_variable_name] = file_path

                logger.debug("Wrote file secret '%s' to %s", secret.name, file_path)

            elif secret.secret_type in ("value", TEMPLATE_REF_SECRET_TYPE) and var_key:
                raw_val = self._resolve_value_secret_for_execution(
                    project_id,
                    secret,
                    module_path=module_path,
                    path_in_project=path_in_project,
                )
                normalized = (
                    self._normalize_inline_secret_value(var_key, raw_val)
                    if isinstance(raw_val, str)
                    else raw_val
                )
                if is_nested_secret_record(secret) and "." in var_key:
                    set_nested_path(value_secrets, var_key, normalized)
                else:
                    value_secrets[var_key] = normalized
                explicit_value_keys.add(var_key)

            # Update last_used_at
            secret.last_used_at = datetime.now(UTC)

        logger.info(
            "Prepared %d file secrets and %d value secrets for module %s",
            len(file_paths),
            len(value_secrets),
            module_path or path_in_project,
        )
        return value_secrets, file_paths

    def get_required_secrets_for_module(
        self,
        module_path: str,
        inputs_metadata: dict,
        pack_manifest: dict | None = None,
    ) -> list[dict]:
        """
        Analyze module inputs to determine required secrets.

        Args:
            module_path: Module path (e.g., "bnk/far-setup")
            inputs_metadata: Module's inputs_metadata from ModuleLibrary
            pack_manifest: Module's pack_manifest (container artifacts declare
                required secrets via the merged `secret_files` block — #442)

        Returns:
            List of required secret definitions
        """
        required_secrets = []
        seen_names: set[str] = set()

        # Container artifacts declare their requirement as secret_files: the
        # engine materializes each named project secret into the run workspace,
        # so the secret is required whether or not it is also an input.
        for entry in (pack_manifest or {}).get("secret_files") or []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("secret_name")
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            required_secrets.append(
                {
                    "name": name,
                    "type": "file",
                    "description": entry.get("description")
                    or f"Materialized into the module workspace at {entry.get('path')}",
                    "module_path": module_path,
                    "variable_name": name,
                    "required": True,
                }
            )

        all_inputs = inputs_metadata.get("required", []) + inputs_metadata.get("optional", [])

        cloud_credential_names: set[str] = set(CLOUD_CREDENTIAL_TEMPLATE_VARS)
        credentials_block = (pack_manifest or {}).get("credentials")
        if isinstance(credentials_block, dict):
            for group_name in ("required", "optional"):
                for entry in credentials_block.get(group_name) or []:
                    if isinstance(entry, dict) and entry.get("type") == "cloud":
                        cred_name = entry.get("name")
                        if isinstance(cred_name, str) and cred_name.strip():
                            cloud_credential_names.add(cred_name.strip())

        for inp in all_inputs:
            validation = inp.get("validation", {})
            validation_type = validation.get("type", "")
            inp_source = inp.get("source")
            inp_name = inp.get("name")
            if inp_name in seen_names:
                # Already required via secret_files — don't report it twice.
                continue

            # Skip inputs whose value forge resolves automatically or from the
            # bound cloud credential template — they must not be reported as
            # required user-provided project secrets.
            if inp_source in CONTEXT_RESOLVED_SECRET_SOURCES or inp_name in cloud_credential_names:
                continue

            # Check if this is a file or secret input
            if validation_type == "file_path":
                required_secrets.append(
                    {
                        "name": inp.get("name"),
                        "type": "file",
                        "description": inp.get("description"),
                        "module_path": module_path,
                        "variable_name": inp.get("name"),
                        "required": inp in inputs_metadata.get("required", []),
                    }
                )
            elif validation_type == "secret" or inp.get("sensitive"):
                required_secrets.append(
                    {
                        "name": inp.get("name"),
                        "type": "value",
                        "description": inp.get("description"),
                        "module_path": module_path,
                        "variable_name": inp.get("name"),
                        "required": inp in inputs_metadata.get("required", []),
                    }
                )

        return required_secrets
