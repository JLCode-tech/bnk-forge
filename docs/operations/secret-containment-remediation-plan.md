# Secret Containment & Plaintext Remediation Runbook

## 1. Purpose & Scope

Prior to the Package A secret-containment release, sensitive inputs supplied through blueprint creation, stack creation, project variable defaults, module overrides, templates, snapshots, or execution logs could be persisted in plaintext inside ordinary database columns or workspace/state artifacts in addition to (or instead of) encrypted `project_secrets` rows.

This operator runbook defines the **approved, conflict-safe, idempotent discovery, backfill, scrubbing, and retention procedure** for remediating pre-existing plaintext secret material across deployed BNK-Forge environments without disrupting subsequent `plan`, `apply`, `retry`, or `destroy` operations.

> **Safety Invariant**: Never execute remediation against a production database without an access-restricted backup (`0600`), a verified `ENCRYPTION_KEY` fingerprint, and a reviewed `--dry-run` audit report (including `conflicts`). All automated CI/integration tests exercise `remediate_plaintext_secrets.py` exclusively against disposable SQLite databases.

### Surfaces & Artifacts Covered

| Surface | Table / Path | Remediation Mechanism & Gate |
|---|---|---|
| Project variables & defaults | `projects.project_variables` | Automated (`remediate_plaintext_secrets.py`): conflict-checked migration into encrypted `project_secrets` (`secret_type = 'value'`) and JSON key stripping |
| Module overrides & base variables | `project_modules.variable_overrides`, `project_modules.variables` | Automated (`remediate_plaintext_secrets.py`): precedence-ordered (`variable_overrides` before `variables`) migration into scoped `project_secrets` (`module:<path>:<var>`, `module:<path>:__nested__:<a.b>`) and JSON stripping |
| Stack instance inputs & errors | `stack_instances.variables`, `stack_instances.error_message` | Automated (`remediate_plaintext_secrets.py`): conflict-checked migration into encrypted `project_secrets`, JSON stripping, and error scrubbing |
| Config snapshots | `config_snapshots.config_data` | Automated (`remediate_plaintext_secrets.py`): schema-, blueprint-, array-, and `outputs_metadata`-aware `[REDACTED]` scrubbing |
| Stack templates (referenced & unreferenced) | `stack_templates.modules`, `stack_templates.variable_templates` | Automated (`remediate_plaintext_secrets.py`): catalog-schema-aware discovery & stripping of sensitive defaults across all templates |
| Historical deployment & task logs | `deployments.stdout` / `stderr`, `deployment_logs.message`, `tasks.logs` / `error`, `project_modules.deployment_error` | Automated in-place scrubbing (`remediate_plaintext_secrets.py`) + explicit retention/purge SQL for retired credentials (§5.3) |
| Persistent OpenTofu workspaces | `/app/workspaces/<project_id>/<module_id>/terraform.tfvars.json` | Operator filesystem hygiene (§5.2): delete idle plaintext `terraform.tfvars.json` & `secrets/*` files (regenerated from `project_secrets` on next run) |
| Historical OpenTofu state & backups | `/app/state/<project_id>/<module_id>/terraform.tfstate*`, S3 state object versions | Operator state containment (§5.4): enable state encryption, re-encrypt existing state via `tofu state push` / `apply -refresh-only`, purge plaintext `.tfstate.backup` & unencrypted S3 versions, and rotate pre-containment credentials |

---

## 2. Pre-Flight Checklist & Restrictive Backup Handling

1. **Verify `ENCRYPTION_KEY` stability and record key fingerprint**:
   - Confirm `ENCRYPTION_KEY` (or persistent `/app/keys/encryption.key`) is backed up in your external secrets manager (Vault / OpenBao / Kubernetes Secret) and record its non-secret SHA-256 fingerprint before and after remediation:
     ```sh
     python3 -c "import hashlib, os; k = os.environ['ENCRYPTION_KEY'].encode(); print('key_sha256_prefix=' + hashlib.sha256(k).hexdigest()[:16])"
     ```
