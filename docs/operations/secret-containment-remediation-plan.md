# Secret Containment & Plaintext Remediation Runbook

## 1. Purpose & Scope

Prior to the Package A secret-containment release, sensitive inputs supplied through blueprint creation, stack creation, project variable defaults, or module overrides could be persisted in plaintext inside ordinary JSON database columns in addition to (or instead of) encrypted `project_secrets` rows.

This operator runbook defines the **approved, idempotent discovery, backfill, and scrubbing procedure** for remediating pre-existing plaintext secret values across deployed BNK-Forge environments without disrupting subsequent `plan`, `apply`, `retry`, or `destroy` operations.

> **Safety Invariant**: Never execute remediation against a production database without an operator-verified backup, a verified `ENCRYPTION_KEY`, and a reviewed `--dry-run` audit report. All automated CI/integration tests exercise the remediation helper exclusively against disposable SQLite databases.

### Columns & Artifacts Covered

| Surface | Table / Path | Remediation Action |
|---|---|---|
| Project variables & defaults | `projects.project_variables` | Route sensitive scalars/objects into encrypted `project_secrets` (`secret_type = 'value'`) and strip plaintext keys from JSON |
| Module base variables & overrides | `project_modules.variables`, `project_modules.variable_overrides` | Route module-scoped & nested sensitive fields into scoped `project_secrets` (`module:<path>:<var>`, `module:<path>:__nested__:<a.b>`) and strip plaintext keys |
| Stack instance inputs | `stack_instances.variables` | Route flat and module-scoped sensitive inputs into encrypted `project_secrets` and strip plaintext keys |
| Config snapshots & custom stack templates | `config_snapshots.config_data`, `stack_templates.modules` | Scrub any legacy sensitive keys captured in historical module snapshots or user-saved templates (`[REDACTED]` / stripped) |
| Persistent OpenTofu workspaces | `/app/workspaces/<project_id>/<module_id>/terraform.tfvars.json` | Remove lingering plaintext `terraform.tfvars.json` files outside active runs (regenerated on next `plan`/`apply` from encrypted `project_secrets`) |
| OpenTofu state & deployment logs | `/app/state/...`, `deployments.stdout` / `stderr`, `tasks.logs` | Verify OpenTofu state encryption (`state_encryption_enabled = true`) and purge/rotate historical logs if secret values were echoed prior to containment |

---

## 2. Pre-Flight Checklist

1. **Verify `ENCRYPTION_KEY` stability**:
   - Confirm `ENCRYPTION_KEY` (or persistent `/app/keys/encryption.key`) is backed up in your external secrets manager (Vault / OpenBao / Kubernetes Secret) and matches the active application key.
2. **Quiesce active Celery mutating tasks**:
   - Ensure no `init`, `plan`, `apply`, or `destroy` tasks are actively mid-flight (`SELECT count(*) FROM tasks WHERE status IN ('queued', 'pending', 'in_progress');` should be `0`).
3. **Take a verified PostgreSQL backup**:
   ```sh
   pg_dump --format=custom --file="bnk_forge_pre_secret_remediation_$(date -u +%Y%m%dT%H%M%SZ).dump" "$DATABASE_URL"
   ```
4. **Deploy the Package A backend code** so new writes already route sensitive fields into `project_secrets` and defense-in-depth read redaction is active.

---

## 3. Step 1 — Read-Only SQL Discovery & Dry-Run Audit

### 3.1 Read-Only PostgreSQL Discovery Queries

Run the following read-only SQL queries (which inspect **key names only** and never print secret values) to estimate affected rows:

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

-- 3. Stack instances with candidate secret keys (flat or 1-level module-scoped)
SELECT si.id AS stack_id, si.project_id, si.name AS stack_name
FROM stack_instances si
WHERE si.variables IS NOT NULL
  AND si.variables::text ~* '"[a-z0-9_]*(secret|password|passwd|token|api_key|apikey|private_key|client_secret|kubeconfig|pull_secret)[a-z0-9_]*"';
