import { Navigate } from "react-router-dom";
import { Loader2 } from "lucide-react";
import {
  useCapabilities,
  type CapabilityKey,
} from "@/hooks/useCapabilities";

interface CapabilityGuardProps {
  capability: CapabilityKey;
  fallbackPath?: string;
  children: React.ReactNode;
}

/**
 * Route-level feature-flag guard.
 *
 * Holds lazy route rendering until capabilities have resolved, so disabled
 * modules never mount their React.lazy() element and download zero JS chunks.
 */
export function CapabilityGuard({
  capability,
  fallbackPath = "/",
  children,
}: CapabilityGuardProps) {
  const { capabilities, isLoading, isReady } = useCapabilities();

  if (isLoading && !isReady) {
    return (
      <div className="flex items-center justify-center h-full">
        <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (!capabilities[capability]) {
    return <Navigate to={fallbackPath} replace />;
  }

  return <>{children}</>;
}
