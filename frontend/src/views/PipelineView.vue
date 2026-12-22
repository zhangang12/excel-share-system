<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Refresh, Setting, FullScreen, Search } from '@element-plus/icons-vue'
import {
  pipelineApi,
  type PipelineBoard,
  type PipelineItem,
} from '@/api/pipeline'
import { useAuthStore } from '@/stores/auth'
import StatusPill from '@/components/StatusPill.vue'
import PipelineStageNoteDialog from '@/components/PipelineStageNoteDialog.vue'

const router = useRouter()
const auth = useAuthStore()

const loading = ref(false)
const board = ref<PipelineBoard | null>(null)
const keyword = ref('')
const deptFilter = ref('')
const includeSpare = ref(false)
const levelFilter = ref<'all' | 'mine' | 'bad' | 'warn'>('all')
const openId = ref<number | null>(null)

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

async function load() {
  loading.value = true
  try {
    const res = await pipelineApi.getBoard({ include_spare: includeSpare.value })
    board.value = res
    if (openId.value === null && res.items.length && res.items[0].level !== 'ok') {
      openId.value = res.items[0].project_id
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
  openId.value = openId.value === pid ? null : pid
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

function goProject(it: PipelineItem) {
  if (canViewDetail.value) router.push(`/projects/${it.project_id}`)
  else router.push({ name: 'overview' })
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
        <el-checkbox v-model="includeSpare" border @change="load">含备机</el-checkbox>
        <el-button v-if="board?.is_manager" :icon="Setting" @click="openConfig">阈值设置</el-button>
        <el-button :icon="Refresh" @click="load">刷新</el-button>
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
        <div>7 站工况（下单=总历时 · 其余=各站停留天数）</div>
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
              :class="`st-${s.state}`"
              :title="s.key === 'order'
                ? `销售下单：${s.owner}${it.order_date ? '（' + it.order_date + ' 下单' : '（'}${s.days != null ? '，总历时 ' + s.days.toFixed(1) + ' 天）' : '）'}`
                : `${s.label}：${s.owner}${s.days != null ? '（已停 ' + s.days.toFixed(1) + ' 天）' : ''}${s.overdue_due_date ? ' · 预计 ' + s.overdue_due_date + ' 已超期' : ''}`"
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

        <!-- 展开行：卡点说明 / 抛球留痕 / 快捷操作 -->
        <div v-if="openId === it.project_id" class="pl-detail">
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
              <span>各站均在正常阈值内，无需处理。</span>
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
      @saved="load"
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
.pl-st { min-width: 0; }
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
  padding: 10px 16px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 12.5px;
}
.pl-detail-meta { color: #4b5563; }
.pl-detail-meta .num { color: #1f2937; font-variant-numeric: tabular-nums; }
.pl-detail-note { flex: 1; min-width: 220px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pl-note-txt { color: #1f2937; }
.pl-note-by { color: #9ca3af; font-size: 12px; }
.pl-note-empty { color: #9ca3af; }
.pl-detail-ops { display: flex; align-items: center; gap: 6px; white-space: nowrap; }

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
