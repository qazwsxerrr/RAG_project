<template>
  <div class="glass-panel rounded-2xl overflow-hidden border border-slate-200/90 bg-white shadow-sm">
    <div class="overflow-x-auto">
      <table class="w-full text-left text-xs text-slate-700">
        <thead class="bg-slate-50/90 text-slate-500 font-semibold border-b border-slate-200 uppercase tracking-wider text-[11px] whitespace-nowrap">
          <tr v-for="headerGroup in table.getHeaderGroups()" :key="headerGroup.id">
            <th
              v-for="header in headerGroup.headers"
              :key="header.id"
              :class="getThClass(header.column.columnDef.meta)"
              :aria-sort="getAriaSort(header.column.getCanSort(), header.column.getIsSorted())"
            >
              <button
                v-if="header.column.getCanSort()"
                type="button"
                class="inline-flex items-center gap-1 hover:text-slate-800 transition-colors cursor-pointer select-none uppercase"
                :aria-label="`按${String(header.column.columnDef.header)}排序`"
                @click="header.column.getToggleSortingHandler()?.($event)"
              >
                <FlexRender :render="header.column.columnDef.header" :props="header.getContext()" />
                <ArrowUp v-if="header.column.getIsSorted() === 'asc'" class="w-3.5 h-3.5 text-blue-600 shrink-0" />
                <ArrowDown v-else-if="header.column.getIsSorted() === 'desc'" class="w-3.5 h-3.5 text-blue-600 shrink-0" />
                <ArrowUpDown v-else class="w-3.5 h-3.5 text-slate-300 shrink-0" />
              </button>
              <FlexRender v-else :render="header.column.columnDef.header" :props="header.getContext()" />
            </th>
          </tr>
        </thead>

        <tbody class="divide-y divide-slate-100 font-normal">
          <tr v-if="loading && documents.length === 0">
            <td colspan="7" class="py-12 text-center text-slate-400">
              <span class="inline-flex items-center gap-2">
                <Loader2 class="w-4 h-4 text-blue-500 animate-spin" />
                <span>正在加载文档列表...</span>
              </span>
            </td>
          </tr>
          <tr v-else-if="table.getRowModel().rows.length === 0">
            <td colspan="7" class="py-12 text-center text-slate-400">
              暂无符合条件的文档
            </td>
          </tr>

          <tr
            v-for="row in table.getRowModel().rows"
            :key="row.original.doc_id"
            class="hover:bg-slate-50/80 transition-colors group"
          >
            <!-- 文档名称 -->
            <td class="py-3 px-2.5 xl:px-3.5 whitespace-nowrap">
              <div class="flex items-center space-x-2 min-w-0 max-w-[175px] xl:max-w-[260px]">
                <FileText
                  v-if="isPdfFile(row.original.file_name)"
                  class="w-4 h-4 text-rose-500 shrink-0"
                />
                <FileCode
                  v-else-if="isMarkdownFile(row.original.file_name)"
                  class="w-4 h-4 text-sky-600 shrink-0"
                />
                <File v-else class="w-4 h-4 text-slate-400 shrink-0" />
                <div class="min-w-0 flex-1">
                  <div
                    class="font-medium text-slate-900 group-hover:text-blue-600 transition-colors truncate"
                    :title="`${row.original.file_name}\nID: ${row.original.doc_id}`"
                  >
                    {{ row.original.file_name }}
                  </div>
                  <div
                    v-if="row.original.tags && row.original.tags.length > 0"
                    class="text-[10px] text-slate-400 truncate mt-0.5"
                  >
                    {{ row.original.tags.map((t) => `#${t}`).join(' ') }}
                  </div>
                </div>
              </div>
            </td>

            <!-- 所属知识库 -->
            <td class="py-3 px-2.5 xl:px-3.5 whitespace-nowrap">
              <div class="min-w-0 max-w-[115px] xl:max-w-[165px]">
                <div class="text-slate-700 font-medium text-xs truncate" :title="row.original.kb_name || '-'">
                  {{ row.original.kb_name || '-' }}
                </div>
                <div
                  v-if="row.original.department"
                  class="text-[10px] text-slate-400 font-mono truncate"
                  :title="row.original.department"
                >
                  {{ row.original.department }}
                </div>
              </div>
            </td>

            <!-- 文档有效密级 -->
            <td class="py-3 px-2 xl:px-3 whitespace-nowrap">
              <ClassificationBadge
                :level="row.original.effective_classification_level ?? row.original.classification_level"
                compact
              />
            </td>

            <!-- 分类 -->
            <td class="py-3 px-2 xl:px-3 whitespace-nowrap text-slate-500 text-xs">
              <span class="block max-w-[72px] xl:max-w-[96px] truncate" :title="row.original.category || '默认'">
                {{ row.original.category || '默认' }}
              </span>
            </td>

            <!-- 状态 -->
            <td class="py-3 px-2 xl:px-3 whitespace-nowrap">
              <StatusTag :status="row.original.status" />
            </td>

            <!-- 入库时间 -->
            <td
              class="py-3 px-2 xl:px-3 whitespace-nowrap text-slate-400 font-mono text-[11px]"
              :title="formatFullDate(row.original.created_at)"
            >
              {{ formatDate(row.original.created_at) }}
            </td>

            <!-- 操作 (右侧 sticky 列) -->
            <td class="py-3 px-2.5 xl:px-3.5 whitespace-nowrap text-right sticky right-0 bg-white group-hover:bg-slate-50 transition-colors z-10 shadow-[-6px_0_8px_-6px_rgba(15,23,42,0.1)]">
              <div class="flex items-center justify-end space-x-0.5">
                <button
                  type="button"
                  @click="$emit('previewDoc', row.original)"
                  class="text-slate-600 hover:text-blue-600 px-1.5 py-1 rounded-md text-xs font-medium hover:bg-slate-100 transition-colors cursor-pointer"
                  :title="isMarkdownFile(row.original.file_name) ? '页内排版预览 Markdown 文档' : '在新标签页打开原文档'"
                >
                  预览
                </button>
                <span class="text-slate-200">|</span>
                <button
                  type="button"
                  @click="$emit('viewChunks', row.original)"
                  class="text-slate-600 hover:text-blue-600 px-1.5 py-1 rounded-md text-xs font-medium hover:bg-slate-100 transition-colors cursor-pointer"
                >
                  切片
                </button>
                <span class="text-slate-200">|</span>
                <button
                  type="button"
                  @click="$emit('viewProgress', row.original)"
                  class="text-slate-600 hover:text-slate-900 px-1.5 py-1 rounded-md text-xs font-medium hover:bg-slate-100 transition-colors cursor-pointer"
                >
                  进度
                </button>
                <template v-if="row.original.can_manage">
                  <span class="text-slate-200">|</span>
                  <button
                    type="button"
                    @click="$emit('reclassifyDoc', row.original)"
                    class="text-indigo-600 hover:text-indigo-800 px-1.5 py-1 rounded-md text-xs font-medium hover:bg-indigo-50 transition-colors cursor-pointer"
                    title="调整单篇文档密级"
                  >
                    调密
                  </button>
                </template>
                <template v-if="row.original.can_delete !== undefined ? row.original.can_delete : canDelete">
                  <span class="text-slate-200">|</span>
                  <button
                    type="button"
                    @click="$emit('deleteDoc', row.original)"
                    class="text-slate-400 hover:text-rose-600 p-1 rounded-md transition-colors cursor-pointer"
                    title="删除文档"
                    :aria-label="`删除文档 ${row.original.file_name}`"
                  >
                    <Trash2 class="w-3.5 h-3.5" />
                  </button>
                </template>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 内置分页栏 -->
    <div
      v-if="documents.length > 0"
      class="px-4 py-2.5 border-t border-slate-100 bg-slate-50/50 flex flex-wrap items-center justify-between gap-3 text-xs text-slate-500"
    >
      <span>
        共 <strong class="text-slate-800 font-mono">{{ documents.length }}</strong> 篇文档 · 第
        <span class="font-mono text-slate-700">{{ currentPageDisplay }} / {{ pageCountDisplay }}</span>
        页
      </span>

      <div class="flex items-center gap-3">
        <label class="inline-flex items-center gap-1.5 text-slate-500">
          <span>每页</span>
          <select
            :value="pagination.pageSize"
            aria-label="每页显示条数"
            class="px-2 py-1 rounded-lg border border-slate-200 bg-white text-slate-700 text-xs outline-none focus:border-blue-500 cursor-pointer"
            @change="handlePageSizeChange"
          >
            <option :value="15">15 条</option>
            <option :value="30">30 条</option>
            <option :value="50">50 条</option>
          </select>
        </label>

        <div class="flex items-center gap-1.5">
          <button
            type="button"
            :disabled="!table.getCanPreviousPage()"
            @click="table.previousPage()"
            class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer"
          >
            <ChevronLeft class="w-3.5 h-3.5" />
            <span>上一页</span>
          </button>
          <button
            type="button"
            :disabled="!table.getCanNextPage()"
            @click="table.nextPage()"
            class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer"
          >
            <span>下一页</span>
            <ChevronRight class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import {
  FlexRender,
  getCoreRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  useVueTable,
  type ColumnDef,
  type PaginationState,
  type SortDirection,
  type SortingState,
  type Updater,
} from '@tanstack/vue-table';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  ChevronLeft,
  ChevronRight,
  File,
  FileCode,
  FileText,
  Loader2,
  Trash2,
} from 'lucide-vue-next';
import type { DocumentItem } from '@/types';
import StatusTag from './StatusTag.vue';
import ClassificationBadge from '@/components/common/ClassificationBadge.vue';

