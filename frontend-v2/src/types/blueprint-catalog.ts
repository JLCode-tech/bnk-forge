export interface BlueprintSource {
  id: number;
  name: string;
  source_type: "git" | "builtin";
  url: string;
  branch?: string | null;
  git_ref?: string | null;
  sync_status: "pending" | "syncing" | "success" | "failed";
  sync_error?: string | null;
  last_synced_at?: string | null;
  release_count: number;
  is_active: boolean;
  is_default: boolean;
  description?: string | null;
  created_at: string;
  updated_at: string;
}

export interface BlueprintSourceCreate {
  name: string;
  source_type: "git" | "builtin";
  url: string;
  branch?: string;
  git_ref?: string;
  is_active?: boolean;
  description?: string;
  make_default?: boolean;
}

export interface BlueprintSourceUpdate {
  name?: string;
  url?: string;
  branch?: string;
  git_ref?: string;
  is_active?: boolean;
  description?: string;
  make_default?: boolean;
}

export interface BlueprintReleaseModuleSummary {
  id: string;
  name: string;
  module: string;
  version?: string | null;
  optional?: boolean;
}

export interface BlueprintRelease {
  id: number;
  blueprint_source_id: number;
  source_name?: string | null;
  source_type?: string | null;
  blueprint_id: string;
  blueprint_version: string;
  blueprint_name: string;
  blueprint_description?: string | null;
  category?: string | null;
  cloud_provider?: string | null;
  bnk_version?: string | null;
  resolved_bnk_version?: string | null;
  bnk_display_label?: string | null;
  family_id?: string | null;
  family_name?: string | null;
  deployment_pattern?: string | null;
  variant_key?: string | null;
  variant_label?: string | null;
  is_recommended?: boolean;
  module_count?: number;
  modules?: BlueprintReleaseModuleSummary[];
  tags?: string[];
  schema_version: number;
  source_path?: string | null;
  source_ref?: string | null;
  content_sha256: string;
  validation_state: string;
  validation_errors?: Array<Record<string, unknown>> | null;
  release_state: string;
  state_reason?: string | null;
  is_active: boolean;
  imported_at?: string | null;
  created_at: string;
  updated_at: string;
  deployed_project_count?: number;
  is_featured: boolean;
  mutable_lifecycle_fields: string[];
}

export interface BlueprintSourceSyncResult {
  success: boolean;
  source_id: number;
  source_name: string;
  sync_status: string;
  results: {
    blueprints_found: number;
    releases_created: number;
    releases_existing: number;
    releases_conflicted?: number;
    releases_invalid: number;
    errors: string[];
  };
}

export interface CatalogCurationPolicy {
  curated_mode: boolean;
  enabled_blueprint_ids: string[];
  effective_blueprint_ids: string[];
  default_blueprint_ids: string[];
  git_token_configured: boolean;
  github_app_configured: boolean;
  git_host_prefix: string;
}

export interface CatalogCurationUpdate {
  curated_mode: boolean;
  enabled_blueprint_ids?: string[];
  reset_to_default?: boolean;
  git_token?: string;
  clear_git_token?: boolean;
  clear_github_app?: boolean;
  git_host_prefix?: string;
}

export interface CatalogGitAuthTestRequest {
  git_token?: string;
  git_host_prefix?: string;
}

export interface CatalogGitAuthSourceResult {
  name: string;
  url: string;
  ok: boolean;
  error_kind?: string | null;
  message: string;
}

export interface CatalogGitAuthTestResponse {
  ok: boolean;
  auth_configured: boolean;
  credential_type: string;
  results: CatalogGitAuthSourceResult[];
}
