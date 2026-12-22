<script setup lang="ts">
/**
 * 🆕 车间 / 老板实时投屏大屏模式（全屏深海蓝，无侧边栏，无金额/客户/明细）。
 * 默认优先展示红灯和黄灯滞留机器，支持切换「含正常」，60 秒自动刷新。
 */
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { pipelineApi, type PipelineBoard } from '@/api/pipeline'

const router = useRouter()
const board = ref<PipelineBoard | null>(null)
const showAll = ref(false)
const clock = ref('')
const isFullscreen = ref(false)

let refreshTimer: number | undefined
let clockTimer: number | undefined

const displayRows = computed(() => {
  const list = board.value?.items || []
  if (showAll.value) return list
  const urgent = list.filter(x => x.level !== 'ok')
  return urgent.length ? urgent : list
})

function updateClock() {
  const d = new Date()
  clock.value = d.toTimeString().slice(0, 5)
}

async function load() {
  try {
    board.value = await pipelineApi.getBoard()
  } catch { /* 下轮重试 */ }
}

function toggleFullscreen() {
  if (!document.fullscreenElement) {
    document.documentElement.requestFullscreen?.().catch(() => {})
  } else {
    document.exitFullscreen?.().catch(() => {})
  }
}

function onFsChange() {
  isFullscreen.value = !!document.fullscreenElement
}

function exitScreen() {
  if (document.fullscreenElement) document.exitFullscreen?.().catch(() => {})
  router.push({ name: 'pipeline' })
}

onMounted(() => {
  updateClock()
  load()
  clockTimer = window.setInterval(updateClock, 15_000)
  refreshTimer = window.setInterval(load, 60_000)
  document.addEventListener('fullscreenchange', onFsChange)
})

onUnmounted(() => {
  if (clockTimer) window.clearInterval(clockTimer)
  if (refreshTimer) window.clearInterval(refreshTimer)
  document.removeEventListener('fullscreenchange', onFsChange)
})
</script>

<template>
  <div class="tv">
    <header class="tv-head">
      <div>
        <div class="tv-eyebrow">同辉智能 · 在制机器输送线（只显大方向）</div>
        <div class="tv-stat">
          红灯 <span class="tx-red">{{ board?.counts.bad ?? 0 }}</span> 台
          <span class="tv-sep">·</span>
          黄灯 <span class="tx-warn">{{ board?.counts.warn ?? 0 }}</span> 台
          <span class="tv-sep">·</span>
          在制共 <span class="tx-norm">{{ board?.counts.total ?? 0 }}</span> 台
        </div>
      </div>

      <div class="tv-right">
        <div class="tv-clock-wrap">
          <div class="tv-clock">{{ clock }}</div>
          <div class="tv-refresh">每 60 秒自动刷新</div>
        </div>
        <div class="tv-tools">
          <button type="button" class="tv-btn" @click="showAll = !showAll">
            {{ showAll ? '只看红黄灯' : '显示全部' }}
          </button>
          <button type="button" class="tv-btn" @click="toggleFullscreen">
            {{ isFullscreen ? '退出全屏' : '全屏' }}
          </button>
          <button type="button" class="tv-btn tv-btn-gold" @click="exitScreen">返回系统</button>
        </div>
      </div>
    </header>

    <main class="tv-body">
      <div v-if="!displayRows.length" class="tv-empty">
        当前全部在制机器均正常推进，无滞留告警
      </div>

      <div v-for="it in displayRows" :key="it.project_id" class="tv-row">
        <div class="tv-proj">
          <div class="tv-code">{{ it.code }}</div>
          <div class="tv-name">
            {{ it.name }}
            <span v-if="it.deliver_date"> · 交期 {{ it.deliver_date.slice(5) }}</span>
          </div>
          <div v-if="it.active_note" class="tv-note">
            <template v-if="it.active_note.kind === 'upstream'">
              被{{ it.active_note.upstream_label }}卡住：{{ it.active_note.note }}
            </template>
            <template v-else>
              承诺 {{ it.active_note.promised_date || '' }} {{ it.active_note.note || '' }}
            </template>
          </div>
        </div>

        <div class="tv-track">
          <div v-for="s in it.stages" :key="s.key" class="tv-st" :class="`st-${s.state}`">
            <div class="tv-st-nm">{{ s.label }}</div>
            <div class="tv-st-bar"></div>
            <div class="tv-st-who" :class="{ 'is-order-days': s.key === 'order' && s.days != null }">
              <template v-if="s.key === 'order' && s.days != null">{{ s.days.toFixed(1) }}天</template>
              <template v-else-if="s.state === 'done'">✓</template>
              <template v-else-if="s.days != null">{{ s.days.toFixed(1) }}天</template>
              <template v-else>{{ s.owner }}</template>
            </div>
          </div>
        </div>

        <div class="tv-days" :class="`lv-${it.level}`">
          <div class="tv-days-lbl">{{ it.blocker_label }} · {{ it.blocker_owner }}</div>
          <div class="tv-days-num" :class="{ breathe: it.level === 'bad' }">
            <template v-if="it.blocker_days != null">
              {{ it.blocker_days.toFixed(1) }}<span class="unit">天</span>
            </template>
            <template v-else>正常</template>
          </div>
        </div>
      </div>
    </main>
  </div>
