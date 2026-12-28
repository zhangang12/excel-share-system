<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Refresh, Setting, FullScreen, Search } from '@element-plus/icons-vue'
import {
  pipelineApi,
  type PipelineBoard,
  type PipelineBreakdown,
  type PipelineBreakdownSection,
  type PipelineItem,
} from '@/api/pipeline'
import { useAuthStore } from '@/stores/auth'
import StatusPill from '@/components/StatusPill.vue'
import PipelineStageNoteDialog from '@/components/PipelineStageNoteDialog.vue'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

const loading = ref(false)
const board = ref<PipelineBoard | null>(null)
const keyword = ref('')
const deptFilter = ref('')
const includeSpare = ref(route.query.spare === '1')
const levelFilter = ref<'all' | 'mine' | 'bad' | 'warn'>('all')
const openId = ref<number | null>(null)
const openTab = ref<string>('all')
let consumedOpenQuery = false

// 单机板块细分进度缓存（按需懒加载，不拖慢主列表）
const breakdownMap = ref<Record<number, PipelineBreakdown>>({})
const breakdownLoading = ref<Record<number, boolean>>({})
const breakdownError = ref<Record<number, string>>({})

const BREAKDOWN_STAGES = new Set(['design', 'purchase', 'produce', 'electric', 'quality', 'ship'])

// 卡点说明弹窗
const noteVisible = ref(false)
const noteItem = ref<PipelineItem | null>(null)
const noteStage = ref<string | null>(null)
const noteKind = ref<'self' | 'upstream'>('self')

// 阈值设置弹窗
const cfgVisible = ref(false)
const cfgForm = ref<Record<string, { yellow: number; red: number }>>({})
const cfgLabels = ref<Record<string, string>>({})
const cfgSaving = ref(false)

const urgingId = ref<number | null>(null)
let timer: number | undefined

const canViewDetail = computed(() => auth.hasMenu('list'))

async function ensureBreakdown(pid: number, force = false) {
  if (!force && breakdownMap.value[pid]) return
  if (breakdownLoading.value[pid]) return
  breakdownLoading.value = { ...breakdownLoading.value, [pid]: true }
  breakdownError.value = { ...breakdownError.value, [pid]: '' }
  try {
    const data = await pipelineApi.getBreakdown(pid)
    breakdownMap.value = { ...breakdownMap.value, [pid]: data }
  } catch (e: any) {
    breakdownError.value = {
      ...breakdownError.value,
      [pid]: e?.response?.data?.detail || '加载细分进度失败',
    }
  } finally {
    breakdownLoading.value = { ...breakdownLoading.value, [pid]: false }
  }
}

async function load(clearCache = false) {
  loading.value = true
  try {
    const res = await pipelineApi.getBoard({ include_spare: includeSpare.value })
    board.value = res
    if (clearCache) {
      breakdownMap.value = {}
      breakdownError.value = {}
    }
    // 🆕 #487：进入输送线默认折叠列表（不自动展开）；仅从分项页点「返回输送线」带 ?open=<pid> 返回时恢复展开该行
    if (!consumedOpenQuery) {
      consumedOpenQuery = true
      const qOpen = Number(route.query.open)
      if (qOpen && res.items.some(x => x.project_id === qOpen)) {
        openId.value = qOpen
        const qTab = typeof route.query.tab === 'string' ? route.query.tab : 'all'
        openTab.value = qTab === 'all' || BREAKDOWN_STAGES.has(qTab) ? qTab : 'all'
        nextTick(() => {
          document.querySelector(`[data-pl-pid="${qOpen}"]`)?.scrollIntoView({ block: 'nearest' })
        })
      }
    }
    if (openId.value !== null && res.items.some(x => x.project_id === openId.value)) {
      ensureBreakdown(openId.value, clearCache)
    }
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '加载输送线失败')
  } finally {
    loading.value = false
  }
}

const filteredItems = computed<PipelineItem[]>(() => {
  const list = board.value?.items || []
  const kw = keyword.value.trim().toLowerCase()
  return list.filter((it) => {
    if (levelFilter.value === 'mine' && !it.is_mine) return false
    if (levelFilter.value === 'bad' && it.level !== 'bad') return false
    if (levelFilter.value === 'warn' && it.level !== 'warn') return false
    if (deptFilter.value) {
      const hit = it.stages.some(s => s.key === deptFilter.value && ['bad', 'warn', 'ok'].includes(s.state))
      if (!hit) return false
    }
    if (kw) {
      const text = `${it.code} ${it.name} ${it.blocker_owner} ${it.blocker_label}`.toLowerCase()
      if (!text.includes(kw)) return false
    }
    return true
  })
})

function toggleRow(pid: number) {
  if (openId.value === pid) {
    openId.value = null
  } else {
    openId.value = pid
    openTab.value = 'all'
    ensureBreakdown(pid)
  }
}

function clickStage(pid: number, stageKey: string) {
  if (!BREAKDOWN_STAGES.has(stageKey)) {
    toggleRow(pid)
    return
  }
  if (openId.value === pid && openTab.value === stageKey) {
    openId.value = null
    return
  }
  openId.value = pid
  openTab.value = stageKey
  ensureBreakdown(pid)
}