interface DocColumnMeta {
  thClass: string;
}

const props = withDefaults(
  defineProps<{
    documents: DocumentItem[];
    canDelete?: boolean;
    loading?: boolean;
    filterKey?: string;
  }>(),
  {
    canDelete: false,
    loading: false,
    filterKey: '',
  }
);

defineEmits<{
  (e: 'previewDoc', doc: DocumentItem): void;
  (e: 'viewChunks', doc: DocumentItem): void;
  (e: 'viewProgress', doc: DocumentItem): void;
  (e: 'reclassifyDoc', doc: DocumentItem): void;
  (e: 'deleteDoc', doc: DocumentItem): void;
}>();

const sorting = ref<SortingState>([{ id: 'created_at', desc: true }]);
const pagination = ref<PaginationState>({ pageIndex: 0, pageSize: 15 });

function resolveUpdater<T>(updater: Updater<T>, current: T): T {
  return typeof updater === 'function' ? (updater as (prev: T) => T)(current) : updater;
}

function parseTimestamp(isoStr?: string): number {
  if (!isoStr) return 0;
  const ts = Date.parse(isoStr);
  return Number.isNaN(ts) ? 0 : ts;
}

const columns: ColumnDef<DocumentItem, unknown>[] = [
  {
    id: 'file_name',
    accessorKey: 'file_name',
    header: '文档名称',
    enableSorting: true,
    sortingFn: (rowA, rowB) =>
      rowA.original.file_name.localeCompare(rowB.original.file_name, 'zh-CN'),
    meta: { thClass: 'py-3 px-2.5 xl:px-3.5' } satisfies DocColumnMeta,
  },
  {
    id: 'kb_name',
    accessorKey: 'kb_name',
    header: '所属知识库',
    enableSorting: false,
    meta: { thClass: 'py-3 px-2.5 xl:px-3.5' } satisfies DocColumnMeta,
  },
  {
    id: 'classification',
    accessorFn: (row) => row.effective_classification_level ?? row.classification_level ?? 0,
    header: '密级',
    enableSorting: true,
    sortingFn: 'basic',
    meta: { thClass: 'py-3 px-2 xl:px-3' } satisfies DocColumnMeta,
  },
  {
    id: 'category',
    accessorKey: 'category',
    header: '分类',
    enableSorting: false,
    meta: { thClass: 'py-3 px-2 xl:px-3' } satisfies DocColumnMeta,
  },
  {
    id: 'status',
    accessorKey: 'status',
    header: '状态',
    enableSorting: true,
    sortingFn: (rowA, rowB) =>
      (rowA.original.status || '').localeCompare(rowB.original.status || '', 'en'),
    meta: { thClass: 'py-3 px-2 xl:px-3' } satisfies DocColumnMeta,
  },
  {
    id: 'created_at',
    accessorFn: (row) => parseTimestamp(row.created_at),
    header: '入库时间',
    enableSorting: true,
    sortDescFirst: true,
    sortingFn: 'basic',
    meta: { thClass: 'py-3 px-2 xl:px-3' } satisfies DocColumnMeta,
  },
  {
    id: 'actions',
    header: '操作',
    enableSorting: false,
    meta: {
      thClass: 'py-3 px-2.5 xl:px-3.5 text-right sticky right-0 bg-slate-50/95 z-10',
    } satisfies DocColumnMeta,
  },
];

