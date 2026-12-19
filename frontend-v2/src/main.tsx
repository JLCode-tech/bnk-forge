import React from "react";
import ReactDOM from "react-dom/client";
import { RouterProvider } from "react-router-dom";
import { QueryClientProvider } from "@tanstack/react-query";

// Detect post-restore reload and force all queries to refetch.
// The _restored param is added by BackupPanel's reload logic.
const isPostRestore = new URL(window.location.href).searchParams.has(
  "_restored",
);
if (isPostRestore) {
  const url = new URL(window.location.href);
  url.searchParams.delete("_restored");
  window.history.replaceState({}, "", url.toString());
}
import { queryClient } from "./lib/queryClient";
import { router } from "./router";
import { bootstrapCapabilities } from "./hooks/useCapabilities";
import { NotificationProvider } from "./components/providers/NotificationProvider";
import { WebSocketProvider } from "./components/providers/WebSocketProvider";
import { ThemeProvider } from "./context/ThemeContext";
import { useUIStore } from "./stores/uiStore";
import { TooltipProvider } from "@/components/ui/tooltip";
import "@fontsource-variable/inter";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/500.css";
import "@fontsource/jetbrains-mono/600.css";
import "@fontsource/jetbrains-mono/700.css";
import "./styles.css";

// After a restore reload, nuke the entire query cache so no hook
// (even those with their own staleTime overrides) can serve pre-restore data.
if (isPostRestore) {
  queryClient.clear();
}

// Initialize theme from persisted state
const storedTheme = useUIStore.getState().theme;
if (storedTheme === "dark") {
  document.documentElement.classList.add("dark");
} else {
  document.documentElement.classList.remove("dark");
}

const root = ReactDOM.createRoot(document.getElementById("root")!);

void bootstrapCapabilities(queryClient).finally(() => {
  root.render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <ThemeProvider>
          <NotificationProvider>
            <WebSocketProvider>
              <TooltipProvider delayDuration={200}>
                <RouterProvider
                  router={router}
                  future={{
                    v7_startTransition: true,
                  }}
                />
              </TooltipProvider>
            </WebSocketProvider>
          </NotificationProvider>
        </ThemeProvider>
      </QueryClientProvider>
    </React.StrictMode>,
  );
});
