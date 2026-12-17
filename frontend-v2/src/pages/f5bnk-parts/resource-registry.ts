/**
 * F5 BNK Resource Registry
 *
 * Maps resource.kind → detail component, context menu actions, and icon.
 * Replaces the 24-branch if/else chain and 17 conditional dropdown items
 * in the original F5BNK.tsx with a single registry lookup.
 */

import type { ComponentType } from 'react';
import type { LucideIcon } from 'lucide-react';
import type { K8sResource } from '@/types/kubernetes';
import {
  Shield, Globe, Route, Network, Server, Activity, Settings,
  Code, ShieldAlert, FileText, Map, Eye, Layers, Cpu, Database, Bot, Lock, KeyRound,
} from 'lucide-react';

// Detail panel components
import { GatewayDetail } from '@/components/k8s/GatewayDetail';
import { HTTPRouteDetail } from '@/components/k8s/HTTPRouteDetail';
import {
  VlanDetail,
  FirewallPolicyDetail,
  SecurityPolicyDetail,
  NetworkPolicyDetail,
  iRuleDetail as IRuleDetailPanel,
  SnatPoolDetail,
  AddressListDetail,
  PortListDetail,
  CNEInstanceDetail,
  StaticRouteDetail,
  EgressDetail,
  LogProfileDetail,
  GlobalOptionsDetail,
  DdosGlobalDetail,
  GatewayClassDetail,
  L4RouteDetail,
  BnkGatewayDetail,
  FirewallRuleListDetail,
  ServiceDetail,
  InfraDetail,
  GatewaySettingsDetail,
  EgressGatewayDetail,
  F5EPPDetail,
  InferencePoolDetail,
} from '@/components/k8s/f5bnk-details';
import {
  Bnk24ResourceDetail,
  type DetailPanelProps,
} from '@/components/k8s/f5bnk-details/shared';
import { getResourceTypeKey as baseGetResourceTypeKey } from './resource-type-key';

import { VIEW_POLICY_MAP, VIEW_AI_ANALYZERS } from './bnk-constants';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type { DetailPanelProps };

/**
 * A context action for a resource kind.
 * - `navigate` means "switch the sidebar to this view"
 * - `select` means "select this resource in the detail panel"
 * - `dialog` means "open a specific dialog"
 */
export interface ResourceContextAction {
  label: string;
  icon: LucideIcon;
  type: 'navigate' | 'select' | 'dialog';
  /** For 'navigate': the view key to switch to */
  targetView?: string;
  /** For 'dialog': which dialog to open */
  dialogKey?: string;
}

export interface ResourceRegistryEntry {
  /** Detail panel component (or null for fallback) */
  detailComponent: ComponentType<DetailPanelProps> | null;
  /** Context-specific dropdown actions */
  contextActions: ResourceContextAction[];
  /** Icon for this resource kind */
  icon: LucideIcon;
}

// ---------------------------------------------------------------------------
// Registry Data
// ---------------------------------------------------------------------------

