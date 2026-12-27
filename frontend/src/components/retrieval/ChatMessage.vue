<template>
  <div class="chat-message-item mb-7 transition-all">
    <!-- 用户提问 (轻量自然灰底气泡，避免沉重黑块) -->
    <div v-if="message.role === 'user'" class="flex justify-end">
      <div class="max-w-xl bg-slate-100 text-slate-800 text-xs sm:text-sm px-3.5 py-2 rounded-xl leading-relaxed whitespace-pre-wrap select-text">
        {{ message.content }}
      </div>
    </div>

    <!-- AI 响应内容 (靠左对齐，完全开放呼吸于画布之上) -->
    <div v-else class="flex justify-start">
      <div class="w-full space-y-3">
        <!-- 思考流看板嵌入 (清爽无冗余边框) -->
        <ThoughtTimeline v-if="message.thinking" :thinking="message.thinking" />

        <!-- 大模型深度推理可折叠看板 -->
        <div v-if="hasReasoning" class="deep-thinking-section mb-2 select-none">
          <button
            type="button"
            @click="isReasoningExpanded = !isReasoningExpanded"
            :aria-expanded="isReasoningExpanded"
            class="w-full py-1 flex items-center justify-between cursor-pointer text-xs text-slate-500 hover:text-slate-800 transition-colors"
          >
            <div class="flex items-center space-x-2">
              <span v-if="message.isReasoning" class="flex h-1.5 w-1.5 relative">
                <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-purple-400 opacity-75"></span>
                <span class="relative inline-flex rounded-full h-1.5 w-1.5 bg-purple-600"></span>
              </span>
              <span v-else class="h-1.5 w-1.5 rounded-full bg-purple-400"></span>

              <span class="font-medium text-slate-700">深度推理过程</span>

              <span v-if="message.isReasoning" class="text-purple-600 font-mono text-[11px] animate-pulse">
                正在深度思考与证据核对中...
              </span>
              <span v-else-if="reasoningDurationText" class="text-slate-400 font-mono text-[11px]">
                {{ reasoningDurationText }}
              </span>
            </div>

            <span
              class="p-1 rounded text-slate-400 hover:text-slate-700 transition-colors"
              :title="isReasoningExpanded ? '收起思考' : '展开思考'"
            >
              <ChevronDown
                class="w-3.5 h-3.5 transition-transform duration-200"
                :class="{ 'rotate-180': isReasoningExpanded }"
              />
            </span>
          </button>

          <div
            v-show="isReasoningExpanded"
            class="mt-1 pl-3.5 py-1 text-xs text-slate-500 leading-relaxed font-sans whitespace-pre-wrap select-text max-h-72 overflow-y-auto border-l-2 border-slate-200"
          >
            {{ cleanReasoningContent }}
          </div>
        </div>

        <!-- 错误提示卡片 -->
        <div v-if="message.error" class="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-start gap-2">
          <AlertCircle class="w-4 h-4 text-rose-500 mt-0.5 flex-shrink-0" />
          <div class="space-y-0.5">
            <div class="font-semibold text-rose-800">推理检索发生异常</div>
            <div class="font-mono text-[11px] text-rose-600">{{ message.error }}</div>
          </div>
        </div>

        <!-- 安全合规熔断与拦截专属警示卡片 -->
        <div v-if="isSecurityBlocked" class="p-3.5 rounded-xl bg-amber-50/90 border border-amber-200/90 text-xs text-amber-800 flex items-start gap-3 shadow-sm my-2 select-none">
          <div class="w-7 h-7 rounded-lg bg-amber-100 flex items-center justify-center flex-shrink-0 text-amber-600 mt-0.5">
            <ShieldAlert class="w-4 h-4" />
          </div>
          <div class="space-y-1 flex-1">
            <div class="font-bold text-amber-900 flex items-center justify-between">
              <span>当前内容触发安全限制，无法生成回答</span>
            </div>
            <div class="text-[12px] text-amber-800 leading-relaxed font-sans select-text">
              {{ securityBlockMessage }}
            </div>
          </div>
        </div>

        <!-- 正文 Markdown 渲染区域 -->
        <div v-if="hasCleanContent" class="relative group pt-1">
          <div
            ref="contentRef"
            @click="handleContentClick"
            class="markdown-body select-text text-slate-800 text-xs sm:text-sm leading-relaxed"
            v-html="renderedMarkdown"
          ></div>

          <!-- 底部轻量辅助条：字数统计与复制回答 -->
          <div v-if="!message.isStreaming && hasCleanContent" class="mt-2.5 pt-2 flex items-center justify-between text-[11px] text-slate-400 select-none">
            <span class="font-mono text-[10px] text-slate-400">
              {{ cleanContentText.length }} 字 · {{ displayCitations.length > 0 ? `已标注 ${displayCitations.length} 处溯源依据` : '知识库无直接关联依据 (防幻觉保护)' }}
            </span>

            <button
              type="button"
              @click="copyContent"
              class="hover:text-slate-700 flex items-center gap-1 transition-colors px-2 py-0.5 rounded text-slate-400 hover:bg-slate-100 text-[11px] cursor-pointer"
              title="复制回答"
              aria-label="复制回答"
            >
              <Check v-if="copied" class="w-3 h-3 text-emerald-600" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copied ? '已复制' : '复制' }}</span>
            </button>
          </div>
        </div>

        <!-- 流式等待大模型生成时的状态提示 -->
        <div v-if="message.isStreaming && !hasCleanContent && !message.isReasoning" class="text-xs text-slate-500 flex items-center gap-2 py-1 select-none">
          <Loader2 class="w-3.5 h-3.5 text-slate-500 animate-spin" />
          <span v-if="message.citations && message.citations.length > 0" class="font-mono text-[11px] text-slate-500">已锁定 {{ message.citations.length }} 处切片依据 · 大模型正在流式撰写解答...</span>
          <span v-else class="font-mono text-[11px] text-slate-500">多路检索与逻辑推演中，正在锁定知识依据...</span>
        </div>

        <!-- 引用来源卡片条：仅在正文中确实引用了该角标时展示 -->
        <div v-if="displayCitations.length > 0 && (message.content || !message.isStreaming)" class="flex flex-wrap items-center gap-2 pt-2 border-t border-slate-100 text-xs">
          <span class="text-[11px] text-slate-400 font-medium">参考来源：</span>
          <CitationCard
            v-for="cit in displayCitations"
            :key="cit.citation_id"
            :citation="cit"
            variant="inline"
            @select="$emit('citationClick', $event)"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import { useClipboard } from '@vueuse/core';
