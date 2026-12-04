import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  CheckCircle2,
  KeyRound,
  Loader2,
  RotateCcw,
  ShieldCheck,
  XCircle,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SectionCard } from "@/components/ui/section-card";
import { Switch } from "@/components/ui/switch";
import {
  useBlueprintReleases,
  useCatalogCuration,
  useTestCatalogGitAuth,
  useUpdateCatalogCuration,
} from "@/hooks/useBlueprintCatalog";
import { stacksApi } from "@/lib/api/stacks";
import { notify } from "@/lib/notify";
import type { BlueprintRelease, CatalogGitAuthSourceResult } from "@/types";
import {
  BLUEPRINT_PROVIDER_LABELS,
  CANONICAL_BLUEPRINT_META,
  compareBlueprintVersions,
  normalizeBlueprintCloudProvider,
  resolveBlueprintFamilyMeta,
} from "./blueprintVersionUtils";

interface CuratableBlueprintItem {
  blueprint_id: string;
  title: string;
  variant_label: string;
  provider: string;
  bnk_display_label: string | null;
  has_bnk: boolean;
  is_synced: boolean;
}

const PROVIDER_ORDER = [
  "aws",
  "gcp",
  "azure",
  "openshift",
  "ibm",
  "bare-metal",
  "kubernetes",
];

