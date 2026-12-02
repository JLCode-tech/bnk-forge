"""
Credential Template Service — DB and business logic for cloud credential templates.

Extracted from routes/credential_templates.py to separate HTTP handling from domain logic.

Covers:
- Credential template CRUD (list, get, create, update, delete)
- Credential testing (AWS STS, SSH)
- AWS SSO device flow (initiate, poll, refresh, status)
- Audit logging for SSO operations
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
from sqlalchemy.orm import Session

from core.encryption import decrypt_value, encrypt_value
from core.errors import AppError, BadRequestError, InternalError, NotFoundError
from models import CloudCredentialTemplate
from services.aws_auth_service import AWSAuthService
from services.azure_auth_service import AzureAuthService, clear_azure_sso_session
from services.credential_refresh_service import resolve_azure_refresh_failure
from services.defaults_service import get_default

logger = logging.getLogger(__name__)

# Canonical set of providers a credential template may declare.
#
# This is the single source of truth for provider validation.  It must stay in
# lock-step with every consumer that branches on ``template.provider`` to inject
# or resolve credentials, otherwise a template can be created that looks healthy
# in the API yet contributes no credentials at deploy time (see issue #191):
#   - ``aws``   -> AWS_* env + TF_VAR_* mirror   (credentials_service, terraform-env injection)
#   - ``ibm``   -> IC_API_KEY / IBMCLOUD_API_KEY  (credentials_service, terraform-env injection)
#   - ``gcp``   -> GKE kubeconfig token            (credentials_service.get_gcp_service_account_info; post-provision cluster access, not terraform env)
#   - ``azure`` -> AKS kubeconfig token            (execution.engine_router; post-provision cluster access, not terraform env)
#   - ``ssh``   -> SSH tunnel / on-prem            (credential test + tunnel manager)
# These are exactly the four cloud providers the UI offers plus the legacy
# ``ssh`` on-prem provider.  Adding a new provider here without wiring its
# consumer (or vice-versa) is the bug this constant exists to prevent.  NOTE:
# ``aws``/``ibm`` inject credentials into the terraform provisioning env, so
# #191's "looks healthy, injects nothing" class is fully closed for them;
# ``azure``/``gcp`` are consumed only for post-provision cluster access, so a
# mis-set provider is still rejected here but the underlying #191 class for the
# terraform-env path only ever applied to aws/ibm.
SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"aws", "gcp", "azure", "ibm", "ssh"})


def validate_provider(provider: Any) -> str:
    """Return ``provider`` if it is a supported credential-template provider.

    Raises ``BadRequestError`` with a clear, enumerated message otherwise so a
    misspelled or unknown value (e.g. ``"ibmcloud"``) is rejected at the point
    of the mistake instead of silently injecting nothing later.
    """
    if provider not in SUPPORTED_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_PROVIDERS))
        raise BadRequestError(f"Unsupported credential-template provider '{provider}'. Must be one of: {supported}.")
    return provider


_SSO_DEFAULT_ERROR = (
    "An Entra ID SSO template cannot be the Azure default: projects provision through the "
    "default template, which requires a service principal."
)


class _AwsTestError(Exception):
    """Carrier object mimicking botocore ClientError shape for cloud observation.

    Used when the credential test fails for a non-boto3 reason (missing
    config, decryption failure, etc.) — wraps the message in the same
    ``{"Error": {"Code", "Message"}}`` shape ``services.cloud_observation``
    expects from real ClientError instances.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


def _test_aws_template_via_boto3(template: Any) -> dict[str, Any]:
    """Validate an AWS template using boto3 (no aws-CLI dependency).

    Calls ``sts:GetCallerIdentity`` with the template's stored credentials.
    Returns the same dict shape the legacy subprocess path returned, so
    callers (UI + observation hook) don't have to change.

    Lazy boto3 import — keeps non-AWS callers from paying the boto3 import
    cost on test_template().
    """
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError, ConnectTimeoutError, ReadTimeoutError

    from core.aws_config import adaptive_retry_config

    if template.aws_auth_method == "access_keys":
        if not template.aws_access_key_id:
            return {
                "success": False,
                "error": "No access key ID configured",
                "message": "Please configure AWS credentials in this template",
            }
        access_key = template.aws_access_key_id
        secret_key = (
            decrypt_value(template.aws_secret_access_key_encrypted)
            if template.aws_secret_access_key_encrypted
            else None
        )
        session_token = (
            decrypt_value(template.aws_session_token_encrypted) if template.aws_session_token_encrypted else None
        )
        session = boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=template.region or None,
        )
    elif template.aws_auth_method == "profile":
        if not template.aws_profile:
            return {
                "success": False,
                "error": "No AWS profile configured",
                "message": "Please configure AWS profile name in this template",
            }
        from services.credentials_service import attach_aws_cli_credential_cache

        session = boto3.Session(profile_name=template.aws_profile, region_name=template.region or None)
        attach_aws_cli_credential_cache(session)
    elif template.aws_auth_method == "sso" and template.aws_access_key_id:
        access_key = template.aws_access_key_id
        secret_key = (
            decrypt_value(template.aws_secret_access_key_encrypted)
            if template.aws_secret_access_key_encrypted
            else None
        )
        session_token = (
            decrypt_value(template.aws_session_token_encrypted) if template.aws_session_token_encrypted else None
        )
        session = boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=template.region or None,
        )
    else:
        # SSO / other — fall back to default session, which will pick up
        # whatever creds the SSO flow already populated into the environment.
        session = boto3.Session(region_name=template.region or None)

    try:
        sts = session.client("sts", config=adaptive_retry_config())
        identity = sts.get_caller_identity()
        return {
            "success": True,
            "message": "Credentials are valid and working",
            "account_id": identity.get("Account"),
            "user_id": identity.get("UserId"),
            "arn": identity.get("Arn"),
        }
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "ClientError")
        msg = e.response.get("Error", {}).get("Message", str(e))
        friendly = {
            "ExpiredToken": (
                "Credentials have expired",
                "Your AWS session token has expired. Please refresh your credentials.",
            ),
            "InvalidClientTokenId": ("Invalid credentials", "The AWS access key ID you provided does not exist."),
            "SignatureDoesNotMatch": ("Invalid secret key", "The AWS secret access key you provided is incorrect."),
        }.get(code, (code, msg))
        return {"success": False, "error": friendly[0], "message": friendly[1], "details": msg}
    except (ConnectTimeoutError, ReadTimeoutError) as e:
        return {
            "success": False,
            "error": "AWS request timed out",
            "message": "AWS API request timed out. Check network connectivity.",
            "details": str(e),
        }
    except BotoCoreError as e:
        return {"success": False, "error": "AWS request failed", "message": str(e), "details": str(e)}
    except Exception as e:
        return {"success": False, "error": str(e), "message": f"Failed to test credentials: {str(e)}"}