function visibleSections(pid: number): PipelineBreakdownSection[] {
  const bd = breakdownMap.value[pid]
  if (!bd) return []
  if (openTab.value === 'all') {
    // 全部总览：红/黄/进行中优先，再按流程顺序排（保留采购/生产靠前易扫视）
    const rank: Record<string, number> = { bad: 3, warn: 2, ok: 1, done: 0, idle: -1 }
    const order: Record<string, number> = { purchase: 0, produce: 1, design: 2, electric: 3, quality: 4, ship: 5 }
    return [...bd.sections].sort((a, b) => {
      const ra = rank[a.state] ?? -1
      const rb = rank[b.state] ?? -1
      if (ra !== rb) return rb - ra
      return (order[a.key] ?? 9) - (order[b.key] ?? 9)
    })
  }
  return bd.sections.filter(s => s.key === openTab.value)
}

function sectionBadgeText(st: string): string {
  if (st === 'done') return '已完成'
  if (st === 'bad') return '红灯'
  if (st === 'warn') return '黄灯'
  if (st === 'ok') return '进行中'
  return '待开始'
}

function sectionBadgeVariant(st: string): 'success' | 'danger' | 'warn' | 'info' {
  if (st === 'done') return 'success'
  if (st === 'bad') return 'danger'
  if (st === 'warn') return 'warn'
  return 'info'
}

function toggleDept(k: string) {
  deptFilter.value = deptFilter.value === k ? '' : k
}

function openNoteDialog(it: PipelineItem, kind: 'self' | 'upstream' = 'self', stageKey?: string | null) {
  noteItem.value = it
  noteStage.value = stageKey || (!board.value?.is_manager && it.my_stage ? it.my_stage : it.blocker_stage)
  noteKind.value = kind
  noteVisible.value = true
}

async function doUrge(it: PipelineItem) {
  urgingId.value = it.project_id
  try {
    const r = await pipelineApi.urge(it.project_id, it.blocker_stage)
    ElMessage.success(r.message)
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '催办失败')
  } finally {
    urgingId.value = null
  }
}

function pipelineReturnQuery(it: PipelineItem): Record<string, string> {
  const q: Record<string, string> = {
    from: 'pipeline',
    pid: String(it.project_id),
    pcode: it.code,
  }
  if (openTab.value && openTab.value !== 'all') q.ptab = openTab.value
  if (includeSpare.value) q.pspare = '1'
  return q
}

function goProject(it: PipelineItem) {
  if (canViewDetail.value) router.push({ path: `/projects/${it.project_id}`, query: pipelineReturnQuery(it) })
  else router.push({ name: 'overview' })
}

// 🆕 #486：细分板块项点击直达对应业务页/清单/分组 tab（按当前账号菜单权限自动路由）
const PURCHASE_SHEET_NAME: Record<string, string> = {
  standard: '标准件清单',
  material: '不锈钢原料下料单',
  laser: '激光件清单',
  outsource: '外协加工',
  elec_po: '电工采购单',
}
const PRODUCE_TAB_MAP: Record<string, string> = {
  sheetmetal: 'sm',
  sealing: 'seal',
  assembly: 'asm',
}

interface LinkTarget {
  path: string
  query?: Record<string, string>
  tip: string
}

function getBreakdownRowLink(it: PipelineItem, secKey: string, rowKey: string): LinkTarget | null {
  if (secKey === 'purchase') {
    const sheetName = PURCHASE_SHEET_NAME[rowKey]
    if (sheetName) {
      if (canViewDetail.value) {
        return { path: `/projects/${it.project_id}`, query: { sheet: sheetName }, tip: `打开项目详单 · ${sheetName}` }
      }
      if (auth.hasMenu('purchase_mgmt')) {
        return { path: '/purchase-mgmt', query: { tab: 'items', code: it.code, source: rowKey }, tip: `打开采购明细 · ${sheetName}` }
      }
      return null
    }
    if (rowKey === 'loose') {
      if (auth.hasMenu('purchase_mgmt')) {
        return { path: '/purchase-mgmt', query: { tab: 'items', code: it.code, source: 'loose' }, tip: '打开采购明细（散单）' }
      }
      if (canViewDetail.value) {
        return { path: `/projects/${it.project_id}`, tip: '打开项目详单' }
      }
      return null
    }
  }
  if (secKey === 'produce') {
    const tab = PRODUCE_TAB_MAP[rowKey]
    if (auth.hasMenu('produce')) {
      return { path: '/dept/produce', query: tab ? { tab, code: it.code } : { code: it.code }, tip: '打开生产部工作台' }
    }
    if (canViewDetail.value) {
      return { path: `/projects/${it.project_id}`, query: rowKey === 'sheetmetal' ? { sheet: '钣金装配' } : undefined, tip: '打开项目详单 · 钣金装配' }
    }
    return null
  }
  if (secKey === 'design') {
    if (rowKey === 'bom_sheets' && canViewDetail.value) {
      return { path: `/projects/${it.project_id}`, tip: '打开项目详单（5 张 BOM 清单）' }
    }
    if (auth.hasMenu('design')) {
      return { path: '/dept/design', query: { code: it.code }, tip: '打开设计部工作台' }
    }
    if (canViewDetail.value) {
      return { path: `/projects/${it.project_id}`, tip: '打开项目详单' }
    }
    return null
  }
  if (secKey === 'electric') {
    if (auth.hasMenu('electric')) {
      return { path: '/dept/electric', query: { code: it.code }, tip: '打开电工部工作台' }
    }
    if (canViewDetail.value) {
      return { path: `/projects/${it.project_id}`, query: { sheet: '电工采购单' }, tip: '打开项目详单 · 电工采购单' }
    }
    return null
  }
  if (secKey === 'quality') {
    if (auth.hasMenu('quality')) {
      return { path: '/dept/quality', query: { code: it.code }, tip: '打开质检部' }
    }
    if (auth.hasMenu('produce')) {
      return { path: '/dept/produce', query: { tab: 'asm', code: it.code }, tip: '打开生产部 · 装配组' }
    }
    return null
  }
  if (secKey === 'ship') {
    if (auth.hasMenu('logistics')) {
      return { path: '/logistics', query: { code: it.code }, tip: '打开物流发货部' }
    }
    if (canViewDetail.value) {
      return { path: `/projects/${it.project_id}`, tip: '打开项目详单' }
    }
    return null
  }
  return null
}

