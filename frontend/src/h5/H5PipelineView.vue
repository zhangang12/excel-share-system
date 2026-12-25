<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { http, errText } from './http'
import { toast } from './ui'
import H5PipelineNoteSheet, { type H5PipelineItem } from './H5PipelineNoteSheet.vue'

interface H5Board {
  items: H5PipelineItem[]
  counts: { bad: number; warn: number; ok: number; total: number }
  mine_counts: { bad: number; warn: number; ok: number; total: number }
  is_manager: boolean
  updated_at: string
}

interface H5BreakdownItem {
  key: string
  label: string
  owner?: string | null
  state: 'done' | 'ok' | 'warn' | 'bad' | 'idle' | 'na'
  total: number
  done: number
  in_progress: number
  pct: number
  in_progress_pct: number
  summary: string
  meta?: string | null
}

interface H5BreakdownSection {
  key: string
  label: string
  state: string
  owner?: string | null
  summary: string
  pct: number
  in_progress_pct: number
  items: H5BreakdownItem[]
}

interface H5Breakdown {
  project_id: number
  sections: H5BreakdownSection[]
}

const router = useRouter()
const board = ref<H5Board | null>(null)
const loading = ref(true)
const err = ref('')
const filter = ref<'all' | 'mine' | 'bad' | 'warn'>('all')
const expandedId = ref<number | null>(null)
const activeTab = ref<string>('all')
const urgingId = ref<number | null>(null)

const breakdownMap = ref<Record<number, H5Breakdown>>({})
const breakdownLoading = ref<Record<number, boolean>>({})
const breakdownErr = ref<Record<number, string>>({})
const BD_STAGES = new Set(['design', 'purchase', 'produce', 'electric', 'quality', 'ship'])

const sheetOpen = ref(false)
const sheetItem = ref<H5PipelineItem | null>(null)
const sheetStage = ref<string | null>(null)
const sheetKind = ref<'self' | 'upstream'>('self')

const SEG_COLOR: Record<string, string> = {
  done: '#a7d8bf',
  ok: '#2A7A52',
  warn: '#A96A08',
  bad: '#C4362F',
  idle: '#cfd5dd',
}

const list = computed(() => {
  const items = board.value?.items || []
  if (filter.value === 'mine') return items.filter(x => x.is_mine)
  if (filter.value === 'bad') return items.filter(x => x.level === 'bad')
  if (filter.value === 'warn') return items.filter(x => x.level === 'warn')
  return items
})

async function ensureBreakdown(pid: number, force = false) {
  if (!force && breakdownMap.value[pid]) return
  if (breakdownLoading.value[pid]) return
  breakdownLoading.value = { ...breakdownLoading.value, [pid]: true }
  breakdownErr.value = { ...breakdownErr.value, [pid]: '' }
  try {
    const { data } = await http.get(`/pipeline/${pid}/breakdown`)
    breakdownMap.value = { ...breakdownMap.value, [pid]: data }
  } catch (e: any) {
    breakdownErr.value = { ...breakdownErr.value, [pid]: errText(e, '加载细分进度失败') }
  } finally {
    breakdownLoading.value = { ...breakdownLoading.value, [pid]: false }
  }
}

function toggleCard(it: H5PipelineItem) {
  if (expandedId.value === it.project_id) {
    expandedId.value = null
    return
  }
  expandedId.value = it.project_id
  activeTab.value = BD_STAGES.has(it.blocker_stage) ? it.blocker_stage : 'all'
  ensureBreakdown(it.project_id)
}

function selectStage(pid: number, key: string) {
  if (!BD_STAGES.has(key)) return
  activeTab.value = activeTab.value === key ? 'all' : key
  ensureBreakdown(pid)
}

function h5Sections(pid: number): H5BreakdownSection[] {
  const bd = breakdownMap.value[pid]
  if (!bd) return []
  if (activeTab.value === 'all') {
    const rank: Record<string, number> = { bad: 3, warn: 2, ok: 1, done: 0, idle: -1 }
    const order: Record<string, number> = { purchase: 0, produce: 1, design: 2, electric: 3, quality: 4, ship: 5 }
    return [...bd.sections].sort((a, b) => {
      const ra = rank[a.state] ?? -1
      const rb = rank[b.state] ?? -1
      if (ra !== rb) return rb - ra
      return (order[a.key] ?? 9) - (order[b.key] ?? 9)
    })
  }
  return bd.sections.filter(s => s.key === activeTab.value)
}

