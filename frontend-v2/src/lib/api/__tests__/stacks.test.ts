/**
 * FU-023: lib/api/stacks — stack API calls
 */
import { describe, it, expect } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/test/mocks/server';
import { stacksApi } from '../stacks';

describe('stacksApi', () => {
  it('preserves blueprint stack_instance_id in the project creation contract', async () => {
    server.use(http.post('*/api/stacks/releases/:releaseId/projects', () => HttpResponse.json({
      success: true, project_id: 12, project_name: 'contract', blueprint_release_id: 7,
      stack_instance_id: 34, module_count: 1, created_module_ids: [56], message: 'Created',
    })));
    const response = await stacksApi.createProjectFromImportedBlueprint(7, { name: 'contract' });
    expect(response.stack_instance_id).toBe(34);
    expect(response.created_module_ids).toEqual([56]);
  });
  it('fetchStackTemplates returns array of templates', async () => {
    // API does .then(res => res.data) — handler returns plain array
    const templates = await stacksApi.fetchStackTemplates();
    expect(Array.isArray(templates)).toBe(true);
    expect(templates.length).toBeGreaterThan(0);
  });

  it('fetchStackInstances returns array of instances', async () => {
    // API does .then(res => res.data) — handler returns plain array
    const instances = await stacksApi.fetchStackInstances(1);
    expect(Array.isArray(instances)).toBe(true);
    expect(instances.length).toBeGreaterThan(0);
  });

  it('previewStackTemplate returns preview data', async () => {
    const preview = await stacksApi.previewStackTemplate('aws-k8s-foundation');
    expect(preview).toBeDefined();
  });

  it('checkStackPrerequisites returns check result', async () => {
    const result = await stacksApi.checkStackPrerequisites('aws-k8s-foundation', 1);
    expect(result).toBeDefined();
  });
});