def _test_azure_template(template: Any, db: Session | None = None) -> dict[str, Any]:
    """Validate an Azure template using AzureAuthService."""
    auth_service = AzureAuthService()

    # Check if SSO authentication was used or present
    if template.azure_auth_method == "sso" or (
        template.azure_sso_access_token_encrypted and not template.azure_client_secret_encrypted
    ):
        if not template.azure_sso_access_token_encrypted:
            return {
                "success": False,
                "error": "Azure SSO not authenticated",
                "message": "Please click 'Authenticate SSO' to log in to Azure with your account.",
            }
        access_token = decrypt_value(template.azure_sso_access_token_encrypted)
        # Check if expired and can refresh
        now = datetime.now(UTC)
        token_expiry = template.azure_sso_token_expiry
        if token_expiry and token_expiry.tzinfo is None:
            # Normalize naive expiries (SQLite/dev round-trip) to UTC before
            # comparing — avoids TypeError on offset-naive vs offset-aware.
            token_expiry = token_expiry.replace(tzinfo=UTC)
        if token_expiry and now > token_expiry:
            if template.azure_sso_refresh_token_encrypted:
                refresh_token = decrypt_value(template.azure_sso_refresh_token_encrypted)
                try:
                    refreshed = auth_service.refresh_credentials(
                        refresh_token=refresh_token,
                        tenant_id=template.azure_tenant_id or "common",
                        client_id=template.azure_client_id,
                    )
                    access_token = refreshed["access_token"]
                    template.azure_sso_access_token_encrypted = encrypt_value(access_token)
                    if refreshed.get("refresh_token"):
                        template.azure_sso_refresh_token_encrypted = encrypt_value(refreshed["refresh_token"])
                    template.azure_sso_token_expiry = datetime.now(UTC) + timedelta(
                        seconds=refreshed.get("expires_in", 3600)
                    )
                    if db:
                        try:
                            db.commit()
                        except Exception as e:
                            logger.warning(f"Failed to persist refreshed Azure SSO tokens: {e}")
                except Exception as e:
                    return {
                        "success": False,
                        "error": "Token expired",
                        "message": f"Azure SSO token has expired and refresh failed: {e}. Please re-authenticate.",
                    }
            else:
                return {
                    "success": False,
                    "error": "Token expired",
                    "message": "Azure SSO token has expired. Please re-authenticate.",
                }

        if template.azure_subscription_id:
            try:
                sub_info = auth_service.validate_subscription_access(access_token, template.azure_subscription_id)
                return {
                    "success": True,
                    "message": f"Azure SSO credentials are valid and have access to subscription '{sub_info.get('display_name', template.azure_subscription_id)}'",
                    "subscription_id": template.azure_subscription_id,
                    "display_name": sub_info.get("display_name"),
                }
            except Exception as e:
                return {
                    "success": False,
                    "error": "Subscription access failed",
                    "message": f"Failed to access subscription {template.azure_subscription_id}: {str(e)}",
                }
        else:
            try:
                subs = auth_service.list_subscriptions(access_token)
                return {
                    "success": True,
                    "message": f"Azure SSO credentials are valid (found {len(subs)} accessible subscription(s))",
                    "subscriptions_count": len(subs),
                }
            except Exception as e:
                return {
                    "success": False,
                    "error": "Azure API request failed",
                    "message": str(e),
                }

    # Service Principal flow
    if not template.azure_tenant_id or not template.azure_client_id:
        return {
            "success": False,
            "error": "Incomplete configuration",
            "message": "Please configure Azure Tenant ID and Client ID in this template",
        }
    if not template.azure_client_secret_encrypted:
        return {
            "success": False,
            "error": "Missing client secret",
            "message": "Please configure Azure Client Secret in this template",
        }

    client_secret = decrypt_value(template.azure_client_secret_encrypted)
    if not client_secret:
        return {
            "success": False,
            "error": "Decryption error",
            "message": "Failed to decrypt Azure client secret",
        }

    try:
        token_resp = auth_service.acquire_service_principal_token(
            tenant_id=template.azure_tenant_id,
            client_id=template.azure_client_id,
            client_secret=client_secret,
        )
        access_token = token_resp["access_token"]

        if template.azure_subscription_id:
            sub_info = auth_service.validate_subscription_access(access_token, template.azure_subscription_id)
            return {
                "success": True,
                "message": f"Service Principal credentials are valid for subscription '{sub_info.get('display_name', template.azure_subscription_id)}'",
                "subscription_id": template.azure_subscription_id,
                "tenant_id": template.azure_tenant_id,
                "display_name": sub_info.get("display_name"),
            }
        else:
            subs = auth_service.list_subscriptions(access_token)
            return {
                "success": True,
                "message": f"Service Principal credentials are valid (found {len(subs)} accessible subscription(s))",
                "tenant_id": template.azure_tenant_id,
                "subscriptions_count": len(subs),
            }
    except Exception as e:
        return {
            "success": False,
            "error": "Azure authentication failed",
            "message": str(e),
        }