function goBreakdownRow(it: PipelineItem, secKey: string, rowKey: string) {
  const target = getBreakdownRowLink(it, secKey, rowKey)
  if (!target) return
  router.push({ path: target.path, query: { ...(target.query || {}), ...pipelineReturnQuery(it) } })
}

function goBreakdownSection(it: PipelineItem, secKey: string) {
  if (secKey === 'purchase') {
    if (auth.hasMenu('purchase_mgmt')) {
      router.push({ path: '/purchase-mgmt', query: { tab: 'items', code: it.code, ...pipelineReturnQuery(it) } })
      return
    }
  }
  const fallbackKey: Record<string, string> = {
    purchase: 'standard',
    produce: 'sheetmetal',
    design: 'sheetpkg',
    electric: 'mainboard',
    quality: 'quality_confirm',
    ship: 'confirm',
  }
  goBreakdownRow(it, secKey, fallbackKey[secKey] || '')
}

function openScreen() {
  router.push({ name: 'pipeline-screen' })
}

function openConfig() {
  if (!board.value) return
  const clone: Record<string, { yellow: number; red: number }> = {}
  for (const [k, v] of Object.entries(board.value.thresholds)) {
    clone[k] = { yellow: v.yellow, red: v.red }
  }
  cfgForm.value = clone
  cfgLabels.value = board.value.threshold_labels || {}
  cfgVisible.value = true
}

async function saveConfig() {
  cfgSaving.value = true
  try {
    const r = await pipelineApi.saveConfig(cfgForm.value)
    ElMessage.success(r.message)
    cfgVisible.value = false
    await load()
    window.dispatchEvent(new Event('pms:pipeline-updated'))
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '保存失败')
  } finally {
    cfgSaving.value = false
  }
}

function pillVariant(lvl: string): 'danger' | 'warn' | 'success' {
  if (lvl === 'bad') return 'danger'
  if (lvl === 'warn') return 'warn'
  return 'success'
}

onMounted(() => {
  load()
  timer = window.setInterval(load, 60_000)
})
onUnmounted(() => {
  if (timer) window.clearInterval(timer)
})
</script>