const table = useVueTable({
  get data() {
    return props.documents;
  },
  columns,
  state: {
    get sorting() {
      return sorting.value;
    },
    get pagination() {
      return pagination.value;
    },
  },
  onSortingChange: (updater) => {
    sorting.value = resolveUpdater(updater, sorting.value);
    pagination.value = {
      ...pagination.value,
      pageIndex: 0,
    };
  },
  onPaginationChange: (updater) => {
    pagination.value = resolveUpdater(updater, pagination.value);
  },
  getCoreRowModel: getCoreRowModel(),
  getSortedRowModel: getSortedRowModel(),
  getPaginationRowModel: getPaginationRowModel(),
  autoResetPageIndex: false,
});

watch(
  () => props.filterKey,
  () => {
    if (pagination.value.pageIndex !== 0) {
      pagination.value = {
        ...pagination.value,
        pageIndex: 0,
      };
    }
  }
);

const pageCountDisplay = computed(() => Math.max(1, table.getPageCount()));
const currentPageDisplay = computed(() =>
  Math.min(pagination.value.pageIndex + 1, pageCountDisplay.value)
);

watch(
  () => [props.documents.length, pagination.value.pageSize] as const,
  () => {
    const maxIndex = Math.max(0, Math.ceil(props.documents.length / pagination.value.pageSize) - 1);
    if (pagination.value.pageIndex > maxIndex) {
      pagination.value = {
        ...pagination.value,
        pageIndex: maxIndex,
      };
    }
  }
);

