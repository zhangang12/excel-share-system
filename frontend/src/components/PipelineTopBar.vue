<script setup lang="ts">
/**
 * 🆕 全局第一条置顶输送线横幅（挂在 MainLayout 主内容区最顶上）。
 * 无论负责人在哪个菜单干活，只要手里有滞留（或老板看全厂最急第 1 台），
 * 第一条输送线永远钉在屏幕最上方，实时刷新、不遗漏。
 */
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { pipelineApi, type PipelineBoard, type PipelineItem } from '@/api/pipeline'
import PipelineStageNoteDialog from './PipelineStageNoteDialog.vue'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

const board = ref<PipelineBoard | null>(null)
const noteVisible = ref(false)
const noteKind = ref<'self' | 'upstream'>('self')

let timer: number | undefined

const hiddenOnRoute = computed(() =>
  route.name === 'pipeline' || route.name === 'pipeline-screen',
)

const pinned = computed<PipelineItem | null>(() => board.value?.pinned || null)

// 仅在有置顶项，且（管理层有红/黄灯 或 负责人本人有在手机器）时常驻；全厂全绿时仍保持轻提示
const shouldShow = computed(() => {
  if (!auth.isLoggedIn || hiddenOnRoute.value || !board.value) return false
  if (!pinned.value) return false
  // 非管理层只显示卡在自己手里的（含红/黄/绿）
  if (!board.value.is_manager) return pinned.value.is_mine
  // 管理层：有红或黄灯时强置顶；全部正常时不打扰
  return board.value.counts.bad > 0 || board.value.counts.warn > 0
})

const level = computed<'bad' | 'warn' | 'ok'>(() => {
  const p = pinned.value
  if (!p) return 'ok'
  if (!board.value?.is_manager && p.my_stage_level) return p.my_stage_level
  return p.level
})

const focusLabel = computed(() => {
  const p = pinned.value
  if (!p) return ''
  if (!board.value?.is_manager && p.my_stage_label) {
    const d = p.my_stage_days != null ? ` ${p.my_stage_days.toFixed(1)}天` : ''
    return `卡在你这里 · ${p.my_stage_label}${d}`
  }
  const d = p.blocker_days != null ? ` ${p.blocker_days.toFixed(1)}天` : ''
  return `${p.blocker_label}·${p.blocker_owner}${d}`
})

const totalUrgent = computed(() => {
  if (!board.value) return 0
  const c = board.value.is_manager ? board.value.counts : board.value.mine_counts
  return c.bad + c.warn
})

async function refresh() {
  if (!auth.isLoggedIn) return
  try {
    board.value = await pipelineApi.getBoard()
  } catch { /* 不阻塞主页面 */ }
}

function onUpdated() { refresh() }
function onFocus() { refresh() }

function openNote(k: 'self' | 'upstream') {
  noteKind.value = k
  noteVisible.value = true
}

function goBoard() {
  router.push({ name: 'pipeline' })
}

const SEG_COLOR: Record<string, string> = {
  done: '#a7f3d0',
  ok: '#10b981',
  warn: '#f59e0b',
  bad: '#ef4444',
  idle: '#d1d5db',
}

onMounted(() => {
  refresh()
  timer = window.setInterval(refresh, 60_000)
  window.addEventListener('pms:pipeline-updated', onUpdated)
  window.addEventListener('focus', onFocus)
})

onUnmounted(() => {
  if (timer) window.clearInterval(timer)
  window.removeEventListener('pms:pipeline-updated', onUpdated)
  window.removeEventListener('focus', onFocus)
})
</script>