const registry: Record<string, ResourceRegistryEntry> = {
  Gateway: {
    detailComponent: GatewayDetail,
    contextActions: [
      { label: 'View Policies', icon: Shield, type: 'navigate', targetView: VIEW_POLICY_MAP },
    ],
    icon: Globe,
  },
  HTTPRoute: {
    detailComponent: HTTPRouteDetail,
    contextActions: [
      { label: 'View Route Details', icon: Activity, type: 'select' },
    ],
    icon: Route,
  },
  GatewayClass: {
    detailComponent: GatewayClassDetail,
    contextActions: [],
    icon: Shield,
  },
  F5SPKVlan: {
    detailComponent: VlanDetail,
    contextActions: [
      { label: 'View Configuration', icon: Server, type: 'select' },
    ],
    icon: Network,
  },
  F5BigFwPolicy: {
    detailComponent: FirewallPolicyDetail,
    contextActions: [
      { label: 'View Gateway Associations', icon: Globe, type: 'navigate', targetView: VIEW_POLICY_MAP },
    ],
    icon: Shield,
  },
  F5BigFwRulelist: {
    detailComponent: FirewallRuleListDetail,
    contextActions: [
      { label: 'View Rules', icon: Shield, type: 'select' },
    ],
    icon: Shield,
  },
  BNKSecPolicy: {
    detailComponent: SecurityPolicyDetail,
    contextActions: [
      { label: 'View Gateway Associations', icon: Globe, type: 'navigate', targetView: VIEW_POLICY_MAP },
    ],
    icon: Shield,
  },
  BNKNetPolicy: {
    detailComponent: NetworkPolicyDetail,
    contextActions: [
      { label: 'View Extensions', icon: Settings, type: 'select' },
    ],
    icon: Network,
  },
  F5BigCneIrule: {
    detailComponent: IRuleDetailPanel,
    contextActions: [
      { label: 'View iRule Code', icon: Code, type: 'dialog', dialogKey: 'irule-viewer' },
    ],
    icon: Code,
  },
  F5SPKSnatpool: {
    detailComponent: SnatPoolDetail,
    contextActions: [],
    icon: Server,
  },
  F5BigCneAddresslist: {
    detailComponent: AddressListDetail,
    contextActions: [],
    icon: Network,
  },
  F5BigCnePortlist: {
    detailComponent: PortListDetail,
    contextActions: [],
    icon: Network,
  },
  CNEInstance: {
    detailComponent: CNEInstanceDetail,
    contextActions: [
      { label: 'View Features & Config', icon: Server, type: 'select' },
    ],
    icon: Server,
  },
  F5SPKStaticRoute: {
    detailComponent: StaticRouteDetail,
    contextActions: [
      { label: 'View Configuration', icon: Server, type: 'select' },
    ],
    icon: Route,
  },
  F5SPKEgress: {
    detailComponent: EgressDetail,
    contextActions: [
      { label: 'View Egress Config', icon: Network, type: 'select' },
    ],
    icon: Network,
  },
  F5BigLogHslpub: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View Publisher Config', icon: Activity, type: 'select' },
    ],
    icon: Activity,
  },
  F5BigLogProfile: {
    detailComponent: LogProfileDetail,
    contextActions: [
      { label: 'View Log Config', icon: FileText, type: 'select' },
    ],
    icon: FileText,
  },
  F5BigGlobalOptions: {
    detailComponent: GlobalOptionsDetail,
    contextActions: [],
    icon: Settings,
  },
  F5SPKGlobalOptions: {
    detailComponent: GlobalOptionsDetail,
    contextActions: [],
    icon: Settings,
  },
  F5BigDdosGlobal: {
    detailComponent: DdosGlobalDetail,
    contextActions: [
      { label: 'View DDoS Config', icon: ShieldAlert, type: 'select' },
    ],
    icon: ShieldAlert,
  },
  L4Route: {
    detailComponent: L4RouteDetail,
    contextActions: [
      { label: 'View Backends', icon: Route, type: 'select' },
    ],
    icon: Route,
  },
  IPAMRange: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View Allocations', icon: Network, type: 'select' },
    ],
    icon: Network,
  },
  IPAM: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View Allocations', icon: Network, type: 'select' },
    ],
    icon: Network,
  },
  F5BnkGateway: {
    detailComponent: BnkGatewayDetail,
    contextActions: [
      { label: 'View IPAM Config', icon: Network, type: 'select' },
    ],
    icon: Globe,
  },
  F5BigAnalyzer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View AI Dashboard', icon: Activity, type: 'navigate', targetView: VIEW_AI_ANALYZERS },
    ],
    icon: Activity,
  },
  Analyzer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View AI Dashboard', icon: Activity, type: 'navigate', targetView: VIEW_AI_ANALYZERS },
    ],
    icon: Activity,
  },
  Service: {
    detailComponent: ServiceDetail,
    contextActions: [
      { label: 'View Service Details', icon: Server, type: 'select' },
    ],
    icon: Server,
  },
  Infra: {
    detailComponent: InfraDetail,
    contextActions: [
      { label: 'View Underlay Networks', icon: Layers, type: 'select' },
    ],
    icon: Layers,
  },
  GatewaySettings: {
    detailComponent: GatewaySettingsDetail,
    contextActions: [
      { label: 'View Ingress & SNAT Config', icon: Settings, type: 'select' },
    ],
    icon: Settings,
  },
  EgressGateway: {
    detailComponent: EgressGatewayDetail,
    contextActions: [
      { label: 'View Egress Steering', icon: Network, type: 'select' },
    ],
    icon: Network,
  },
  SecPolicy: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View Gateway Associations', icon: Globe, type: 'navigate', targetView: VIEW_POLICY_MAP },
    ],
    icon: Shield,
  },
  AppPolicy: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [
      { label: 'View Gateway Associations', icon: Globe, type: 'navigate', targetView: VIEW_POLICY_MAP },
    ],
    icon: Shield,
  },
  NetPolicy: {
    detailComponent: NetworkPolicyDetail,
    contextActions: [
      { label: 'View Extensions', icon: Settings, type: 'select' },
    ],
    icon: Network,
  },
  F5EPP: {
    detailComponent: F5EPPDetail,
    contextActions: [
      { label: 'View AI Dashboard', icon: Activity, type: 'navigate', targetView: VIEW_AI_ANALYZERS },
    ],
    icon: Activity,
  },
  InferencePool: {
    detailComponent: InferencePoolDetail,
    contextActions: [
      { label: 'View AI Dashboard', icon: Activity, type: 'navigate', targetView: VIEW_AI_ANALYZERS },
    ],
    icon: Cpu,
  },
  InferenceModelRewrite: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Route,
  },
  InferenceObjective: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Cpu,
  },
  InferencePoolImport: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Server,
  },
  F5BigPersistenceProfile: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Database,
  },
  CNEManifest: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [{ label: 'View Release BOM', icon: Layers, type: 'select' }],
    icon: Layers,
  },
  AIGatewayProfile: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Bot,
  },
  AITenant: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Layers,
  },
  AIModel: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Cpu,
  },
  AIProvider: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Server,
  },
  AICredential: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  AIGateway: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Globe,
  },
  ScrapeTemplate: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Activity,
  },
  ScrapeClass: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  Scrape: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: FileText,
  },
  Observer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Activity,
  },
  License: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: KeyRound,
  },
  GlobalRoutingConfig: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Route,
  },
  RoutingConfig: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Route,
  },
  RoutingTemplate: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: FileText,
  },
  Vrf: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Layers,
  },
  F5SPKVxlan: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Network,
  },
  F5BigGreTunnel: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Network,
  },
  F5VirtualServer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Globe,
  },
  Pool: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Server,
  },
  BackendTLSPolicy: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  F5BigClientSslSetting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  F5BigServerSslSetting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  F5BigHttpSetting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  F5BigHttp2Setting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  F5BigTcpSetting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  F5BigFastl4Setting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  F5BigUdpSetting: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Settings,
  },
  AccessPolicyManagement: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Shield,
  },
  F5BigAccessProfile: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Shield,
  },
  F5BigAccessAccessPolicy: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  F5BigAccessOauthServer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: KeyRound,
  },
  F5BigAccessOauthProvider: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: KeyRound,
  },
  F5BigAccessJwtConfig: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: KeyRound,
  },
  F5BigAccessSamlServer: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: Lock,
  },
  F5BigOauthJwkConfig: {
    detailComponent: Bnk24ResourceDetail,
    contextActions: [],
    icon: KeyRound,
  },
};

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

