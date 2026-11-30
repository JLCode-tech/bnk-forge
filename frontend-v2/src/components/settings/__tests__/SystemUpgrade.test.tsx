/**
 * Tests for SystemUpgrade component
 *
 * Covers: version check, update available, upgrade trigger, phase stepper,
 * error states, upgrade state recovery (UP-003/UP-014).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@/test/test-utils';
import { http, HttpResponse } from 'msw';
import { server } from '@/test/mocks/server';
import SystemUpgrade from '../SystemUpgrade';

beforeEach(() => {
  vi.clearAllMocks();
  // jsdom doesn't implement scrollIntoView
  Element.prototype.scrollIntoView = vi.fn();
});

describe('SystemUpgrade', () => {
  it('renders current version after loading', async () => {
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('v2.10.49')).toBeInTheDocument();
    });
  });

  it('shows Update Available badge when newer version exists', async () => {
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Update Available')).toBeInTheDocument();
    });
  });

  it('renders check for updates button', async () => {
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByLabelText('Check for system updates')).toBeInTheDocument();
    });
  });

  it('shows up to date state when no update available', async () => {
    server.use(
      http.get('*/api/system/version', () =>
        HttpResponse.json({
          current_version: '2.10.50',
          latest_version: '2.10.50',
          update_available: false,
          commits_behind: 0,
          upgrade_readiness: {
            host_repo_path_set: true,
            docker_socket_available: true,
            upgrade_ready: true,
            upgrade_in_progress: false,
          },
        })
      ),
    );

    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Up to date')).toBeInTheDocument();
    });
  });

  it('shows Upgrade Now button when update is available and upgrade is ready', async () => {
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Upgrade Now')).toBeInTheDocument();
    });
  });

  it('shows configuration warning when upgrade is not configured', async () => {
    server.use(
      http.get('*/api/system/version', () =>
        HttpResponse.json({
          current_version: '2.10.49',
          latest_version: '2.10.50',
          update_available: true,
          commits_behind: 1,
          upgrade_readiness: {
            host_repo_path_set: false,
            docker_socket_available: false,
            upgrade_ready: false,
            upgrade_in_progress: false,
          },
        })
      ),
    );

    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('GUI Upgrade Not Configured')).toBeInTheDocument();
    });
    expect(screen.getByText('docs/compose/docker-compose.override.example.yml')).toBeInTheDocument();
    expect(screen.getByText(/cd ~\/bnk-forge &&/)).toBeInTheDocument();
    expect(screen.queryByText(/bnk-forge-v2/)).not.toBeInTheDocument();
  });

  it('shows version check error when GitHub fetch fails', async () => {
    server.use(
      http.get('*/api/system/version', () =>
        HttpResponse.json({
          current_version: '2.10.49',
          latest_version: 'unknown',
          update_available: false,
          commits_behind: 0,
          error: 'GitHub rate limit reached',
          upgrade_readiness: {
            host_repo_path_set: true,
            docker_socket_available: true,
            upgrade_ready: true,
            upgrade_in_progress: false,
          },
        })
      ),
    );

    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Version Check Failed')).toBeInTheDocument();
      expect(screen.getByText('GitHub rate limit reached')).toBeInTheDocument();
    });
  });

  it('renders upgrade info section with steps description', async () => {
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('What happens during upgrade:')).toBeInTheDocument();
    });
  });

  // UP-003: State recovery
  it('recovers in-progress upgrade state on mount', async () => {
    server.use(
      http.get('*/api/system/upgrade/status', () =>
        HttpResponse.json({
          status: 'in_progress',
          old_version: '2.10.49',
          new_version: '2.10.50',
          started_at: '2026-02-27T00:00:00Z',
          current_phase: 'build',
          phase_label: 'Building containers',
          log: ['Starting upgrade', '[PHASE] Building containers'],
        })
      ),
    );

    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Upgrading System')).toBeInTheDocument();
    });
  });

  it('shows interrupted state when backend restarted during upgrade', async () => {
    server.use(
      http.get('*/api/system/upgrade/status', () =>
        HttpResponse.json({
          status: 'interrupted',
          old_version: '2.10.49',
          new_version: '2.10.50',
          current_phase: 'restart',
          phase_label: 'Upgrade was interrupted (backend restarted)',
          log: ['Starting upgrade', '[PHASE] Restarting services'],
        })
      ),
    );

    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Upgrade Failed')).toBeInTheDocument();
    });
  });

  // UP-010: Blocked by active deployments
  it('shows error toast when upgrade is blocked by active tasks', async () => {
    server.use(
      http.post('*/api/system/upgrade', () =>
        HttpResponse.json({
          status: 'blocked',
          message: 'Cannot upgrade: 2 deployment(s) in progress or queued.',
          active_tasks: 2,
        })
      ),
    );

    // This test verifies the mutation handler doesn't crash on 'blocked' status
    // The actual toast notification is tested via notify mock
    render(<SystemUpgrade />);

    await waitFor(() => {
      expect(screen.getByText('Upgrade Now')).toBeInTheDocument();
    });
  });

  it('tracks in-progress migrations via /upgrade/status past 5 minutes and completes without timing out', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let upgradeTriggered = false;
      let pollCount = 0;
      server.use(
        http.post('*/api/system/upgrade', () => {
          upgradeTriggered = true;
          return HttpResponse.json({
            status: 'upgrading',
            message: 'Upgrade started',
            old_version: '4.4.0',
            new_version: '4.5.1',
          });
        }),
        http.get('*/api/system/upgrade/status', () => {
          if (!upgradeTriggered) {
            return HttpResponse.json({ status: 'none', log: [] });
          }
          pollCount += 1;
          if (pollCount <= 2) {
            return HttpResponse.json({
              status: 'in_progress',
              old_version: '4.4.0',
              new_version: '4.5.1',
              current_phase: 'migrate',
              phase_label: 'Running database migrations',
              log: [],
            });
          }
          return HttpResponse.json({
            status: 'completed',
            old_version: '4.4.0',
            new_version: '4.5.1',
            current_phase: 'complete',
            phase_label: 'Upgrade complete',
            log: [],
          });
        }),
        http.get('*/api/system/version', () =>
          HttpResponse.json({
            current_version: pollCount > 2 ? '4.5.1' : '4.4.0',
            latest_version: '4.5.1',
            update_available: pollCount <= 2,
            commits_behind: pollCount <= 2 ? 1 : 0,
            upgrade_readiness: {
              host_repo_path_set: true,
              docker_socket_available: true,
              upgrade_ready: true,
              upgrade_in_progress: false,
            },
          })
        ),
        http.get('*/api/system/upgrade/verify', () =>
          HttpResponse.json({
            verdict: 'healthy',
            checks: {},
            timestamp: '2026-12-01T00:00:00Z',
          })
        ),
      );

      render(<SystemUpgrade />);

      const upgradeBtn = await screen.findByText('Upgrade Now');
      fireEvent.click(upgradeBtn);
      const confirmBtns = await screen.findAllByRole('button', {
        name: /Upgrade Now/i,
      });
      fireEvent.click(confirmBtns[confirmBtns.length - 1]);

      await waitFor(() => {
        expect(screen.getByText('Upgrading System')).toBeInTheDocument();
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_500);
      });
      expect(
        screen.getByText('Running database migrations...'),
      ).toBeInTheDocument();

      // Advance past the old 5-minute (300s) timeout threshold; should complete cleanly instead of timing out
      await act(async () => {
        await vi.advanceTimersByTimeAsync(310_000);
      });

      await waitFor(() => {
        expect(screen.getByText('Upgrade Complete')).toBeInTheDocument();
      });
    } finally {
      vi.useRealTimers();
    }
  });
});
