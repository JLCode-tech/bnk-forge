import { createBrowserRouter, Navigate } from "react-router-dom";
import { lazy, Suspense } from "react";
import { AppShell } from "@/components/layout/AppShell";
import { AuthGuard, AdminGuard } from "@/components/layout/AuthGuard";
import { CapabilityGuard } from "@/components/layout/CapabilityGuard";
import { RoleGuard } from "@/components/layout/RoleGuard";
import { ErrorBoundary, NotFound } from "@/components/ErrorBoundary";
import { Loader2 } from "lucide-react";

// Lazy load route components for code splitting
const Login = lazy(() => import("@/pages/Login"));
const Dashboard = lazy(() => import("@/pages/Dashboard"));
const Projects = lazy(() => import("@/pages/Projects"));
const ProjectDetailV2 = lazy(() => import("@/pages/ProjectDetailV2"));
const Catalog = lazy(() => import("@/pages/Catalog"));
const TaskHistory = lazy(() => import("@/pages/TaskHistory"));
const KubernetesV2 = lazy(() => import("@/pages/KubernetesV2"));
const CRExplorer = lazy(() => import("@/pages/CRExplorer"));
const F5BNK = lazy(() => import("@/pages/F5BNK"));
const CNF = lazy(() => import("@/pages/CNF"));
const AuthTemplates = lazy(() => import("@/pages/AuthTemplates"));
const System = lazy(() => import("@/pages/System"));
const Fleet = lazy(() => import("@/pages/Fleet"));
const UserManagement = lazy(() => import("@/pages/UserManagement"));
const Benchmarks = lazy(() => import("@/pages/Benchmarks"));
const BenchmarkIndexRedirect = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkIndexRedirect,
  })),
);
const BenchmarkLegacyRedirect = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkLegacyRedirect,
  })),
);
const BenchmarkOverviewRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkOverviewRoute,
  })),
);
const BenchmarkRunsRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkRunsRoute,
  })),
);
const BenchmarkTargetsRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkTargetsRoute,
  })),
);
const BenchmarkBlueprintsRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkBlueprintsRoute,
  })),
);
const BenchmarkAgentsRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkAgentsRoute,
  })),
);
const BenchmarkLaunchRoute = lazy(() =>
  import("@/pages/Benchmarks").then((m) => ({
    default: m.BenchmarkLaunchRoute,
  })),
);
const Infrastructure = lazy(() => import("@/pages/Infrastructure"));
const LlmDashboard = lazy(() => import("@/pages/observability/LlmDashboard"));
const LlmLogs = lazy(() => import("@/pages/observability/LlmLogs"));
const AgentFleetPage = lazy(() => import("@/pages/ai/AgentFleetPage"));
const SmartLlmRouterPage = lazy(() => import("@/pages/ai/SmartLlmRouterPage"));
const SecurityPlane = lazy(() => import("@/pages/SecurityPlane"));

export interface RouteBreadcrumb {
  label: string;
  href?: string;
}

export interface RouteHandle {
  title: string;
  breadcrumbs: RouteBreadcrumb[];
}

const PROJECT_DETAIL_HANDLE: RouteHandle = {
  title: "Workspaces",
  breadcrumbs: [
    { label: "Build", href: "/projects" },
    { label: "Workspaces", href: "/projects" },
  ],
};

