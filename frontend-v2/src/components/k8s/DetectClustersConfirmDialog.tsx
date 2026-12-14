import { useState } from 'react';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import type { SteadyStateMode } from '@/types';
import { SteadyStateAuthSelector } from './ClusterAuthModeControl';

interface DetectClustersConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: (steadyStateMode: SteadyStateMode) => void;
}

export function DetectClustersConfirmDialog({ open, onOpenChange, onConfirm }: DetectClustersConfirmDialogProps) {
  const [steadyStateMode, setSteadyStateMode] = useState<SteadyStateMode>('service_account');

  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent className="sm:max-w-[560px]">
        <AlertDialogHeader>
          <AlertDialogTitle>Detect and register clusters?</AlertDialogTitle>
          <AlertDialogDescription>
            This registers the clusters deployed by this project&apos;s modules and every cluster the project&apos;s
            cloud credential template can list. Clusters already registered are left unchanged.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="py-2 space-y-1.5">
          <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Steady-State 24/7 Connection Mode
          </p>
          <SteadyStateAuthSelector
            compact
            value={steadyStateMode}
            onChange={setSteadyStateMode}
          />
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction onClick={() => onConfirm(steadyStateMode)}>
            Detect and register
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