export default function CatalogCurationPanel() {
  const { data: curation, isLoading: curationLoading } = useCatalogCuration();
  const { data: allReleases } = useBlueprintReleases({
    include_uncurated: true,
  });
  const { data: allTemplates } = useQuery({
    queryKey: ["stacks", "templates", { include_uncurated: true }],
    queryFn: () => stacksApi.fetchStackTemplates({ include_uncurated: true }),
  });

  const updateCuration = useUpdateCatalogCuration();
  const testAuth = useTestCatalogGitAuth();

  const [gitHostPrefixInput, setGitHostPrefixInput] = useState("");
  const [patInput, setPatInput] = useState("");
  const [authResults, setAuthResults] = useState<
    CatalogGitAuthSourceResult[] | null
  >(null);

  useEffect(() => {
    if (curation?.git_host_prefix !== undefined) {
      setGitHostPrefixInput(curation.git_host_prefix);
    }
  }, [curation?.git_host_prefix]);

  const enabledSet = useMemo(
    () => new Set(curation?.enabled_blueprint_ids ?? []),
    [curation?.enabled_blueprint_ids],
  );

  const activeReleaseIds = useMemo(
    () =>
      new Set(
        (allReleases ?? [])
          .filter(
            (r) =>
              r.is_active &&
              (r.release_state === "imported" ||
                r.release_state === "approved"),
          )
          .map((r) => r.blueprint_id),
      ),
    [allReleases],
  );

  const groupedBlueprints = useMemo(() => {
    const byId = new Map<string, CuratableBlueprintItem>();
    const hasBnkBadge = (
      resolved: ReturnType<typeof resolveBlueprintFamilyMeta>,
    ) =>
      Boolean(resolved.bnk_version) &&
      resolved.bnk_display_label !== "Cluster Foundation" &&
      resolved.deployment_pattern !== "infra-only";
    const isDeployableActive = (r: BlueprintRelease) =>
      Boolean(r.is_active) &&
      (r.release_state === "imported" || r.release_state === "approved");

    for (const [bpId, meta] of Object.entries(CANONICAL_BLUEPRINT_META)) {
      const resolved = resolveBlueprintFamilyMeta({
        blueprint_id: bpId,
        ...meta,
      });
      byId.set(bpId, {
        blueprint_id: bpId,
        title: resolved.family_name,
        variant_label: resolved.variant_label,
        provider: normalizeBlueprintCloudProvider({ blueprint_id: bpId }),
        bnk_display_label: resolved.bnk_display_label,
        has_bnk: hasBnkBadge(resolved),
        is_synced: activeReleaseIds.has(bpId),
      });
    }

    for (const t of allTemplates ?? []) {
      const bpId = t.blueprint_id || t.slug;
      const resolved = resolveBlueprintFamilyMeta({
        blueprint_id: bpId,
        name: t.name,
        category: t.category,
        bnk_version: t.bnk_version,
        resolved_bnk_version: t.resolved_bnk_version,
        bnk_display_label: t.bnk_display_label,
      });
      byId.set(bpId, {
        blueprint_id: bpId,
        title: resolved.family_name || t.name,
        variant_label: resolved.variant_label,
        provider: normalizeBlueprintCloudProvider({
          blueprint_id: bpId,
          cloud_provider: t.cloud_provider,
          category: t.category,
        }),
        bnk_display_label: resolved.bnk_display_label,
        has_bnk: hasBnkBadge(resolved),
        is_synced: true,
      });
    }

    const bestReleaseById = new Map<string, BlueprintRelease>();
    for (const r of allReleases ?? []) {
      const existing = bestReleaseById.get(r.blueprint_id);
      if (!existing) {
        bestReleaseById.set(r.blueprint_id, r);
        continue;
      }
      const candActive = isDeployableActive(r);
      const existActive = isDeployableActive(existing);
      if (candActive !== existActive) {
        if (candActive) bestReleaseById.set(r.blueprint_id, r);
        continue;
      }
      const verCmp = compareBlueprintVersions(
        r.blueprint_version,
        existing.blueprint_version,
      );
      if (verCmp > 0 || (verCmp === 0 && r.id > existing.id)) {
        bestReleaseById.set(r.blueprint_id, r);
      }
    }

    for (const r of bestReleaseById.values()) {
      const resolved = resolveBlueprintFamilyMeta(r);
      byId.set(r.blueprint_id, {
        blueprint_id: r.blueprint_id,
        title: resolved.family_name || r.blueprint_name,
        variant_label: resolved.variant_label,
        provider: normalizeBlueprintCloudProvider(r),
        bnk_display_label: resolved.bnk_display_label,
        has_bnk: hasBnkBadge(resolved),
        is_synced:
          activeReleaseIds.has(r.blueprint_id) ||
          Boolean(byId.get(r.blueprint_id)?.is_synced),
      });
    }

    const groups = new Map<string, CuratableBlueprintItem[]>();
    for (const item of byId.values()) {
      const list = groups.get(item.provider) ?? [];
      list.push(item);
      groups.set(item.provider, list);
    }

    return Array.from(groups.entries())
      .sort(
        ([a], [b]) =>
          (PROVIDER_ORDER.indexOf(a) === -1 ? 99 : PROVIDER_ORDER.indexOf(a)) -
          (PROVIDER_ORDER.indexOf(b) === -1 ? 99 : PROVIDER_ORDER.indexOf(b)),
      )
      .map(([provider, items]) => ({
        provider,
        label: BLUEPRINT_PROVIDER_LABELS[provider] || provider.toUpperCase(),
        items: items.sort((a, b) => a.title.localeCompare(b.title)),
      }));
  }, [allReleases, allTemplates, activeReleaseIds]);

  const handleToggleMaster = async (checked: boolean) => {
    if (!curation) return;
    await updateCuration.mutateAsync({
      curated_mode: checked,
      enabled_blueprint_ids: curation.enabled_blueprint_ids,
    });
    notify.success(
      checked ? "Curated catalog enforced" : "Full uncurated catalog enabled",
    );
  };

  const handleResetDefault = async () => {
    await updateCuration.mutateAsync({
      curated_mode: true,
      reset_to_default: true,
    });
    notify.success("Catalog curation reset to Default 5 families");
  };

  const handleToggleBlueprint = async (bpId: string, checked: boolean) => {
    if (!curation) return;
    const next = checked
      ? Array.from(new Set([...curation.enabled_blueprint_ids, bpId]))
      : curation.enabled_blueprint_ids.filter((id) => id !== bpId);
    await updateCuration.mutateAsync({
      curated_mode: curation.curated_mode,
      enabled_blueprint_ids: next,
    });
  };

  const handleSaveAccess = async () => {
    if (!curation) return;
    const trimmedPrefix = gitHostPrefixInput.trim();
    const trimmedToken = patInput.trim();
    const prefixChanged = trimmedPrefix !== curation.git_host_prefix;
    if (!prefixChanged && !trimmedToken) return;
    await updateCuration.mutateAsync({
      curated_mode: curation.curated_mode,
      enabled_blueprint_ids: curation.enabled_blueprint_ids,
      ...(prefixChanged ? { git_host_prefix: trimmedPrefix } : {}),
      ...(trimmedToken ? { git_token: trimmedToken } : {}),
    });
    setPatInput("");
    notify.success("Private catalog GitHub access settings saved");
  };

  const handleClearToken = async () => {
    if (!curation) return;
    await updateCuration.mutateAsync({
      curated_mode: curation.curated_mode,
      enabled_blueprint_ids: curation.enabled_blueprint_ids,
      clear_git_token: true,
      ...(curation.github_app_configured ? { clear_github_app: true } : {}),
    });
    setPatInput("");
    notify.success("Private catalog GitHub credentials cleared");
  };

  const handleTestAccess = async () => {
    const res = await testAuth.mutateAsync({
      git_host_prefix: gitHostPrefixInput.trim(),
      ...(patInput.trim() ? { git_token: patInput.trim() } : {}),
    });
    setAuthResults(res.results);
    if (res.ok) {
      notify.success("All active Git catalog sources verified");
    } else {
      notify.warning("One or more Git catalog sources failed authentication");
    }
  };

  if (curationLoading || !curation) {
    return (
      <SectionCard title="Catalog Curation">
        <div className="flex items-center justify-center py-8">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      </SectionCard>
    );
  }

  const authConfigured =
    curation.git_token_configured || curation.github_app_configured;
  const ocpPlaceholderActive =
    enabledSet.has("openshift-bnk-existing-cluster") &&
    !activeReleaseIds.has("openshift-bnk-existing-cluster");

  const canSaveAccess =
    gitHostPrefixInput.trim() !== curation.git_host_prefix ||
    Boolean(patInput.trim());

  return (
    <div className="space-y-6">
      {/* (i) Private Catalog GitHub Access */}
      <SectionCard title="Private Catalog GitHub Access">
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-muted-foreground">
              Encrypted read-only GitHub Fine-Grained PAT scoped exclusively to{" "}
              <code className="font-mono text-foreground">
                {curation.git_host_prefix}
              </code>
              .
            </p>
            <Badge variant={authConfigured ? "success" : "muted"}>
              <KeyRound className="mr-1 h-3 w-3" />
              {curation.github_app_configured
                ? "GitHub App Configured"
                : curation.git_token_configured
                  ? "Encrypted PAT Configured"
                  : "No Token Configured"}
            </Badge>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="catalog-git-host-prefix" className="text-xs">
              Allowed GitHub Org or Repo URL(s)
            </Label>
            <Input
              id="catalog-git-host-prefix"
              type="text"
              autoComplete="off"
              value={gitHostPrefixInput}
              onChange={(e) => setGitHostPrefixInput(e.target.value)}
              placeholder="https://github.com/JLCode-tech/"
            />
          </div>

          <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
            <div className="flex-1 space-y-1.5">
              <Label htmlFor="catalog-git-pat" className="text-xs">
                GitHub Fine-Grained Read-Only PAT
              </Label>
              <Input
                id="catalog-git-pat"
                type="password"
                autoComplete="off"
                value={patInput}
                onChange={(e) => setPatInput(e.target.value)}
                placeholder={
                  curation.git_token_configured
                    ? "•••••••••••••••• (encrypted token stored — enter new value to rotate)"
                    : "Paste Fine-Grained read-only PAT"
                }
              />
            </div>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                onClick={handleSaveAccess}
                disabled={!canSaveAccess || updateCuration.isPending}
              >
                Save
              </Button>
              {authConfigured && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={handleClearToken}
                  disabled={updateCuration.isPending}
                >
                  Clear
                </Button>
              )}
              <Button
                size="sm"
                variant="outline"
                onClick={handleTestAccess}
                disabled={testAuth.isPending}
              >
                {testAuth.isPending ? (
                  <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                ) : (
                  <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />
                )}
                Test Access
              </Button>
            </div>
          </div>

          {authResults && (
            <div className="rounded-md border border-border bg-muted/20 divide-y divide-border text-xs">
              {authResults.length === 0 ? (
                <div className="px-3 py-2 text-muted-foreground">
                  No active Git catalog sources registered.
                </div>
              ) : (
                authResults.map((res) => (
                  <div
                    key={`${res.name}:${res.url}`}
                    className="flex flex-wrap items-center justify-between gap-2 px-3 py-2"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      {res.ok ? (
                        <CheckCircle2 className="h-3.5 w-3.5 text-success shrink-0" />
                      ) : (
                        <XCircle className="h-3.5 w-3.5 text-destructive shrink-0" />
                      )}
                      <span className="font-medium text-foreground">
                        {res.name}
                      </span>
                      <span className="font-mono text-muted-foreground truncate">
                        {res.url}
                      </span>
                    </div>
                    <span
                      className={
                        res.ok ? "text-success" : "text-destructive max-w-md"
                      }
                    >
                      {res.message}
                    </span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </SectionCard>

      {/* (ii) Master Switch + Reset to Default 5 */}
      <SectionCard title="Curated Blueprint Catalog">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <span className="text-sm font-medium text-foreground">
                Enforce Curated Catalog
              </span>
              <Badge variant={curation.curated_mode ? "info" : "muted"}>
                {curation.curated_mode
                  ? `${curation.enabled_blueprint_ids.length} enabled`
                  : "Uncurated"}
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground">
              Show only admin-approved blueprint cards on Blueprints and Catalog
              views.
              {ocpPlaceholderActive
                ? " OpenShift Cluster Connection remains active as automatic placeholder until openshift-bnk-existing-cluster is synced."
                : ""}
            </p>
          </div>

          <div className="flex items-center gap-3">
            <Button
              variant="outline"
              size="sm"
              onClick={handleResetDefault}
              disabled={updateCuration.isPending}
            >
              <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
              Reset to Default 5
            </Button>
            <Switch
              checked={curation.curated_mode}
              onCheckedChange={handleToggleMaster}
              disabled={updateCuration.isPending}
              aria-label="Enforce Curated Catalog"
            />
          </div>
        </div>
      </SectionCard>

      {/* (iii) Per-blueprint switches grouped by Cloud/Platform */}
      <div className="space-y-4">
        {groupedBlueprints.map(({ provider, label, items }) => (
          <SectionCard key={provider} title={label} compact>
            <div className="divide-y divide-border">
              {items.map((item) => {
                const checked = enabledSet.has(item.blueprint_id);
                const isAutoPlaceholder =
                  item.blueprint_id === "ocp-connection" &&
                  ocpPlaceholderActive &&
                  !checked;
                return (
                  <div
                    key={item.blueprint_id}
                    className="flex items-center justify-between gap-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-foreground">
                          {item.title}
                        </span>
                        <span className="text-xs text-muted-foreground">
                          — {item.variant_label}
                        </span>
                        {item.has_bnk && item.bnk_display_label ? (
                          <Badge
                            variant="outline"
                            className="border-primary/40 bg-primary/10 text-primary text-[10px] font-mono"
                          >
                            {item.bnk_display_label}
                          </Badge>
                        ) : (
                          <Badge variant="muted" className="text-[10px]">
                            Cluster Foundation
                          </Badge>
                        )}
                        {isAutoPlaceholder && (
                          <Badge variant="outline" className="text-[10px]">
                            Auto-placeholder active
                          </Badge>
                        )}
                        {!item.is_synced &&
                          (item.blueprint_id ===
                            "openshift-bnk-existing-cluster" &&
                          ocpPlaceholderActive ? (
                            <Badge variant="warning" className="text-[10px]">
                              Pending private sync · /catalog using Built-In
                              fallback
                            </Badge>
                          ) : checked ? (
                            <Badge
                              variant="outline"
                              className="text-[10px] text-muted-foreground"
                            >
                              Pending private sync
                            </Badge>
                          ) : null)}
                      </div>
                      <code className="text-[11px] font-mono text-muted-foreground">
                        {item.blueprint_id}
                      </code>
                    </div>

                    <Switch
                      checked={checked}
                      onCheckedChange={(next) =>
                        handleToggleBlueprint(item.blueprint_id, next)
                      }
                      disabled={
                        !curation.curated_mode || updateCuration.isPending
                      }
                      aria-label={`Enable ${item.blueprint_id}`}
                    />
                  </div>
                );
              })}
            </div>
          </SectionCard>
        ))}
      </div>
    </div>
  );
}