2. **Quiesce active Celery mutating tasks**:
   - Ensure no `init`, `plan`, `apply`, or `destroy` tasks are actively mid-flight:
     ```sql
     SELECT count(*) AS in_flight_tasks
     FROM tasks
     WHERE status IN ('queued', 'pending', 'in_progress');
     -- Gate: must equal 0
     ```
3. **Create an access-restricted, encrypted pre-remediation PostgreSQL backup**:
   - Pre-remediation backups contain the legacy plaintext rows being scrubbed and MUST be written with `umask 077` (`chmod 0600`) to an encrypted operator volume, never to world-readable `/tmp` or shared CI artifacts:
     ```sh
     (
       umask 077
       BACKUP_FILE="/var/backups/bnk-forge-restricted/pre_secret_remediation_$(date -u +%Y%m%dT%H%M%SZ).dump"
       pg_dump --format=custom --file="$BACKUP_FILE" "$DATABASE_URL"
       chmod 0600 "$BACKUP_FILE"
       ls -la "$BACKUP_FILE"
     )
     ```
   - **Backup Retention & Destruction Schedule**: Retain this pre-remediation dump for **at most 7 days** (or until post-remediation `plan` verification and §4.3 acceptance gates sign off), then securely overwrite/delete it (`shred -u "$BACKUP_FILE"` or KMS-encrypted volume purge) so legacy plaintext does not persist indefinitely in backups.
4. **Deploy the Package A backend release** so all new writes route sensitive fields into `project_secrets` and defense-in-depth read redaction is active on every API endpoint.

---

## 3. Step 1 — Read-Only SQL Discovery & Conflict-Safe Dry-Run Audit

### 3.1 Read-Only PostgreSQL Discovery Queries (Key Metadata Only)

Run the following read-only SQL queries (which inspect **key names and counts only**, never secret values) across all declared JSON and template surfaces:

```sql
-- 1. Projects with candidate secret keys in projects.project_variables
SELECT p.id AS project_id, p.name AS project_name, k.key AS candidate_key
FROM projects p,
LATERAL (
    SELECT jsonb_object_keys(
        CASE
            WHEN jsonb_typeof(p.project_variables::jsonb) = 'object'
                 AND p.project_variables::jsonb ? 'variable_defaults'
                 AND jsonb_typeof(p.project_variables::jsonb -> 'variable_defaults') = 'object'
            THEN p.project_variables::jsonb -> 'variable_defaults'
            WHEN jsonb_typeof(p.project_variables::jsonb) = 'object'
            THEN p.project_variables::jsonb
            ELSE '{}'::jsonb
        END
    ) AS key
) k
WHERE k.key ~* '(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)';

-- 2. Project modules with candidate secret keys in variables or variable_overrides
SELECT pm.id AS module_id, pm.project_id, pm.path_in_project, k.key AS candidate_key
FROM project_modules pm,
LATERAL (
    SELECT jsonb_object_keys(
        COALESCE(pm.variables::jsonb, '{}'::jsonb) || COALESCE(pm.variable_overrides::jsonb, '{}'::jsonb)
    ) AS key
) k
WHERE k.key ~* '(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)';

-- 3. Stack instances with candidate secret keys
SELECT si.id AS stack_id, si.project_id, si.name AS stack_name
FROM stack_instances si
WHERE si.variables IS NOT NULL
  AND si.variables::text ~* '"[a-z0-9_]*(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)[a-z0-9_]*"';

-- 4. Stack templates (both referenced and unreferenced) with candidate secret keys in modules or variable_templates
SELECT st.id AS template_id, st.slug, st.is_public
FROM stack_templates st
WHERE COALESCE(st.modules::text, '') ~* '"[a-z0-9_]*(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)[a-z0-9_]*"'
   OR COALESCE(st.variable_templates::text, '') ~* '"[a-z0-9_]*(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)[a-z0-9_]*"';
```

### 3.2 Schema-, Provenance-, and Conflict-Aware Dry-Run Helper

