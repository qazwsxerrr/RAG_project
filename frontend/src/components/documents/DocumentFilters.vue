<template>
  <div class="rounded-xl px-3 py-1.5 border border-slate-200 bg-white flex flex-wrap items-center gap-2 shadow-sm">
    <!-- 搜索输入 -->
    <div class="relative flex-1 min-w-[200px] flex items-center">
      <Search class="w-3.5 h-3.5 text-slate-400 absolute left-1 pointer-events-none" />
      <input
        v-model="filters.keyword"
        type="text"
        aria-label="搜索文档名称、知识库或标签"
        placeholder="搜索文档名称 / 知识库 / 标签..."
        class="w-full text-xs pl-6 pr-2 py-1 bg-transparent text-slate-800 placeholder-slate-400 outline-none"
        @input="debouncedEmitChange"
      />
    </div>

    <div class="h-4 w-px bg-slate-200 hidden sm:block"></div>

    <!-- 知识库筛选 -->
    <div class="relative">
      <select
        v-model="filters.kbId"
        aria-label="按知识库筛选"
        class="text-xs py-1 pl-1 pr-2 bg-transparent text-slate-600 hover:text-slate-900 outline-none cursor-pointer border-0 font-medium max-w-[180px]"
        @change="emitChange"
      >
        <option value="">全部授权知识库</option>
        <option v-for="kb in knowledgeBases" :key="kb.id" :value="kb.id">
          {{ kb.name }}
        </option>
      </select>
    </div>

    <div class="h-4 w-px bg-slate-200 hidden sm:block"></div>

    <!-- 密级筛选 -->
    <div class="relative">
      <select
        v-model="filters.classificationLevel"
        aria-label="按密级筛选"
        class="text-xs py-1 pl-1 pr-2 bg-transparent text-slate-600 hover:text-slate-900 outline-none cursor-pointer border-0 font-medium"
        @change="emitChange"
      >
        <option value="">全部密级</option>
        <option value="1">L1 全员公开</option>
        <option value="2">L2 部门内部</option>
        <option value="3">L3 管理层机密</option>
        <option value="4">L4 核心绝密</option>
      </select>
    </div>

    <div class="h-4 w-px bg-slate-200 hidden sm:block"></div>

    <!-- 分类筛选 -->
    <div class="relative">
      <select
        v-model="filters.category"
        aria-label="按分类筛选"
        class="text-xs py-1 pl-1 pr-2 bg-transparent text-slate-600 hover:text-slate-900 outline-none cursor-pointer border-0 font-medium"
        @change="emitChange"
      >
        <option value="">全部分类</option>
        <option v-for="c in categoryOptions" :key="c" :value="c">{{ c }}</option>
      </select>
    </div>

    <div class="h-4 w-px bg-slate-200 hidden sm:block"></div>

    <!-- 状态筛选 -->
    <div class="relative">
      <select
        v-model="filters.status"
        aria-label="按状态筛选"
        class="text-xs py-1 pl-1 pr-2 bg-transparent text-slate-600 hover:text-slate-900 outline-none cursor-pointer border-0 font-medium"
        @change="emitChange"
      >
        <option value="">全部状态</option>
        <option value="queued">队列排队中</option>
        <option value="completed">入库完成</option>
        <option value="running">入库处理中</option>
        <option value="pending_review">待人工审核</option>
        <option value="failed">异常失败</option>
      </select>
    </div>

    <!-- 重置按钮 -->
    <button
      v-if="hasActiveFilters"
      type="button"
      @click="resetFilters"
      class="text-xs text-rose-500 hover:text-rose-700 px-2 py-1 transition-colors font-medium ml-auto cursor-pointer"
    >
      清空筛选
    </button>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive } from 'vue';
import { useDebounceFn } from '@vueuse/core';
import { Search } from 'lucide-vue-next';
import type { AccessibleKnowledgeBase } from '@/types';

export interface DocumentFilterState {
  keyword: string;
  kbId: string;
  classificationLevel: string;
  category: string;
  status: string;
}

defineProps<{
  knowledgeBases: AccessibleKnowledgeBase[];
  categoryOptions: string[];
}>();

const emit = defineEmits<{
  (e: 'change', filters: DocumentFilterState): void;
}>();

const filters = reactive<DocumentFilterState>({
  keyword: '',
  kbId: '',
  classificationLevel: '',
  category: '',
  status: '',
});

const hasActiveFilters = computed(() =>
  Boolean(
    filters.keyword ||
      filters.kbId ||
      filters.classificationLevel ||
      filters.category ||
      filters.status
  )
);

const emitChange = () => {
  emit('change', { ...filters });
};

const debouncedEmitChange = useDebounceFn(emitChange, 150);

const resetFilters = () => {
  filters.keyword = '';
  filters.kbId = '';
  filters.classificationLevel = '';
  filters.category = '';
  filters.status = '';
  emitChange();
};
</script>