async function load(clearCache = false) {
  loading.value = true
  err.value = ''
  try {
    const { data } = await http.get('/pipeline/board')
    board.value = data
    if (clearCache) {
      breakdownMap.value = {}
      breakdownErr.value = {}
    }
    if (expandedId.value !== null) {
      ensureBreakdown(expandedId.value, clearCache)
    }
  } catch (e: any) {
    err.value = errText(e, '加载输送线失败')
  } finally {
    loading.value = false
  }
}

function openSheet(it: H5PipelineItem, kind: 'self' | 'upstream') {
  sheetItem.value = it
  sheetStage.value = !board.value?.is_manager && it.my_stage ? it.my_stage : it.blocker_stage
  sheetKind.value = kind
  sheetOpen.value = true
}

async function doUrge(it: H5PipelineItem) {
  urgingId.value = it.project_id
  try {
    const { data } = await http.post(`/pipeline/${it.project_id}/urge`, { stage: it.blocker_stage })
    toast(data?.message || '已催办')
  } catch (e: any) {
    toast(errText(e, '催办失败'))
  } finally {
    urgingId.value = null
  }
}

onMounted(load)
</script>

<template>
  <div class="wrap">
    <div class="panel">
      <header class="hd">
        <button type="button" class="back" @click="router.push('/')">‹</button>
        <div class="ttl">
          <div class="t1">在制机器输送线</div>
          <div class="t2">
            <b class="tx-red">{{ board?.counts.bad || 0 }} 红</b> ·
            <b class="tx-warn">{{ board?.counts.warn || 0 }} 黄</b> ·
            共 {{ board?.counts.total || 0 }} 台
          </div>
        </div>
        <button type="button" class="tbtn" @click="load(true)">刷新</button>
      </header>

      <div class="filters">
        <button type="button" :class="{ on: filter === 'all' }" @click="filter = 'all'">全部 ({{ board?.counts.total || 0 }})</button>
        <button type="button" :class="{ on: filter === 'mine' }" @click="filter = 'mine'">卡在我这 ({{ board?.mine_counts.total || 0 }})</button>
        <button type="button" :class="{ on: filter === 'bad' }" @click="filter = 'bad'">红灯 ({{ board?.counts.bad || 0 }})</button>
        <button type="button" :class="{ on: filter === 'warn' }" @click="filter = 'warn'">黄灯 ({{ board?.counts.warn || 0 }})</button>
      </div>

      <main class="scroll">
        <p v-if="err" class="err">{{ err }}</p>
        <div v-else-if="loading && !board" class="empty">加载中…</div>
        <div v-else-if="!list.length" class="empty">暂无符合条件的在制机器</div>

        <div v-for="it in list" :key="it.project_id" class="card" :class="`lv-${it.level}`">
          <div class="c-top" @click="toggleCard(it)">
            <div class="c-line1">
              <span class="c-code">{{ it.code }} {{ it.name }}</span>
              <span class="tag" :class="`tag-${it.level}`">
                {{ it.level === 'bad' ? '红灯' : it.level === 'warn' ? '黄灯' : '正常' }}
              </span>
            </div>
            <div class="c-line2">
              <span v-if="it.level !== 'ok'">
                卡在 <b :class="it.level === 'bad' ? 'tx-red' : 'tx-warn'">{{ it.blocker_label }} · {{ it.blocker_owner }}</b>
                <template v-if="it.blocker_days != null"> 已 {{ it.blocker_days.toFixed(1) }} 天</template>
              </span>
              <span v-else class="tx-good">正常推进中</span>
              <span v-if="it.deliver_date" class="c-due">交期 {{ it.deliver_date.slice(5) }}</span>
            </div>
            <div class="seg7">
              <span v-for="s in it.stages" :key="s.key" :style="{ background: SEG_COLOR[s.state] || '#cfd5dd' }"></span>
            </div>
          </div>

          <div v-if="it.active_note" class="c-note">
            <template v-if="it.active_note.kind === 'upstream'">
              <b class="tx-blue">被{{ it.active_note.upstream_label }}卡住：</b>{{ it.active_note.note }}
            </template>
            <template v-else>
              <b>本部门在赶：</b>{{ it.active_note.promised_date || '' }} {{ it.active_note.note || '' }}
            </template>
          </div>

          <!-- 展开 7 站详情 + 各板块细分进度条 + 动作按钮 -->
          <div v-if="expandedId === it.project_id" class="c-exp">
            <div class="st-grid">
              <button
                v-for="s in it.stages"
                :key="s.key"
                type="button"
                class="st-cell"
                :class="{
                  'is-tap': BD_STAGES.has(s.key),
                  'is-on': activeTab === s.key,
                }"
                @click="selectStage(it.project_id, s.key)"
              >
                <div class="st-l">{{ s.label }}</div>
                <div class="st-v" :class="`st-${s.state}`">
                  <template v-if="s.key === 'order' && s.days != null">{{ s.days.toFixed(1) }}天</template>
                  <template v-else-if="s.state === 'done'">✓</template>
                  <template v-else-if="s.days != null">{{ s.days.toFixed(1) }}天</template>
                  <template v-else>{{ s.owner }}</template>
                </div>
              </button>
            </div>

            <!-- 板块细分进度 -->
            <div class="bd-box">
              <div class="bd-hd">
                <span class="bd-ttl">
                  {{ activeTab === 'all' ? '全部板块细分进度' : `${h5Sections(it.project_id)[0]?.label || ''}细分进度` }}
                </span>
                <div class="bd-hd-r">
                  <span class="bd-lg"><i></i>已到</span>
                  <span class="bd-lg is-p"><i></i>在途</span>
                  <button
                    type="button"
                    class="bd-toggle"
                    @click="activeTab = activeTab === 'all' ? (BD_STAGES.has(it.blocker_stage) ? it.blocker_stage : 'purchase') : 'all'"
                  >{{ activeTab === 'all' ? '看主卡点' : '看全部' }}</button>
                </div>
              </div>

              <div v-if="breakdownLoading[it.project_id] && !breakdownMap[it.project_id]" class="bd-msg">
                正在加载细分进度…
              </div>
              <div v-else-if="breakdownErr[it.project_id]" class="bd-msg is-err">
                {{ breakdownErr[it.project_id] }}
                <button type="button" class="bd-retry" @click="ensureBreakdown(it.project_id, true)">重试</button>
              </div>
              <div v-else class="bd-secs">
                <div v-for="sec in h5Sections(it.project_id)" :key="sec.key" class="bd-sec">
                  <div class="bd-sec-hd">
                    <span class="bd-sec-nm">
                      <span class="bd-dot" :class="`dot-${sec.state}`"></span>
                      {{ sec.label }}
                    </span>
                    <span class="bd-sec-sum">{{ sec.summary }}</span>
                  </div>
                  <div v-if="!sec.items.length" class="bd-none">暂无细分项</div>
                  <div v-else class="bd-list">
                    <div
                      v-for="row in sec.items"
                      :key="row.key"
                      class="bd-row"
                      :class="`row-${row.state}`"
                    >
                      <div class="bd-row-t">
                        <span class="bd-row-l">
                          <span class="bd-row-lbl">{{ row.label }}</span>
                          <span v-if="row.owner && row.owner !== '—'" class="bd-row-own">{{ row.owner }}</span>
                        </span>
                        <span class="bd-row-s" :class="`stx-${row.state}`">{{ row.summary }}</span>
                      </div>
                      <div class="bd-bar">
                        <span v-if="row.pct > 0" class="bd-f is-done" :style="{ width: row.pct + '%' }"></span>
                        <span
                          v-if="row.in_progress_pct > 0"
                          class="bd-f"
                          :class="row.state === 'bad' ? 'is-bad' : (row.state === 'warn' ? 'is-warn' : 'is-prog')"
                          :style="{ width: row.in_progress_pct + '%' }"
                        ></span>
                      </div>
                      <div v-if="row.meta" class="bd-meta" :class="`m-${row.state}`">{{ row.meta }}</div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <div class="c-ops">
              <button type="button" class="btn-ghost" @click="openSheet(it, 'upstream')">被上游卡住</button>
              <button type="button" class="btn-blue" @click="openSheet(it, 'self')">填完成日期</button>
              <button v-if="it.level !== 'ok'" type="button" class="btn-warn" :disabled="urgingId === it.project_id" @click="doUrge(it)">催办</button>
            </div>
          </div>
        </div>
      </main>
    </div>

    <H5PipelineNoteSheet
      :open="sheetOpen"
      :item="sheetItem"
      :default-stage="sheetStage"
      :default-kind="sheetKind"
      @close="sheetOpen = false"
      @saved="load(true)"
    />
  </div>