</template>

<style scoped>
.tv {
  min-height: 100vh;
  background: radial-gradient(circle at 80% 0%, #223751 0%, #16293f 48%, #0f1d30 100%);
  color: #e2e8f0;
  padding: 26px 36px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.tv-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 16px;
  border-bottom: 1px solid rgba(255, 255, 255, .12);
}
.tv-eyebrow { font-size: 14px; color: #f0d99a; font-weight: 500; }
.tv-stat { margin-top: 4px; font-size: 30px; font-weight: 700; color: #ffffff; letter-spacing: -.5px; }
.tv-sep { margin: 0 8px; color: rgba(255, 255, 255, .3); }
.tx-red { color: #f87171; font-variant-numeric: tabular-nums; }
.tx-warn { color: #fbbf24; font-variant-numeric: tabular-nums; }
.tx-norm { color: #34d399; font-variant-numeric: tabular-nums; }

.tv-right { display: flex; align-items: center; gap: 20px; }
.tv-clock-wrap { text-align: right; }
.tv-clock { font-size: 32px; font-weight: 700; color: #fff; font-variant-numeric: tabular-nums; line-height: 1; }
.tv-refresh { margin-top: 4px; font-size: 12px; color: #94a3b8; }

.tv-tools { display: flex; align-items: center; gap: 8px; }
.tv-btn {
  padding: 7px 14px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, .2);
  background: rgba(255, 255, 255, .06);
  color: #e2e8f0;
  font-size: 13px;
  cursor: pointer;
}
.tv-btn:hover { background: rgba(255, 255, 255, .14); }
.tv-btn-gold {
  background: #c8a24f;
  border-color: #c8a24f;
  color: #0f1d30;
  font-weight: 700;
}

.tv-body { display: flex; flex-direction: column; }
.tv-empty {
  padding: 80px 20px;
  text-align: center;
  font-size: 20px;
  color: #34d399;
}

.tv-row {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr) 170px;
  gap: 24px;
  align-items: center;
  padding: 18px 0;
  border-bottom: 1px solid rgba(255, 255, 255, .09);
}
.tv-proj { min-width: 0; }
.tv-code { font-size: 20px; font-weight: 700; color: #ffffff; font-variant-numeric: tabular-nums; }
.tv-name {
  margin-top: 3px;
  font-size: 14px;
  color: #94a3b8;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tv-note {
  margin-top: 5px;
  font-size: 12.5px;
  color: #f0d99a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tv-track {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 10px;
}
.tv-st-nm { font-size: 13px; color: #94a3b8; white-space: nowrap; }
.tv-st-bar { height: 8px; border-radius: 4px; margin: 6px 0 5px; background: #334155; }
.tv-st-who { font-size: 13px; color: #cbd5e1; white-space: nowrap; font-variant-numeric: tabular-nums; }

.st-done .tv-st-bar { background: rgba(16, 185, 129, .45); }
.st-done .tv-st-who { color: #64748b; }
.st-done .tv-st-who.is-order-days { color: #cbd5e1; }
.st-ok .tv-st-bar { background: #10b981; }
.st-ok .tv-st-nm { color: #34d399; }
.st-warn .tv-st-bar { background: #f59e0b; }
.st-warn .tv-st-nm, .st-warn .tv-st-who { color: #fbbf24; font-weight: 700; }
.st-bad .tv-st-bar { background: #ef4444; }
.st-bad .tv-st-nm, .st-bad .tv-st-who { color: #f87171; font-weight: 700; }
.st-idle .tv-st-bar { background: repeating-linear-gradient(90deg, #334155 0 5px, transparent 5px 9px); }
.st-idle .tv-st-who { color: #475569; }

.tv-days { text-align: right; }
.tv-days-lbl { font-size: 13.5px; color: #94a3b8; margin-bottom: 4px; }
.tv-days-num { font-size: 34px; font-weight: 700; line-height: 1; font-variant-numeric: tabular-nums; }
.tv-days-num .unit { font-size: 15px; font-weight: 500; margin-left: 3px; }
.lv-bad .tv-days-lbl, .lv-bad .tv-days-num { color: #f87171; }
.lv-warn .tv-days-lbl, .lv-warn .tv-days-num { color: #fbbf24; }
.lv-ok .tv-days-lbl, .lv-ok .tv-days-num { color: #34d399; }

@keyframes breathe { 0%, 100% { opacity: 1 } 50% { opacity: .48 } }
.breathe { animation: breathe 2.4s ease-in-out infinite; }
@media (prefers-reduced-motion: reduce) { .breathe { animation: none } }
</style>
