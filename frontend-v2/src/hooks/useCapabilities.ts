import { type QueryClient, useQuery } from "@tanstack/react-query";
import { apiClient } from "@/lib/api/client";

export interface PlatformCapabilities {
  core_fleet: boolean;
  build_iac: boolean;
  security: boolean;
  ai_gateway: boolean;
  benchmarks: boolean;
  eob: boolean;
  agent_forge: boolean;
}

export type CapabilityKey = keyof PlatformCapabilities;

export const DEFAULT_CAPABILITIES: PlatformCapabilities = {
  core_fleet: true,
  build_iac: true,
  security: true,
  ai_gateway: true,
  benchmarks: true,
  eob: false,
  agent_forge: false,
};

export const CAPABILITIES_QUERY_KEY = ["capabilities"] as const;

function normalizeCapabilities(
  raw?: Partial<PlatformCapabilities> | null,
): PlatformCapabilities {
  return {
    core_fleet: raw?.core_fleet ?? DEFAULT_CAPABILITIES.core_fleet,
    build_iac: raw?.build_iac ?? DEFAULT_CAPABILITIES.build_iac,
    security: raw?.security ?? DEFAULT_CAPABILITIES.security,
    ai_gateway: raw?.ai_gateway ?? DEFAULT_CAPABILITIES.ai_gateway,
    benchmarks: raw?.benchmarks ?? DEFAULT_CAPABILITIES.benchmarks,
    eob: raw?.eob ?? DEFAULT_CAPABILITIES.eob,
    agent_forge: raw?.agent_forge ?? DEFAULT_CAPABILITIES.agent_forge,
  };
}

export async function fetchCapabilities(): Promise<PlatformCapabilities> {
  const response =
    await apiClient.get<Partial<PlatformCapabilities>>("/api/capabilities");
  return normalizeCapabilities(response.data);
}

/**
 * Fetch platform capabilities once at SPA bootstrap before initial route render.
 * Falls back cleanly to DEFAULT_CAPABILITIES if the endpoint is unreachable.
 */
export async function bootstrapCapabilities(
  queryClient: QueryClient,
): Promise<PlatformCapabilities> {
  try {
    return await queryClient.fetchQuery({
      queryKey: CAPABILITIES_QUERY_KEY,
      queryFn: fetchCapabilities,
      staleTime: Infinity,
      gcTime: Infinity,
      retry: 0,
    });
  } catch {
    queryClient.setQueryData(CAPABILITIES_QUERY_KEY, DEFAULT_CAPABILITIES);
    return DEFAULT_CAPABILITIES;
  }
}

export function useCapabilities(): {
  capabilities: PlatformCapabilities;
  isLoading: boolean;
  isReady: boolean;
} {
  const query = useQuery({
    queryKey: CAPABILITIES_QUERY_KEY,
    queryFn: fetchCapabilities,
    staleTime: Infinity,
    gcTime: Infinity,
    retry: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  const capabilities = query.data
    ? normalizeCapabilities(query.data)
    : DEFAULT_CAPABILITIES;

  return {
    capabilities,
    isLoading: query.isLoading,
    isReady: query.isSuccess || query.isError,
  };
}
