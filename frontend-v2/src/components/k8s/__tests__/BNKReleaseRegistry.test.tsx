import { render, screen } from '@testing-library/react';
import { describe, it, vi, expect } from 'vitest';
import { BNKReleaseRegistry } from '../BNKReleaseRegistry';

vi.mock('@/hooks/useK8sBnk', () => ({
  useBnkReleases: () => ({ data: { releases: [
    { id: 1, ga_label: 'Exact', source_type: 'oci', flo_version_prefix: '2.30.0-0.11.8' },
    { id: 2, ga_label: 'Line', source_type: 'manual', flo_version_prefix: '2.30' },
  ] }, isLoading: false, isError: false }),
  useSyncBnkReleasesFromOci: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe('BNKReleaseRegistry', () => {
  it('does not append a floating suffix to exact FLO builds', () => {
    render(<BNKReleaseRegistry clusterId={1} />);
    expect(screen.getByText('FLO 2.30.0-0.11.8')).toBeInTheDocument();
    expect(screen.queryByText('FLO 2.30.0-0.11.8.x')).not.toBeInTheDocument();
    expect(screen.getByText('FLO 2.30.x')).toBeInTheDocument();
  });
});
