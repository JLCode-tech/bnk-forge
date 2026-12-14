/**
 * Role-based access control hook.
 * 
 * Provides role checks for the current authenticated user.
 * Roles hierarchy: admin > operator > viewer
 */
import { useAuthStore } from '@/stores/authStore';
import type { UserRole } from '@/types';

const ROLE_HIERARCHY: Record<UserRole, number> = {
  admin: 3,
  operator: 2,
  viewer: 1,
};

export interface MutableProjectLike {
  is_protected?: boolean;
  user_id?: number | null;
}

export interface MutableClusterLike {
  is_protected?: boolean;
  project_id?: number | null;
}

export function useRole() {
  const user = useAuthStore((s) => s.user);
  const role = (user?.role ?? 'viewer') as UserRole;
  const isAdmin = role === 'admin';
  const isOperator = role === 'admin' || role === 'operator';

  const canMutateProject = (project?: MutableProjectLike | null): boolean => {
    if (isAdmin) return true;
    if (role !== 'operator' || !project || project.is_protected) return false;
    return project.user_id != null && project.user_id === user?.id;
  };

  const canMutateCluster = (
    cluster?: MutableClusterLike | null,
    project?: MutableProjectLike | null,
  ): boolean => {
    if (isAdmin) return true;
    if (role !== 'operator' || !cluster || cluster.is_protected) return false;
    if (!project) return false;
    return canMutateProject(project);
  };

  return {
    role,
    isAdmin,
    isOperator,
    isViewer: true, // everyone authenticated is at least viewer
    isReadOnly: role === 'viewer',
    canExploreCluster: isOperator,
    canMutateProject,
    canMutateCluster,

    /** Check if user has one of the allowed roles */
    hasRole: (...allowed: UserRole[]) => allowed.includes(role),

    /** Check if user's role level is >= the required role */
    hasMinRole: (minRole: UserRole) =>
      ROLE_HIERARCHY[role] >= ROLE_HIERARCHY[minRole],

    /** Get display label for current role */
    roleLabel: role.charAt(0).toUpperCase() + role.slice(1),
  };
}
