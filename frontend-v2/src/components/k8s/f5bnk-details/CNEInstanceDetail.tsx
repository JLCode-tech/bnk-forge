import { useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { CheckCircle2, Layers, Loader2, Lock, Network, Settings2 } from 'lucide-react';
import { useClusterResources } from '@/hooks/useK8sResources';
import { refreshBnkData } from '@/hooks/k8s/useBnk';
import { useRole } from '@/hooks/useRole';
import { useAuthStore } from '@/stores/authStore';
import { api } from '@/lib/api';
import { parseApiError } from '@/lib/error-handler';
import { notify } from '@/lib/notify';
import { formatAge } from '@/lib/time-utils';
import type { JsonValue, K8sResource } from '@/types';
import {
  InfoRow,
  Section,
  ConditionsTab,
  extractResourceConditions,
  type DetailPanelProps,
} from './shared';

type FeatureToggleKey =
  | 'dynamicRouting'
  | 'firewallACL'
  | 'intelligentLB'
  | 'metricSubsystem'
  | 'loggingSubsystem'
  | 'coreCollection'
  | 'dpu'
  | 'envDiscovery'
  | 'pseudoCNI';

const DAY2_FEATURE_DEFS: ReadonlyArray<{
  key: FeatureToggleKey;
  label: string;
  day2Editable: boolean;
}> = [
  { key: 'dynamicRouting', label: 'Dynamic Routing (BGP)', day2Editable: true },
  { key: 'firewallACL', label: 'Firewall ACL', day2Editable: true },
  { key: 'intelligentLB', label: 'Intelligent LB', day2Editable: true },
  { key: 'metricSubsystem', label: 'Metric Subsystem', day2Editable: true },
  { key: 'loggingSubsystem', label: 'Logging Subsystem', day2Editable: true },
  { key: 'coreCollection', label: 'Core Collection', day2Editable: true },
  { key: 'dpu', label: 'DPU', day2Editable: false },
  { key: 'envDiscovery', label: 'Env Discovery', day2Editable: true },
  { key: 'pseudoCNI', label: 'Pseudo CNI', day2Editable: true },
];

interface FeatureToggleSpec {
  enabled?: boolean;
  [key: string]: unknown;
}

interface CNEInstanceSpec {
  dynamicRouting?: FeatureToggleSpec;
  firewallACL?: FeatureToggleSpec;
  intelligentLB?: FeatureToggleSpec;
  metricSubsystem?: FeatureToggleSpec;
  loggingSubsystem?: FeatureToggleSpec;
  coreCollection?: FeatureToggleSpec;
  dpu?: FeatureToggleSpec;
  envDiscovery?: FeatureToggleSpec;
  pseudoCNI?: FeatureToggleSpec;
  wholeCluster?: boolean;
  manifest?: string | { name?: string };
  cneManifest?: { name?: string };
  manifestVersion?: string;
  version?: string;
  telemetry?: {
    metricSubsystem?: FeatureToggleSpec;
    loggingSubsystem?: FeatureToggleSpec;
  };
  containerPlatform?: string;
  dataplaneMode?: string;
  tmmReplicas?: number;
  storageClassName?: string;
  imageRepository?: string;
  imagePullSecrets?: unknown;
  jwtSecret?: string;
  networkAttachments?: unknown[];
  vlanInterfaces?: unknown[];
  tmmEnv?: unknown;
  dataPlane?: {
    type?: string;
    mode?: string;
    replicas?: number;
    hugepages?: unknown;
    debugSidecar?: boolean;
    resources?: { hugepages?: unknown };
  };
  storage?: {
    storageClassName?: string;
    size?: string;
  };
  registry?:
    | string
    | {
        url?: string;
        repository?: string;
        imagePullSecrets?: unknown;
      };
  license?: {
    secretName?: string;
    jwtSecret?: string;
  };
  advanced?: {
    tmm?: { env?: unknown };
    cneController?: { env?: unknown };
    controller?: { env?: unknown };
  };
  [key: string]: unknown;
}

interface CNEInstanceStatus {
  manifestName?: string;
  manifestVersion?: string;
  version?: string;
  phase?: string;
  state?: string;
  readyReplicas?: number;
  licenseStatus?: string;
  observedGeneration?: number;
  [key: string]: unknown;
}

export function CNEInstanceDetail({
  resource,
  clusterId,
  canWrite,
  onNavigateView,
}: DetailPanelProps) {
  const queryClient = useQueryClient();
  const currentUser = useAuthStore((s) => s.user);
  const { isOperator } = useRole();
  const effectiveCanWrite = canWrite ?? (!currentUser || isOperator);

  const spec = (resource.spec || {}) as CNEInstanceSpec;
  const status = (resource.status || {}) as CNEInstanceStatus;
  const conditions = extractResourceConditions(resource);

  const [mode, setMode] = useState<'display' | 'configure'>('display');
  const [draftToggles, setDraftToggles] = useState<Record<string, boolean>>({});
  const [isPatching, setIsPatching] = useState(false);

  // CNEManifest BOM linkage when clusterId is available
  const { data: manifestsResp } = useClusterResources(
    clusterId ?? 0,
    'cnemanifest',
    undefined,
    { enabled: Boolean(clusterId) },
  );
  const manifestRefName =
    (typeof spec.manifest === 'string'
      ? spec.manifest
      : spec.manifest?.name ?? spec.cneManifest?.name ?? status.manifestName) ||
    '';
  const desiredVersion = String(
    spec.manifestVersion ??
      spec.version ??
      status.manifestVersion ??
      status.version ??
      '',
  )
    .trim()
    .replace(/^v/, '');

  const linkedManifest = useMemo((): K8sResource | null => {
    const items = Array.isArray(manifestsResp)
      ? (manifestsResp as K8sResource[])
      : (
          manifestsResp as
            | { resources?: K8sResource[]; items?: K8sResource[] }
            | undefined
        )?.resources ??
        (manifestsResp as { items?: K8sResource[] } | undefined)?.items ??
        [];
    if (items.length === 0) return null;
    if (manifestRefName) {
      const byRef = items.find(
        (m) => (m.metadata?.name ?? m.name) === manifestRefName,
      );
      if (byRef) return byRef;
    }
    if (desiredVersion) {
      const hyphenVer = desiredVersion.replace(/\./g, '-');
      const byVersion = items.find((m) => {
        const mName = m.metadata?.name ?? m.name ?? '';
        const mVer = String(m.spec?.version ?? '').trim().replace(/^v/, '');
        return (
          mName === `bnk-${desiredVersion}` ||
          mVer === desiredVersion ||
          mName.endsWith(`-${hyphenVer}`)
        );
      });
      if (byVersion) return byVersion;
    }
    return items[0];
  }, [manifestsResp, manifestRefName, desiredVersion]);

  const readToggleEnabled = (
    featureName: FeatureToggleKey,
  ): boolean | undefined => {
    if (
      featureName === 'metricSubsystem' ||
      featureName === 'loggingSubsystem'
    ) {
      return (
        spec.telemetry?.[featureName]?.enabled ?? spec[featureName]?.enabled
      );
    }
    return spec[featureName]?.enabled;
  };

  // Display feature toggles (preserve backward-compatible filtering when undefined in minimal fixtures)
  const definedFeatures = DAY2_FEATURE_DEFS.map((def) => ({
    ...def,
    value: readToggleEnabled(def.key),
  }));
  const displayFeatures = definedFeatures.some((f) => f.value !== undefined)
    ? [
        ...definedFeatures.filter((f) => f.value !== undefined),
        ...(spec.wholeCluster !== undefined
          ? [{ key: 'wholeCluster' as const, label: 'Whole Cluster', value: Boolean(spec.wholeCluster), day2Editable: false }]
          : []),
      ]
    : definedFeatures.map((f) => ({ ...f, value: false }));

  const hasDirtyToggles = (Object.keys(draftToggles) as FeatureToggleKey[]).some(
    (featureName) => {
      const currentVal = Boolean(readToggleEnabled(featureName));
      return draftToggles[featureName] !== currentVal;
    },
  );

  const handleApplyToggles = async () => {
    if (!clusterId || !effectiveCanWrite || !resource.metadata?.name) return;
    const isLegacy23Telemetry =
      spec.telemetry === undefined &&
      (spec.metricSubsystem !== undefined ||
        spec.loggingSubsystem !== undefined);
    const use24Telemetry =
      spec.telemetry !== undefined ||
      (!isLegacy23Telemetry &&
        (resource.kind === 'CNEInstance' ||
          Boolean(
            resource.apiVersion?.includes('k8s.f5.com') ||
              spec.manifestVersion ||
              spec.dataPlane ||
              spec.storage ||
              spec.registry ||
              spec.license,
          )));

    const specPatch: Record<string, JsonValue> = {};
    const telemetryPatch: Record<string, JsonValue> = {};
    let changedCount = 0;

    for (const [rawField, nextVal] of Object.entries(draftToggles)) {
      const featureName = rawField as FeatureToggleKey;
      if (nextVal !== Boolean(readToggleEnabled(featureName))) {
        changedCount += 1;
        if (
          use24Telemetry &&
          (featureName === 'metricSubsystem' ||
            featureName === 'loggingSubsystem')
        ) {
          telemetryPatch[featureName] = { enabled: nextVal };
        } else {
          specPatch[featureName] = { enabled: nextVal };
        }
      }
    }
    if (Object.keys(telemetryPatch).length > 0) {
      specPatch.telemetry = telemetryPatch;
    }
    if (changedCount === 0) {
      setMode('display');
      return;
    }

    setIsPatching(true);
    try {
      await api.patchK8sResource(
        clusterId,
        'cneinstance',
        resource.metadata.name,
        {
          namespace: resource.metadata.namespace,
          patch_type: 'merge',
          patch_data: { spec: specPatch },
        },
      );
      notify.success(
        'CNEInstance feature toggles updated',
        `${changedCount} Day-2 toggle(s) patched on ${resource.metadata.name}`,
        { category: 'cluster' },
      );
      setDraftToggles({});
      setMode('display');
      queryClient.invalidateQueries({ queryKey: ['bnk-resources'] });
      refreshBnkData(queryClient, clusterId);
    } catch (err: unknown) {
      const parsed = parseApiError(err);
      notify.error('Failed to patch CNEInstance', parsed.message, {
        category: 'cluster',
      });
    } finally {
      setIsPatching(false);
    }
  };

  // Extract 2.4 advanced env vars (supports object map OR [{name, value}] array)
  const normalizeEnvMap = (raw: unknown): Array<[string, string]> => {
    if (!raw) return [];
    if (Array.isArray(raw)) {
      return raw
        .filter((e) => e && typeof e === 'object' && 'name' in e)
        .map((e: { name: string; value?: unknown }) => [
          e.name,
          String(e.value ?? ''),
        ]);
    }
    if (typeof raw === 'object') {
      return Object.entries(raw as Record<string, unknown>).map(([k, v]) => [
        k,
        String(v ?? ''),
      ]);
    }
    return [];
  };

  const tmmEnvEntries = [
    ...normalizeEnvMap(spec.advanced?.tmm?.env),
    ...normalizeEnvMap(spec.tmmEnv),
  ];
  const controllerEnvEntries = normalizeEnvMap(
    spec.advanced?.cneController?.env ?? spec.advanced?.controller?.env,
  );
  const networkAttachments: unknown[] =
    spec.networkAttachments || spec.vlanInterfaces || [];
  const dataPlane = spec.dataPlane || {};
  const storage = spec.storage || {};
  const registryCfg = spec.registry || {};
  const licenseCfg = spec.license || {};

  const bomComponents = linkedManifest
    ? ((linkedManifest.spec?.components ??
        linkedManifest.spec?.charts ??
        linkedManifest.spec?.helmCharts ??
        linkedManifest.spec?.helm_charts ??
        linkedManifest.status?.components ??
        []) as Array<Record<string, unknown>>)
    : [];
  const bomImages = linkedManifest
    ? ((linkedManifest.spec?.images ??
        linkedManifest.spec?.dockerImages ??
        linkedManifest.spec?.docker_images ??
        linkedManifest.status?.images ??
        []) as unknown[])
    : [];

  return (
    <div className="space-y-4">
      <Tabs defaultValue="features" className="w-full">
        <TabsList className="grid w-full grid-cols-3">
          <TabsTrigger value="features">Features</TabsTrigger>
          <TabsTrigger value="config">Config & BOM</TabsTrigger>
          <TabsTrigger value="status">Status</TabsTrigger>
        </TabsList>

        <TabsContent value="features" className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-2xs text-muted-foreground">
              {mode === 'configure'
                ? 'Day-2 merge-patch controls'
                : 'Operational subsystem state'}
            </span>
            {effectiveCanWrite && clusterId ? (
              <div className="inline-flex items-center rounded-md border border-border p-0.5 bg-muted/40">
                <button
                  type="button"
                  onClick={() => {
                    setMode('display');
                    setDraftToggles({});
                  }}
                  className={`px-2 py-0.5 text-2xs rounded ${
                    mode === 'display'
                      ? 'bg-background text-foreground font-medium shadow-sm'
                      : 'text-muted-foreground'
                  }`}
                >
                  Display
                </button>
                <button
                  type="button"
                  onClick={() => setMode('configure')}
                  className={`px-2 py-0.5 text-2xs rounded inline-flex items-center gap-1 ${
                    mode === 'configure'
                      ? 'bg-background text-foreground font-medium shadow-sm'
                      : 'text-muted-foreground'
                  }`}
                >
                  <Settings2 className="h-2.5 w-2.5" />
                  Configure
                </button>
              </div>
            ) : !effectiveCanWrite ? (
              <Badge variant="outline" className="text-2xs gap-1 text-muted-foreground">
                <Lock className="h-2.5 w-2.5" />
                Read-only
              </Badge>
            ) : null}
          </div>

          <Section title="Feature Toggles">
            {mode === 'configure' && effectiveCanWrite && clusterId ? (
              <div className="space-y-2.5">
                {DAY2_FEATURE_DEFS.filter((d) => d.day2Editable).map((def) => {
                  const currentEnabled = Boolean(readToggleEnabled(def.key));
                  const checked =
                    def.key in draftToggles
                      ? draftToggles[def.key]
                      : currentEnabled;
                  return (
                    <div
                      key={def.key}
                      className="flex items-center justify-between gap-2"
                    >
                      <span className="text-muted-foreground">{def.label}:</span>
                      <Switch
                        aria-label={`Toggle ${def.label}`}
                        checked={checked}
                        disabled={isPatching}
                        onCheckedChange={(val) =>
                          setDraftToggles((prev) => ({
                            ...prev,
                            [def.key]: val,
                          }))
                        }
                      />
                    </div>
                  );
                })}
                <div className="pt-2 border-t border-border flex items-center justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs"
                    disabled={isPatching}
                    onClick={() => {
                      setDraftToggles({});
                      setMode('display');
                    }}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    className="h-7 text-xs"
                    disabled={!hasDirtyToggles || isPatching}
                    onClick={handleApplyToggles}
                  >
                    {isPatching && (
                      <Loader2 className="h-3 w-3 mr-1.5 animate-spin" />
                    )}
                    Apply Changes
                  </Button>
                </div>
              </div>
            ) : (
              displayFeatures.map((f, idx) => (
                <div key={idx} className="flex items-center justify-between">
                  <span className="text-muted-foreground">{f.label}:</span>
                  {f.value ? (
                    <Badge variant="success" className="text-2xs">
                      <CheckCircle2 className="h-2.5 w-2.5 mr-1" />
                      Enabled
                    </Badge>
                  ) : (
                    <Badge variant="outline" className="text-2xs">
                      Disabled
                    </Badge>
                  )}
                </div>
              ))
            )}
          </Section>

          {(manifestRefName || linkedManifest || desiredVersion) && (
            <Section title="CNEManifest & Release BOM">
              <InfoRow
                label="Manifest Ref"
                value={
                  manifestRefName ||
                  linkedManifest?.metadata?.name ||
                  linkedManifest?.name ||
                  (spec.manifestVersion ? `bnk-${spec.manifestVersion}` : undefined)
                }
                mono
              />
              <InfoRow
                label="Release Version"
                value={
                  linkedManifest?.spec?.version ??
                  spec.manifestVersion ??
                  spec.version ??
                  status.version ??
                  status.manifestVersion
                }
                mono
              />
              {linkedManifest && (
                <>
                  <InfoRow label="BOM Charts" value={bomComponents.length} />
                  <InfoRow label="BOM Images" value={bomImages.length} />
                </>
              )}
              {onNavigateView && (
                <div className="pt-1">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-7 text-2xs w-full gap-1.5"
                    onClick={() => onNavigateView('cnemanifest')}
                  >
                    <Layers className="h-3 w-3" />
                    Inspect CNEManifest BOM
                  </Button>
                </div>
              )}
            </Section>
          )}
        </TabsContent>

        <TabsContent value="config" className="space-y-3">
          <Section title="Instance & Platform (16-Field Spec)">
            <InfoRow
              label="Namespace"
              value={resource.metadata?.namespace}
              mono
            />
            <InfoRow
              label="Age"
              value={formatAge(resource.metadata?.creationTimestamp)}
            />
            <InfoRow
              label="Manifest"
              value={
                manifestRefName ||
                linkedManifest?.metadata?.name ||
                linkedManifest?.name ||
                spec.manifestVersion ||
                spec.version
              }
              mono
            />
            <InfoRow
              label="Container Platform"
              value={spec.containerPlatform}
            />
            <InfoRow
              label="Data Plane Mode"
              value={dataPlane.type ?? dataPlane.mode ?? spec.dataplaneMode}
            />
            <InfoRow
              label="TMM Replicas"
              value={dataPlane.replicas ?? spec.tmmReplicas ?? status.readyReplicas}
            />
            <InfoRow
              label="Hugepages"
              value={dataPlane.hugepages ?? dataPlane.resources?.hugepages}
              mono
            />
            <InfoRow
              label="Debug Sidecar"
              value={
                dataPlane.debugSidecar !== undefined
                  ? Boolean(dataPlane.debugSidecar)
                  : undefined
              }
            />
            <InfoRow
              label="Storage Class"
              value={storage.storageClassName ?? spec.storageClassName}
              mono
            />
            <InfoRow label="Storage Size" value={storage.size} mono />
            <InfoRow
              label="Image Registry"
              value={
                typeof registryCfg === 'string'
                  ? registryCfg
                  : registryCfg.url ?? registryCfg.repository ?? spec.imageRepository
              }
              mono
            />
            <InfoRow
              label="Pull Secrets"
              value={
                spec.imagePullSecrets ??
                (typeof registryCfg === 'object'
                  ? registryCfg.imagePullSecrets
                  : undefined)
              }
              mono
            />
            <InfoRow
              label="License / JWT"
              value={
                licenseCfg.secretName ??
                licenseCfg.jwtSecret ??
                spec.jwtSecret ??
                status.licenseStatus
              }
              mono
            />
            <InfoRow label="Status Phase" value={status.phase ?? status.state} />
            <InfoRow
              label="Observed Generation"
              value={status.observedGeneration}
            />
          </Section>

          {networkAttachments.length > 0 && (
            <Section title={`Network Attachments (${networkAttachments.length})`}>
              {networkAttachments.map((na, idx) => (
                <div key={idx} className="flex items-center gap-2">
                  <Network className="h-3 w-3 text-info shrink-0" />
                  <code className="font-mono text-foreground/80 break-all">
                    {typeof na === 'string'
                      ? na
                      : String(
                          (na as Record<string, unknown>).name ??
                            JSON.stringify(na),
                        )}
                  </code>
                </div>
              ))}
            </Section>
          )}

          {tmmEnvEntries.length > 0 && (
            <Section title="TMM Environment (advanced.tmm.env)">
              {tmmEnvEntries.map(([key, val]) => (
                <InfoRow key={key} label={key} value={val} mono />
              ))}
            </Section>
          )}

          {controllerEnvEntries.length > 0 && (
            <Section title="Controller Environment (advanced.cneController.env)">
              {controllerEnvEntries.map(([key, val]) => (
                <InfoRow key={key} label={key} value={val} mono />
              ))}
            </Section>
          )}
        </TabsContent>

        <TabsContent value="status">
          <ConditionsTab conditions={conditions} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
