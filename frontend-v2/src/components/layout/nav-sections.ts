import type React from "react";
import {
  LayoutDashboard,
  Layers,
  BarChart3,
  ScrollText,
  Users,
  Package,
  FolderGit2,
  KeyRound,
  Bot,
  Zap,
  Globe,
  HardDrive,
  Box,
  Shield,
  ShieldAlert,
  ShieldCheck,
  Network,
  FileSearch,
  Cpu,
  Server,
  Activity,
  Sparkles,
} from "lucide-react";
import type { UserRole } from "@/types";
import type { CapabilityKey } from "@/hooks/useCapabilities";

// Navigation item type
export interface NavItem {
  name: string;
  href: string;
  matchPaths?: string[];
  description?: string;
  icon: React.ElementType;
  showCount?: string;
  minRole?: UserRole;
  capability?: CapabilityKey;
  showDriftBadge?: boolean;
}

export interface NavSection {
  label: string;
  icon?: React.ElementType;
  minRole?: UserRole;
  capability?: CapabilityKey;
  items: NavItem[];
}

export const TOP_STANDALONES: NavItem[] = [
  {
    name: "Overview",
    href: "/",
    description: "Platform overview, fleet health & quick actions",
    icon: LayoutDashboard,
  },
];

// Workflow-First Single-Column Navigation Structure
export const navigationSections: NavSection[] = [
  {
    // Standalone home item (no section header) — sits at the top of the sidebar.
    label: "",
    icon: LayoutDashboard,
    items: TOP_STANDALONES,
  },
  {
    label: "Build",
    icon: FolderGit2,
    capability: "build_iac",
    items: [
      {
        name: "Workspaces",
        href: "/projects",
        description: "IaC workspaces, modules, variables & state",
        icon: FolderGit2,
        showCount: "projects",
        showDriftBadge: true,
      },
      {
        name: "Catalog & Blueprints",
        href: "/catalog",
        description: "Deployable blueprints, stacks, modules & Helm charts",
        icon: Package,
      },
      {
        name: "Activity Log",
        href: "/tasks",
        description: "Global task queue, execution logs & history",
        icon: ScrollText,
        showCount: "activity",
      },
    ],
  },
  {
    label: "Clusters",
    icon: Globe,
    capability: "core_fleet",
    items: [
      {
        name: "Cluster Fleet",
        href: "/fleet",
        description: "Multi-cluster health, comparison, promotion & lifecycle",
        icon: Globe,
        showCount: "fleet",
      },
      {
        name: "Kubernetes",
        href: "/kubernetes",
        description: "Single-cluster workloads, networking, storage & CRDs",
        icon: Box,
        showCount: "clusters",
      },
      {
        name: "F5 BNK",
        href: "/bnk",
        description:
          "BIG-IP Next for Kubernetes — Gateway, BGP/BFD, CGNAT & Security",
        icon: Shield,
      },
      {
        name: "F5 CNF",
        href: "/cnf",
        description: "Cloud-Native Network Functions — DNS, Telco & L4/L7",
        icon: Cpu,
      },
      {
        name: "CR Explorer",
        href: "/crds",
        description:
          "Browse Custom Resource Definitions, schemas & live instances",
        icon: Layers,
      },
      {
        name: "Infrastructure",
        href: "/infrastructure",
        description: "Bare-metal hosts, NVIDIA BlueField DPUs & topology",
        icon: HardDrive,
      },
    ],
  },
  {
    label: "Security",
    icon: ShieldCheck,
    minRole: "viewer",
    capability: "security",
    items: [
      {
        name: "AI Agent Security",
        href: "/security/agents",
        matchPaths: ["/security/agents"],
        description:
          "Discovered AI agents, MCP persistence profiles, guardrail iRules & security policies",
        icon: ShieldCheck,
        minRole: "viewer",
      },
      {
        name: "L2–L4 Network & Firewall",
        href: "/security/network",
        description:
          "Firewall policies, DDoS profiles, Multus NADs, VLANs & SNAT egress",
        icon: Network,
        minRole: "viewer",
      },
      {
        name: "DPU & Runtime",
        href: "/security/runtime",
        description:
          "Runtime containment policies, BlueField DPU inventory & quarantine receiver",
        icon: ShieldAlert,
        minRole: "viewer",
      },
      {
        name: "Security Audit",
        href: "/security/audit",
        description:
          "Security enforcement log across HTTP status blocks and runtime quarantines",
        icon: FileSearch,
        minRole: "viewer",
      },
    ],
  },
  {
    label: "AI Service Plane",
    icon: Bot,
    capability: "ai_gateway",
    items: [
      {
        name: "Token Governance and Intelligence",
        href: "/ai/token-governance",
        matchPaths: [
          "/ai/token-governance",
          "/ai/mcp-gateway",
          "/ai/governance",
        ],
        description:
          "AI Gateway token telemetry, virtual keys, budgets & tenant governance",
        icon: Layers,
        minRole: "viewer",
      },
      {
        name: "Agent Fleet",
        href: "/ai/agents",
        description: "Autonomous AI agents, identities & policies",
        icon: Bot,
        minRole: "viewer",
      },
      {
        name: "Intelligent Inference",
        href: "/ai/llm-router",
        matchPaths: ["/ai/llm-router", "/ai/routing"],
        description: "SmartLLM traffic routing, failover & model endpoints",
        icon: Zap,
        minRole: "viewer",
      },
      {
        name: "AI Traffic Logs",
        href: "/ai/logs",
        description: "AI request audit trail, latency & token telemetry",
        icon: ScrollText,
        minRole: "viewer",
      },
    ],
  },
  {
    label: "Benchmarks",
    icon: BarChart3,
    minRole: "viewer",
    capability: "benchmarks",
    items: [
      {
        name: "Overview & Fleet",
        href: "/benchmarks/overview",
        matchPaths: ["/benchmarks/overview"],
        description: "Multi-cluster F5 BNK readiness, KPIs & recent executions",
        icon: LayoutDashboard,
        minRole: "viewer",
      },
      {
        name: "Blueprints",
        href: "/benchmarks/blueprints",
        matchPaths: ["/benchmarks/blueprints"],
        description: "Curated F5 BNK/F5EPP/AIGateway blueprints & custom aiperf profiles",
        icon: Sparkles,
        minRole: "viewer",
      },
      {
        name: "Runs & Compare",
        href: "/benchmarks/runs",
        matchPaths: ["/benchmarks/runs", "/benchmarks/compare", "/benchmarks/groups"],
        description: "Benchmark run history, side-by-side A/B compare & load curves",
        icon: Activity,
        minRole: "viewer",
      },
      {
        name: "Targets & Routing",
        href: "/benchmarks/targets",
        matchPaths: ["/benchmarks/targets"],
        description: "LLM targets, Native F5 BNK/F5EPP/AIGateway routes & 3-step Validate",
        icon: Zap,
        minRole: "viewer",
      },
      {
        name: "Load Agents",
        href: "/benchmarks/agents",
        matchPaths: ["/benchmarks/agents"],
        description: "Zero-SSH In-Cluster Load Agents & external SSH load generators",
        icon: Server,
        minRole: "viewer",
      },
    ],
  },
  {
    label: "Settings & Access",
    icon: KeyRound,
    minRole: "operator",
    items: [
      {
        name: "Credentials & Registries",
        href: "/access-methods",
        matchPaths: ["/access-methods", "/auth-templates"],
        description: "SSH keys, cloud credentials & container registries",
        icon: KeyRound,
        minRole: "operator",
      },
      {
        name: "Users",
        href: "/users",
        description: "User accounts & role assignments",
        icon: Users,
        minRole: "admin",
      },
      {
        name: "System",
        href: "/system",
        description: "Platform health, backups, upgrades & configuration",
        icon: Server,
        minRole: "admin",
      },
    ],
  },
];
