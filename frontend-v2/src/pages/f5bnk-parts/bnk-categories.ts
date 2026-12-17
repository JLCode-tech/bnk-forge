/**
 * buildBnkCategories — merges the curated BNK category list with live CRD discovery.
 *
 * `bnkResourceCategories` is always the baseline (preserves curated ordering, special
 * VIEW_* entries, and icons).  Discovered CRDs are merged into matching static
 * categories by name, or appended as new categories.  Duplicate item keys are
 * deduplicated so discovery never double-renders a curated entry.
 *
 * Falls back to the static list unchanged when `crds` is empty (loading / unreachable).
 */

import {
  Activity,
  Cpu,
  FileText,
  Globe,
  KeyRound,
  Layers,
  Lock,
  Network,
  Route,
  Server,
  Settings,
  Shield,
} from "lucide-react";
import type { CRDInfo } from "@/hooks/useCrds";
import { bnkResourceCategories } from "./bnk-constants";

/**
 * API groups this page's curated categories actually populate from
 * (mirrors core/k8s_types.py ApiGroups). Passed to `useCrds`'s `group` filter
 * at the call site so the CRD fetch itself is scoped to F5/Gateway CRDs —
 * a generic cluster CRD (e.g. monitoring.coreos.com/ServiceMonitor) never
 * reaches `buildBnkCategories` and can't land in "Other" in the first place.
 */
export const BNK_CRD_GROUPS = [
  "gateway.networking.k8s.io", // Gateway API — Gateway, HTTPRoute, ReferenceGrant, BackendTLSPolicy
  "gateway.networking.x-k8s.io", // Experimental Gateway API (XBackendTrafficPolicy, XListenerSet)
  "k8s.f5net.com", // F5 BNK data-plane CRDs (default _f5_resource group)
  "k8s.f5.com", // FLO-managed CRDs (CNEInstance, CNEManifest, AIGateway, Observer, License, F5EPP)
  "gateway.k8s.f5.com", // BNK 2.4 Gateway API & Tenant (Infra, GatewaySettings, EgressGateway, SecPolicy, NetPolicy, AppPolicy)
  "gateway.k8s.f5net.com", // BNK 2.3 Gateway extensions (BNKSecPolicy, BNKNetPolicy, L4Route)
  "inference.k8s.f5.com", // BNK 2.4 AI Gateway (AIGatewayProfile, AITenant, AIModel, AIProvider, AICredential)
  "inference.networking.k8s.io", // GAIE (InferencePool, InferenceModelRewrite)
  "inference.networking.x-k8s.io", // Experimental GAIE (InferenceObjective, InferencePoolImport)
  "access.k8s.f5net.com", // BNK 2.4 Zero-Trust Access / OAuth / JWT / SAML
  "routing.f5.com", // BNK 2.4 BGP / Dynamic Routing (GlobalRoutingConfig, RoutingConfig, RoutingTemplate)
  "fic.f5.com", // F5 IPAM Controller CRDs (IPAM, IPAMRange)
  "metrics.f5.com", // BNK 2.4 Analytics / Scrape CRDs (ScrapeTemplate, ScrapeClass, Scrape)
];

export interface BnkCategoryItem {
  key: string;
  label: string;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  icon: any;
}

export interface BnkCategory {
  category: string;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  icon: any;
  items: BnkCategoryItem[];
}

export interface BuildBnkCategoriesOptions {
  /** Detected BNK / CNEInstance version string (e.g. "2.4.3", "2.3.0") */
  bnkVersion?: string | null;
  /** Resource keys known to have live CR instances on the selected cluster */
  liveResourceKeys?: ReadonlySet<string>;
}

/** Detect whether a cluster is BNK 2.4+ from served CRDs or CNEInstance version. */
export function isBnk24Cluster(
  crds: readonly CRDInfo[],
  bnkVersion?: string | null,
): boolean {
  if (crds.some((c) => c.group === "gateway.k8s.f5.com")) return true;
  if (bnkVersion && /^v?2\.([4-9]|\d{2,})\b/.test(bnkVersion.trim())) {
    return true;
  }
  return false;
}