const handlePageSizeChange = (event: Event) => {
  const target = event.target as HTMLSelectElement | null;
  const nextSize = Number(target?.value);
  if (nextSize === 15 || nextSize === 30 || nextSize === 50) {
    table.setPageSize(nextSize);
  }
};

const getThClass = (meta: unknown): string => {
  if (typeof meta === 'object' && meta !== null && 'thClass' in meta) {
    const val = (meta as { thClass?: unknown }).thClass;
    if (typeof val === 'string') return val;
  }
  return 'py-3 px-2 xl:px-3';
};

const getAriaSort = (
  canSort: boolean,
  sorted: false | SortDirection
): 'ascending' | 'descending' | 'none' | undefined => {
  if (!canSort) return undefined;
  if (sorted === 'asc') return 'ascending';
  if (sorted === 'desc') return 'descending';
  return 'none';
};

const isPdfFile = (name: string) => /\.pdf$/i.test(name || '');
const isMarkdownFile = (name: string) => /\.(md|markdown)$/i.test(name || '');

const formatDate = (isoStr: string) => {
  if (!isoStr) return '-';
  const d = new Date(isoStr);
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
};

const formatFullDate = (isoStr: string) => {
  if (!isoStr) return '-';
  const d = new Date(isoStr);
  return d.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
};
</script>
