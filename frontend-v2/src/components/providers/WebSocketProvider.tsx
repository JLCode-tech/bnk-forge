import { useTaskWebSocket } from "@/hooks/useTaskWebSocket";
import { useCapabilities } from "@/hooks/useCapabilities";
import { useAuthStore } from "@/stores/authStore";
import { Badge } from "@/components/ui/badge";

/**
 * WebSocket Provider Component
 *
 * Establishes and maintains WebSocket connection for real-time task updates.
 * Shows reconnection status to user when connection is lost.
 */
export function WebSocketProvider({ children }: { children: React.ReactNode }) {
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const { capabilities, isReady } = useCapabilities();
  const isLoginRoute =
    typeof window !== "undefined" && window.location.pathname === "/login";
  const enabled =
    isAuthenticated && !isLoginRoute && isReady && capabilities.build_iac;
  const { isConnected, gaveUp } = useTaskWebSocket(enabled);

  return (
    <>
      {children}

      {/* Show reconnecting indicator only while authenticated and actively retrying */}
      {enabled && !isConnected && !gaveUp && (
        <div className="fixed bottom-4 right-4 z-50 pointer-events-none">
          <Badge
            variant="outline"
            className="bg-warning/10 border-warning/30 text-warning px-3 py-1.5 shadow-lg"
          >
            <div className="flex items-center gap-2">
              <div className="w-2 h-2 bg-warning rounded-full animate-pulse" />
              <span className="text-xs font-medium">Reconnecting...</span>
            </div>
          </Badge>
        </div>
      )}
    </>
  );
}
