import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h, nextTick, ref } from 'vue';
import { mount } from '@vue/test-utils';
import { documentsApi } from '@/api/documents';
import { accessControlApi } from '@/api/accessControl';
import { useAuthStore, PERMISSIONS } from '@/stores/auth';
import { usePipelineMonitor } from '@/composables/usePipelineMonitor';
import { renderMermaid } from '@/composables/useMermaidRenderer';
import DocumentForm from '@/components/documents/DocumentForm.vue';
import KnowledgeBaseAclDrawer from '@/components/access/KnowledgeBaseAclDrawer.vue';
import DocumentTable from '@/components/documents/DocumentTable.vue';
import PipelineLogConsole from '@/components/documents/pipeline/PipelineLogConsole.vue';
import type { AccessibleKnowledgeBase, AdminKnowledgeBase, DocumentItem, PipelineSnapshot } from '@/types';

function makeDoc(id: string, createdAt: string): DocumentItem {
  return {
    doc_id: id,
    file_name: `${id}.md`,
    kb_id: 'kb-1',
    kb_name: '默认库',
    classification_level: 1,
    effective_classification_level: 1,
    department: '/corp/tech',
    category: '规范',
    tags: [],
    status: 'completed',
    step_index: 11,
    chunk_count: 1,
    created_at: createdAt,
    updated_at: createdAt,
  };
}