def _test_gcp_template(template: Any) -> dict[str, Any]:
    """Validate a GCP credential template by minting an OAuth2 token."""
    if not template.gcp_credentials_encrypted:
        return {
            "success": False,
            "error": "No GCP credentials configured",
            "message": "Please configure a GCP service account JSON key in this template",
        }
    sa_json = decrypt_value(template.gcp_credentials_encrypted)
    if not sa_json:
        raise InternalError("Failed to decrypt GCP credentials")
    try:
        import json

        sa_info = json.loads(sa_json)
    except Exception as e:
        return {
            "success": False,
            "error": "Invalid GCP credentials JSON",
            "message": f"GCP service account credentials are not valid JSON: {e}",
        }
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_info(
            sa_info,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        session = requests.Session()
        credentials.refresh(Request(session=session))
        if credentials.token:
            client_email = sa_info.get("client_email")
            project_id = sa_info.get("project_id") or template.gcp_project_id
            return {
                "success": True,
                "message": f"GCP service account '{client_email}' is valid and working",
                "account_id": client_email,
                "details": f"Project: {project_id}",
            }
        return {
            "success": False,
            "error": "Failed to obtain GCP token",
            "message": "Service account credentials could not generate an access token",
        }
    except Exception as e:
        return {
            "success": False,
            "error": "GCP credential test failed",
            "message": f"Failed to test GCP credentials: {str(e)}",
        }


def _parse_iso_utc(value: str) -> datetime:
    """Parse an ISO timestamp and normalize naive values to UTC."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class CredentialTemplateService:
    """Service layer for cloud credential template operations."""

    def __init__(self, db: Session):
        self.db = db

    # ================================================================
    # Lookups / Helpers
    # ================================================================

    def _get_template(self, template_id: int) -> CloudCredentialTemplate:
        template = self.db.query(CloudCredentialTemplate).filter(CloudCredentialTemplate.id == template_id).first()
        if not template:
            raise NotFoundError("template", template_id)
        return template

    def get_template_or_404(self, template_id: int) -> CloudCredentialTemplate:
        """Fetch a CloudCredentialTemplate by ID or raise NotFoundError (404)."""
        template = self.db.query(CloudCredentialTemplate).filter(CloudCredentialTemplate.id == template_id).first()
        if not template:
            raise NotFoundError("credential_template", template_id)
        return template

    @staticmethod
    def resolve_source_field(template: CloudCredentialTemplate, source_field: str) -> tuple[Any, bool]:
        """Resolve a blueprint/module ``credential_template`` input ``source_field``.

        Returns ``(value, is_secret)`` where ``is_secret=True`` signals the caller
        must route the value into encrypted ``ProjectSecret`` storage and never
        persist it in plaintext JSON columns.
        """
        from core.encryption import decrypt_value_or_none

        provider = (template.provider or "").strip().lower()
        field = (source_field or "").strip()

        if provider == "ibm":
            if field == "ibmcloud_resource_group":
                return template.ibmcloud_resource_group, False
            if field in ("region", "ibmcloud_cluster_region", "ibmcloud_region"):
                return template.region, False
            if field == "ibmcloud_api_key" and template.ibmcloud_api_key_encrypted:
                return decrypt_value_or_none(template.ibmcloud_api_key_encrypted), True

        elif provider == "aws":
            if field in ("region", "aws_region"):
                return template.region, False
            if field == "aws_profile":
                return template.aws_profile, False
            if field == "aws_access_key_id":
                return template.aws_access_key_id, False
            if field == "aws_secret_access_key" and template.aws_secret_access_key_encrypted:
                return decrypt_value_or_none(template.aws_secret_access_key_encrypted), True
            if field == "aws_session_token" and template.aws_session_token_encrypted:
                return decrypt_value_or_none(template.aws_session_token_encrypted), True

        elif provider == "azure":
            if field == "azure_subscription_id":
                return template.azure_subscription_id, False
            if field == "azure_tenant_id":
                return template.azure_tenant_id, False
            if field == "azure_client_id":
                return template.azure_client_id, False
            if field == "azure_client_secret" and template.azure_client_secret_encrypted:
                return decrypt_value_or_none(template.azure_client_secret_encrypted), True

        elif provider == "gcp":
            if field == "gcp_project_id":
                return template.gcp_project_id, False
            if field in ("gcp_credentials", "gcp_service_account_json") and template.gcp_credentials_encrypted:
                return decrypt_value_or_none(template.gcp_credentials_encrypted), True

        return None, False

    def _create_audit_log(
        self, action: str, template: CloudCredentialTemplate, status: str, details: dict = None, request=None
    ):
        """Helper to create audit log for SSO actions."""
        try:
            from services.audit_service import log_from_request

            log_from_request(
                self.db,
                action=action,
                resource_type="credential_template",
                request=request,
                resource_id=str(template.id),
                resource_name=template.name,
                status=status,
                details=details,
            )
        except Exception as e:
            logger.error(f"Failed to create audit log: {e}")
            pass

    @staticmethod
    def serialize_template(template: CloudCredentialTemplate) -> dict:
        """Build a response dict for a credential template."""
        return {
            "id": template.id,
            "name": template.name,
            "description": template.description,
            "provider": template.provider,
            "aws_auth_method": template.aws_auth_method,
            "aws_profile": template.aws_profile,
            "region": template.region,
            "aws_access_key_id": template.aws_access_key_id,
            "has_aws_secret_access_key": bool(template.aws_secret_access_key_encrypted),
            "has_aws_session_token": bool(template.aws_session_token_encrypted),
            "aws_sso_enabled": template.aws_sso_enabled or False,
            "aws_sso_start_url": template.aws_sso_start_url,
            "aws_sso_region": template.aws_sso_region,
            "aws_sso_account_id": template.aws_sso_account_id,
            "aws_sso_role_name": template.aws_sso_role_name,
            "aws_sso_authenticated_at": template.aws_sso_authenticated_at,
            "aws_sso_token_expiry": template.aws_sso_token_expiry,
            "aws_credentials_expiry": template.aws_credentials_expiry,
            "gcp_project_id": template.gcp_project_id,
            "has_gcp_credentials": bool(template.gcp_credentials_encrypted),
            "azure_auth_method": template.azure_auth_method,
            "azure_subscription_id": template.azure_subscription_id,
            "azure_tenant_id": template.azure_tenant_id,
            "azure_client_id": template.azure_client_id,
            "has_azure_client_secret": bool(template.azure_client_secret_encrypted),
            "has_azure_credentials": bool(template.azure_credentials_encrypted),
            "azure_sso_authenticated_at": template.azure_sso_authenticated_at,
            "azure_sso_token_expiry": template.azure_sso_token_expiry,
            "has_ibmcloud_api_key": bool(template.ibmcloud_api_key_encrypted),
            "ibmcloud_resource_group": template.ibmcloud_resource_group,
            "ibm_cos_instance_name": template.ibm_cos_instance_name,
            "has_tfc_api_token": bool(template.tfc_api_token_encrypted),
            "tfc_hostname": template.tfc_hostname,
            "ssh_host": template.ssh_host,
            "ssh_port": template.ssh_port,
            "ssh_username": template.ssh_username,
            "ssh_auth_type": template.ssh_auth_type,
            "has_ssh_password": bool(template.ssh_password_encrypted),
            "has_ssh_key": bool(template.ssh_key_encrypted),
            "is_default": template.is_default or False,
            "created_at": template.created_at,
            "updated_at": template.updated_at,
            "projects_count": len(template.projects) if template.projects else 0,
            # Passive cloud-API observation (RFC connectivity Phase 2).
            "last_successful_call_at": template.last_successful_call_at,
            "last_error_at": template.last_error_at,
            "last_error_code": template.last_error_code,
            "last_error_message": template.last_error_message,
        }

    # ================================================================
    # CRUD
    # ================================================================

    def list_templates(self, provider: str | None = None) -> list[dict]:
        """List all credential templates, optionally filtered by provider."""
        query = self.db.query(CloudCredentialTemplate)
        if provider:
            query = query.filter(CloudCredentialTemplate.provider == provider)
        templates = query.order_by(CloudCredentialTemplate.is_default.desc(), CloudCredentialTemplate.name).all()
        return [self.serialize_template(t) for t in templates]

    def get_template(self, template_id: int) -> dict:
        """Get a specific credential template by ID."""
        return self.serialize_template(self._get_template(template_id))

    def create_template(self, template_data) -> dict:
        """Create a new credential template."""
        # Reject unknown/misspelled providers before persisting: a template whose
        # provider matches no injection path is created "successfully" yet
        # contributes no credentials at deploy time (issue #191).
        validate_provider(template_data.provider)

        # Duplicate name check
        existing = (
            self.db.query(CloudCredentialTemplate).filter(CloudCredentialTemplate.name == template_data.name).first()
        )
        if existing:
            raise BadRequestError(f"Credential template '{template_data.name}' already exists")

        if (
            template_data.provider == "azure"
            and getattr(template_data, "azure_auth_method", None) == "sso"
            and template_data.is_default
        ):
            raise BadRequestError(_SSO_DEFAULT_ERROR)

        # Default management
        if template_data.is_default:
            self.db.query(CloudCredentialTemplate).filter(
                CloudCredentialTemplate.provider == template_data.provider, CloudCredentialTemplate.is_default
            ).update({"is_default": False})

        region = template_data.region
        if template_data.provider == "aws":
            region = region or get_default(self.db, "cloud.aws.default_region")

        template = CloudCredentialTemplate(
            name=template_data.name,
            description=template_data.description,
            provider=template_data.provider,
            aws_auth_method=template_data.aws_auth_method,
            aws_profile=template_data.aws_profile,
            region=region,
            aws_access_key_id=template_data.aws_access_key_id,
            aws_sso_enabled=template_data.aws_sso_enabled,
            aws_sso_start_url=template_data.aws_sso_start_url,
            aws_sso_region=template_data.aws_sso_region,
            aws_sso_account_id=template_data.aws_sso_account_id,
            aws_sso_role_name=template_data.aws_sso_role_name,
            gcp_project_id=template_data.gcp_project_id,
            azure_auth_method=getattr(template_data, "azure_auth_method", None),
            azure_subscription_id=template_data.azure_subscription_id,
            azure_tenant_id=template_data.azure_tenant_id,
            azure_client_id=getattr(template_data, "azure_client_id", None),
            ibmcloud_resource_group=getattr(template_data, "ibmcloud_resource_group", None) or "default",
            ibm_cos_instance_name=getattr(template_data, "ibm_cos_instance_name", None),
            tfc_hostname=getattr(template_data, "tfc_hostname", None)
            or ("app.terraform.io" if getattr(template_data, "tfc_api_token", None) else None),
            ssh_host=template_data.ssh_host,
            ssh_port=template_data.ssh_port or 22,
            ssh_username=template_data.ssh_username,
            ssh_auth_type=template_data.ssh_auth_type,
            is_default=template_data.is_default,
        )

        # Encrypt sensitive fields
        if template_data.aws_secret_access_key:
            template.aws_secret_access_key_encrypted = encrypt_value(template_data.aws_secret_access_key)
        if template_data.aws_session_token:
            template.aws_session_token_encrypted = encrypt_value(template_data.aws_session_token)
        if template_data.gcp_credentials:
            template.gcp_credentials_encrypted = encrypt_value(template_data.gcp_credentials)
        if getattr(template_data, "azure_client_secret", None) and template.azure_auth_method != "sso":
            template.azure_client_secret_encrypted = encrypt_value(template_data.azure_client_secret)
        if template_data.azure_credentials and template.azure_auth_method != "sso":
            template.azure_credentials_encrypted = encrypt_value(template_data.azure_credentials)
        if template_data.ibmcloud_api_key:
            template.ibmcloud_api_key_encrypted = encrypt_value(template_data.ibmcloud_api_key)
        if getattr(template_data, "tfc_api_token", None):
            template.tfc_api_token_encrypted = encrypt_value(template_data.tfc_api_token)
        if template_data.ssh_password:
            template.ssh_password_encrypted = encrypt_value(template_data.ssh_password)
        if template_data.ssh_private_key:
            template.ssh_key_encrypted = encrypt_value(template_data.ssh_private_key)
        if template_data.ssh_key_passphrase:
            template.ssh_key_passphrase_encrypted = encrypt_value(template_data.ssh_key_passphrase)

        self.db.add(template)
        self.db.flush()
        self.db.refresh(template)
        return self.serialize_template(template)

    def update_template(self, template_id: int, template_data) -> dict:
        """Update a credential template."""
        template = self._get_template(template_id)

        if template_data.name and template_data.name != template.name:
            existing = (
                self.db.query(CloudCredentialTemplate)
                .filter(CloudCredentialTemplate.name == template_data.name)
                .first()
            )
            if existing:
                raise BadRequestError(f"Credential template '{template_data.name}' already exists")

        if template_data.is_default and not template.is_default:
            self.db.query(CloudCredentialTemplate).filter(
                CloudCredentialTemplate.provider == template.provider, CloudCredentialTemplate.is_default
            ).update({"is_default": False})

        old_azure = (template.azure_auth_method, template.azure_tenant_id, template.azure_client_id)
        update_data = template_data.model_dump(exclude_unset=True)

        # If the caller is changing the provider, hold it to the same canonical
        # set as create so an update can't move a template onto a value that
        # injects nothing (issue #191).  An explicit ``null`` (or an absent
        # field) leaves the stored provider unchanged: drop it here so the
        # generic assignment loop below can't write None into the
        # ``nullable=False`` column and 500 on flush.
        if update_data.get("provider") is not None:
            validate_provider(update_data["provider"])
        else:
            update_data.pop("provider", None)

        # Handle encrypted fields
        encrypted_map = {
            "aws_secret_access_key": "aws_secret_access_key_encrypted",
            "aws_session_token": "aws_session_token_encrypted",
            "gcp_credentials": "gcp_credentials_encrypted",
            "azure_client_secret": "azure_client_secret_encrypted",
            "azure_credentials": "azure_credentials_encrypted",
            "ibmcloud_api_key": "ibmcloud_api_key_encrypted",
            "tfc_api_token": "tfc_api_token_encrypted",
            "ssh_password": "ssh_password_encrypted",
            "ssh_private_key": "ssh_key_encrypted",
            "ssh_key_passphrase": "ssh_key_passphrase_encrypted",
        }
        for plain_key, enc_attr in encrypted_map.items():
            if plain_key in update_data and update_data[plain_key]:
                setattr(template, enc_attr, encrypt_value(update_data.pop(plain_key)))
            else:
                update_data.pop(plain_key, None)

        for key, value in update_data.items():
            if hasattr(template, key):
                setattr(template, key, value)

        if template.provider == "azure":
            self._apply_azure_auth_change(template, *old_azure)

        template.updated_at = datetime.now(UTC)
        self.db.flush()
        self.db.refresh(template)
        return self.serialize_template(template)

    @staticmethod
    def _apply_azure_auth_change(
        template: CloudCredentialTemplate, old_method: str | None, old_tenant_id: str | None, old_client_id: str | None
    ) -> None:
        """Drop credentials that no longer match the template's Azure identity."""
        method_changed = template.azure_auth_method != old_method
        if template.azure_auth_method == "sso":
            if method_changed and template.projects:
                raise BadRequestError(
                    f"Cannot switch to Entra ID SSO. {len(template.projects)} project(s) use this template, "
                    "and provisioning requires a service principal."
                )
            if template.is_default:
                raise BadRequestError(_SSO_DEFAULT_ERROR)
            template.azure_client_secret_encrypted = None
            template.azure_credentials_encrypted = None
        identity_changed = (template.azure_tenant_id or None) != (old_tenant_id or None) or (
            template.azure_client_id or None
        ) != (old_client_id or None)
        if (method_changed and old_method == "sso") or identity_changed:
            clear_azure_sso_session(template)

    def delete_template(self, template_id: int) -> None:
        """Delete a credential template."""
        template = self._get_template(template_id)
        projects_using = len(template.projects) if template.projects else 0
        if projects_using > 0:
            raise BadRequestError(
                f"Cannot delete template. {projects_using} project(s) are using this credential template. "
                f"Please update those projects to use a different template first."
            )
        self.db.delete(template)

    # ================================================================
    # Credential Testing
    # ================================================================

    def test_template(self, template_id: int) -> dict[str, Any]:
        """Test if credential template credentials are valid.

        Stamps the cloud_credential_templates row with success/error
        observation columns (RFC connectivity Phase 2) so the UI can
        glance at "AWS access OK as of X" / "Azure access OK as of X"
        without re-clicking Test.
        """
        template = self._get_template(template_id)
        result = self._test_template_inner(template)
        # Observation: stamp observation for AWS and Azure templates
        if template.provider == "aws":
            from services.cloud_observation import record_aws_observation

            if result.get("success"):
                record_aws_observation(template_id, success=True)
            else:
                err = _AwsTestError(
                    code=result.get("error") or "TestFailed",
                    message=(result.get("message") or result.get("details") or "")[:1000],
                )
                record_aws_observation(template_id, success=False, error=err)
        elif template.provider == "azure":
            from services.cloud_observation import record_azure_observation

            if result.get("success"):
                record_azure_observation(template_id, success=True)
            else:
                record_azure_observation(
                    template_id,
                    success=False,
                    error_code=result.get("error") or "TestFailed",
                    error_message=result.get("message") or result.get("details") or "",
                )
        return result

    def _test_template_inner(self, template: Any) -> dict[str, Any]:
        """Execute the credential test and return the raw result dict."""

        # SSH provider
        if template.provider == "ssh":
            from services.ssh_tunnel_manager import get_tunnel_manager

            tunnel_mgr = get_tunnel_manager()
            return tunnel_mgr.test_ssh_connection(
                ssh_host=template.ssh_host,
                ssh_port=template.ssh_port or 22,
                ssh_username=template.ssh_username,
                ssh_auth_type=template.ssh_auth_type or "password",
                ssh_password_encrypted=template.ssh_password_encrypted,
                ssh_key_encrypted=template.ssh_key_encrypted,
                ssh_key_passphrase_encrypted=template.ssh_key_passphrase_encrypted,
            )

        if template.provider == "azure":
            return _test_azure_template(template, db=self.db)

        if template.provider == "ibm":
            if not template.ibmcloud_api_key_encrypted:
                return {
                    "success": False,
                    "error": "No IBM Cloud API key configured",
                    "message": "Please configure an IBM Cloud API key in this template",
                }

            api_key = decrypt_value(template.ibmcloud_api_key_encrypted)
            if not api_key:
                raise InternalError("Failed to decrypt IBM Cloud API key")

            try:
                response = requests.post(
                    "https://iam.cloud.ibm.com/identity/token",
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                    },
                    data={
                        "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                        "apikey": api_key,
                    },
                    timeout=10,
                )

                if response.ok:
                    token_data = response.json()
                    expires_in = token_data.get("expires_in")
                    iam_id = token_data.get("iam_id") or token_data.get("sub")
                    result = {
                        "success": True,
                        "message": "IBM Cloud API key is valid and working",
                    }
                    if iam_id:
                        result["iam_id"] = iam_id
                    if expires_in is not None:
                        result["expires_in"] = expires_in
                    return result

                try:
                    error_payload = response.json()
                    error_description = error_payload.get("error_description") or error_payload.get("errorMessage")
                    error_code = error_payload.get("errorCode") or error_payload.get("error")
                except ValueError:
                    error_payload = None
                    error_description = response.text.strip() or None
                    error_code = None

                if response.status_code in {400, 401}:
                    return {
                        "success": False,
                        "error": "Invalid IBM Cloud API key",
                        "message": error_description or "The IBM Cloud API key is invalid or expired.",
                        "details": error_code or error_description or response.text,
                    }

                return {
                    "success": False,
                    "error": "Credential test failed",
                    "message": error_description or f"IBM IAM request failed with status {response.status_code}",
                    "details": error_code or response.text,
                }
            except requests.Timeout:
                return {
                    "success": False,
                    "error": "Request timed out",
                    "message": "IBM Cloud IAM request timed out after 10 seconds",
                }
            except requests.RequestException as e:
                return {
                    "success": False,
                    "error": "Credential test failed",
                    "message": f"Failed to test IBM Cloud credentials: {str(e)}",
                }

        if template.provider == "gcp":
            return _test_gcp_template(template)

        if template.provider != "aws":
            raise BadRequestError(
                f"Credential testing only supported for AWS, Azure, GCP, IBM, and SSH. This template is {template.provider}"
            )

        return _test_aws_template_via_boto3(template)

    # ================================================================
    # SSO Flow (AWS & Azure)
    # ================================================================

    @staticmethod
    def _has_complete_sso_config(template: Any) -> bool:
        """Return True when the template has all fields required to run SSO device auth."""
        if template.provider == "azure":
            return template.azure_auth_method == "sso"
        return bool(
            template.aws_sso_start_url
            and template.aws_sso_region
            and template.aws_sso_account_id
            and template.aws_sso_role_name
        )

    def initiate_sso(self, template_id: int) -> dict[str, Any]:
        """Initiate SSO device code flow for AWS or Azure."""
        template = self._get_template(template_id)

        if template.provider == "azure":
            if not self._has_complete_sso_config(template):
                raise BadRequestError(
                    "Azure SSO is not enabled for this template. Set the authentication method to Entra ID SSO."
                )
            auth_service = AzureAuthService()
            result = auth_service.initiate_device_authorization(
                tenant_id=template.azure_tenant_id or "common",
                client_id=template.azure_client_id,
            )
            self._create_audit_log(
                "azure_sso_auth_initiated",
                template,
                "success",
                {
                    "tenant_id": template.azure_tenant_id or "common",
                    "client_id": result["client_id"],
                },
            )
            return {
                "success": True,
                "message": "Azure device authorization initiated",
                "data": {
                    "user_code": result["user_code"],
                    "verification_uri": result["verification_uri"],
                    "verification_uri_complete": result["verification_uri_complete"],
                    "expires_in": result["expires_in"],
                    "interval": result["interval"],
                    "device_code": result["device_code"],
                    "message": result.get("message"),
                },
            }

        if not self._has_complete_sso_config(template):
            raise BadRequestError(
                "SSO configuration incomplete. Please provide SSO start URL, region, account ID, and role name."
            )

        auth_service = AWSAuthService()
        result = auth_service.initiate_device_authorization(
            start_url=template.aws_sso_start_url, region=template.aws_sso_region
        )

        template.aws_sso_client_id = result["client_id"]
        template.aws_sso_client_secret_encrypted = encrypt_value(result["client_secret"])

        self._create_audit_log(
            "sso_auth_initiated",
            template,
            "success",
            {"sso_region": template.aws_sso_region, "account_id": template.aws_sso_account_id},
        )

        return {
            "success": True,
            "message": "SSO device authorization initiated",
            "data": {
                "user_code": result["user_code"],
                "verification_uri": result["verification_uri"],
                "verification_uri_complete": result["verification_uri_complete"],
                "expires_in": result["expires_in"],
                "interval": result["interval"],
                "device_code": result["device_code"],
            },
        }

    def poll_sso(self, template_id: int, device_code: str) -> dict[str, Any]:
        """Poll for SSO authentication completion. Returns dict or raises."""
        template = self._get_template(template_id)

        if template.provider == "azure":
            if not self._has_complete_sso_config(template):
                raise BadRequestError(
                    "Azure SSO is not enabled for this template. Set the authentication method to Entra ID SSO."
                )
            auth_service = AzureAuthService()
            try:
                token_data = auth_service.poll_for_token(
                    device_code=device_code,
                    tenant_id=template.azure_tenant_id or "common",
                    client_id=template.azure_client_id,
                )
            except Exception as e:
                error_msg = str(e)
                self._create_audit_log("azure_sso_auth_failed", template, "failed", {"error": error_msg})
                if isinstance(e, AppError):
                    raise
                raise InternalError(error_msg)

            if token_data.get("pending"):
                return {"success": False, "message": "Authorization pending", "pending": True}

            template.azure_sso_access_token_encrypted = encrypt_value(token_data["access_token"])
            if token_data.get("refresh_token"):
                template.azure_sso_refresh_token_encrypted = encrypt_value(token_data["refresh_token"])

            expires_in = token_data.get("expires_in", 3600)
            template.azure_sso_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)
            template.azure_sso_authenticated_at = datetime.now(UTC)
            template.last_successful_call_at = datetime.now(UTC)
            template.last_error_at = None
            template.last_error_code = None
            template.last_error_message = None

            resolve_azure_refresh_failure(self.db, template.id)

            self._create_audit_log(
                "azure_sso_auth_completed",
                template,
                "success",
                {
                    "tenant_id": template.azure_tenant_id,
                    "token_expiry": template.azure_sso_token_expiry.isoformat(),
                },
            )

            return {
                "success": True,
                "message": "Azure SSO authentication successful",
                "data": {
                    "authenticated_at": template.azure_sso_authenticated_at.isoformat(),
                    "token_expiry": template.azure_sso_token_expiry.isoformat(),
                    "has_credentials": True,
                },
            }

        if not template.aws_sso_client_id or not template.aws_sso_client_secret_encrypted:
            raise BadRequestError("SSO authentication not initiated. Please call authenticate-sso first.")

        # Already authenticated recently?
        if template.aws_sso_authenticated_at and template.aws_sso_access_token_encrypted:
            if template.aws_sso_authenticated_at > datetime.now(UTC) - timedelta(minutes=5):
                return {
                    "success": True,
                    "message": "SSO authentication already complete",
                    "data": {
                        "authenticated_at": template.aws_sso_authenticated_at.isoformat(),
                        "token_expiry": template.aws_sso_token_expiry.isoformat()
                        if template.aws_sso_token_expiry
                        else None,
                        "credentials_expiry": template.aws_credentials_expiry.isoformat()
                        if template.aws_credentials_expiry
                        else None,
                        "has_credentials": template.aws_access_key_id is not None,
                    },
                }

        client_secret = decrypt_value(template.aws_sso_client_secret_encrypted)
        if not client_secret:
            raise InternalError("Failed to decrypt client secret")

        auth_service = AWSAuthService()

        try:
            token_data = auth_service.poll_for_token(
                client_id=template.aws_sso_client_id,
                client_secret=client_secret,
                device_code=device_code,
                region=template.aws_sso_region,
                max_attempts=1,
            )
        except Exception as e:
            error_msg = str(e)
            self._create_audit_log("sso_auth_failed", template, "failed", {"error": error_msg})
            if "Authorization pending" in error_msg or "AuthorizationPendingException" in error_msg:
                # Signal to route layer to return 202
                return {"success": False, "message": "Authorization pending", "pending": True}
            raise InternalError(error_msg)

        # Store SSO tokens
        template.aws_sso_access_token_encrypted = encrypt_value(token_data["access_token"])
        if token_data.get("refresh_token"):
            template.aws_sso_refresh_token_encrypted = encrypt_value(token_data["refresh_token"])

        expires_in = token_data.get("expires_in", 28800)
        template.aws_sso_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)
        template.aws_sso_authenticated_at = datetime.now(UTC)

        # SSO token exchange succeeded — clear any stale failed-observation badge.
        _now = datetime.now(UTC)
        template.last_successful_call_at = _now
        template.last_error_at = None
        template.last_error_code = None
        template.last_error_message = None

        # Get account credentials immediately — fail clearly if role assumption
        # fails (e.g. typo in aws_sso_account_id / aws_sso_role_name), rather than
        # reporting green SSO login with empty STS credentials.
        if template.aws_sso_account_id and template.aws_sso_role_name:
            try:
                credentials = auth_service.get_account_credentials(
                    access_token=token_data["access_token"],
                    account_id=template.aws_sso_account_id,
                    role_name=template.aws_sso_role_name,
                    region=template.aws_sso_region or template.region,
                )
                template.aws_access_key_id = credentials["access_key_id"]
                template.aws_secret_access_key_encrypted = encrypt_value(credentials["secret_access_key"])
                template.aws_session_token_encrypted = encrypt_value(credentials["session_token"])
                template.aws_credentials_expiry = _parse_iso_utc(credentials["expiration"])
                template.aws_sso_enabled = True
                template.aws_auth_method = "sso"
            except Exception as e:
                logger.warning(f"SSO token obtained but credential exchange failed: {e}")
                err_msg = (
                    f"SSO login succeeded, but IAM role credential exchange failed for account "
                    f"{template.aws_sso_account_id} / role {template.aws_sso_role_name}: {e}"
                )
                template.last_error_at = datetime.now(UTC)
                template.last_error_code = "sso_role_exchange_failed"
                template.last_error_message = err_msg
                self._create_audit_log("sso_auth_role_failed", template, "failed", {"error": err_msg})
                return {
                    "success": False,
                    "error": err_msg,
                    "message": err_msg,
                    "data": {
                        "authenticated_at": template.aws_sso_authenticated_at.isoformat(),
                        "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
                        "has_credentials": False,
                    },
                }
        else:
            template.aws_sso_enabled = True
            template.aws_auth_method = "sso"

        self._create_audit_log(
            "sso_auth_completed",
            template,
            "success",
            {
                "account_id": template.aws_sso_account_id,
                "role_name": template.aws_sso_role_name,
                "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
                "credentials_expiry": template.aws_credentials_expiry.isoformat()
                if template.aws_credentials_expiry
                else None,
            },
        )

        return {
            "success": True,
            "message": "SSO authentication successful",
            "data": {
                "authenticated_at": template.aws_sso_authenticated_at.isoformat(),
                "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
                "credentials_expiry": template.aws_credentials_expiry.isoformat()
                if template.aws_credentials_expiry
                else None,
                "has_credentials": template.aws_access_key_id is not None,
            },
        }

    def refresh_sso(self, template_id: int) -> dict[str, Any]:
        """Refresh SSO credentials using stored refresh token."""
        template = self._get_template(template_id)

        if template.provider == "azure":
            if not template.azure_sso_refresh_token_encrypted:
                raise BadRequestError("No refresh token available. Please re-authenticate.")
            refresh_token = decrypt_value(template.azure_sso_refresh_token_encrypted)
            if not refresh_token:
                raise InternalError("Failed to decrypt Azure SSO refresh token")
            auth_service = AzureAuthService()
            try:
                token_data = auth_service.refresh_credentials(
                    refresh_token=refresh_token,
                    tenant_id=template.azure_tenant_id or "common",
                    client_id=template.azure_client_id,
                )
            except Exception as e:
                self._create_audit_log("azure_sso_refresh_failed", template, "failed", {"error": str(e)})
                if isinstance(e, AppError):
                    raise
                raise InternalError(f"Failed to refresh Azure SSO credentials: {str(e)}")

            template.azure_sso_access_token_encrypted = encrypt_value(token_data["access_token"])
            if token_data.get("refresh_token"):
                template.azure_sso_refresh_token_encrypted = encrypt_value(token_data["refresh_token"])

            expires_in = token_data.get("expires_in", 3600)
            template.azure_sso_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)
            template.last_successful_call_at = datetime.now(UTC)
            template.last_error_at = None
            template.last_error_code = None
            template.last_error_message = None

            resolve_azure_refresh_failure(self.db, template.id)

            self._create_audit_log(
                "azure_sso_refreshed",
                template,
                "success",
                {
                    "token_expiry": template.azure_sso_token_expiry.isoformat(),
                },
            )

            return {
                "success": True,
                "message": "Azure SSO credentials refreshed successfully",
                "data": {
                    "token_expiry": template.azure_sso_token_expiry.isoformat(),
                },
            }

        auth_service = AWSAuthService()
        sso_region = template.aws_sso_region or template.region
        now_utc = datetime.now(UTC)

        # Two separate SSO clocks exist: OIDC accessToken (~8h) and STS role
        # credentials (~1h). If the OIDC accessToken is still fresh, we can mint
        # fresh STS role credentials via sso:GetRoleCredentials without forcing an
        # OIDC refresh; otherwise refresh via OIDC refresh_token first.
        token_expiry = template.aws_sso_token_expiry
        if token_expiry and token_expiry.tzinfo is None:
            token_expiry = token_expiry.replace(tzinfo=UTC)

        current_access_token = (
            decrypt_value(template.aws_sso_access_token_encrypted)
            if template.aws_sso_access_token_encrypted
            else None
        )
        oidc_still_valid = bool(
            current_access_token
            and token_expiry is not None
            and (token_expiry - now_utc).total_seconds() > 300
        )

        refreshed_via_access_token = False
        if oidc_still_valid and template.aws_sso_account_id and template.aws_sso_role_name:
            try:
                credentials = auth_service.get_account_credentials(
                    access_token=current_access_token,
                    account_id=template.aws_sso_account_id,
                    role_name=template.aws_sso_role_name,
                    region=sso_region,
                )
                template.aws_access_key_id = credentials["access_key_id"]
                template.aws_secret_access_key_encrypted = encrypt_value(credentials["secret_access_key"])
                template.aws_session_token_encrypted = encrypt_value(credentials["session_token"])
                template.aws_credentials_expiry = _parse_iso_utc(credentials["expiration"])
                refreshed_via_access_token = True
            except Exception as exc:
                logger.info("Cached SSO access token rejected for template %s (%s); falling back to OIDC refresh", template.id, exc)

        if not refreshed_via_access_token:
            if not template.aws_sso_refresh_token_encrypted:
                raise BadRequestError("No refresh token available. Please re-authenticate.")

            refresh_token = decrypt_value(template.aws_sso_refresh_token_encrypted)
            client_secret = decrypt_value(template.aws_sso_client_secret_encrypted)
            if not refresh_token or not client_secret:
                raise InternalError("Failed to decrypt SSO credentials")

            try:
                token_data = auth_service.refresh_credentials(
                    refresh_token=refresh_token,
                    client_id=template.aws_sso_client_id,
                    client_secret=client_secret,
                    region=sso_region,
                )
            except AppError:
                raise
            except Exception as e:
                self._create_audit_log("sso_credentials_refresh_failed", template, "failed", {"error": str(e)})
                raise InternalError(f"Failed to refresh SSO credentials: {str(e)}")

            template.aws_sso_access_token_encrypted = encrypt_value(token_data["access_token"])
            if token_data.get("refresh_token"):
                template.aws_sso_refresh_token_encrypted = encrypt_value(token_data["refresh_token"])

            expires_in = token_data.get("expires_in", 28800)
            template.aws_sso_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in)

            if template.aws_sso_account_id and template.aws_sso_role_name:
                credentials = auth_service.get_account_credentials(
                    access_token=token_data["access_token"],
                    account_id=template.aws_sso_account_id,
                    role_name=template.aws_sso_role_name,
                    region=sso_region,
                )
                template.aws_access_key_id = credentials["access_key_id"]
                template.aws_secret_access_key_encrypted = encrypt_value(credentials["secret_access_key"])
                template.aws_session_token_encrypted = encrypt_value(credentials["session_token"])
                template.aws_credentials_expiry = _parse_iso_utc(credentials["expiration"])

        template.aws_sso_enabled = True
        template.aws_auth_method = "sso"

        # Credential refresh succeeded — clear any stale failed-observation badge.
        _now = datetime.now(UTC)
        template.last_successful_call_at = _now
        template.last_error_at = None
        template.last_error_code = None
        template.last_error_message = None

        self._create_audit_log(
            "sso_credentials_refreshed",
            template,
            "success",
            {
                "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
                "credentials_expiry": template.aws_credentials_expiry.isoformat()
                if template.aws_credentials_expiry
                else None,
            },
        )

        return {
            "success": True,
            "message": "SSO credentials refreshed successfully",
            "data": {
                "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
                "credentials_expiry": template.aws_credentials_expiry.isoformat()
                if template.aws_credentials_expiry
                else None,
            },
        }

    def get_sso_status(self, template_id: int) -> dict[str, Any]:
        """Get SSO authentication status for a credential template."""
        template = self._get_template(template_id)

        if template.provider == "azure":
            now = datetime.now(UTC)
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            is_authenticated = template.azure_sso_authenticated_at is not None
            token_expiry = template.azure_sso_token_expiry
            if token_expiry and token_expiry.tzinfo is None:
                token_expiry = token_expiry.replace(tzinfo=UTC)
            token_expired = (now > token_expiry) if token_expiry else False
            can_refresh = template.azure_sso_refresh_token_encrypted is not None
            return {
                "success": True,
                "sso_enabled": template.azure_auth_method == "sso" or is_authenticated,
                "is_authenticated": is_authenticated,
                "authenticated_at": template.azure_sso_authenticated_at.isoformat()
                if template.azure_sso_authenticated_at
                else None,
                "token_expired": token_expired,
                "token_expiry": template.azure_sso_token_expiry.isoformat()
                if template.azure_sso_token_expiry
                else None,
                "credentials_expired": token_expired,
                "credentials_expiry": template.azure_sso_token_expiry.isoformat()
                if template.azure_sso_token_expiry
                else None,
                "has_credentials": is_authenticated and not token_expired,
                "can_refresh": can_refresh,
                "needs_reauth": token_expired and not can_refresh,
            }

        if not template.aws_sso_enabled:
            return {"success": True, "sso_enabled": False, "message": "SSO is not enabled for this template"}

        now = datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        is_authenticated = template.aws_sso_authenticated_at is not None
        aws_token_expiry = template.aws_sso_token_expiry
        if aws_token_expiry and aws_token_expiry.tzinfo is None:
            aws_token_expiry = aws_token_expiry.replace(tzinfo=UTC)
        aws_cred_expiry = template.aws_credentials_expiry
        if aws_cred_expiry and aws_cred_expiry.tzinfo is None:
            aws_cred_expiry = aws_cred_expiry.replace(tzinfo=UTC)

        token_expired = (now > aws_token_expiry) if aws_token_expiry else False
        credentials_expired = (now > aws_cred_expiry) if aws_cred_expiry else False
        can_refresh = template.aws_sso_refresh_token_encrypted is not None

        return {
            "success": True,
            "sso_enabled": True,
            "is_authenticated": is_authenticated,
            "authenticated_at": template.aws_sso_authenticated_at.isoformat()
            if template.aws_sso_authenticated_at
            else None,
            "token_expired": token_expired,
            "token_expiry": template.aws_sso_token_expiry.isoformat() if template.aws_sso_token_expiry else None,
            "credentials_expired": credentials_expired,
            "credentials_expiry": template.aws_credentials_expiry.isoformat()
            if template.aws_credentials_expiry
            else None,
            "has_credentials": template.aws_access_key_id is not None,
            "can_refresh": can_refresh,
            "needs_reauth": (token_expired and not can_refresh) or (credentials_expired and token_expired),
        }