import { toast } from 'vue-sonner';
import {
  ChevronDown,
  AlertCircle,
  ShieldAlert,
  Check,
  Copy,
  Loader2,
} from 'lucide-vue-next';
import { renderCitationMarkdown } from '../../utils/markdown';
import {
  isSecurityBlockedContent,
  extractSecurityBlockMessage,
  stripThinkAndSecurityBlocks,
  stripCodeSegments,
  extractValidCitedIds,
  isNoEvidenceAnswer,
  filterDisplayCitations,
} from '../../utils/citationFilter';
import { getErrorMessage } from '../../utils/errors';
import type { ChatMessage as ChatMessageType, CitationSource } from '../../types';
import ThoughtTimeline from './ThoughtTimeline.vue';
import CitationCard from '../common/CitationCard.vue';

const props = defineProps<{
  message: ChatMessageType;
}>();

const emit = defineEmits<{
  (e: 'citationClick', citation: CitationSource): void;
}>();

const { copy, copied, isSupported } = useClipboard({ copiedDuring: 2000, legacy: true });
const contentRef = ref<HTMLElement | null>(null);

// ==================== 1. 深度推理过程折叠状态管理 ====================
const isReasoningExpanded = ref(false);

const hasReasoning = computed(() => {
  return Boolean(
    props.message.isReasoning ||
    (props.message.reasoning_content && props.message.reasoning_content.trim().length > 0)
  );
});

const cleanReasoningContent = computed(() => {
  if (!props.message.reasoning_content) return '';
  return props.message.reasoning_content
    .replace(/<think>/g, '')
    .replace(/<\/think>/g, '')
    .trim();
});

const reasoningDurationText = computed(() => {
  if (!props.message.reasoning_content) return '';
  const charCount = props.message.reasoning_content.trim().length;
  return `已完成推理分析 · 约 ${charCount} 字`;
});

watch(
  () => props.message.isReasoning,
  (newVal, oldVal) => {
    if (newVal) {
      isReasoningExpanded.value = true;
    } else if (oldVal && !newVal) {
      isReasoningExpanded.value = false;
    }
  },
  { immediate: true }
);

// ==================== 2. 正文安全 Markdown 与防幻觉引文过滤 ====================
const isSecurityBlocked = computed(() => isSecurityBlockedContent(props.message.content));

const securityBlockMessage = computed(() => extractSecurityBlockMessage(props.message.content));

const cleanContentText = computed(() => stripThinkAndSecurityBlocks(props.message.content));

const hasCleanContent = computed(() => cleanContentText.value.length > 0);

const validCitationIds = computed(() => {
  const ids = new Set<number>();
  for (const c of props.message.citations || []) {
    if (typeof c.citation_id === 'number') {
      ids.add(c.citation_id);
    }
  }
  return ids;
});

const proseOnlyText = computed(() => {
  if (!hasCleanContent.value) return '';
  return stripCodeSegments(cleanContentText.value);
});

const citedIds = computed(() => {
  if (!proseOnlyText.value) return new Set<number>();
  return extractValidCitedIds(proseOnlyText.value, validCitationIds.value);
});

const isNoEvidence = computed(() => {
  if (!proseOnlyText.value) return false;
  return isNoEvidenceAnswer(proseOnlyText.value, citedIds.value);
});

const displayCitations = computed(() =>
  filterDisplayCitations(props.message.content || '', props.message.citations)
);

const renderedMarkdown = computed(() => {
  if (!hasCleanContent.value) return '';
  return renderCitationMarkdown(cleanContentText.value, {
    allowCitations: !isNoEvidence.value,
    validCitationIds: validCitationIds.value,
  });
});

const handleContentClick = (e: MouseEvent) => {
  const rawTarget = e.target;
  if (!(rawTarget instanceof HTMLElement)) return;
  const target = rawTarget.closest('.citation-badge');
  if (!(target instanceof HTMLElement)) return;

  const citId = Number(target.getAttribute('data-citation-id'));
  if (Number.isNaN(citId)) return;

  const found = props.message.citations?.find((c: CitationSource) => c.citation_id === citId);
  if (found) {
    emit('citationClick', found);
  }
};

const copyContent = async () => {
  if (!cleanContentText.value) return;
  if (!isSupported.value) {
    toast.error('当前浏览器环境不支持自动复制，请手动选择复制');
    return;
  }
  try {
    await copy(cleanContentText.value);
    if (!copied.value) {
      toast.error('复制失败，请手动选择复制');
    }
  } catch (err: unknown) {
    toast.error(`复制失败: ${getErrorMessage(err, '无法写入剪贴板')}`);
  }
};
</script>