const DEFAULT_ENTRY: ResourceRegistryEntry = {
  detailComponent: null,
  contextActions: [],
  icon: Eye,
};

/**
 * Backend registry key for a fetched resource, handling BNK 2.4 group/kind aliases
 * (`L4Route` in `gateway.k8s.f5.com` -> `l4route_24`, `Pool` in `k8s.f5net.com` -> `f5pool`, etc.).
 */
export function getResourceTypeKey(
  resource: Pick<K8sResource, 'kind' | 'apiVersion'>,
): string {
  const base = baseGetResourceTypeKey(resource);
  if (base === 'pool' && resource.apiVersion?.startsWith('k8s.f5net.com/')) {
    return 'f5pool';
  }
  if (base === 'f5spkvxlan') return 'vxlan';
  if (base === 'f5biggretunnel') return 'gretunnel';
  return base;
}

/** Look up the full registry entry for a resource kind */
export function getRegistryEntry(kind: string): ResourceRegistryEntry {
  return registry[kind] ?? DEFAULT_ENTRY;
}

/** Get the detail component for a resource kind (null = use fallback) */
export function getDetailComponent(kind: string): ComponentType<DetailPanelProps> | null {
  return (registry[kind]?.detailComponent) ?? null;
}

/** Get the context-specific actions for a resource kind */
export function getContextActions(kind: string): ResourceContextAction[] {
  return registry[kind]?.contextActions ?? [];
}

/** Get the icon for a resource kind */
export function getResourceIcon(kind: string): LucideIcon {
  return registry[kind]?.icon ?? Eye;
}

/** Quick actions that appear in the detail panel (beyond Describe/Edit/Delete) */
export function getDetailQuickActions(kind: string): ResourceContextAction[] {
  const actions: ResourceContextAction[] = [];

  // iRule code viewer
  if (kind === 'F5BigCneIrule') {
    actions.push({ label: 'View Code', icon: Code, type: 'dialog', dialogKey: 'irule-viewer' });
  }

  // Policy map navigation for gateways and policies
  if (kind === 'Gateway' || kind === 'F5BigFwPolicy' || kind === 'BNKSecPolicy' || kind === 'SecPolicy') {
    actions.push({ label: 'Policy Map', icon: Map, type: 'navigate', targetView: VIEW_POLICY_MAP });
  }

  // AI dashboard navigation
  if (kind === 'F5BigAnalyzer' || kind === 'F5EPP' || kind === 'InferencePool') {
    actions.push({ label: 'AI Dashboard', icon: Activity, type: 'navigate', targetView: VIEW_AI_ANALYZERS });
  }

  return actions;
}