<template>
  <div v-if="shouldShow && pinned" class="ptop" :class="`ptop--${level}`">
    <div class="ptop-left" @click="goBoard" title="点击进入输送线看板">
      <span class="ptop-tag">
        <i class="ptop-dot"></i>
        {{ board?.is_manager ? '置顶输送线' : '卡在你这里' }}
      </span>
      <span class="ptop-code">{{ pinned.code }}</span>
      <span class="ptop-name">{{ pinned.name }}</span>
      <span v-if="pinned.deliver_date" class="ptop-due">交期 {{ pinned.deliver_date.slice(5) }}</span>
    </div>

    <!-- 7 站极简色条 -->
    <div class="ptop-track" @click="goBoard" title="下单 → 设计 → 采购 → 生产 → 电工 → 质检 → 发货">
      <span
        v-for="s in pinned.stages"
        :key="s.key"
        class="ptop-seg"
        :style="{ background: SEG_COLOR[s.state] || '#d1d5db' }"
        :title="`${s.label}：${s.owner}${s.days != null ? ' ' + s.days.toFixed(1) + '天' : ''}`"
      />
    </div>

    <div class="ptop-right">
      <span class="ptop-focus" :class="`is-${level}`">{{ focusLabel }}</span>
      <button v-if="level !== 'ok'" type="button" class="ptop-btn" @click="openNote('self')">填完成日</button>
      <button v-if="level !== 'ok'" type="button" class="ptop-btn" @click="openNote('upstream')">被上游卡</button>
      <button type="button" class="ptop-link" @click="goBoard">
        {{ totalUrgent > 1 ? `全部 ${totalUrgent} 台 ›` : '看输送线 ›' }}
      </button>
    </div>

    <PipelineStageNoteDialog
      v-model="noteVisible"
      :item="pinned"
      :default-stage="!board?.is_manager ? pinned.my_stage : pinned.blocker_stage"
      :default-kind="noteKind"
      @saved="refresh"
    />
  </div>
</template>

<style scoped>
.ptop {
  position: sticky;
  top: 0;
  z-index: 40;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 7px 16px;
  background: linear-gradient(180deg, #ffffff, #fafbfc);
  border-bottom: 1px solid #e5e7eb;
  box-shadow: 0 2px 8px rgba(22, 41, 63, .06);
  font-size: 12.5px;
  flex-wrap: wrap;
}
.ptop--bad {
  background: linear-gradient(90deg, #fef2f2 0%, #ffffff 35%, #ffffff 100%);
  border-bottom-color: #fecaca;
  box-shadow: inset 3px 0 0 #ef4444, 0 2px 10px rgba(239, 68, 68, .08);
}
.ptop--warn {
  background: linear-gradient(90deg, #fffbeb 0%, #ffffff 35%, #ffffff 100%);
  border-bottom-color: #fde68a;
  box-shadow: inset 3px 0 0 #f59e0b, 0 2px 10px rgba(245, 158, 11, .08);
}
.ptop--ok {
  box-shadow: inset 3px 0 0 #10b981, 0 2px 8px rgba(22, 41, 63, .05);
}

.ptop-left {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  min-width: 0;
}
.ptop-tag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  background: #16293f;
  color: #f0d99a;
  white-space: nowrap;
}
.ptop--bad .ptop-tag { background: #b91c1c; color: #fff; }
.ptop--warn .ptop-tag { background: #b45309; color: #fff; }
.ptop-dot {
  width: 6px; height: 6px; border-radius: 50%; background: currentColor;
}
.ptop-code {
  color: #9a7220;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.ptop-name {
  font-weight: 600;
  color: #1f2937;
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ptop-due {
  color: #9ca3af;
  font-size: 12px;
  white-space: nowrap;
}

.ptop-track {
  display: flex;
  align-items: center;
  gap: 3px;
  width: 140px;
  flex-shrink: 0;
  cursor: pointer;
}
.ptop-seg {
  flex: 1;
  height: 6px;
  border-radius: 3px;
}

.ptop-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ptop-focus {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.ptop-focus.is-bad { color: #b91c1c; }
.ptop-focus.is-warn { color: #b45309; }
.ptop-focus.is-ok { color: #047857; }

.ptop-btn {
  padding: 3px 9px;
  border-radius: 6px;
  border: 1px solid #d1d5db;
  background: #fff;
  color: #374151;
  font-size: 12px;
  cursor: pointer;
  transition: all .15s;
}
.ptop-btn:hover {
  border-color: #c8a24f;
  color: #9a7220;
}
.ptop-link {
  padding: 3px 10px;
  border-radius: 6px;
  border: 0;
  background: #16293f;
  color: #f0d99a;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.ptop-link:hover { opacity: .9; }
</style>
