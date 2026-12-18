import { useState } from "react";
import { LayoutGrid } from "lucide-react";
import { cn } from "@/lib/utils";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useAllClusters } from "@/hooks/k8s/useClusterCRUD";
import { useConnectivity } from "@/hooks/useConnectivity";
import { reachabilityKey } from "@/lib/api/connectivity";
import { useProjects } from "@/hooks/useProjects";
import { STORAGE_KEYS } from "@/lib/storage-keys";

export interface ClusterPickerProps {
  /** A cluster id, `null` for all clusters, `undefined` while unset. */
  value: number | null | undefined;
  onChange: (clusterId: number | null) => void;
  allowAll?: boolean;
  className?: string;
  placeholder?: string;
  /** Render the F5 BNK-style `All Projects / All Clusters` paired selector. */
  showProjectSelector?: boolean;
  projectId?: number | null;
  onProjectChange?: (projectId: number | null) => void;
}

export function ClusterPicker({
  value,
  onChange,
  allowAll = true,
  className,
  placeholder = "Select Cluster",
  showProjectSelector = false,
  projectId: controlledProjectId,
  onProjectChange,
}: ClusterPickerProps) {
  const [internalProjectId, setInternalProjectId] = useState<number | null>(
    () => {
      try {
        const stored = localStorage.getItem(STORAGE_KEYS.PROJECT_SCOPE);
        if (!stored || stored === "all") return null;
        const parsed = parseInt(stored, 10);
        return Number.isNaN(parsed) ? null : parsed;
      } catch {
        return null;
      }
    },
  );

  const selectedProjectId =
    controlledProjectId !== undefined ? controlledProjectId : internalProjectId;

  const handleProjectChange = (nextProjectId: number | null) => {
    if (controlledProjectId === undefined) {
      setInternalProjectId(nextProjectId);
    }
    try {
      if (nextProjectId === null) {
        localStorage.removeItem(STORAGE_KEYS.PROJECT_SCOPE);
      } else {
        localStorage.setItem(STORAGE_KEYS.PROJECT_SCOPE, String(nextProjectId));
      }
    } catch {
      // ignore storage errors
    }
    onProjectChange?.(nextProjectId);
  };

  const { data: projects = [] } = useProjects({ enabled: showProjectSelector });

  const { data } = useAllClusters();
  const { states: connectivityStates } = useConnectivity();
  const allClusters = data?.clusters ?? [];

  const handleProjectSelect = (nextProjectId: number | null) => {
    handleProjectChange(nextProjectId);
    if (nextProjectId !== null && value != null) {
      const current = allClusters.find((c) => c.id === value);
      if (current && current.project_id !== nextProjectId) {
        onChange(null);
      }
    }
  };

  const clusters =
    showProjectSelector && selectedProjectId !== null
      ? allClusters.filter((c) => c.project_id === selectedProjectId)
      : allClusters;

  const clusterDotClass = (clusterId: number, fallbackStatus?: string) => {
    const reach = connectivityStates[reachabilityKey("cluster", clusterId)];
    if (reach?.state === "unreachable") return "bg-destructive";
    if (reach?.state === "reachable") return "bg-success";
    return fallbackStatus === "active" ? "bg-success" : "bg-muted-foreground";
  };

  const isClusterUnreachable = (clusterId: number) =>
    connectivityStates[reachabilityKey("cluster", clusterId)]?.state ===
    "unreachable";

  const clusterSelect = (
    <Select
      value={value != null ? String(value) : allowAll ? "__all__" : ""}
      onValueChange={(v) => onChange(v === "__all__" ? null : Number(v))}
      disabled={!clusters.length && !allowAll}
    >
      <SelectTrigger
        data-testid="cluster-selector"
        className={cn("w-[180px] h-8 text-xs font-sans", className)}
        aria-label="Cluster"
      >
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {allowAll && (
          <SelectItem value="__all__" className="text-xs font-medium">
            <div className="flex items-center gap-2 min-w-0">
              <span className="h-2 w-2 rounded-full flex-shrink-0 bg-primary" />
              <span className="truncate font-medium">All Clusters</span>
            </div>
          </SelectItem>
        )}
        {clusters.length === 0 ? (
          <div className="p-2 text-xs text-muted-foreground text-center">
            No clusters found
          </div>
        ) : (
          clusters.map((c) => {
            const offline = isClusterUnreachable(c.id);
            return (
              <SelectItem key={c.id} value={String(c.id)} className="text-xs">
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className={cn(
                      "h-2 w-2 rounded-full flex-shrink-0",
                      clusterDotClass(c.id, c.status),
                    )}
                  />
                  <span
                    className={cn("truncate", offline && "text-muted-foreground")}
                  >
                    {c.name}
                    {offline ? " (Offline)" : ""}
                  </span>
                </div>
              </SelectItem>
            );
          })
        )}
      </SelectContent>
    </Select>
  );

  if (!showProjectSelector) {
    return clusterSelect;
  }

  return (
    <div className="flex items-center gap-2">
      <div className="flex items-center gap-1.5">
        <Select
          value={
            selectedProjectId !== null && selectedProjectId !== undefined
              ? selectedProjectId.toString()
              : "all"
          }
          onValueChange={(val) => {
            handleProjectSelect(val === "all" ? null : parseInt(val, 10));
          }}
        >
          <SelectTrigger
            data-testid="project-selector"
            className="w-[150px] h-8 text-xs font-sans"
            aria-label="Project scope"
          >
            <div className="flex items-center gap-1.5 min-w-0">
              <LayoutGrid className="h-3.5 w-3.5 text-muted-foreground flex-shrink-0" />
              <span className="min-w-0 flex-1 truncate text-left">
                <SelectValue placeholder="All Projects" />
              </span>
            </div>
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">
              <div className="flex items-center gap-2 min-w-0">
                <span className="h-2 w-2 rounded-full flex-shrink-0 bg-primary/60" />
                <span className="truncate font-medium">All Projects</span>
              </div>
            </SelectItem>
            {projects.map((project) => (
              <SelectItem key={project.id} value={project.id.toString()}>
                {project.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-sm font-light text-muted-foreground/50">/</span>
      </div>
      {clusterSelect}
    </div>
  );
}