The Python remediation helper inspects **all classification sources** (known secret names, module `variables_schema` / `inputs_metadata` / `outputs_metadata` including nested objects and array `items`, blueprint manifests, `Project.meta_data` provenance, `StackTemplate` definitions, and historical log/error columns) without printing any secret values:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run
```

To inspect a single canary project (and its referenced `StackTemplate` rows) first:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run --project-id <PROJECT_ID>
```

### 3.3 Reviewing Reported Conflicts (`conflicts_detected` & `quarantined_conflicts`)

When an existing `project_secrets` row already exists for a target identity (`<var>`, `__nested__:<a.b>`, `module:<scope>:<var>`, or `module:<scope>:__nested__:<a.b>`), `--dry-run` classifies the relationship without exposing either value:

- **Identical active encrypted value**: Treated as a proven duplicate copy; `project_secrets` is untouched and the JSON copy is scrubbed.
- **`value_mismatch`**: `project_secrets` holds an active, decryptable `value` secret whose credential differs from the stale plaintext JSON copy.
- **`credential_template_ref`**: `project_secrets` holds an active, resolvable out-of-band `CloudCredentialTemplate` pointer (`secret_type = 'template_ref'`).
- **`inactive_secret`**: `project_secrets` has an inactive row (`is_active = false`), meaning runtime ignores that row and the JSON value may still be the effective credential.
- **`undecryptable_existing_secret` / `empty_existing_ciphertext`**: `project_secrets` has corrupted or empty ciphertext, meaning the JSON value may be the only readable/recoverable copy.
- **`secret_type_mismatch`**: `project_secrets` holds a `file` secret while JSON contains a scalar/object value.

Conflict resolution flags:
- `--resolve-conflicts keep-encrypted` (**default & recommended**):
  - For **`value_mismatch`** and resolvable **`credential_template_ref`**, preserves the authoritative active `project_secrets` row and scrubs the stale JSON copy (`resolution = "kept_existing_encrypted_scrubbed_json"`).
  - For **`inactive_secret`**, **`undecryptable_existing_secret`**, **`empty_existing_ciphertext`**, and **`secret_type_mismatch`**, **quarantines** the conflict (`resolution = "quarantined"`), leaving BOTH `project_secrets` AND the JSON key untouched so the effective or only recoverable copy is never destroyed silently. Operators must resolve each quarantined row explicitly (e.g., via `PUT /api/projects/{id}/secrets/{sid}/value` or `--resolve-conflicts prefer-json` for active value repairs) before the §4.3 gate passes.
- `--resolve-conflicts quarantine`: Quarantines **all** conflicts (`value_mismatch` included), leaving conflicting JSON keys untouched alongside `project_secrets` for manual per-project sign-off.
- `--resolve-conflicts prefer-json`: Operator repair override that updates active `value` rows from JSON on `value_mismatch`, `empty_existing_ciphertext`, or `undecryptable_existing_secret` (never silently reactivating `inactive_secret` or overwriting `file` rows).

### 3.4 Reviewing `StackTemplate` Sensitive Default Warnings (`template_defaults_stripped_warnings`)

`StackTemplate` rows (`stack_templates.modules` and `stack_templates.variable_templates`) are catalog-level blueprints rather than project-owned records, so they have no `project_secrets` target table. When `remediate_plaintext_secrets.py` detects sensitive values embedded in a legacy `StackTemplate`:
- Both `--dry-run` and `--apply` emit an explicit `template_defaults_stripped_warnings` entry naming `template_id`, `template_slug`, `column`, and `stripped_variable_names`.
- Before shredding the 7-day pre-remediation backup (§2.3), review `template_defaults_stripped_warnings` and ensure any projects instantiating those templates provide the listed variables via `ProjectSecret` or `CloudCredentialTemplate`.

---

## 4. Step 2 — Idempotent Backfill & Scrubbing Execution

### 4.1 Canary Project Execution