<template>
  <div class="pl-page" v-loading="loading">
    <!-- 页头：与设计部工作台同结构（品牌金竖条 + 筛选工具栏） -->
    <div class="pl-head">
      <div>
        <div class="pl-title-row">
          <span class="pl-gold-bar"></span>
          <h2 class="pl-title">输送线看板</h2>
        </div>
        <div class="pl-sub">
          下单 → 设计 → 采购 → 生产 → 电工 → 质检 → 发货 · 每站自动分段计时，只显大方向
          <span v-if="board?.updated_at" class="pl-upd">更新于 {{ board.updated_at }}</span>
        </div>
      </div>

      <div class="pl-actions">
        <el-input
          v-model="keyword"
          placeholder="搜项目编号/设备/负责人"
          clearable
          :prefix-icon="Search"
          style="width: 200px"
        />
        <el-select v-model="deptFilter" placeholder="全部部门" clearable style="width: 120px">
          <el-option v-for="d in (board?.dept_summary || [])" :key="d.key" :label="d.label" :value="d.key" />
        </el-select>
        <el-checkbox v-model="includeSpare" border @change="load(false)">含备机</el-checkbox>
        <el-button v-if="board?.is_manager" :icon="Setting" @click="openConfig">阈值设置</el-button>
        <el-button :icon="Refresh" @click="load(true)">刷新</el-button>
        <el-button type="primary" :icon="FullScreen" @click="openScreen">投到大屏</el-button>
      </div>
    </div>

    <!-- 各部门在手机器比例条（按红灯数排序；点击可筛选该部门） -->
    <div v-if="board?.dept_summary?.length" class="pl-card pl-dept-card">
      <div class="pl-dept-hd">
        <span class="pl-sec-title">各部门在手机器</span>
        <span class="pl-hint">按红灯数排序 · 点击部门可筛选</span>
      </div>
      <div class="pl-dept-grid">
        <div
          v-for="d in board.dept_summary"
          :key="d.key"
          class="pl-dept-item"
          :class="{ active: deptFilter === d.key }"
          @click="toggleDept(d.key)"
        >
          <div class="pl-dept-top">
            <span class="pl-dept-name">{{ d.label }}</span>
            <span
              class="pl-dept-avg"
              :class="{ 'is-bad': d.avg_days >= 3, 'is-warn': d.avg_days >= 2 && d.avg_days < 3 }"
            >
              均停 {{ d.avg_days.toFixed(1) }}天
            </span>
          </div>
          <div class="pl-dept-bar">
            <span v-if="d.bad" :style="{ width: (d.bad / Math.max(1, d.total) * 100) + '%', background: '#ef4444' }"></span>
            <span v-if="d.warn" :style="{ width: (d.warn / Math.max(1, d.total) * 100) + '%', background: '#f59e0b' }"></span>
            <span v-if="d.ok" :style="{ width: (d.ok / Math.max(1, d.total) * 100) + '%', background: '#10b981' }"></span>
          </div>
          <div class="pl-dept-foot">
            <template v-if="d.bad"><b class="tx-bad">{{ d.bad }} 红</b> · </template>
            <template v-if="d.warn"><b class="tx-warn">{{ d.warn }} 黄</b> · </template>
            在手 {{ d.total }} 台
          </div>
        </div>
      </div>
    </div>

    <!-- 主列表卡片 -->
    <div class="pl-card pl-table-card">
      <div class="pl-toolbar">
        <div class="pl-seg">
          <button type="button" :class="{ on: levelFilter === 'all' }" @click="levelFilter = 'all'">
            全部在制 ({{ board?.counts.total || 0 }})
          </button>
          <button type="button" :class="{ on: levelFilter === 'mine' }" @click="levelFilter = 'mine'">
            卡在我这 ({{ board?.mine_counts.total || 0 }})
          </button>
          <button type="button" :class="{ on: levelFilter === 'bad' }" @click="levelFilter = 'bad'">
            红灯 ({{ board?.counts.bad || 0 }})
          </button>
          <button type="button" :class="{ on: levelFilter === 'warn' }" @click="levelFilter = 'warn'">
            黄灯 ({{ board?.counts.warn || 0 }})
          </button>
        </div>

        <div class="pl-pills">
          <StatusPill :text="`红 ${board?.counts.bad || 0}`" variant="danger" />
          <StatusPill :text="`黄 ${board?.counts.warn || 0}`" variant="warn" />
          <StatusPill :text="`正常 ${board?.counts.ok || 0}`" variant="success" />
        </div>
      </div>

      <!-- 深 Navy 表头 -->
      <div class="pl-thead pl-rowgrid">
        <div>项目编号 / 设备</div>
        <div>7 站工况（点任意板块查看细分进度 · 下单=总历时）</div>
        <div class="text-right">主卡点</div>
      </div>

      <!-- 数据行 -->
      <div v-if="!filteredItems.length" class="pl-empty">
        暂无符合条件的在制机器
      </div>

      <template v-for="it in filteredItems" :key="it.project_id">
        <div
          class="pl-row pl-rowgrid"
          :class="{ open: openId === it.project_id, [`lv-${it.level}`]: true }"
          :data-pl-pid="it.project_id"
          @click="toggleRow(it.project_id)"
        >
          <div class="pl-proj">
            <div class="pl-proj-top">
              <span class="pl-code">{{ it.code }}</span>
              <span v-if="it.deliver_date" class="pl-due">交期 {{ it.deliver_date.slice(5) }}</span>
            </div>
            <div class="pl-name" :title="it.name">{{ it.name }}</div>
          </div>

          <div class="pl-track">
            <div
              v-for="s in it.stages"
              :key="s.key"
              class="pl-st"
              :class="[
                `st-${s.state}`,
                {
                  'is-clickable': BREAKDOWN_STAGES.has(s.key),
                  'is-selected': openId === it.project_id && openTab === s.key,
                },
              ]"
              :title="s.key === 'order'
                ? `销售下单：${s.owner}${it.order_date ? '（' + it.order_date + ' 下单' : '（'}${s.days != null ? '，总历时 ' + s.days.toFixed(1) + ' 天）' : '）'}`
                : `${s.label}：${s.owner}${s.days != null ? '（已停 ' + s.days.toFixed(1) + ' 天）' : ''}${s.overdue_due_date ? ' · 预计 ' + s.overdue_due_date + ' 已超期' : ''} · 点击查看细分进度`"
              @click.stop="clickStage(it.project_id, s.key)"
            >
              <div class="pl-st-nm">{{ s.label }}</div>
              <div class="pl-st-bar"></div>
              <div class="pl-st-who" :class="{ 'is-order-days': s.key === 'order' && s.days != null }">
                <template v-if="s.key === 'order' && s.days != null">{{ s.days.toFixed(1) }}天</template>
                <template v-else-if="s.state === 'done'">✓</template>
                <template v-else-if="s.days != null">{{ s.days.toFixed(1) }}天</template>
                <template v-else>{{ s.owner }}</template>
              </div>
            </div>
          </div>

          <div class="pl-blocker">
            <StatusPill
              :text="it.level === 'ok' ? '正常' : it.blocker_owner"
              :variant="pillVariant(it.level)"
            />
          </div>
        </div>

        <!-- 展开行：各板块细分进度条 + 卡点说明 / 抛球留痕 / 快捷操作 -->
        <div v-if="openId === it.project_id" class="pl-detail" @click.stop>
          <!-- 顶部卡点摘要 + 快捷操作 -->
          <div class="pl-detail-top">
            <div class="pl-detail-meta">
              <template v-if="it.level !== 'ok'">
                <span>
                  <b>{{ it.blocker_label }}</b>（{{ it.blocker_owner }}）已停
                  <b class="num">{{ (it.blocker_days ?? 0).toFixed(1) }} 天</b>
                  <template v-if="it.stages[it.worst_idx]?.threshold_yellow">
                    · 黄线 {{ it.stages[it.worst_idx].threshold_yellow }}天 / 红线 {{ it.stages[it.worst_idx].threshold_red }}天
                  </template>
                  <template v-if="it.stages[it.worst_idx]?.overdue_due_date">
                    · 预计完成 {{ it.stages[it.worst_idx].overdue_due_date }} 已超期
                  </template>
                </span>
              </template>
              <template v-else>
                <span>各站均在正常阈值内，可查看下方各板块细分齐套进度。</span>
              </template>
            </div>

            <div class="pl-detail-note">
              <template v-if="it.active_note">
                <StatusPill
                  :text="it.active_note.kind === 'upstream' ? '被上游卡住' : '本部门在赶'"
                  :variant="it.active_note.kind === 'upstream' ? 'info' : 'warn'"
                />
                <span class="pl-note-txt">
                  <template v-if="it.active_note.kind === 'upstream'">
                    <b>{{ it.active_note.note }}</b>
                    → 已转告 <b class="tx-bad">{{ it.active_note.upstream_label }}</b>
                  </template>
                  <template v-else>
                    <b v-if="it.active_note.promised_date">承诺 {{ it.active_note.promised_date }} 完成</b>
                    <span v-if="it.active_note.note"> {{ it.active_note.note }}</span>
                  </template>
                  <span class="pl-note-by">（{{ it.active_note.by_name }} {{ it.active_note.created_at }}）</span>
                </span>
              </template>
              <span v-else-if="it.level !== 'ok'" class="pl-note-empty">
                负责人尚未填写卡点说明，系统每日企微提醒{{ it.level === 'bad' ? '并汇总抄送管理层' : '' }}。
              </span>
            </div>

            <div class="pl-detail-ops">
              <el-button size="small" @click.stop="openNoteDialog(it, 'self')">填完成日</el-button>
              <el-button size="small" @click.stop="openNoteDialog(it, 'upstream')">被上游卡住</el-button>
              <el-button
                v-if="it.level !== 'ok'"
                size="small"
                type="warning"
                plain
                :loading="urgingId === it.project_id"
                @click.stop="doUrge(it)"
              >催办</el-button>
              <el-button size="small" link type="primary" @click.stop="goProject(it)">
                {{ canViewDetail ? '项目详单' : '项目目录' }}
              </el-button>
            </div>
          </div>

          <!-- 板块细分进度区 -->
          <div class="pl-bd-wrap">
            <div class="pl-bd-bar">
              <div class="pl-bd-tabs">
                <button
                  type="button"
                  class="pl-bd-tab"
                  :class="{ on: openTab === 'all' }"
                  @click="openTab = 'all'"
                >全部板块</button>
                <button
                  v-for="sec in (breakdownMap[it.project_id]?.sections || [])"
                  :key="sec.key"
                  type="button"
                  class="pl-bd-tab"
                  :class="{ on: openTab === sec.key }"
                  @click="openTab = sec.key"
                >
                  <span class="pl-bd-dot" :class="`dot-${sec.state}`"></span>
                  <span>{{ sec.label }}</span>
                  <span v-if="sec.items.length" class="pl-bd-tab-pct">{{ sec.pct }}%</span>
                </button>
              </div>
              <div class="pl-bd-legend">
                <span><i class="lg-dot lg-done"></i>已到 / 完成</span>
                <span><i class="lg-dot lg-prog"></i>已下单 / 进行中</span>
                <span><i class="lg-dot lg-wait"></i>未开始 / 未下单</span>
              </div>
            </div>

            <div v-if="breakdownLoading[it.project_id] && !breakdownMap[it.project_id]" class="pl-bd-state">
              正在加载各板块细分进度…
            </div>
            <div v-else-if="breakdownError[it.project_id]" class="pl-bd-state is-err">
              {{ breakdownError[it.project_id] }}
              <el-button size="small" link type="primary" @click="ensureBreakdown(it.project_id, true)">重试</el-button>
            </div>
            <div
              v-else-if="breakdownMap[it.project_id]"
              class="pl-bd-grid"
              :class="{ 'is-single': openTab !== 'all' }"
            >
              <div
                v-for="sec in visibleSections(it.project_id)"
                :key="sec.key"
                class="pl-bd-card"
                :class="`sec-${sec.state}`"
              >
                <div class="pl-bd-card-hd">
                  <div class="pl-bd-card-l">
                    <span
                      class="pl-bd-card-ttl is-link"
                      title="点击跳转对应业务板块"
                      @click.stop="goBreakdownSection(it, sec.key)"
                    >{{ sec.label }}<span class="pl-bd-arrow">↗</span></span>
                    <StatusPill :text="sectionBadgeText(sec.state)" :variant="sectionBadgeVariant(sec.state)" />
                    <span class="pl-bd-card-sum">{{ sec.summary }}</span>
                  </div>
                  <span class="pl-bd-card-pct">{{ sec.pct }}%</span>
                </div>

                <div v-if="!sec.items.length" class="pl-bd-empty">暂无细分项</div>
                <div v-else class="pl-bd-rows">
                  <div
                    v-for="row in sec.items"
                    :key="row.key"
                    class="pl-bd-row"
                    :class="[`row-${row.state}`, { 'is-link': !!getBreakdownRowLink(it, sec.key, row.key) }]"
                    :title="getBreakdownRowLink(it, sec.key, row.key)?.tip || ''"
                    @click.stop="goBreakdownRow(it, sec.key, row.key)"
                  >
                    <div class="pl-bd-row-top">
                      <div class="pl-bd-row-l">
                        <span class="pl-bd-dot" :class="`dot-${row.state}`"></span>
                        <span class="pl-bd-row-lbl">{{ row.label }}</span>
                        <span v-if="row.owner && row.owner !== '—'" class="pl-bd-row-own">{{ row.owner }}</span>
                      </div>
                      <span class="pl-bd-row-sum" :class="`tx-st-${row.state}`">
                        {{ row.summary }}
                        <span v-if="getBreakdownRowLink(it, sec.key, row.key)" class="pl-bd-row-go">↗</span>
                      </span>
                    </div>

                    <div class="pl-bd-track">
                      <span
                        v-if="row.pct > 0"
                        class="pl-bd-fill is-done"
                        :style="{ width: row.pct + '%' }"
                      ></span>
                      <span
                        v-if="row.in_progress_pct > 0"
                        class="pl-bd-fill"
                        :class="row.state === 'bad' ? 'is-bad' : (row.state === 'warn' ? 'is-warn' : 'is-prog')"
                        :style="{ width: row.in_progress_pct + '%' }"
                      ></span>
                    </div>

                    <div v-if="row.meta" class="pl-bd-row-meta" :class="`meta-${row.state}`">
                      {{ row.meta }}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 阈值设置弹窗（管理层） -->
    <el-dialog v-model="cfgVisible" title="各环节黄 / 红灯停留阈值设置（天）" width="520px">
      <div class="cfg-hint">停留达到黄线亮黄灯提醒本人，达到红线亮红灯置顶并汇总抄送管理层；有预计完成日的超期自动亮红。</div>
      <div class="cfg-grid">
        <div class="cfg-head">环节</div>
        <div class="cfg-head">黄灯（天）</div>
        <div class="cfg-head">红灯（天）</div>
        <template v-for="(val, k) in cfgForm" :key="k">
          <div class="cfg-lbl">{{ cfgLabels[k] || k }}</div>
          <el-input-number v-model="val.yellow" :min="0.5" :max="60" :step="0.5" size="small" />
          <el-input-number v-model="val.red" :min="1" :max="90" :step="0.5" size="small" />
        </template>
      </div>
      <template #footer>
        <el-button @click="cfgVisible = false">取消</el-button>
        <el-button type="primary" :loading="cfgSaving" @click="saveConfig">保存生效</el-button>
      </template>
    </el-dialog>

    <PipelineStageNoteDialog
      v-model="noteVisible"
      :item="noteItem"
      :default-stage="noteStage"
      :default-kind="noteKind"
      @saved="load(true)"
    />
  </div>
