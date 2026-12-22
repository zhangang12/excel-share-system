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

const router = useRouter()
const board = ref<H5Board | null>(null)
const loading = ref(true)
const err = ref('')
const filter = ref<'all' | 'mine' | 'bad' | 'warn'>('all')
const expandedId = ref<number | null>(null)
const urgingId = ref<number | null>(null)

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

async function load() {
  loading.value = true
  err.value = ''
  try {
    const { data } = await http.get('/pipeline/board')
    board.value = data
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
        <button type="button" class="tbtn" @click="load">刷新</button>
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
          <div class="c-top" @click="expandedId = expandedId === it.project_id ? null : it.project_id">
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

          <!-- 展开 7 站详情 + 动作按钮 -->
          <div v-if="expandedId === it.project_id" class="c-exp">
            <div class="st-grid">
              <div v-for="s in it.stages" :key="s.key" class="st-cell">
                <div class="st-l">{{ s.label }}</div>
                <div class="st-v" :class="`st-${s.state}`">
                  <template v-if="s.key === 'order' && s.days != null">{{ s.days.toFixed(1) }}天</template>
                  <template v-else-if="s.state === 'done'">✓</template>
                  <template v-else-if="s.days != null">{{ s.days.toFixed(1) }}天</template>
                  <template v-else>{{ s.owner }}</template>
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
      @saved="load"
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
.st-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; text-align: center }
.st-l { font-size: 11px; color: var(--h5-ink-3) }
.st-v { font-size: 11px; margin-top: 3px; font-weight: 600; font-variant-numeric: tabular-nums }
.st-done { color: var(--h5-good) }
.st-ok { color: var(--h5-good) }
.st-warn { color: var(--h5-warn) }
.st-bad { color: var(--h5-danger) }
.st-idle { color: var(--h5-ink-4); font-weight: 400 }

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