Run `--apply` against one canary project first:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --apply --project-id <CANARY_PROJECT_ID>
```

Verify on the canary project:
1. Re-running `--dry-run --fail-on-quarantine --project-id <CANARY_PROJECT_ID>` exits `0` and reports `"secrets_to_migrate": 0`, `"columns_to_scrub": 0`, `"conflicts_detected": 0`, and `"quarantined_conflicts": 0`.
2. `GET /api/projects/<CANARY_PROJECT_ID>/variables` and `GET /api/project-modules/project/<CANARY_PROJECT_ID>` return `[REDACTED]` / `has_sensitive: true`.
3. Running `plan` on an initialized module in `<CANARY_PROJECT_ID>` succeeds cleanly.

### 4.2 Full Environment Execution

Execute across all projects, snapshots, logs, and all `stack_templates` (both referenced and standalone):

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --apply --resolve-conflicts keep-encrypted
```

### 4.3 Post-Apply Zero-Findings & Zero-Quarantine Gate

Re-run `--dry-run --fail-on-quarantine` immediately after `--apply`:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run --fail-on-quarantine
```

**Mandatory Acceptance Gate** — command MUST exit `0` (exits `2` if any quarantined conflict or un-scrubbed finding remains) and report:
- `"secrets_to_migrate": 0`
- `"columns_to_scrub": 0`
- `"conflicts_detected": 0`
- `"quarantined_conflicts": 0`
- `"findings": []`

---

## 5. Step 3 — Cache, Workspace, Log Retention & Historical State Hygiene

### 5.1 Invalidate Redis Caches

Flush cached variable, module, state, and snapshot payloads so no pre-remediation cache entry is served:

```sh
redis-cli --scan --pattern "project:variables:*" | xargs -r redis-cli del
redis-cli --scan --pattern "projects:*" | xargs -r redis-cli del
redis-cli --scan --pattern "state:project:*" | xargs -r redis-cli del
```

### 5.2 Clean Idle Workspace Plaintext Files

Remove lingering workspace `terraform.tfvars.json` and transient `secrets/*` files (regenerated on demand from encrypted `project_secrets` during future runs):

```sh
find /app/workspaces -mindepth 3 -maxdepth 3 -name "terraform.tfvars.json" -delete
find /app/workspaces -mindepth 4 -maxdepth 4 -path "*/secrets/*" -type f -delete
# Verification gate (must output 0):
find /app/workspaces -mindepth 3 -maxdepth 3 -name "terraform.tfvars.json" | wc -l
```

### 5.3 Historical Log Scrubbing & Retention Enforcement

1. By default, `remediate_plaintext_secrets.py --apply` persists **structured/assignment-based** credential scrubs (heuristic keys + schema/provenance-sensitive variable names, including quoted values with whitespace) across `deployments.stdout`, `deployments.stderr`, `deployment_logs.message`, `tasks.logs`, `tasks.error`, `project_modules.deployment_error`, and `stack_instances.error_message` without mutating unrelated prose. Operators may opt into boundary-checked known-secret-value substitution in DB logs by passing `--scrub-known-values` (HTTP read endpoints always apply boundary-checked known-value, file-secret, and JSON-escaped redaction dynamically).
2. **Retired credentials no longer present in `ProjectSecret`**: If an environment previously echoed raw third-party output containing retired secrets under non-heuristic names, purge terminal historical task/deployment logs older than your approved incident window (or predating the cutover timestamp `<CUTOVER_ISO8601>`):
   ```sql
   -- Purge pre-cutover terminal task logs and deployment stdout/stderr where retired secrets may have been echoed
   UPDATE deployments
   SET stdout = '[PURGED_PRE_CONTAINMENT_LOG]', stderr = NULL
   WHERE completed_at < '<CUTOVER_ISO8601>'
     AND status IN ('success', 'failed', 'cancelled');

   DELETE FROM deployment_logs
   WHERE timestamp < '<CUTOVER_ISO8601>';

   DELETE FROM tasks
   WHERE created_at < '<CUTOVER_ISO8601>'
     AND status IN ('completed', 'failed', 'cancelled');
   ```
3. **Verification gate**: Confirm zero unredacted heuristic assignments remain in `deployments` or `tasks`:
   ```sql
   SELECT count(*) FROM deployments
   WHERE COALESCE(stdout, '') ~* '(password|token|secret|api_key|private_key)\s*[=:]\s*(?!\[REDACTED\]|\*\*\*REDACTED\*\*\*)[^\s,;&"'']+';
   -- Gate: must equal 0
   ```

### 5.4 Historical OpenTofu State & Backup Containment

Enabling `state_encryption_enabled = true` alone only encrypts **future** state writes; operators MUST contain existing plaintext `.tfstate`, `.tfstate.backup`, and S3 object versions:

1. **Audit unencrypted state files on disk**:
   ```sh
   python3 -c "
   import glob, json
   plain = []
   for p in glob.glob('/app/state/*/*/terraform.tfstate*'):
       with open(p) as f:
           data = json.load(f)
       if 'encryption' not in data and isinstance(data.get('resources'), list):
           plain.append(p)
   print('plaintext_state_files=', len(plain), plain)
   "
   ```
2. **Migrate existing plaintext state to OpenTofu native encryption**:
   - Set `state_encryption_enabled = true` on all active projects:
     ```sql
     SELECT id, name, state_encryption_enabled FROM projects WHERE state_encryption_enabled IS DISTINCT FROM TRUE;
     ```
   - For each module with a plaintext `terraform.tfstate`, trigger a non-destructive `refresh` (`POST /api/state/module/<MODULE_ID>/refresh` / `tofu apply -refresh-only`) with OpenTofu state encryption configured so the active `terraform.tfstate` is rewritten in encrypted form.
3. **Purge plaintext `.tfstate.backup` files and S3 historical versions**:
   - Delete legacy plaintext backup files on disk:
     ```sh
     find /app/state -name "*.tfstate.backup" -type f -delete
     ```
   - If using an S3 state backend with bucket versioning enabled, apply an S3 lifecycle/object-version expiration on non-current pre-cutover `.tfstate` object versions so plaintext historical versions are purged.
   - Re-run the audit snippet in step 1 and verify `plaintext_state_files= 0 []`.

### 5.5 Mandatory Credential Rotation Policy

- DB/log scrubbing and state re-encryption contain stored artifacts, **not** credentials that may have been read prior to upgrade or captured in external log forwarders (ELK / CloudWatch / Datadog).
- Any cloud credential (`CloudCredentialTemplate`), license token (`jwt_token`), pull secret (`cne_pull_secret`), or database/SSH credential that existed in plaintext JSON, unencrypted `.tfstate`, or forwarded logs prior to cutover MUST be rotated via `PUT /api/projects/{id}/secrets/{secret_id}/value` or `CloudCredentialTemplate` rotation (Package A dynamically resolves rotated `CloudCredentialTemplate` fields without requiring blueprint recreation).
- **`ENCRYPTION_KEY` (`FERNET_KEY`) Rotation & `template_ref` Re-Binding**: Out-of-band `secret_type = 'template_ref'` rows bind `(project_id, secret_name, source_field, target_variable_name, target_module_path)` using an HMAC-SHA256 keyed with `FERNET_KEY`. Rotating `ENCRYPTION_KEY` therefore invalidates existing `template_ref` MACs (causing runtime resolution to fail closed with `SecretResolutionError`) unless every `template_ref` row is re-bound (`upsert_credential_template_ref_secret`) alongside ciphertext re-encryption.

---

## 6. Rollback & Key-Matching Procedure

Rollback is only required if an unexpected database or infrastructure failure interrupts cutover:

1. Stop backend API and Celery workers so no writes occur during restore.
2. **Verify `ENCRYPTION_KEY` matches the pre-remediation fingerprint** recorded in §2.1 (`key_sha256_prefix=...`). Never mix a post-rotation `ENCRYPTION_KEY` with a pre-rotation database dump (or vice versa), as Package A fails closed (`SecretResolutionError`) on undecryptable `project_secrets` rows.
3. Restore the restricted pre-remediation dump (`pg_restore --clean --if-exists --dbname="$DATABASE_URL" "$BACKUP_FILE"`).
4. Flush Redis (`redis-cli flushdb`), restart services, and retain `$BACKUP_FILE` under `0600` permissions until the remediated cutover is re-run and verified.