export const ROUTE_HANDLES: Record<string, RouteHandle> = {
  "/": {
    title: "Overview",
    breadcrumbs: [{ label: "Overview" }],
  },
  "/projects": {
    title: "Workspaces",
    breadcrumbs: [{ label: "Build" }],
  },
  "/catalog": {
    title: "Catalog & Blueprints",
    breadcrumbs: [{ label: "Build" }],
  },
  "/stacks": {
    title: "Blueprints",
    breadcrumbs: [{ label: "Build" }],
  },
  "/access-methods": {
    title: "Credentials & Registries",
    breadcrumbs: [{ label: "Settings & Access" }],
  },
  "/auth-templates": {
    title: "Credentials & Registries",
    breadcrumbs: [{ label: "Settings & Access" }],
  },
  "/tasks": {
    title: "Activity Log",
    breadcrumbs: [{ label: "Build" }],
  },
  "/fleet": {
    title: "Cluster Fleet",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/infrastructure": {
    title: "Infrastructure",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/kubernetes": {
    title: "Kubernetes",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/crds": {
    title: "CR Explorer",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/bnk": {
    title: "F5 BNK",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/cnf": {
    title: "F5 CNF",
    breadcrumbs: [{ label: "Clusters" }],
  },
  "/security": {
    title: "AI Agent Security",
    breadcrumbs: [{ label: "Security" }],
  },
  "/security/agents": {
    title: "AI Agent Security",
    breadcrumbs: [{ label: "Security" }],
  },
  "/security/network": {
    title: "L2–L4 Network & Firewall",
    breadcrumbs: [{ label: "Security" }],
  },
  "/security/runtime": {
    title: "DPU & Runtime",
    breadcrumbs: [{ label: "Security" }],
  },
  "/security/audit": {
    title: "Security Audit",
    breadcrumbs: [{ label: "Security" }],
  },
  "/ai/agents": {
    title: "Agent Fleet",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/token-governance": {
    title: "Token Governance and Intelligence",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/mcp-gateway": {
    title: "Token Governance and Intelligence",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/governance": {
    title: "Token Governance and Intelligence",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/llm-router": {
    title: "Intelligent Inference",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/routing": {
    title: "Intelligent Inference",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/ai/logs": {
    title: "AI Traffic Logs",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/observability/ai-gateway": {
    title: "Token Governance and Intelligence",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/observability/ai-gateway/logs": {
    title: "AI Traffic Logs",
    breadcrumbs: [{ label: "AI Service Plane" }],
  },
  "/benchmarks": {
    title: "Benchmarks",
    breadcrumbs: [{ label: "Benchmarks" }],
  },
  "/benchmarks/overview": {
    title: "Overview & Fleet",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/runs": {
    title: "Runs & Compare",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/compare": {
    title: "Runs & Compare",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/groups": {
    title: "Runs & Compare",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/targets": {
    title: "Targets & Routing",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/blueprints": {
    title: "Blueprints",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/agents": {
    title: "Load Agents",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/benchmarks/run": {
    title: "Launch Benchmark",
    breadcrumbs: [{ label: "Benchmarks", href: "/benchmarks/overview" }],
  },
  "/users": {
    title: "Users",
    breadcrumbs: [{ label: "Settings & Access" }],
  },
  "/system": {
    title: "System",
    breadcrumbs: [{ label: "Settings & Access" }],
  },
};

export function getRouteHandle(pathname: string): RouteHandle | undefined {
  if (ROUTE_HANDLES[pathname]) {
    return ROUTE_HANDLES[pathname];
  }
  if (pathname.startsWith("/projects/")) {
    return PROJECT_DETAIL_HANDLE;
  }
  if (
    pathname.startsWith("/benchmarks/runs/") ||
    pathname.startsWith("/benchmarks/groups/")
  ) {
    return ROUTE_HANDLES["/benchmarks/runs"];
  }
  return undefined;
}