/** Curated Wave 3A BNK 2.4.3 + Zero-Trust Access items merged into the 6 domains. */
const CURATED_WAVE3_ITEMS_BY_CATEGORY: Record<string, BnkCategoryItem[]> = {
  "System & Configuration": [
    { key: "cnemanifest", label: "CNE Manifests", icon: Layers },
    { key: "ipam", label: "IPAM Pools", icon: Network },
    { key: "license", label: "Licenses", icon: KeyRound },
    { key: "globalroutingconfig", label: "Global Routing (BGP)", icon: Route },
    { key: "routingconfig", label: "Routing Configs (BGP)", icon: Route },
    { key: "routingtemplate", label: "Routing Templates", icon: FileText },
    { key: "vrf", label: "VRFs", icon: Layers },
    { key: "vxlan", label: "VXLAN Tunnels", icon: Network },
    { key: "gretunnel", label: "GRE Tunnels", icon: Network },
  ],
  "Gateways & Traffic": [
    { key: "f5virtualserver", label: "Virtual Servers", icon: Globe },
    { key: "f5pool", label: "Backend Pools", icon: Server },
    { key: "backendtlspolicy", label: "Backend TLS Policies", icon: Lock },
    { key: "f5bigclientsslsetting", label: "Client SSL Settings", icon: Lock },
    { key: "f5bigserversslsetting", label: "Server SSL Settings", icon: Lock },
    { key: "f5bighttpsetting", label: "HTTP Settings", icon: Settings },
    { key: "f5bighttp2setting", label: "HTTP/2 Settings", icon: Settings },
    { key: "f5bigtcpsetting", label: "TCP Settings", icon: Settings },
    { key: "f5bigfastl4setting", label: "FastL4 Settings", icon: Settings },
    { key: "f5bigudpsetting", label: "UDP Settings", icon: Settings },
  ],
  "Policies & Security": [
    { key: "accesspolicymanagement", label: "Access Policy Mgmt", icon: Shield },
    { key: "f5bigaccessprofile", label: "Access Profiles", icon: Shield },
    { key: "f5bigaccessaccesspolicy", label: "Access Policies", icon: Lock },
    { key: "f5bigaccessoauthserver", label: "OAuth Servers", icon: KeyRound },
    { key: "f5bigaccessoauthprovider", label: "OAuth Providers", icon: KeyRound },
    { key: "f5bigaccessjwtconfig", label: "JWT Configs", icon: KeyRound },
    { key: "f5bigaccesssamlserver", label: "SAML Servers", icon: Lock },
    { key: "f5bigoauthjwkconfig", label: "OAuth JWK Configs", icon: KeyRound },
  ],
  "Health & Diagnostics": [
    { key: "observer", label: "Observers", icon: Activity },
  ],
  "AI Gateway & A2A": [
    { key: "f5aianalyzer", label: "AI Analyzers", icon: Activity },
    { key: "inferenceobjective", label: "Inference Objectives (GAIE)", icon: Cpu },
    { key: "inferencepoolimport", label: "Pool Imports (GAIE)", icon: Server },
  ],
};

/** 2.3-era keys superseded in BNK 2.4+ (hidden on 2.4+ unless live CRs exist). */
const ERA_23_ONLY_KEYS = new Set([
  "f5spkvlan",
  "bnksecpolicy",
  "bnknetpolicy",
  "f5spkegress",
  "l4route",
]);

/** 2.4+-only keys (hidden on 2.3 clusters without gateway.k8s.f5.com unless served or live CRs exist). */
const ERA_24_ONLY_KEYS = new Set([
  "infra",
  "cnemanifest",
  "gatewaysettings",
  "l4route_24",
  "secpolicy",
  "netpolicy",
  "apppolicy",
  "egressgateway",
  "f5bigpersistenceprofile",
  "scrapetemplate",
  "scrapeclass",
  "scrape",
  "aigatewayprofile",
  "aitenant",
  "aimodel",
  "aiprovider",
  "aicredential",
  "aigateway",
  "inferenceobjective",
  "inferencepoolimport",
  "globalroutingconfig",
  "routingconfig",
  "routingtemplate",
  "f5bigclientsslsetting",
  "f5bigserversslsetting",
  "f5bighttpsetting",
  "f5bighttp2setting",
  "f5bigtcpsetting",
  "f5bigfastl4setting",
  "f5bigudpsetting",
  "backendtlspolicy",
  "accesspolicymanagement",
  "f5bigaccessprofile",
  "f5bigaccessaccesspolicy",
  "f5bigaccessoauthserver",
  "f5bigaccessoauthprovider",
  "f5bigaccessjwtconfig",
  "f5bigaccesssamlserver",
  "f5bigoauthjwkconfig",
]);

/** Map CRD (kind.lower() or group+kind) to canonical sidebar item key for deduplication. */
function canonicalRegistryKeyForCrd(crd: CRDInfo): string {
  const kindLower = crd.kind.toLowerCase();
  if (kindLower === "l4route" && crd.group === "gateway.k8s.f5.com") {
    return "l4route_24";
  }
  if (kindLower === "pool" && crd.group === "k8s.f5net.com") return "f5pool";
  if (kindLower === "f5spkvxlan") return "vxlan";
  if (kindLower === "f5biggretunnel") return "gretunnel";
  if (
    kindLower === "f5bigglobaloptions" ||
    kindLower === "f5spkglobaloptions"
  ) {
    return "f5spkglobaloptions";
  }
  if (
    kindLower === "f5biganalyzer" ||
    kindLower === "f5aianalyzer" ||
    (kindLower === "analyzer" && crd.group === "k8s.f5.com")
  ) {
    return "f5aianalyzer";
  }
  return kindLower;
}

