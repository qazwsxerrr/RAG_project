import type { AccessibleKnowledgeBase, KbSourceType } from '../types/authz';

export interface GroupedKnowledgeBases {
  PUBLIC: AccessibleKnowledgeBase[];
  DEPARTMENT: AccessibleKnowledgeBase[];
  SHARED_ACL: AccessibleKnowledgeBase[];
}

export interface LabeledKnowledgeBaseGroup {
  key: KbSourceType;
  label: string;
  items: AccessibleKnowledgeBase[];
}

export const KB_SOURCE_GROUP_META: ReadonlyArray<{ key: KbSourceType; label: string }> = [
  { key: 'PUBLIC', label: '全员公开库' },
  { key: 'DEPARTMENT', label: '所属部门库' },
  { key: 'SHARED_ACL', label: '跨部门共享库' },
];

export function groupKnowledgeBasesBySource(
  kbs: readonly AccessibleKnowledgeBase[]
): GroupedKnowledgeBases {
  const groups: GroupedKnowledgeBases = {
    PUBLIC: [],
    DEPARTMENT: [],
    SHARED_ACL: [],
  };
  for (const kb of kbs) {
    if (kb.source_type === 'PUBLIC') {
      groups.PUBLIC.push(kb);
    } else if (kb.source_type === 'DEPARTMENT') {
      groups.DEPARTMENT.push(kb);
    } else {
      groups.SHARED_ACL.push(kb);
    }
  }
  return groups;
}

export function getLabeledKnowledgeBaseGroups(
  kbs: readonly AccessibleKnowledgeBase[],
  options?: { includeEmpty?: boolean }
): LabeledKnowledgeBaseGroup[] {
  const grouped = groupKnowledgeBasesBySource(kbs);
  const result = KB_SOURCE_GROUP_META.map(({ key, label }) => ({
    key,
    label,
    items: grouped[key],
  }));
  return options?.includeEmpty ? result : result.filter((group) => group.items.length > 0);
}