```

### 3.2 Schema-Aware Dry-Run Helper

The Python remediation helper inspects **all three classification sources** (known secret key names, module `variables_schema` / `inputs_metadata` including nested JSON-Schema properties, and blueprint release / stack template manifests) without printing any secret values:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run
```

To inspect a single canary project first:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run --project-id <PROJECT_ID>
```

Review the JSON summary emitted to stdout (`projects_scanned`, `projects_with_findings`, `secrets_to_migrate`, `columns_to_scrub`, and per-table key paths). Zero secret plaintext values are ever logged or printed.

---

## 4. Step 2 — Idempotent Backfill & JSON Scrubbing

### 4.1 Canary Project Execution

Run `--apply` against one non-critical / canary project first:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --apply --project-id <CANARY_PROJECT_ID>
```

Verify:
1. Re-running `--dry-run --project-id <CANARY_PROJECT_ID>` reports `secrets_to_migrate: 0` and `columns_to_scrub: 0`.
2. `GET /api/projects/<CANARY_PROJECT_ID>/variables` and `GET /api/project-modules/project/<CANARY_PROJECT_ID>` return `[REDACTED]` / `has_sensitive: true` metadata.
3. Running `plan` on an initialized module in the canary project succeeds without missing-variable errors.

### 4.2 Full Environment Execution

Once the canary succeeds, execute across all projects:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --apply
```

### 4.3 Post-Apply Verification (Idempotency Gate)

Re-run `--dry-run` immediately after `--apply`:

```sh
PYTHONPATH=backend python backend/scripts/remediate_plaintext_secrets.py --dry-run
```

Expected output:
- `"secrets_to_migrate": 0`
- `"columns_to_scrub": 0`

Because `remediate_plaintext_secrets.py` uses deterministic scoped `ProjectSecret` identities (`<var>`, `__nested__:<a.b>`, `module:<scope>:<var>`, `module:<scope>:__nested__:<a.b>`) and skips already-redacted/empty placeholders, running `--apply` multiple times is strictly idempotent.

---

## 5. Step 3 — Workspace, Cache, State & Log Hygiene

1. **Invalidate Redis API caches** so cached `/api/projects/{id}/variables` entries refresh immediately:
   ```sh
   redis-cli --scan --pattern "project:variables:*" | xargs -r redis-cli del
   redis-cli --scan --pattern "projects:*" | xargs -r redis-cli del
   ```
2. **Clean idle persistent workspace `terraform.tfvars.json` files** (regenerated automatically from `project_secrets` on the next OpenTofu operation):
   ```sh
   find /app/workspaces -mindepth 3 -maxdepth 3 -name "terraform.tfvars.json" -delete
   find /app/workspaces -mindepth 4 -maxdepth 4 -path "*/secrets/*" -type f -delete
   ```
3. **Verify OpenTofu State Encryption**:
   ```sql
   SELECT id, name, state_encryption_enabled, encryption_provider
   FROM projects
   WHERE state_encryption_enabled IS DISTINCT FROM TRUE;
   ```
   Enable state encryption on any project storing infrastructure state on disk or S3 before its next `apply`.
4. **Credential Rotation Policy**:
   - Containment + DB scrubbing eliminates plaintext persistence going forward and removes historical DB JSON exposure.
   - If an environment previously exposed `GET /api/projects/{id}/variables`, `GET /api/project-modules/...`, or `GET /api/stacks/...` to untrusted multi-user accounts prior to this upgrade, schedule rotation of affected cloud API keys, pull secrets, and license JWTs via `PUT /api/projects/{id}/secrets/{secret_id}/value` or `CloudCredentialTemplate` rotation.

---

## 6. Rollback Procedure

Because `--apply` migrates plaintext secrets into `project_secrets` before removing keys from JSON columns AND the deployed Package A runtime (`variable_assembler.py` + `SecretsService`) hydrates `project_secrets` automatically, rollback is only required if an unexpected database error occurs:

1. Stop backend API and Celery workers.
2. Restore the pre-remediation `pg_dump` archive into a staging/recovery database or target instance (`pg_restore --clean --if-exists --dbname="$DATABASE_URL" <backup.dump>`).
3. Flush Redis (`redis-cli flushdb`) and restart services.
