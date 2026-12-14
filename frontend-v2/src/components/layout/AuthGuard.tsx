import { useEffect, useState } from "react";
import { Navigate } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";
import { STORAGE_KEYS } from "@/lib/storage-keys";

interface AuthGuardProps {
  children: React.ReactNode;
}

function useAuthHydrated(): boolean {
  const [hydrated, setHydrated] = useState(() =>
    useAuthStore.persist?.hasHydrated?.() ?? true,
  );
  useEffect(() => {
    if (useAuthStore.persist?.hasHydrated?.()) {
      setHydrated(true);
      return;
    }
    return useAuthStore.persist?.onFinishHydration?.(() => setHydrated(true));
  }, []);
  return hydrated;
}

export function AuthGuard({ children }: AuthGuardProps) {
  const { isAuthenticated, token } = useAuthStore();
  const hasStoredToken =
    typeof window !== "undefined" &&
    !!window.localStorage.getItem(STORAGE_KEYS.AUTH_TOKEN);

  if (!isAuthenticated && !token && !hasStoredToken) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
}

export function AdminGuard({ children }: AuthGuardProps) {
  const hydrated = useAuthHydrated();
  const { user, isAuthenticated, token } = useAuthStore();
  const hasStoredToken =
    typeof window !== "undefined" &&
    !!window.localStorage.getItem(STORAGE_KEYS.AUTH_TOKEN);

  // Fail-closed: hold render while hydrating or when user profile is not yet populated
  if (!hydrated) {
    return null;
  }
  if (!user) {
    if (!isAuthenticated && !token && !hasStoredToken) {
      return <Navigate to="/login" replace />;
    }
    return null;
  }
  if (user.role !== "admin") {
    return <Navigate to="/" replace />;
  }

  return <>{children}</>;
}