export function buildBnkCategories(
  crds: CRDInfo[],
  options?: BuildBnkCategoriesOptions,
): BnkCategory[] {
  // Deep-clone the static baseline and merge curated Wave 3A items without mutating bnkResourceCategories.
  const result: BnkCategory[] = bnkResourceCategories.map((cat) => {
    const baseItems = cat.items.map((item) => ({
      key: item.key,
      label: item.label,
      icon: item.icon,
    }));
    const existingKeys = new Set(baseItems.map((i) => i.key));
    for (const extra of CURATED_WAVE3_ITEMS_BY_CATEGORY[cat.category] ?? []) {
      if (!existingKeys.has(extra.key)) {
        baseItems.push({ ...extra });
        existingKeys.add(extra.key);
      }
    }
    return {
      category: cat.category,
      icon: cat.icon,
      items: baseItems,
    };
  });

  if (crds.length === 0 && !options?.bnkVersion) return result;

  const is24Plus = isBnk24Cluster(crds, options?.bnkVersion);
  const liveKeys = options?.liveResourceKeys;
  const servedKeys = new Set(crds.map((c) => canonicalRegistryKeyForCrd(c)));
  const hasF5BigGlobalOptions = crds.some(
    (c) => c.kind.toLowerCase() === "f5bigglobaloptions",
  );
  const hasF5SpkGlobalOptions = crds.some(
    (c) => c.kind.toLowerCase() === "f5spkglobaloptions",
  );

  // Deduplicate Global Options across 2.3 (f5spkglobaloptions) & 2.4 (f5bigglobaloptions)
  // and apply dynamic 2.3 vs 2.4+ visibility + label cleanup.
  for (const cat of result) {
    cat.items = cat.items
      .filter((item) => {
        if (is24Plus && ERA_23_ONLY_KEYS.has(item.key)) {
          // On 2.4+, keep l4route only if l4route_24 is NOT served, or if live 2.3 CRs exist.
          if (item.key === "l4route" && !servedKeys.has("l4route_24")) {
            return true;
          }
          return Boolean(liveKeys?.has(item.key));
        }
        if (!is24Plus && ERA_24_ONLY_KEYS.has(item.key)) {
          return servedKeys.has(item.key) || Boolean(liveKeys?.has(item.key));
        }
        return true;
      })
      .map((item) => {
        if (
          item.key === "f5spkglobaloptions" &&
          hasF5BigGlobalOptions &&
          !hasF5SpkGlobalOptions
        ) {
          return { ...item, key: "f5bigglobaloptions" };
        }
        if (!is24Plus && /\s*\(Legacy\)$/i.test(item.label)) {
          return { ...item, label: item.label.replace(/\s*\(Legacy\)$/i, "") };
        }
        return item;
      });
  }

  if (crds.length === 0) return result;

  const curatedNames = new Set(result.map((c) => c.category));
  const catIndex = new Map<string, BnkCategory>(
    result.map((c) => [c.category, c]),
  );

  const domainSlugMap: Record<string, string> = {
    "gateway-api": "Gateways & Traffic",
    "traffic-management": "Gateways & Traffic",
    gateways: "Gateways & Traffic",
    security: "Policies & Security",
    access: "Policies & Security",
    firewall: "Policies & Security",
    policies: "Policies & Security",
    networking: "System & Configuration",
    routing: "System & Configuration",
    "f5-bnk": "System & Configuration",
    logging: "System & Configuration",
    system: "System & Configuration",
    "ai-gateway": "AI Gateway & A2A",
    a2a: "AI Gateway & A2A",
    health: "Health & Diagnostics",
    diagnostics: "Health & Diagnostics",
    metrics: "Health & Diagnostics",
    observability: "Health & Diagnostics",
  };

  const curatedKinds = new Set<string>([
    "f5bigglobaloptions",
    "f5spkglobaloptions",
    "f5biganalyzer",
    "f5aianalyzer",
    "analyzer",
  ]);
  for (const cat of result) {
    for (const item of cat.items) {
      curatedKinds.add(item.key.toLowerCase());
    }
  }
  for (const k of ERA_23_ONLY_KEYS) curatedKinds.add(k);
  for (const k of ERA_24_ONLY_KEYS) curatedKinds.add(k);

  for (const crd of crds) {
    const rawCategory = crd.category?.toLowerCase() || "";
    const mappedDomain =
      domainSlugMap[rawCategory] ||
      (curatedNames.has(crd.category ?? "") ? crd.category : undefined);
    // Unmapped CRDs (internal operator controller CRDs like rabbitmq, fluentd, dwbld, etc.)
    // are accessible in Kubernetes Explorer (/kubernetes) and should not clutter the curated BNK navigation.
    if (!mappedDomain) continue;

    const categoryName = mappedDomain;
    const label = crd.display_name ?? crd.kind;
    const key = crd.name;
    const canonicalKey = canonicalRegistryKeyForCrd(crd);
    const registryKey = crd.kind.toLowerCase();

    if (curatedKinds.has(canonicalKey) || curatedKinds.has(registryKey)) {
      continue;
    }

    let bucket = catIndex.get(categoryName);
    if (!bucket) {
      bucket = { category: categoryName, icon: null, items: [] };
      result.push(bucket);
      catIndex.set(categoryName, bucket);
    }

    const alreadyPresent = bucket.items.some(
      (i) => i.key === canonicalKey || i.key === registryKey || i.key === key,
    );
    if (!alreadyPresent) {
      bucket.items.push({ key, label, icon: null });
    }
  }

  return result;
}