export const router = createBrowserRouter(
  [
    {
      path: "/login",
      element: (
        <Suspense
          fallback={
            <div className="flex items-center justify-center h-screen">
              <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
            </div>
          }
        >
          <Login />
        </Suspense>
      ),
      errorElement: <ErrorBoundary />,
      handle: {
        title: "Sign In",
        breadcrumbs: [],
      },
    },
    {
      path: "/",
      element: (
        <AuthGuard>
          <AppShell />
        </AuthGuard>
      ),
      errorElement: <ErrorBoundary />,
      children: [
        {
          index: true,
          element: <Dashboard />,
          handle: ROUTE_HANDLES["/"],
        },
        {
          path: "projects",
          element: (
            <CapabilityGuard capability="build_iac">
              <Projects />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/projects"],
        },
        {
          path: "projects/:id",
          element: (
            <CapabilityGuard capability="build_iac">
              <ProjectDetailV2 />
            </CapabilityGuard>
          ),
          handle: PROJECT_DETAIL_HANDLE,
        },
        {
          path: "projects/:id/:section",
          element: (
            <CapabilityGuard capability="build_iac">
              <ProjectDetailV2 />
            </CapabilityGuard>
          ),
          handle: PROJECT_DETAIL_HANDLE,
        },
        {
          // Old /modules URL now lives under the tabbed Catalog page.
          path: "modules",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=modules" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog",
          element: (
            <CapabilityGuard capability="build_iac">
              <Catalog />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/catalog"],
        },
        {
          path: "catalog/modules",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=modules" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog/module-library",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=modules" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog/blueprint-catalog",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=blueprints" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog/blueprints",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=blueprints" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog/bfb-images",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=bfb-images" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "catalog/bf-conf-templates",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog?tab=bf-conf-templates" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "tasks",
          element: (
            <CapabilityGuard capability="build_iac">
              <TaskHistory />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/tasks"],
        },
        {
          path: "kubernetes",
          element: (
            <CapabilityGuard capability="core_fleet">
              <KubernetesV2 />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/kubernetes"],
        },
        {
          path: "crds",
          element: (
            <CapabilityGuard capability="core_fleet">
              <CRExplorer />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/crds"],
        },
        {
          path: "custom-resources",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Navigate to="/kubernetes?view=crds" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "kubernetes/crds",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Navigate to="/kubernetes?view=crds" replace />
            </CapabilityGuard>
          ),
        },
        {
          // K8S-UX-004: /helm redirects to /kubernetes — Helm is now integrated into K8s page
          path: "helm",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Navigate to="/kubernetes" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "bnk",
          element: (
            <CapabilityGuard capability="core_fleet">
              <F5BNK />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/bnk"],
        },
        {
          path: "cnf",
          element: (
            <CapabilityGuard capability="core_fleet">
              <CNF />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/cnf"],
        },
        {
          // Blueprints (/stacks and /blueprints) collated into Catalog & Blueprints (/catalog)
          path: "stacks",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog" replace />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/stacks"],
        },
        {
          path: "blueprints",
          element: (
            <CapabilityGuard capability="build_iac">
              <Navigate to="/catalog" replace />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/stacks"],
        },
        {
          path: "access-methods",
          element: (
            <RoleGuard require="operator" fallback={<Navigate to="/" replace />}>
              <AuthTemplates />
            </RoleGuard>
          ),
          handle: ROUTE_HANDLES["/access-methods"],
        },
        {
          path: "auth-templates",
          element: (
            <RoleGuard require="operator" fallback={<Navigate to="/" replace />}>
              <Navigate to="/access-methods" replace />
            </RoleGuard>
          ),
        },
        {
          path: "system",
          element: (
            <AdminGuard>
              <System />
            </AdminGuard>
          ),
          handle: ROUTE_HANDLES["/system"],
        },
        {
          // K8S-UX-005: Operators merged into Fleet page
          path: "operators",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Navigate to="/fleet?tab=overview" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "fleet",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Fleet />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/fleet"],
        },
        {
          // D-022 P6 IA: new top-level Infrastructure section (DPU/BlueField + bare-metal hosts).
          path: "infrastructure",
          element: (
            <CapabilityGuard capability="core_fleet">
              <Infrastructure />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/infrastructure"],
        },
        {
          path: "clusters/benchmarks",
          element: (
            <CapabilityGuard capability="benchmarks">
              <BenchmarkLegacyRedirect />
            </CapabilityGuard>
          ),
        },
        {
          path: "clusters/benchmarks/*",
          element: (
            <CapabilityGuard capability="benchmarks">
              <BenchmarkLegacyRedirect />
            </CapabilityGuard>
          ),
        },
        {
          path: "benchmarks",
          element: (
            <CapabilityGuard capability="benchmarks">
              <Benchmarks />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/benchmarks"],
          children: [
            {
              index: true,
              element: <BenchmarkIndexRedirect />,
              handle: ROUTE_HANDLES["/benchmarks"],
            },
            {
              path: "overview",
              element: <BenchmarkOverviewRoute />,
              handle: ROUTE_HANDLES["/benchmarks/overview"],
            },
            {
              path: "runs",
              element: <BenchmarkRunsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/runs"],
            },
            {
              path: "runs/:runId",
              element: <BenchmarkRunsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/runs"],
            },
            {
              path: "groups/:groupId",
              element: <BenchmarkRunsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/groups"],
            },
            {
              path: "compare",
              element: <BenchmarkRunsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/compare"],
            },
            {
              path: "targets",
              element: <BenchmarkTargetsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/targets"],
            },
            {
              path: "blueprints",
              element: <BenchmarkBlueprintsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/blueprints"],
            },
            {
              path: "agents",
              element: <BenchmarkAgentsRoute />,
              handle: ROUTE_HANDLES["/benchmarks/agents"],
            },
            {
              path: "run",
              element: <BenchmarkLaunchRoute />,
              handle: ROUTE_HANDLES["/benchmarks/run"],
            },
            { path: "setup", element: <BenchmarkLegacyRedirect /> },
            { path: "setup/*", element: <BenchmarkLegacyRedirect /> },
          ],
        },
        {
          path: "security",
          element: (
            <CapabilityGuard capability="security">
              <Navigate to="/security/agents" replace />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/security"],
        },
        {
          path: "security/agents",
          element: (
            <CapabilityGuard capability="security">
              <SecurityPlane view="agents" />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/security/agents"],
        },
        {
          path: "security/network",
          element: (
            <CapabilityGuard capability="security">
              <SecurityPlane view="network" />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/security/network"],
        },
        {
          path: "security/runtime",
          element: (
            <CapabilityGuard capability="security">
              <SecurityPlane view="runtime" />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/security/runtime"],
        },
        {
          path: "security/audit",
          element: (
            <CapabilityGuard capability="security">
              <SecurityPlane view="audit" />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/security/audit"],
        },
        {
          path: "ai/agents",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <AgentFleetPage />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/agents"],
        },
        {
          path: "ai/token-governance",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <LlmDashboard />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/token-governance"],
        },
        {
          path: "ai/mcp-gateway",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <Navigate to="/ai/token-governance" replace />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/mcp-gateway"],
        },
        {
          path: "ai/governance",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <Navigate to="/ai/token-governance" replace />
            </CapabilityGuard>
          ),
        },
        {
          path: "ai/llm-router",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <SmartLlmRouterPage />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/llm-router"],
        },
        {
          path: "ai/routing",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <SmartLlmRouterPage />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/routing"],
        },
        {
          path: "ai/logs",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <LlmLogs />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/ai/logs"],
        },
        {
          path: "observability/ai-gateway",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <LlmDashboard />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/observability/ai-gateway"],
        },
        {
          path: "observability/ai-gateway/logs",
          element: (
            <CapabilityGuard capability="ai_gateway">
              <LlmLogs />
            </CapabilityGuard>
          ),
          handle: ROUTE_HANDLES["/observability/ai-gateway/logs"],
        },
        {
          path: "mcp-server",
          element: (
            <AdminGuard>
              <Navigate to="/system?tab=mcp" replace />
            </AdminGuard>
          ),
        },
        {
          path: "users",
          element: (
            <AdminGuard>
              <UserManagement />
            </AdminGuard>
          ),
          handle: ROUTE_HANDLES["/users"],
        },
        {
          path: "*",
          element: <NotFound />,
        },
      ],
    },
  ],
  {
    future: {
      v7_relativeSplatPath: true,
    },
  },
);