describe('Codex review targeted regressions', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('prevents Mermaid inline htmlLabels override and leaves zero error DOM nodes on invalid syntax', async () => {
    await expect(renderMermaid('invalid mermaid syntax !!!', 'bad_case')).rejects.toThrow();
    expect(document.querySelector('[id^="bad_case"]')).toBeNull();
    expect(document.querySelector('[id^="dbad_case"]')).toBeNull();

    const { default: mermaid } = await import('mermaid');
    await mermaid.parse('---\nconfig:\n  htmlLabels: true\n---\ngraph LR\nA-->B');
    expect(mermaid.mermaidAPI.getConfig().htmlLabels).toBe(false);
    expect(mermaid.mermaidAPI.getConfig().suppressErrorRendering).toBe(true);
  });

  it('isolates pipeline monitor snapshot responses and bypasses cooldown across docId switches', async () => {
    let resolveA!: (snap: PipelineSnapshot) => void;
    const snapA = new Promise<PipelineSnapshot>((r) => { resolveA = r; });

    const getStatusSpy = vi
      .spyOn(documentsApi, 'getPipelineStatus')
      .mockImplementation((docId) => {
        if (docId === 'doc-A') return snapA;
        return Promise.resolve({
          doc_id: 'doc-B',
          file_name: 'B.md',
          department: '/corp/tech',
          category: '规范',
          tags: [],
          overall_status: 'completed',
          current_step_index: 11,
          steps: [],
          requires_review: false,
          pending_reviews: [],
        });
      });

    const docId = ref('doc-A');
    const seenFiles: string[] = [];
    const Host = defineComponent({
      setup() {
        return usePipelineMonitor(docId, {
          callbacks: { onFileNameChange: (name) => seenFiles.push(name) },
        });
      },
      render: () => h('div'),
    });

    mount(Host);
    await nextTick();
    expect(getStatusSpy).toHaveBeenCalledWith('doc-A');

    // Immediately switch to doc-B while doc-A snapshot is still pending / cooldown locked
    docId.value = 'doc-B';
    await vi.waitFor(() => {
      expect(getStatusSpy).toHaveBeenCalledWith('doc-B');
      expect(seenFiles).toEqual(['B.md']);
    });

    // Late doc-A response must be ignored completely
    resolveA({
      doc_id: 'doc-A',
      file_name: 'A-stale.md',
      department: '/corp/tech',
      category: '规范',
      tags: [],
      overall_status: 'duplicate_warning',
      current_step_index: 11,
      steps: [],
      requires_review: false,
      pending_reviews: [],
      matched_doc_id: 'stale-match',
    });
    await Promise.resolve();
    await nextTick();
    expect(seenFiles).toEqual(['B.md']);
  });

  it('clears previously selected valid file when replacing it with an invalid file in DocumentForm', async () => {
    const kb: AccessibleKnowledgeBase = {
      id: 'kb-1',
      tenant_id: 't1',
      name: '技术部库',
      owner_dept_path: '/corp/tech',
      source_type: 'DEPARTMENT',
      visibility: 'DEPARTMENT',
      min_classification_level: 1,
      default_doc_level: 2,
      max_doc_level: 4,
      status: 'ACTIVE',
      allowed_upload_levels: [1, 2, 3],
      can_read: true,
      can_upload: true,
      can_manage: false,
      can_review: false,
      can_delete: false,
    };

    const uploadSpy = vi.spyOn(documentsApi, 'uploadDocument');
    const wrapper = mount(DocumentForm, {
      props: { uploadableKbs: [kb] },
      attachTo: document.body,
    });

    await nextTick();
    const dropZone = wrapper.find('.border-dashed');
    const dispatchDrop = async (file: File) => {
      const event = new Event('drop', { bubbles: true, cancelable: true });
      Object.defineProperty(event, 'dataTransfer', {
        value: {
          files: [file],
          items: [{ kind: 'file', type: file.type }],
          dropEffect: 'copy',
        },
      });
      dropZone.element.dispatchEvent(event);
      await nextTick();
    };

    expect(wrapper.find('select').element.value).toBe('kb-1');
    await dispatchDrop(new File(['hello'], 'valid.md', { type: 'text/markdown' }));
    expect(wrapper.text()).toContain('valid.md');
    expect(wrapper.find('button[type="submit"]').attributes('disabled')).toBeUndefined();

    await dispatchDrop(new File(['bad'], 'bad.exe', { type: 'application/octet-stream' }));
    expect(wrapper.find('button[type="submit"]').attributes('disabled')).toBeDefined();
    await wrapper.find('form').trigger('submit');
    expect(uploadSpy).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('blocks non-ORG ROLE grants without department and preserves draft on same-ID KB refresh', async () => {
    const authStore = useAuthStore();
    authStore.currentUser = {
      user_id: 'u1',
      tenant_id: 't1',
      username: 'dept-mgr',
      dept_path: '/corp/tech',
      dept_paths: ['/corp/tech'],
      position_code: 'MANAGER',
      user_clearance_ceiling: 3,
      clearance_level: 3,
      role_assignments: [
        {
          assignment_id: 'a1',
          role_code: 'dept_manager',
          role_name: '部门经理',
          scope: 'DEPARTMENT',
          department_path: '/corp/tech',
          position_code: 'MANAGER',
          effective_clearance: 3,
          permissions: [PERMISSIONS.KB_MANAGE],
          status: 'ACTIVE',
        },
      ],
      authz_ver: 1,
      policy_epoch: 1,
      roles: ['dept_manager'],
      perms: [PERMISSIONS.KB_MANAGE],
      is_to_c: false,
      cv: 1,
    };

    const listSpy = vi.spyOn(accessControlApi, 'listKbGrants').mockResolvedValue([]);
    const createSpy = vi.spyOn(accessControlApi, 'createKbGrant');
    const makeKb = (name: string): AdminKnowledgeBase => ({
      id: 'kb-1',
      tenantId: 't1',
      name,
      ownerDeptPath: '/corp/tech',
      visibility: 'DEPARTMENT',
      minClassificationLevel: 1,
      defaultDocLevel: 2,
      maxDocLevel: 4,
      status: 'ACTIVE',
    });

    const wrapper = mount(KnowledgeBaseAclDrawer, {
      props: {
        visible: false,
        knowledgeBase: makeKb('技术库'),
        departments: [{ id: 'd1', tenantId: 't1', name: '技术部', path: '/corp/tech', sortOrder: 1, status: 'ACTIVE' }],
        users: [],
        roles: [{ tenantId: 't1', roleCode: 'developer', roleName: '研发', maxScope: 'DEPARTMENT', permissions: [], permissionsJson: '[]' }],
      },
      global: {
        stubs: {
          BaseDrawer: { template: '<div><slot /></div>' },
        },
      },
    });

    await wrapper.setProps({ visible: true });
    await vi.waitFor(() => expect(listSpy).toHaveBeenCalledTimes(1));

    const selects = wrapper.findAll('select');
    await selects[0].setValue('ROLE');
    await selects[1].setValue('developer');
    const reasonInput = wrapper.find('input[type="text"]');
    await reasonInput.setValue('保留的草稿原因');

    // Non-ORG manager cannot submit ROLE grant without subjectDepartmentId
    const submitBtn = wrapper.findAll('button').find((b) => b.text().includes('添加授权规则'));
    expect(submitBtn?.attributes('disabled')).toBeDefined();
    await submitBtn?.trigger('click');
    expect(createSpy).not.toHaveBeenCalled();

    // Refreshing KB with a new object reference sharing the same ID must NOT reset form or refetch
    await wrapper.setProps({ knowledgeBase: makeKb('技术库-新引用') });
    await nextTick();
    expect(listSpy).toHaveBeenCalledTimes(1);
    expect((reasonInput.element as HTMLInputElement).value).toBe('保留的草稿原因');
  });

  it('keeps current valid page after deleting a doc and resets to page 1 on filterKey change', async () => {
    const docs = Array.from({ length: 20 }, (_, i) =>
      makeDoc(`doc-${i + 1}`, new Date(2026, 0, i + 1).toISOString())
    );
    const wrapper = mount(DocumentTable, {
      props: { documents: docs, filterKey: 'init' },
    });

    const nextBtn = wrapper.findAll('button').find((b) => b.text().includes('下一页'));
    await nextBtn?.trigger('click');
    expect(wrapper.text()).toContain('2 / 2');

    // Delete one item while keeping 19 items (> 1 page) -> stays on page 2
    await wrapper.setProps({ documents: docs.slice(0, 19) });
    await nextTick();
    expect(wrapper.text()).toContain('2 / 2');

    // Changing filterKey explicitly resets back to page 1
    await wrapper.setProps({ filterKey: 'changed-filter' });
    await nextTick();
    expect(wrapper.text()).toContain('1 / 2');
  });

  it('scrolls PipelineLogConsole to bottom when capped at 100 entries and last id changes', async () => {
    const makeLogs = (start: number) =>
      Array.from({ length: 100 }, (_, i) => ({
        id: `log-${start + i}`,
        time: '12:00:00',
        tag: '进度',
        tagClass: '',
        message: `msg-${start + i}`,
      }));

    const wrapper = mount(PipelineLogConsole, {
      props: { logs: makeLogs(1) },
    });
    const scrollEl = wrapper.find('.overflow-y-auto').element as HTMLElement;
    Object.defineProperty(scrollEl, 'scrollHeight', { value: 999, configurable: true });
    scrollEl.scrollTop = 10;

    // Fixed length (100), shifted window -> last id changes from log-100 to log-101
    await wrapper.setProps({ logs: makeLogs(2) });
    await nextTick();
    expect(scrollEl.scrollTop).toBe(999);
  });
});
