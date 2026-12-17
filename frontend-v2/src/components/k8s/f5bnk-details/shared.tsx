/* eslint-disable react-refresh/only-export-components */
/**
 * Shared helpers, types, and sub-components used across F5 BNK detail panels.
 */

import {
  CheckCircle2,
  XCircle,
  AlertCircle,
  Clock,
  Globe,
  Layers,
  Network,
  Route,
  Shield,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { formatAge } from '@/lib/time-utils';
import { cn } from '@/lib/utils';
import type { K8sResource, K8sCondition } from '@/types';

// ─── Shared Helpers ────────────────────────────────────────────────────

export function getConditionIcon(status: string) {
  switch (status?.toLowerCase()) {
    case 'true':
      return <CheckCircle2 className="h-4 w-4 text-success" />;
    case 'false':
      return <XCircle className="h-4 w-4 text-destructive" />;
    case 'unknown':
      return <AlertCircle className="h-4 w-4 text-warning" />;
    default:
      return <Clock className="h-4 w-4 text-muted-foreground" />;
  }
}

export function getConditionColor(status: string) {
  switch (status?.toLowerCase()) {
    case 'true':
      return 'text-success';
    case 'false':
      return 'text-destructive';
    case 'unknown':
      return 'text-warning';
    default:
      return 'text-muted-foreground';
  }
}

export interface DetailPanelProps {
  resource: K8sResource;
  onNavigateView?: (viewKey: string) => void;
  clusterId?: number;
  canWrite?: boolean;
}

export interface ScopedCondition extends K8sCondition {
  scopeLabel?: string;
}

function formatRefSummary(obj: Record<string, unknown>): string {
  if (typeof obj.name === 'string') {
    const prefix = typeof obj.kind === 'string' ? `${obj.kind}/` : '';
    const ns = typeof obj.namespace === 'string' ? `${obj.namespace}/` : '';
    return `${prefix}${ns}${obj.name}`;
  }
  if (typeof obj.address === 'string' || typeof obj.host === 'string') {
    const host = (obj.address ?? obj.host) as string;
    return obj.port !== undefined ? `${host}:${String(obj.port)}` : host;
  }
  const pairs = Object.entries(obj)
    .filter(([, v]) => v !== undefined && v !== null && typeof v !== 'object')
    .slice(0, 4)
    .map(([k, v]) => `${k}=${String(v)}`);
  return pairs.length > 0 ? pairs.join(', ') : 'configured';
}

export function formatDisplayValue(value: unknown): string {
  if (value === undefined || value === null || value === '') return '';
  if (
    typeof value === 'string' ||
    typeof value === 'number' ||
    typeof value === 'boolean'
  ) {
    return String(value);
  }
  if (Array.isArray(value)) {
    if (value.length === 0) return '';
    if (value.every((v) => typeof v !== 'object' || v === null)) {
      return value.map((v) => String(v)).join(', ');
    }
    return value
      .slice(0, 4)
      .map((v) =>
        v && typeof v === 'object'
          ? formatRefSummary(v as Record<string, unknown>)
          : String(v),
      )
      .join(', ');
  }
  if (typeof value === 'object') {
    return formatRefSummary(value as Record<string, unknown>);
  }
  return String(value);
}

/**
 * Extract conditions from top-level `status.conditions` as well as Gateway API / BNK 2.4
 * `status.ancestors[]`, `status.descendants[]`, and `status.parents[]`.
 */
export function extractResourceConditions(
  resource: K8sResource,
): ScopedCondition[] {
  const status = (resource.status ?? {}) as Record<string, unknown>;
  const out: ScopedCondition[] = [];

  if (Array.isArray(status.conditions)) {
    for (const c of status.conditions as K8sCondition[]) {
      if (c && typeof c.type === 'string') out.push(c);
    }
  }

  const pushScoped = (
    entries: unknown,
    refField: string,
    fallbackPrefix: string,
  ) => {
    if (!Array.isArray(entries)) return;
    for (const entry of entries as Array<Record<string, unknown>>) {
      if (!entry || !Array.isArray(entry.conditions)) continue;
      const ref = (entry[refField] ?? entry) as Record<string, unknown>;
      const refLabel =
        typeof ref?.name === 'string'
          ? `${typeof ref.kind === 'string' ? `${ref.kind}/` : ''}${ref.name}`
          : typeof entry.controllerName === 'string'
            ? entry.controllerName
            : fallbackPrefix;
      for (const c of entry.conditions as K8sCondition[]) {
        if (c && typeof c.type === 'string') {
          out.push({ ...c, scopeLabel: refLabel });
        }
      }
    }
  };

  pushScoped(status.ancestors, 'ancestorRef', 'ancestor');
  pushScoped(status.descendants, 'descendantRef', 'descendant');
  pushScoped(status.parents, 'parentRef', 'parent');

  return out;
}

const PRIMARY_STATUS_CONDITION_TYPES = new Set([
  'Ready',
  'Programmed',
  'Accepted',
  'Available',
  'Valid',
  'Installed',
  'Reconciled',
  'Synced',
]);

function isPrimaryConditionType(type: string): boolean {
  return (
    PRIMARY_STATUS_CONDITION_TYPES.has(type) || type.endsWith('Available')
  );
}

/**
 * Derive normalized table/badge status across `status.conditions`, `ancestors[]`,
 * `descendants[]`, and `parents[]`.
 */
export function deriveResourceStatus(
  resource: K8sResource,
): 'Ready' | 'Failed' | 'Unknown' | 'N/A' {
  const allConditions = extractResourceConditions(resource);
  const primary = allConditions.filter((c) => isPrimaryConditionType(c.type));
  const pool = primary.length > 0 ? primary : allConditions;

  if (pool.length > 0) {
    if (pool.some((c) => c.status === 'False')) return 'Failed';
    if (pool.some((c) => c.status === 'True')) return 'Ready';
    if (pool.some((c) => c.status === 'Unknown')) return 'Unknown';
  }

  const status = (resource.status ?? {}) as Record<string, unknown>;
  const phase = String(status.phase ?? status.state ?? '').toLowerCase();
  if (
    phase === 'ready' ||
    phase === 'active' ||
    phase === 'programmed' ||
    phase === 'accepted' ||
    phase === 'valid' ||
    phase === 'succeeded'
  ) {
    return 'Ready';
  }
  if (phase === 'failed' || phase === 'error' || phase === 'invalid') {
    return 'Failed';
  }
  return 'N/A';
}

export function InfoRow({
  label,
  value,
  mono = false,
}: {
  label: string;
  value: unknown;
  mono?: boolean;
}) {
  const rendered = formatDisplayValue(value);
  if (!rendered) return null;
  return (
    <div className="flex justify-between items-start gap-2">
      <span className="text-muted-foreground shrink-0">{label}:</span>
      {mono ? (
        <code className="font-mono text-right text-foreground/80 break-all">
          {rendered}
        </code>
      ) : (
        <span className="text-right text-foreground/80 break-words">
          {rendered}
        </span>
      )}
    </div>
  );
}

export function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div className="p-3 rounded-lg bg-muted/50">
      <h4 className="text-xs font-semibold mb-2">{title}</h4>
      <div className="space-y-1.5 text-xs">{children}</div>
    </div>
  );
}