</template>

<style scoped>
.pl-page {
  padding: 18px 22px 28px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.pl-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.pl-title-row { display: flex; align-items: center; gap: 10px; }
.pl-gold-bar { width: 4px; height: 20px; border-radius: 2px; background: var(--primary, #c8a24f); }
.pl-title { margin: 0; font-size: 19px; font-weight: 700; color: var(--brand-navy, #16293f); }
.pl-sub { margin-top: 4px; margin-left: 14px; font-size: 12.5px; color: #9ca3af; }
.pl-upd { margin-left: 10px; font-variant-numeric: tabular-nums; }
.pl-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

.pl-card {
  background: linear-gradient(180deg, #ffffff, #fbfcfd);
  border: 1px solid rgba(229, 231, 235, .85);
  border-radius: 14px;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .85), 0 1px 2px rgba(22, 41, 63, .06), 0 4px 12px rgba(22, 41, 63, .05);
}

/* 部门汇总卡片 */
.pl-dept-card { padding: 14px 18px; }
.pl-dept-hd { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
.pl-sec-title { font-size: 13px; font-weight: 700; color: var(--brand-navy, #16293f); }
.pl-hint { font-size: 12px; color: #9ca3af; }
.pl-dept-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 14px;
}
.pl-dept-item {
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid transparent;
  cursor: pointer;
  transition: all .15s;
}
.pl-dept-item:hover { background: #f8fafc; border-color: #e5e7eb; }
.pl-dept-item.active { background: #faf4e6; border-color: #c8a24f; }
.pl-dept-top { display: flex; align-items: baseline; justify-content: space-between; font-size: 12.5px; }
.pl-dept-name { font-weight: 600; color: #1f2937; }
.pl-dept-avg { font-size: 12px; color: #9ca3af; font-variant-numeric: tabular-nums; }
.pl-dept-avg.is-bad { color: #b91c1c; font-weight: 600; }
.pl-dept-avg.is-warn { color: #b45309; font-weight: 600; }
.pl-dept-bar {
  height: 8px;
  border-radius: 4px;
  background: #eef0f3;
  overflow: hidden;
  display: flex;
  margin: 6px 0 5px;
}
.pl-dept-foot { font-size: 12px; color: #9ca3af; white-space: nowrap; }
.tx-bad { color: #b91c1c; }
.tx-warn { color: #b45309; }

/* 主表格 */
.pl-table-card { overflow: hidden; }
.pl-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
}
.pl-seg {
  display: inline-flex;
  background: #fff;
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  padding: 3px;
  gap: 2px;
}
.pl-seg button {
  padding: 4px 12px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: #4b5563;
  font-size: 12.5px;
  cursor: pointer;
  transition: all .15s;
}
.pl-seg button.on {
  background: var(--brand-navy, #16293f);
  color: #fff;
  font-weight: 600;
}
.pl-pills { display: flex; align-items: center; gap: 6px; }

.pl-rowgrid {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr) 110px;
  gap: 14px;
  align-items: center;
}
.pl-thead {
  background: var(--brand-navy, #16293f);
  color: #e2e8f0;
  padding: 9px 16px;
  font-size: 12.5px;
  font-weight: 500;
}
.text-right { text-align: right; }

.pl-empty {
  padding: 44px 16px;
  text-align: center;
  color: #9ca3af;
  font-size: 13px;
}

.pl-row {
  padding: 11px 16px;
  border-bottom: 1px solid #f1f3f6;
  cursor: pointer;
  transition: background .15s;
}
.pl-row:hover { background: #fafbfc; }
.pl-row.open { background: #fbf8f0; }
.pl-row.lv-bad { box-shadow: inset 3px 0 0 #ef4444; }
.pl-row.lv-warn { box-shadow: inset 3px 0 0 #f59e0b; }

.pl-proj { min-width: 0; }
.pl-proj-top { display: flex; align-items: center; gap: 8px; font-size: 12.5px; white-space: nowrap; }
.pl-code { color: var(--link, #9a7220); font-weight: 700; font-variant-numeric: tabular-nums; }
.pl-due { color: #9ca3af; font-size: 12px; }
.pl-name {
  margin-top: 2px;
  font-size: 13.5px;
  font-weight: 500;
  color: #1f2937;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 7 站等宽步进条 */
.pl-track {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 6px;
}
.pl-st {
  min-width: 0;
  padding: 4px 5px;
  margin: -4px -5px;
  border-radius: 7px;
  border: 1px solid transparent;
  transition: background .15s, border-color .15s;
}
.pl-st.is-clickable:hover {
  background: rgba(200, 162, 79, .1);
  border-color: rgba(200, 162, 79, .35);
}
.pl-st.is-selected {
  background: rgba(22, 41, 63, .06);
  border-color: var(--primary, #c8a24f);
}
.pl-st-nm { font-size: 12px; color: #9ca3af; line-height: 1.25; white-space: nowrap; }
.pl-st-bar { height: 6px; border-radius: 3px; margin: 4px 0 3px; background: #e5e7eb; }
.pl-st-who {
  font-size: 12px;
  color: #4b5563;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}

.st-done .pl-st-bar { background: #a7f3d0; }
.st-done .pl-st-who { color: #9ca3af; }
.st-done .pl-st-who.is-order-days { color: #4b5563; font-weight: 500; }
.st-ok .pl-st-bar { background: #10b981; }
.st-ok .pl-st-nm { color: #047857; }
.st-warn .pl-st-bar { background: #f59e0b; }
.st-warn .pl-st-nm, .st-warn .pl-st-who { color: #b45309; font-weight: 600; }
.st-bad .pl-st-bar { background: #ef4444; }
.st-bad .pl-st-nm, .st-bad .pl-st-who { color: #b91c1c; font-weight: 700; }
.st-idle .pl-st-bar { background: repeating-linear-gradient(90deg, #d1d5db 0 4px, transparent 4px 7px); }
.st-idle .pl-st-who { color: #b8bec7; }

.pl-blocker { display: flex; justify-content: flex-end; }

/* 展开行 */
.pl-detail {
  background: #fbf8f0;
  border-bottom: 1px solid #efe6cf;
  padding: 12px 16px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 12.5px;
}
.pl-detail-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.pl-detail-meta { color: #4b5563; }
.pl-detail-meta .num { color: #1f2937; font-variant-numeric: tabular-nums; }
.pl-detail-note { flex: 1; min-width: 220px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pl-note-txt { color: #1f2937; }
.pl-note-by { color: #9ca3af; font-size: 12px; }
.pl-note-empty { color: #9ca3af; }
.pl-detail-ops { display: flex; align-items: center; gap: 6px; white-space: nowrap; }

/* 板块细分进度条 */
.pl-bd-wrap {
  border-top: 1px dashed rgba(200, 162, 79, .38);
  padding-top: 11px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pl-bd-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.pl-bd-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.pl-bd-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid #e5dfd0;
  background: #fff;
  color: #4b5563;
  font-size: 12px;
  cursor: pointer;
  transition: all .15s;
}
.pl-bd-tab:hover { border-color: var(--primary, #c8a24f); color: var(--brand-navy, #16293f); }
.pl-bd-tab.on {
  background: var(--brand-navy, #16293f);
  border-color: var(--brand-navy, #16293f);
  color: #fff;
  font-weight: 600;
}
.pl-bd-tab-pct { font-size: 11px; opacity: .78; font-variant-numeric: tabular-nums; }

.pl-bd-legend {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 11.5px;
  color: #6b7280;
}
.lg-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 2px;
  margin-right: 4px;
  vertical-align: -1px;
}
.lg-done { background: #10b981; }
.lg-prog { background: #3b82f6; }
.lg-wait { background: #e5e7eb; }

.pl-bd-state {
  padding: 18px 12px;
  text-align: center;
  color: #6b7280;
  font-size: 12.5px;
}
.pl-bd-state.is-err { color: #b91c1c; }

.pl-bd-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.pl-bd-grid.is-single {
  grid-template-columns: minmax(0, 1fr);
}
@media (max-width: 980px) {
  .pl-bd-grid { grid-template-columns: minmax(0, 1fr); }
}

.pl-bd-card {
  background: #fff;
  border: 1px solid #ebe6da;
  border-radius: 10px;
  padding: 11px 13px;
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.pl-bd-card.sec-bad { border-color: rgba(239, 68, 68, .35); }
.pl-bd-card.sec-warn { border-color: rgba(245, 158, 11, .4); }
.pl-bd-card.sec-idle { background: #fafaf9; }

.pl-bd-card-hd {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 7px;
  border-bottom: 1px solid #f3f4f6;
}
.pl-bd-card-l {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  min-width: 0;
}
.pl-bd-card-ttl {
  font-size: 13.5px;
  font-weight: 700;
  color: var(--brand-navy, #16293f);
}
.pl-bd-card-ttl.is-link {
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 2px;
  transition: color .15s;
}
.pl-bd-card-ttl.is-link:hover { color: var(--link, #9a7220); }
.pl-bd-arrow { font-size: 11px; opacity: .55; }
.pl-bd-card-ttl.is-link:hover .pl-bd-arrow { opacity: 1; }
.pl-bd-card-sum {
  font-size: 12px;
  color: #6b7280;
}
.pl-bd-card-pct {
  font-size: 13px;
  font-weight: 700;
  color: var(--brand-navy, #16293f);
  font-variant-numeric: tabular-nums;
}
.pl-bd-empty { font-size: 12px; color: #9ca3af; padding: 6px 0; }

.pl-bd-rows { display: flex; flex-direction: column; gap: 6px; }
.pl-bd-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 4px 6px;
  margin: 0 -6px;
  border-radius: 6px;
  transition: background .15s;
}
.pl-bd-row.is-link { cursor: pointer; }
.pl-bd-row.is-link:hover { background: #f8f5ec; }
.pl-bd-row.is-link:hover .pl-bd-row-lbl { color: var(--link, #9a7220); }
.pl-bd-row-go {
  margin-left: 3px;
  font-size: 11px;
  opacity: .38;
  transition: opacity .15s, transform .15s;
  display: inline-block;
}
.pl-bd-row.is-link:hover .pl-bd-row-go { opacity: 1; color: var(--link, #9a7220); transform: translate(1px, -1px); }
.pl-bd-row.row-na { opacity: .68; }
.pl-bd-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
}
.pl-bd-row-l {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.pl-bd-row-lbl { font-weight: 600; color: #1f2937; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pl-bd-row-own {
  font-size: 11.5px;
  color: #6b7280;
  background: #f3f4f6;
  padding: 0 6px;
  border-radius: 4px;
  white-space: nowrap;
}
.pl-bd-row-sum {
  font-size: 12px;
  color: #4b5563;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.tx-st-done { color: #047857; font-weight: 600; }
.tx-st-bad { color: #b91c1c; font-weight: 600; }
.tx-st-warn { color: #b45309; font-weight: 600; }
.tx-st-na, .tx-st-idle { color: #9ca3af; }

.pl-bd-track {
  height: 7px;
  border-radius: 4px;
  background: #edf0f4;
  overflow: hidden;
  display: flex;
}
.pl-bd-grid.is-single .pl-bd-track { height: 9px; }
.pl-bd-fill { height: 100%; transition: width .25s ease; }
.pl-bd-fill.is-done { background: #10b981; }
.pl-bd-fill.is-prog { background: #3b82f6; }
.pl-bd-fill.is-warn { background: #f59e0b; }
.pl-bd-fill.is-bad { background: #ef4444; }

.pl-bd-row-meta { font-size: 11.5px; color: #6b7280; }
.pl-bd-row-meta.meta-bad { color: #b91c1c; font-weight: 500; }
.pl-bd-row-meta.meta-warn { color: #b45309; font-weight: 500; }

.pl-bd-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  background: #d1d5db;
}
.dot-done { background: #10b981; }
.dot-ok { background: #3b82f6; }
.dot-warn { background: #f59e0b; }
.dot-bad { background: #ef4444; }
.dot-idle, .dot-na { background: #d1d5db; }

/* 阈值设置弹窗 */
.cfg-hint { font-size: 12.5px; color: #6b7280; margin-bottom: 14px; line-height: 1.5; }
.cfg-grid {
  display: grid;
  grid-template-columns: 1fr 120px 120px;
  gap: 10px 12px;
  align-items: center;
}
.cfg-head { font-size: 12px; font-weight: 600; color: #6b7280; }
.cfg-lbl { font-size: 13px; color: #1f2937; font-weight: 500; }
</style>