</template>

<style scoped>
.wrap { min-height: 100vh; min-height: 100dvh; background: var(--h5-bg); display: flex; justify-content: center }
.panel {
  width: 100%; max-width: 440px; height: 100vh; height: 100dvh;
  display: flex; flex-direction: column;
  background: var(--h5-panel); background-image: var(--h5-screen-wash), var(--h5-panel);
}
.hd {
  flex: none; display: flex; align-items: center; gap: 10px;
  padding: calc(var(--h5-safe-top) + 14px) 16px 10px;
}
.back {
  width: 34px; height: 34px; border-radius: 50%; border: 1px solid rgba(255,255,255,.85);
  background: rgba(255,255,255,.7); color: var(--h5-ink); font-size: 20px; line-height: 1; cursor: pointer;
}
.ttl { flex: 1; min-width: 0 }
.t1 { font-size: 16px; font-weight: 700; color: var(--h5-ink) }
.t2 { font-size: 12px; color: var(--h5-ink-2); margin-top: 2px }
.tbtn {
  border: 1px solid rgba(255,255,255,.85); background: rgba(255,255,255,.65);
  color: var(--h5-ink-2); border-radius: 999px; padding: 6px 13px;
  font: 600 12px var(--h5-font); cursor: pointer;
}

.filters {
  flex: none; display: flex; gap: 6px; overflow-x: auto; padding: 2px 16px 10px;
}
.filters button {
  flex: none; border: 1px solid rgba(255,255,255,.8); background: rgba(255,255,255,.6);
  color: var(--h5-ink-2); border-radius: 999px; padding: 6px 12px;
  font: 600 12px var(--h5-font); cursor: pointer;
}
.filters button.on { background: var(--h5-grad-btn); color: #fff; border-color: transparent }

.scroll { flex: 1; overflow-y: auto; padding: 2px 16px 20px; display: flex; flex-direction: column; gap: 10px }
.err { margin: 0; font-size: 12px; color: var(--h5-danger); background: rgba(196,54,47,.1); border-radius: 12px; padding: 10px 12px }
.empty { text-align: center; color: var(--h5-ink-3); font-size: 13px; padding: 48px 0 }

.card {
  background: rgba(255,255,255,.84); border: 1px solid rgba(255,255,255,.9);
  border-radius: 16px; padding: 12px 14px; box-shadow: var(--h5-sh-card);
}
.card.lv-bad { box-shadow: 0 0 0 1px rgba(196,54,47,.25), var(--h5-sh-card) }
.c-top { cursor: pointer; display: flex; flex-direction: column; gap: 6px }
.c-line1 { display: flex; align-items: center; justify-content: space-between; gap: 8px }
.c-code { font-size: 13.5px; font-weight: 700; color: var(--h5-ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
.tag { flex: none; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px }
.tag-bad { background: rgba(196,54,47,.12); color: var(--h5-danger) }
.tag-warn { background: rgba(169,106,8,.13); color: var(--h5-warn) }
.tag-ok { background: rgba(42,122,82,.12); color: var(--h5-good) }
.c-line2 { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; color: var(--h5-ink-2) }
.c-due { color: var(--h5-ink-3); font-size: 11.5px; flex: none }
.seg7 { display: flex; gap: 4px; padding-top: 2px }
.seg7 span { flex: 1; height: 5px; border-radius: 3px }

.c-note {
  margin-top: 8px; padding: 7px 10px; border-radius: 10px;
  background: rgba(24,32,50,.04); font-size: 12px; color: var(--h5-ink-2); line-height: 1.45;
}
.c-exp { margin-top: 10px; padding-top: 10px; border-top: 1px solid rgba(24,32,50,.07); display: flex; flex-direction: column; gap: 10px }
.st-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 3px; text-align: center }
.st-cell {
  border: 1px solid transparent; background: transparent; border-radius: 8px;
  padding: 5px 2px; font-family: var(--h5-font); cursor: default;
}
.st-cell.is-tap { cursor: pointer; background: rgba(24,32,50,.03) }
.st-cell.is-on {
  background: rgba(43,110,246,.1); border-color: rgba(43,110,246,.45);
}
.st-l { font-size: 11px; color: var(--h5-ink-3) }
.st-cell.is-on .st-l { color: var(--h5-blue); font-weight: 600 }
.st-v { font-size: 11px; margin-top: 3px; font-weight: 600; font-variant-numeric: tabular-nums }
.st-done { color: var(--h5-good) }
.st-ok { color: var(--h5-good) }
.st-warn { color: var(--h5-warn) }
.st-bad { color: var(--h5-danger) }
.st-idle { color: var(--h5-ink-4); font-weight: 400 }

/* 细分进度条卡片 */
.bd-box {
  background: rgba(24,32,50,.035);
  border-radius: 12px;
  padding: 9px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.bd-hd { display: flex; align-items: center; justify-content: space-between; gap: 6px }
.bd-ttl { font-size: 12px; font-weight: 700; color: var(--h5-ink) }
.bd-hd-r { display: flex; align-items: center; gap: 8px }
.bd-lg { font-size: 10.5px; color: var(--h5-ink-3); display: inline-flex; align-items: center; gap: 3px }
.bd-lg i { width: 7px; height: 7px; border-radius: 2px; background: var(--h5-good); display: inline-block }
.bd-lg.is-p i { background: var(--h5-blue) }
.bd-toggle {
  border: 1px solid rgba(43,110,246,.3); background: #fff; color: var(--h5-blue);
  border-radius: 999px; padding: 2px 9px; font: 600 11px var(--h5-font); cursor: pointer;
}
.bd-msg { text-align: center; font-size: 12px; color: var(--h5-ink-3); padding: 10px 0 }
.bd-msg.is-err { color: var(--h5-danger) }
.bd-retry { border: 0; background: none; color: var(--h5-blue); font-size: 12px; cursor: pointer; margin-left: 6px }

.bd-secs { display: flex; flex-direction: column; gap: 8px }
.bd-sec {
  background: rgba(255,255,255,.88); border: 1px solid rgba(255,255,255,.95);
  border-radius: 10px; padding: 8px 10px; display: flex; flex-direction: column; gap: 7px;
}
.bd-sec-hd { display: flex; align-items: center; justify-content: space-between; gap: 6px }
.bd-sec-nm { font-size: 12.5px; font-weight: 700; color: var(--h5-ink); display: inline-flex; align-items: center; gap: 5px }
.bd-sec-sum { font-size: 11px; color: var(--h5-ink-3); font-variant-numeric: tabular-nums }
.bd-dot { width: 6px; height: 6px; border-radius: 50%; background: #cfd5dd }
.dot-done { background: var(--h5-good) }
.dot-ok { background: var(--h5-blue) }
.dot-warn { background: var(--h5-warn) }
.dot-bad { background: var(--h5-danger) }
.bd-none { font-size: 11.5px; color: var(--h5-ink-4) }

.bd-list { display: flex; flex-direction: column; gap: 7px }
.bd-row { display: flex; flex-direction: column; gap: 3px }
.bd-row.row-na { opacity: .65 }
.bd-row-t { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px }
.bd-row-l { display: inline-flex; align-items: center; gap: 5px; min-width: 0 }
.bd-row-lbl { font-weight: 600; color: var(--h5-ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis }
.bd-row-own {
  font-size: 10.5px; color: var(--h5-ink-3); background: rgba(24,32,50,.05);
  padding: 0 5px; border-radius: 4px; white-space: nowrap;
}
.bd-row-s { font-size: 11px; color: var(--h5-ink-2); font-variant-numeric: tabular-nums; white-space: nowrap }
.stx-done { color: var(--h5-good); font-weight: 600 }
.stx-bad { color: var(--h5-danger); font-weight: 600 }
.stx-warn { color: var(--h5-warn); font-weight: 600 }
.stx-na, .stx-idle { color: var(--h5-ink-4) }

.bd-bar { height: 6px; border-radius: 3px; background: rgba(24,32,50,.08); overflow: hidden; display: flex }
.bd-f { height: 100%; transition: width .2s ease }
.bd-f.is-done { background: var(--h5-good) }
.bd-f.is-prog { background: var(--h5-blue) }
.bd-f.is-warn { background: var(--h5-warn) }
.bd-f.is-bad { background: var(--h5-danger) }

.bd-meta { font-size: 10.5px; color: var(--h5-ink-3) }
.bd-meta.m-bad { color: var(--h5-danger); font-weight: 500 }
.bd-meta.m-warn { color: var(--h5-warn); font-weight: 500 }

.c-ops { display: flex; gap: 8px }
.c-ops button { flex: 1; padding: 8px 6px; border-radius: 10px; font: 600 12.5px var(--h5-font); cursor: pointer }
.btn-ghost { background: #fff; border: 1px solid rgba(43,110,246,.3); color: var(--h5-blue) }
.btn-blue { background: var(--h5-grad-btn); border: 0; color: #fff; box-shadow: var(--h5-sh-btn-sm) }
.btn-warn { flex: none !important; padding: 8px 14px !important; background: rgba(169,106,8,.13); border: 0; color: var(--h5-warn) }

.tx-red { color: var(--h5-danger) }
.tx-warn { color: var(--h5-warn) }
.tx-good { color: var(--h5-good) }
.tx-blue { color: var(--h5-blue) }
</style>