export function ConditionsTab({
  conditions,
}: {
  conditions: ScopedCondition[];
}) {
  if (!conditions || conditions.length === 0) {
    return (
      <div className="p-6 text-center rounded-lg bg-muted/50">
        <AlertCircle className="h-8 w-8 mx-auto mb-2 opacity-50" />
        <p className="text-xs text-muted-foreground">
          No status conditions available
        </p>
      </div>
    );
  }
  return (
    <div className="space-y-3">
      {conditions.map((condition: ScopedCondition, idx: number) => (
        <div
          key={idx}
          className="p-3 rounded-lg border bg-muted/50 border-border"
        >
          <div className="flex items-center justify-between gap-2 mb-2">
            <div className="flex items-center gap-2">
              {getConditionIcon(condition.status)}
              <span
                className={cn(
                  'font-medium text-sm',
                  getConditionColor(condition.status),
                )}
              >
                {condition.type}
              </span>
            </div>
            {condition.scopeLabel && (
              <Badge variant="outline" className="text-2xs font-mono">
                {condition.scopeLabel}
              </Badge>
            )}
          </div>
          <div className="space-y-1 text-xs">
            <div className="flex justify-between">
              <span className="text-muted-foreground">Status:</span>
              <span
                className={cn(
                  'font-medium',
                  getConditionColor(condition.status),
                )}
              >
                {condition.status}
              </span>
            </div>
            {condition.reason && (
              <div className="flex justify-between">
                <span className="text-muted-foreground">Reason:</span>
                <span className="text-foreground/80">{condition.reason}</span>
              </div>
            )}
            {condition.message && (
              <div className="mt-2">
                <p className="text-xs text-muted-foreground">
                  {condition.message}
                </p>
              </div>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}

function humanizeFieldKey(key: string): string {
  return key
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

/**
 * Compact, schema/table-driven detail renderer for BNK 2.4.3 & Zero-Trust Access CRDs,
 * plus upgraded 2.4 structures on SecPolicy, F5BigLogHslpub (v2), Infra, IPAM, and CNEManifest.
 */
export function Bnk24ResourceDetail({ resource }: DetailPanelProps) {
  const spec = (resource.spec ?? {}) as Record<string, unknown>;
  const status = (resource.status ?? {}) as Record<string, unknown>;
  const conditions = extractResourceConditions(resource);
  const kind = resource.kind || '';

  // Dedicated CNEManifest BOM view
  if (kind === 'CNEManifest') {
    const components = Array.isArray(spec.components)
      ? (spec.components as Array<Record<string, unknown>>)
      : Array.isArray(spec.charts)
        ? (spec.charts as Array<Record<string, unknown>>)
        : Array.isArray(status.components)
          ? (status.components as Array<Record<string, unknown>>)
          : [];
    const images = Array.isArray(spec.images)
      ? (spec.images as Array<Record<string, unknown> | string>)
      : Array.isArray(status.images)
        ? (status.images as Array<Record<string, unknown> | string>)
        : [];
    return (
      <div className="space-y-4">
        <Tabs defaultValue="bom" className="w-full">
          <TabsList className="grid w-full grid-cols-2">
            <TabsTrigger value="bom">Release BOM</TabsTrigger>
            <TabsTrigger value="status">Status</TabsTrigger>
          </TabsList>
          <TabsContent value="bom" className="space-y-3">
            <Section title="Manifest Summary">
              <InfoRow
                label="Version"
                value={spec.version ?? spec.releaseVersion ?? status.version}
                mono
              />
              <InfoRow label="Charts / Components" value={components.length} />
              <InfoRow label="Container Images" value={images.length} />
              <InfoRow
                label="Age"
                value={formatAge(resource.metadata?.creationTimestamp)}
              />
            </Section>
            {components.length > 0 && (
              <Section title={`Components (${components.length})`}>
                {components.map((comp, idx) => (
                  <div
                    key={idx}
                    className="flex items-center justify-between gap-2 p-1.5 rounded border bg-background/50"
                  >
                    <code className="font-mono text-foreground/90">
                      {String(comp.name ?? comp.chart ?? `component-${idx + 1}`)}
                    </code>
                    <Badge variant="outline" className="text-2xs font-mono">
                      {String(comp.version ?? comp.tag ?? 'latest')}
                    </Badge>
                  </div>
                ))}
              </Section>
            )}
            {images.length > 0 && (
              <Section title={`Images (${images.length})`}>
                {images.slice(0, 20).map((img, idx) => {
                  const text =
                    typeof img === 'string'
                      ? img
                      : `${String(img.name ?? img.repository ?? 'image')}:${String(img.tag ?? img.version ?? 'latest')}`;
                  return (
                    <div
                      key={idx}
                      className="p-1.5 rounded border bg-background/50 font-mono text-2xs break-all text-foreground/80"
                    >
                      {text}
                    </div>
                  );
                })}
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

  // Dedicated F5BigLogHslpub (v1 + v2 nested syslog/pool)
  if (kind === 'F5BigLogHslpub') {
    const syslogList = Array.isArray(spec.syslog)
      ? (spec.syslog as Array<Record<string, unknown>>)
      : [];
    const poolList = Array.isArray(spec.pool)
      ? (spec.pool as Array<Record<string, unknown>>)
      : [];
    return (
      <div className="space-y-4">
        <Tabs defaultValue="summary" className="w-full">
          <TabsList className="grid w-full grid-cols-2">
            <TabsTrigger value="summary">Summary</TabsTrigger>
            <TabsTrigger value="status">Status</TabsTrigger>
          </TabsList>
          <TabsContent value="summary" className="space-y-3">
            <Section title="HSL Publisher">
              <InfoRow label="API Version" value={resource.apiVersion} mono />
              <InfoRow
                label="Namespace"
                value={resource.metadata?.namespace}
                mono
              />
              <InfoRow
                label="Age"
                value={formatAge(resource.metadata?.creationTimestamp)}
              />
              <InfoRow label="Protocol" value={spec.protocol ?? spec.proto} />
              {!Array.isArray(spec.pool) && (
                <InfoRow label="Pool" value={spec.pool} mono />
              )}
              <InfoRow label="Address" value={spec.address ?? spec.host} mono />
              <InfoRow label="Port" value={spec.port} mono />
            </Section>
            {syslogList.length > 0 && (
              <Section title={`Syslog Destinations (${syslogList.length})`}>
                {syslogList.map((entry, idx) => (
                  <div
                    key={idx}
                    className="p-2 rounded border bg-background/50 space-y-1"
                  >
                    <InfoRow label="Name" value={entry.name} mono />
                    <InfoRow label="Format" value={entry.format} mono />
                    <InfoRow label="Protocol" value={entry.protocol} />
                    <InfoRow label="Pool" value={entry.pool} mono />
                  </div>
                ))}
              </Section>
            )}
            {poolList.length > 0 && (
              <Section title={`Log Pools (${poolList.length})`}>
                {poolList.map((p, idx) => (
                  <div
                    key={idx}
                    className="p-2 rounded border bg-background/50 space-y-1"
                  >
                    <InfoRow label="Pool" value={p.name} mono />
                    <InfoRow label="Distribution" value={p.distribution} />
                    <InfoRow
                      label="Members"
                      value={p.members ?? p.endpoints}
                      mono
                    />
                  </div>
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

  // Generic structured 2.4 renderer (handles targetRefs, extensionRefs,Infra, IPAM, AI Gateway, Access, BGP, Settings)
  const targetRefs = Array.isArray(spec.targetRefs)
    ? (spec.targetRefs as Array<Record<string, unknown>>)
    : spec.targetRef && typeof spec.targetRef === 'object'
      ? [spec.targetRef as Record<string, unknown>]
      : [];
  const extensionRefs = Array.isArray(spec.extensionRefs)
    ? (spec.extensionRefs as Array<Record<string, unknown>>)
    : [];

  const scalarEntries: Array<[string, unknown]> = [];
  const nestedSections: Array<[string, unknown]> = [];

  for (const [k, v] of Object.entries(spec)) {
    if (k === 'targetRefs' || k === 'targetRef' || k === 'extensionRefs') {
      continue;
    }
    if (v === undefined || v === null || v === '') continue;
    if (
      typeof v === 'string' ||
      typeof v === 'number' ||
      typeof v === 'boolean' ||
      (Array.isArray(v) && v.every((item) => typeof item !== 'object'))
    ) {
      scalarEntries.push([k, v]);
    } else {
      nestedSections.push([k, v]);
    }
  }

  return (
    <div className="space-y-4">
      <Tabs defaultValue="summary" className="w-full">
        <TabsList className="grid w-full grid-cols-2">
          <TabsTrigger value="summary">Summary</TabsTrigger>
          <TabsTrigger value="status">
            Status{conditions.length > 0 ? ` (${conditions.length})` : ''}
          </TabsTrigger>
        </TabsList>

        <TabsContent value="summary" className="space-y-3">
          <Section title={`${kind || 'Resource'} Overview`}>
            <InfoRow label="API Version" value={resource.apiVersion} mono />
            <InfoRow
              label="Namespace"
              value={resource.metadata?.namespace || 'cluster-wide'}
              mono
            />
            <InfoRow
              label="Age"
              value={formatAge(resource.metadata?.creationTimestamp)}
            />
            {scalarEntries.map(([k, v]) => (
              <InfoRow
                key={k}
                label={humanizeFieldKey(k)}
                value={v}
                mono={
                  typeof v === 'string' &&
                  (k.toLowerCase().includes('name') ||
                    k.toLowerCase().includes('ip') ||
                    k.toLowerCase().includes('cidr') ||
                    k.toLowerCase().includes('url') ||
                    k.toLowerCase().includes('endpoint') ||
                    k.toLowerCase().includes('host') ||
                    k.toLowerCase().includes('secret') ||
                    k.toLowerCase().includes('model'))
                }
              />
            ))}
          </Section>

          {targetRefs.length > 0 && (
            <Section title={`Target Attachments (${targetRefs.length})`}>
              {targetRefs.map((ref, idx) => (
                <div
                  key={idx}
                  className="flex flex-wrap items-center justify-between gap-2 p-1.5 rounded border bg-background/50"
                >
                  <div className="flex items-center gap-1.5">
                    <Globe className="h-3 w-3 text-info shrink-0" />
                    <code className="font-mono text-foreground/90">
                      {ref.kind ? `${String(ref.kind)}/` : ''}
                      {String(ref.name ?? 'target')}
                    </code>
                  </div>
                  {ref.sectionName ? (
                    <Badge variant="outline" className="text-2xs font-mono">
                      listener: {String(ref.sectionName)}
                    </Badge>
                  ) : ref.group ? (
                    <span className="text-2xs text-muted-foreground font-mono">
                      {String(ref.group)}
                    </span>
                  ) : null}
                </div>
              ))}
            </Section>
          )}

          {extensionRefs.length > 0 && (
            <Section title={`Extension References (${extensionRefs.length})`}>
              {extensionRefs.map((ext, idx) => (
                <div
                  key={idx}
                  className="flex flex-wrap items-center justify-between gap-2 p-1.5 rounded border bg-background/50"
                >
                  <div className="flex items-center gap-1.5">
                    <Shield className="h-3 w-3 text-primary shrink-0" />
                    <code className="font-mono text-foreground/90">
                      {String(ext.name ?? 'extension')}
                    </code>
                  </div>
                  <Badge variant="outline" className="text-2xs font-mono">
                    {String(ext.kind ?? ext.group ?? 'Extension')}
                  </Badge>
                </div>
              ))}
            </Section>
          )}

          {nestedSections.map(([sectionKey, sectionVal]) => {
            if (Array.isArray(sectionVal)) {
              if (sectionVal.length === 0) return null;
              return (
                <Section
                  key={sectionKey}
                  title={`${humanizeFieldKey(sectionKey)} (${sectionVal.length})`}
                >
                  {sectionVal.slice(0, 15).map((entry, idx) => {
                    if (!entry || typeof entry !== 'object') {
                      return (
                        <div key={idx} className="font-mono text-foreground/80">
                          {String(entry)}
                        </div>
                      );
                    }
                    const obj = entry as Record<string, unknown>;
                    const title =
                      obj.name ?? obj.host ?? obj.destination ?? obj.cidr;
                    return (
                      <div
                        key={idx}
                        className="p-2 rounded border bg-background/50 space-y-1"
                      >
                        {title !== undefined && (
                          <div className="flex items-center gap-1.5 font-mono font-medium text-foreground/90">
                            {sectionKey.toLowerCase().includes('route') ? (
                              <Route className="h-3 w-3 text-muted-foreground" />
                            ) : sectionKey.toLowerCase().includes('vrf') ? (
                              <Layers className="h-3 w-3 text-muted-foreground" />
                            ) : (
                              <Network className="h-3 w-3 text-info" />
                            )}
                            <span>{String(title)}</span>
                          </div>
                        )}
                        {Object.entries(obj)
                          .filter(
                            ([ek, ev]) =>
                              ek !== 'name' &&
                              ev !== undefined &&
                              ev !== null &&
                              ev !== '',
                          )
                          .slice(0, 6)
                          .map(([ek, ev]) => (
                            <InfoRow
                              key={ek}
                              label={humanizeFieldKey(ek)}
                              value={ev}
                              mono={typeof ev === 'string'}
                            />
                          ))}
                      </div>
                    );
                  })}
                </Section>
              );
            }

            if (sectionVal && typeof sectionVal === 'object') {
              const entries = Object.entries(
                sectionVal as Record<string, unknown>,
              ).filter(([, ev]) => ev !== undefined && ev !== null && ev !== '');
              if (entries.length === 0) return null;
              return (
                <Section
                  key={sectionKey}
                  title={humanizeFieldKey(sectionKey)}
                >
                  {entries.map(([ek, ev]) => (
                    <InfoRow
                      key={ek}
                      label={humanizeFieldKey(ek)}
                      value={ev}
                      mono={typeof ev === 'string'}
                    />
                  ))}
                </Section>
              );
            }
            return null;
          })}
        </TabsContent>

        <TabsContent value="status">
          <ConditionsTab conditions={conditions} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
