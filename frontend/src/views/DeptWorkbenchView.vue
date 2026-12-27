<script setup lang="ts">
// 🆕 v3 部门工作台（设计/电工/生产共用）：
// 工人视角 = 我的待办（卡片）/ 已完成（表格）
// 负责人/管理层视角 = 待分派（卡片）/ 任务跟踪（表格，含换人/作废/改回）
import { ref, computed, onMounted, watch, reactive } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Document, Download, Close, UploadFilled, Check, RefreshLeft, Switch as SwitchIcon, Lock,
  Promotion, CircleCheck, Delete, View, Van, Plus, EditPen, ArrowDown,
} from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/auth'
import {
  ordersApi, produceApi, downloadAttachment, ORDER_STATUS_TEXT, ORDER_STATUS_TAG,
  type DeptOrder, type DeptOptions, type OrderAttachment, type GroupProjectRow, type DispatchOptions,
} from '@/api/orders'
import { datasheetsApi } from '@/api/datasheets'
import { projectsApi } from '@/api/projects'
import { http } from '@/api'
import SheetmetalGrid from '@/components/SheetmetalGrid.vue'
import FeedbackPanel from '@/components/FeedbackPanel.vue'
import AttachmentPackDialog from '@/components/AttachmentPackDialog.vue'
import AttachmentPreview from '@/components/AttachmentPreview.vue'
import StockQueryDialog from '@/components/StockQueryDialog.vue'
import ProjectFlowButton from '@/components/ProjectFlowButton.vue'   // 🆕 #385 全流程进度同步到各部门
import EmptyHint from '@/components/EmptyHint.vue'
import StatusPill from '@/components/StatusPill.vue'
import { fmtDate, fmtDateTime } from '@/utils/format'
import { reportsApi, type DeptReport } from '@/api/reports'
import PageRefresh from '@/components/PageRefresh.vue'   // 反馈#359：每个页面都有刷新

// el-tag type → StatusPill variant 映射（ORDER_STATUS_TAG 用）
const PILL_VARIANT: Record<string, 'success' | 'warn' | 'info' | 'danger' | 'primary' | 'muted'> = {
  success: 'success', warning: 'warn', info: 'info', danger: 'danger', primary: 'primary',
}

const route = useRoute()
const auth = useAuthStore()

const dept = computed(() => (route.name as string) || 'design')

const WORKER_ROLES: Record<string, string> = { design: 'designer', electric: 'electrician', produce: 'assembler' }
const LEAD_ROLES: Record<string, string> = { design: 'design_lead', electric: 'electric_lead', produce: 'pm_lead' }

const isMgr = computed(() => auth.isAdmin)
const isLead = computed(() => auth.hasRole(LEAD_ROLES[dept.value]))
const isWorker = computed(() => auth.hasRole(WORKER_ROLES[dept.value]))
// 🆕 生产部分组（钣金组/装配组/封板组）；钣金组角色 sheetmetal、装配组 assembler、封板组 sealing
//   （#304 更正：钳工不搞独立组——钳工=装配组的人，钳工图纸链路并入装配组 tab）
const isSheetmetal = computed(() => auth.hasRole('sheetmetal'))
const isAssembler = computed(() => auth.hasRole('assembler'))
const isSealing = computed(() => auth.hasRole('sealing'))   // 🆕 反馈#209 封板组
const isProduce = computed(() => dept.value === 'produce')

// 设计部成员和管理层可在设计工作台下备机单。
const canSpare = computed(() => dept.value === 'design' && (isWorker.value || isLead.value || isMgr.value))
const spareVisible = ref(false)
const spareSubmitting = ref(false)
// 🆕 反馈#433（赵仁辉）：加「下单时间」（默认今天）和「交付时间」，回写项目一览的签订日期/交货日期
function todayStr() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}
const spareForm = ref({ code: '', name: '', qty: 1, unit: '台', depts: ['produce', 'electric'], req_text: '',
  sign_date: todayStr(), deliver_date: '' })
const spareFiles = ref<File[]>([])   // 🆕 #5 备机下单的合同技术资料
async function openSpare() {
  let suggested = ''
  try { suggested = await ordersApi.nextSpareCode() } catch { /* 留空人工填 */ }
  spareForm.value = { code: suggested, name: '', qty: 1, unit: '台', depts: ['produce', 'electric'], req_text: '',
    sign_date: todayStr(), deliver_date: '' }
  spareFiles.value = []
  spareVisible.value = true
}
function onPickSpareFiles(e: Event) {
  const fs = Array.from((e.target as HTMLInputElement).files || [])
  if (fs.length) spareFiles.value.push(...fs)
  ;(e.target as HTMLInputElement).value = ''
}
async function submitSpare() {
  const f = spareForm.value
  if (!f.code.trim()) { ElMessage.warning('请填写项目编号'); return }
  if (!f.name.trim()) { ElMessage.warning('请填写设备名称'); return }
  if (!f.depts.length) { ElMessage.warning('请至少选择一个派往部门'); return }
  if (f.sign_date && f.deliver_date && f.deliver_date < f.sign_date) { ElMessage.warning('交付时间不能早于下单时间'); return }
  spareSubmitting.value = true
  try {
    const r = await ordersApi.spareOrder({ ...f })
    // 🆕 #5 把合同技术资料随附给生成的各部门任务单（下发资料 order_input）
    if (spareFiles.value.length && r.order_ids?.length) {
      const files = spareFiles.value.slice()
      try { await Promise.all(r.order_ids.map(oid => ordersApi.inputUpload(oid, files))) }
      catch { ElMessage.warning('备机已下单，但部分技术资料上传失败，可到部门任务单补传') }
    }
    ElMessage.success(`备机下单成功（${r.code}），已派 ${r.order_ids.length} 个部门`)
    spareVisible.value = false
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '下单失败')
  } finally {
    spareSubmitting.value = false
  }
}

const loading = ref(false)
const orders = ref<DeptOrder[]>([])
const options = ref<DeptOptions | null>(null)
const activeTab = ref('')
// 🆕 生产部三组项目列表（钣金/装配/封板）
const sheetmetalRows = ref<GroupProjectRow[]>([])
const assemblyRows = ref<GroupProjectRow[]>([])
const sealingRows = ref<GroupProjectRow[]>([])   // 🆕 反馈#209 封板组
// 🆕 #1 钣金/装配/封板组 人员筛选
const smWorkerFilter = ref('')
const asmWorkerFilter = ref('')
const sealWorkerFilter = ref('')
const smWorkers = computed(() => Array.from(new Set(sheetmetalRows.value.map(r => r.worker_name).filter((n): n is string => !!n))))
const asmWorkers = computed(() => Array.from(new Set(assemblyRows.value.map(r => r.worker_name).filter((n): n is string => !!n))))
const sealWorkers = computed(() => Array.from(new Set(sealingRows.value.map(r => r.worker_name).filter((n): n is string => !!n))))
function matchGroupSearch(r: GroupProjectRow) {
  if (!searchQuery.value) return true
  const q = searchQuery.value.trim().toLowerCase()
  return (r.code || '').toLowerCase().includes(q) || (r.name || '').toLowerCase().includes(q)
}
const smRowsView = computed(() =>
  sheetmetalRows.value.filter(r => (!smWorkerFilter.value || (r.worker_name || '') === smWorkerFilter.value) && matchGroupSearch(r))
)
const asmRowsView = computed(() =>
  assemblyRows.value.filter(r => (!asmWorkerFilter.value || (r.worker_name || '') === asmWorkerFilter.value) && matchGroupSearch(r))
)
const sealRowsView = computed(() =>
  sealingRows.value.filter(r => (!sealWorkerFilter.value || (r.worker_name || '') === sealWorkerFilter.value) && matchGroupSearch(r))
)

const curYear = String(new Date().getFullYear())
const yearFilter = ref(curYear)
const yearOptions = computed(() => {
  const y = parseInt(curYear); return [y - 1, y, y + 1].map(String)
})
const projStatusFilter = ref('进行中')
// 设计部看完成月份；其他部门沿用接单月份。
const monthFilter = ref('')
const monthOptions = Array.from({ length: 12 }, (_, i) => {
  const v = String(i + 1).padStart(2, '0')
  return { v, l: `${i + 1}月` }
})
// 拼成 YYYY-MM 传给后端；未选月份返回 undefined
const ymParam = () => (monthFilter.value ? `${yearFilter.value}-${monthFilter.value}` : undefined)
// 负责人筛选（仅负责人/管理层可用）：undefined = 全部负责人
const workerFilter = ref<number | undefined>(undefined)
const designMonth = computed(() => dept.value === 'design' ? ymParam() : undefined)
const designMonthTab = computed(() => dept.value === 'design' && ['track', 'done', 'outsource'].includes(activeTab.value))
const filterByCompletion = computed(() => Boolean(designMonth.value && designMonthTab.value))
const shownStatus = computed({
  get: () => filterByCompletion.value ? '已完成' : projStatusFilter.value,
  set: value => { projStatusFilter.value = value },
})
const completedMonthOrders = ref<DeptOrder[]>([])
const loadingMonth = ref(false)
let monthRequest = 0
async function loadCompletedMonth() {
  const request = ++monthRequest
  completedMonthOrders.value = []
  loadingMonth.value = Boolean(designMonth.value)
  if (!designMonth.value) return
  try {
    const rows = await ordersApi.completedDesignOrders(designMonth.value, workerFilter.value)
    if (request === monthRequest) completedMonthOrders.value = rows
  } finally {
    if (request === monthRequest) loadingMonth.value = false
  }
}

// ---- 数据加载 ----
async function load() {
  loading.value = true
  try {
    const ym = ymParam()
    if (isProduce.value) {
      // 生产部：主管/管理层走「派发/跟踪」+ 两组概览；钣金组/装配组仅取本组项目
      const tasks: Promise<any>[] = []
      if (isLead.value || isMgr.value) {
        // 🆕 #334/#335 不再把状态传后端（见下方 statusFiltered 注释）：后端按任务单状态收窄会
        //   把「我的订单（已完成）」的数据在服务端就删光，客户端 tab 再筛只能是空
        tasks.push(ordersApi.list('produce', undefined, yearFilter.value, undefined, ym, undefined, 500)
          .then((os) => { orders.value = os }))
        tasks.push(ordersApi.options('produce').then((o) => { options.value = o }))
        tasks.push(produceApi.sheetmetalProjects(yearFilter.value, projStatusFilter.value).then((r) => { sheetmetalRows.value = r }))
        tasks.push(produceApi.assemblyProjects(yearFilter.value, projStatusFilter.value).then((r) => { assemblyRows.value = r }))
        tasks.push(produceApi.sealingProjects(yearFilter.value, projStatusFilter.value).then((r) => { sealingRows.value = r }))   // 🆕 反馈#209
      } else {
        if (isSheetmetal.value) tasks.push(produceApi.sheetmetalProjects(yearFilter.value, projStatusFilter.value).then((r) => { sheetmetalRows.value = r }))
        if (isAssembler.value) tasks.push(produceApi.assemblyProjects(yearFilter.value, projStatusFilter.value).then((r) => { assemblyRows.value = r }))
        if (isSealing.value) tasks.push(produceApi.sealingProjects(yearFilter.value, projStatusFilter.value).then((r) => { sealingRows.value = r }))   // 🆕 反馈#209
      }
      await Promise.all(tasks)
      const qTab = typeof route.query.tab === 'string' ? route.query.tab : ''
      if (qTab && ['sm', 'asm', 'seal', 'assign', 'track'].includes(qTab)) {
        activeTab.value = qTab
      } else if (!activeTab.value) {
        activeTab.value = (isLead.value || isMgr.value) ? 'assign'
          : (isSheetmetal.value ? 'sm' : (isAssembler.value ? 'asm' : 'seal'))
      }
      return
    }
    const [os, opt] = await Promise.all([
      ordersApi.list(dept.value, undefined, yearFilter.value, undefined, dept.value === 'design' ? undefined : ym, workerFilter.value, 500),
      ordersApi.options(dept.value),
      loadCompletedMonth(),
    ])
    orders.value = os
    options.value = opt
    // 🆕 #303 上传与推送分离：拉本部门各单「待推送」附件计数（卡片显示 待推送 N + 推送按钮）
    ordersApi.pushState(dept.value).then((s) => { pushState.value = s }).catch(() => { /* 不阻塞卡片 */ })
    // 🆕 设计部：拉本人进行中任务的五表导入状态（卡片内「上传一个 Excel 导入五表」）
    if (dept.value === 'design') {
      for (const o of os) {
        if (o.status === 'in_progress') loadSheetStatus(o.project_id)
      }
    }
    // 负责人(含同时是工人的多角色)默认进「待分派」；纯工人进「待接单」；带 ?code= 直跳时默认进「任务跟踪」方便定位
    const qCode = typeof route.query.code === 'string' ? route.query.code.trim() : ''
    if (qCode && (isLead.value || isMgr.value)) {
      activeTab.value = 'track'
    } else if (!activeTab.value) {
      activeTab.value = (isLead.value || isMgr.value) ? 'assign' : 'pending'
    }
  } finally {
    loading.value = false
  }
}

// 🆕 生产派发（主管手动）：分别选钣金组、装配组各一名人员（两组都必选）
const dispatchVisible = ref(false)
const dispatchOrder = ref<DeptOrder | null>(null)
const dispatchOpts = ref<DispatchOptions>({ sheetmetal: [], assembly: [], sealing: [] })
const dispatchSmWid = ref<number | null>(null)
const dispatchAsmWid = ref<number | null>(null)
const dispatchSealWid = ref<number | null>(null)   // 🆕 反馈#209 封板组
const dispatching = ref(false)
// 🆕 反馈#399 的续：派发按钮原来**只在「待分派」页签**，单子一派出去就离开那个列表，
//   漏派的组（2026-067 只派了钣金+封板、没派装配）此后**再也没有入口补**。
//   后端 `dispatch_produce` 本来就是幂等的（已有的组改人、没有的组新建），
//   所以只要把同一个弹窗挂到「任务跟踪」上就行，不用动后端。
//   补派时把已派的人预填进去——不填的话保存会以为要改人，主管也看不出哪组已经派过。
// 这张生产单还缺哪几组没派。三组不是都必须派（有的机器不用封板），
// 所以只是提示"还有哪组没派"，不强制补齐——真要不要派主管自己判断。
const PG_LABEL: Record<string, string> = { sheetmetal: '钣金', assembly: '装配', sealing: '封板' }
function missingGroups(o: DeptOrder): string[] {
  const has = new Set((o.produce_groups || []).map(g => g.group))
  return Object.keys(PG_LABEL).filter(g => !has.has(g)).map(g => PG_LABEL[g])
}

async function openDispatch(o: DeptOrder) {
  dispatchOrder.value = o
  const wid = (g: string) => (o.produce_groups || []).find(x => x.group === g)?.worker_id ?? null
  dispatchSmWid.value = wid('sheetmetal')
  dispatchAsmWid.value = wid('assembly')
  dispatchSealWid.value = wid('sealing')
  dispatchVisible.value = true
  try { dispatchOpts.value = await produceApi.dispatchOptions() } catch { /* 忽略 */ }
}
async function doDispatch() {
  const o = dispatchOrder.value
  if (!o) return
  if (!dispatchSmWid.value && !dispatchAsmWid.value && !dispatchSealWid.value) { ElMessage.warning('至少选择一组（钣金组/装配组/封板组）'); return }
  dispatching.value = true
  try {
    await produceApi.dispatch(o.id, dispatchSmWid.value, dispatchAsmWid.value, dispatchSealWid.value)
    const label = [dispatchSmWid.value && '钣金组', dispatchAsmWid.value && '装配组', dispatchSealWid.value && '封板组'].filter(Boolean).join('、')
    ElMessage.success(`已派发到${label}`)
    dispatchVisible.value = false
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '派发失败')
  } finally { dispatching.value = false }
}

// 🆕 设计部卡片内五表导入：🆕 2026-07-27 改为逐张单独上传（先导入先用，不强制五表齐全）；
//   保留「上传一个 Excel 导入五表」为次要入口（与项目详情同一导入接口）
// 2026-06-24 起新增「激光件清单」（钣金装配拆出的采购信息），故为五张
const TEMPLATE_SHEETS = ['钣金装配', '标准件清单', '外协加工', '不锈钢原料下料单', '激光件清单']
interface SheetImportState { name: string; did: number | null; imported: boolean; imported_at: string | null }
const sheetStatus = ref<Record<number, SheetImportState[]>>({})
async function loadSheetStatus(pid: number) {
  try {
    const ds: any[] = await datasheetsApi.list(pid)
    sheetStatus.value[pid] = TEMPLATE_SHEETS.map((n) => {
      const d = ds.find((x) => x.name === n)
      return { name: n, did: d?.id ?? null, imported: !!d?.imported, imported_at: d?.imported_at || null }
    })
  } catch { /* 无权限/异常忽略，不阻塞卡片 */ }
}
function sheetsReady(pid: number) {
  const s = sheetStatus.value[pid]
  return !!s && s.length === TEMPLATE_SHEETS.length && s.every((x) => x.imported)
}
// 单表上传：选 xlsx → 调单表导入端点（只重建该表，其他表不动）
const importingSheet = ref('')   // `${pid}:${表名}`，上传中的那张
function importOneSheet(o: DeptOrder, s: SheetImportState) {
  const input = document.createElement('input')
  input.type = 'file'
  input.accept = '.xls,.xlsx'
  input.onchange = async () => {
    const f = (input.files || [])[0]
    if (!f) return
    try {
      await ElMessageBox.confirm(
        `导入「${f.name}」到「${s.name}」？将取文件第一个 sheet 重建该表数据（不影响其他表）。`,
        `导入${s.name}`, { type: 'warning', confirmButtonText: '导入', cancelButtonText: '取消' })
    } catch { return }
    importingSheet.value = `${o.project_id}:${s.name}`
    try {
      // 该表还不存在（从未导入过）→ 先按表名建空表再导入
      let did = s.did
      if (!did) did = (await datasheetsApi.create(o.project_id, s.name)).id
      const r = await datasheetsApi.importExcel(did, f)
      ElMessage.success(r.message || '导入成功')
      await loadSheetStatus(o.project_id)
    } catch (e: any) {
      ElMessage.error(e?.response?.data?.detail || '导入失败')
    } finally { importingSheet.value = '' }
  }
  input.click()
}
const importingPid = ref<number | null>(null)
function importTemplateTables(o: DeptOrder) {
  const input = document.createElement('input')
  input.type = 'file'
  input.accept = '.xls,.xlsx'
  input.onchange = async () => {
    const f = (input.files || [])[0]
    if (!f) return
    try {
      await ElMessageBox.confirm(
        `导入「${f.name}」？将按各 sheet 一次性导入/重建本项目数据表（与项目详情「导入 Excel」一致）。`,
        '导入数据表', { type: 'warning', confirmButtonText: '导入', cancelButtonText: '取消' })
    } catch { return }
    const fd = new FormData(); fd.append('file', f)
    importingPid.value = o.project_id
    try {
      const r: any = await http.post(`/projects/${o.project_id}/import-excel`, fd)
      ElMessage.success(r.data?.message || '导入成功')
      await loadSheetStatus(o.project_id)
    } catch (e: any) {
      ElMessage.error(e?.response?.data?.detail || '导入失败')
    } finally { importingPid.value = null }
  }
  input.click()
}

// 🆕 组内标记完成（两组都完成→生产任务单 done）
// 🆕 #194 组任务换人（主管/管理层）：从派发人选里挑新负责人
// 生产各组中文名（组 code → 显示名；DispatchOptions 的 key 与组 code 一致，可直接 dispatchOpts[组]）
const GROUP_LABEL: Record<string, string> = { sheetmetal: '钣金组', assembly: '装配组', sealing: '封板组' }
type ProduceGroup = 'sheetmetal' | 'assembly' | 'sealing'
const grpReVisible = ref(false)
const grpReRow = ref<GroupProjectRow | null>(null)
const grpReGroup = ref<ProduceGroup>('assembly')
const grpReWid = ref<number | null>(null)
async function openGroupReassign(row: GroupProjectRow, group: ProduceGroup) {
  grpReRow.value = row; grpReGroup.value = group; grpReWid.value = null
  if (!dispatchOpts.value.sheetmetal.length && !dispatchOpts.value.assembly.length) {
    try { dispatchOpts.value = await produceApi.dispatchOptions() } catch { /* 忽略 */ }
  }
  grpReVisible.value = true
}
async function submitGroupReassign() {
  if (!grpReRow.value || !grpReWid.value) { ElMessage.warning('请选择新负责人'); return }
  try {
    const r: any = await produceApi.groupReassign(grpReRow.value.task_id, grpReWid.value)
    ElMessage.success(r?.message || '已换人')
    grpReVisible.value = false
    await load()
  } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '换人失败') }
}

async function toggleGroupDone(row: GroupProjectRow) {
  try {
    const result = await produceApi.groupDone(row.task_id, !row.group_done)
    ElMessage.success(result.message)
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  }
}

function deviceCountdown(days: GroupProjectRow['device_countdown_days']) {
  if (days == null) return '—'
  if (days < 0) return `超期 ${-days} 天`
  return days === 0 ? '今日到期' : `剩 ${days} 天`
}
// 🆕 封板组资料列不再罗列文件：点「打包下载」开抽屉（预览+勾选+打包 zip，同采购部交互，复用 AttachmentPackDialog）
function openCellPack(row: GroupProjectRow, files: { id: number; name: string }[] | undefined, label: string) {
  const items = (files || []).map(f => ({ id: f.id, name: f.name }))
  if (!items.length) return
  packTitle.value = `${row.code} · ${label}`
  packZipname.value = `${row.code}_${label}`
  packGroups.value = [{ label, items }]
  packVisible.value = true
}
// 🆕 任务跟踪父视图：取生产单某组(钣金/装配)的预计完成 / 完成日期
function pgDue(row: DeptOrder, group: string): string {
  const b = (row.produce_groups || []).find(g => g.group === group)
  return b && b.due_date ? fmtDate(b.due_date) : '—'
}
function pgDone(row: DeptOrder, group: string): string {
  const b = (row.produce_groups || []).find(g => g.group === group)
  return b && b.done_date ? fmtDate(b.done_date) : '—'
}
// 🆕 反馈#209：该生产单是否派了某组(封板组为可选,派了才在任务跟踪里显示行)
function hasGroup(row: DeptOrder, group: string): boolean {
  return (row.produce_groups || []).some(g => g.group === group)
}

// 🆕 #9 任务跟踪：资料预览 + 打包下载（复用 AttachmentPackDialog）
const packVisible = ref(false)
const packTitle = ref('')
const packZipname = ref('资料')
const packGroups = ref<{ label: string; items: { id: number; name: string }[] }[]>([])
function uploadedCount(row: DeptOrder) {
  return row.start_files.length + row.output_files.length + (row.outsource_files?.length ?? 0)
}
function openPack(row: DeptOrder) {
  packTitle.value = `${row.project_code} 资料`
  packZipname.value = `${row.project_code}_资料`
  packGroups.value = [
    { label: '合同技术资料', items: (row.input_files || []).map(f => ({ id: f.id, name: f.name })) },
    { label: '外协资料', items: row.outsource_files || [] },
    { label: '上传资料', items: [...(row.start_files || []), ...(row.output_files || [])].map(f => ({ id: f.id, name: f.name })) },
  ]
  packVisible.value = true
}

// 🆕 #6 电工部：标准件清单只读引用（复用 SheetmetalGrid canEdit=false 读任意数据表）
const stdVisible = ref(false)
const stdRow = ref<DeptOrder | null>(null)
const stdTitle = ref('')
function openStdSheet(o: DeptOrder) {
  stdRow.value = o
  stdTitle.value = `${o.project_code} · 标准件清单（只读）`
  stdVisible.value = true
}

// 🆕 设计完成第一步（设计完成按钮）
const markingDesignDone = ref<number | null>(null)
function canDesignDone(o: DeptOrder) {
  // 🆕 #4 放开文件必传：图纸/外购图/五表均改为可选，进行中即可点设计完成
  return o.status === 'in_progress'
}
async function doDesignDone(o: DeptOrder) {
  // #481 防呆：上传与推送分离(#303)，若仍有待推送图纸直接完成，生产/采购端会全显示「待推送」
  const pendingKinds = (options.value?.start_outputs || [])
    .map(so => ({ label: so.label, n: unpushedOf(o, so.k) }))
    .filter(x => x.n > 0)
  if (pendingKinds.length) {
    const total = pendingKinds.reduce((s, x) => s + x.n, 0)
    const detail = pendingKinds.map(x => `${x.label} ${x.n}份`).join('、')
    try {
      await ElMessageBox.confirm(
        `本单还有 ${total} 份资料处于「待推送」状态（${detail}），未推送下游（生产/采购）看不到。\n建议先点「取消」返回推送，确认不需要推送再点「仍然完成」。`,
        '有资料未推送',
        { type: 'warning', confirmButtonText: '仍然完成', cancelButtonText: '取消（去推送）' },
      )
    } catch { return }
  }
  markingDesignDone.value = o.id
  try {
    const r: any = await ordersApi.markDesignDone(o.id)
    ElMessage.success(r?.message || '设计完成，已计入考核')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  } finally {
    markingDesignDone.value = null
  }
}

// 🆕 电工部三步完成流（2026-08-12 业务确认）：主板完成 → 电路完成 → 上传电路图
//   第一步结考核（done_date/效率/逾期都按主板完成那天算，预计完成也是对着它定的）；
//   第二步才 status=done、物流发货闸门放行；
//   第三步电路图必传，但只在这里催，不拦第二步——忘传图不该把整个项目的发货顶住。
const markingMainboardDone = ref<number | null>(null)
const markingElectricDone = ref<number | null>(null)
async function doMainboardDone(o: DeptOrder) {
  markingMainboardDone.value = o.id
  try {
    const r: any = await ordersApi.markMainboardDone(o.id)
    ElMessage.success(r?.message || '主板完成，已计入考核')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  } finally {
    markingMainboardDone.value = null
  }
}
async function doElectricDone(o: DeptOrder) {
  markingElectricDone.value = o.id
  try {
    const r: any = await ordersApi.markElectricDone(o.id)
    ElMessage.success(r?.message || '安装调试完成，本项目发货闸门已放行')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  } finally {
    markingElectricDone.value = null
  }
}
function cardOutputFiles(o: DeptOrder, kind: string) {
  return o.output_files.filter(f => f.kind === kind)
}
async function pickCardOutputUpload(o: DeptOrder, kind: string) {
  const input = document.createElement('input')
  input.type = 'file'
  input.onchange = async () => {
    const files = Array.from(input.files || [])
    if (!files.length) return
    await ordersApi.outputUpload(o.id, kind, files)
    // 🆕 #294 电路图上传后=待推送，点「推送」才下发物流
    ElMessage.success('已上传（待推送，点「推送」下发物流）')
    await load()
  }
  input.click()
}
// 🆕 #5 替换/删除已上传产物（删后可重新上传替换）；已完成的设计单产物也可替换
async function removeCardOutput(o: DeptOrder, fileId: number) {
  try { await ElMessageBox.confirm('删除该文件？删除后可重新上传替换。', '替换 / 删除', { type: 'warning' }) } catch { return }
  try {
    await ordersApi.removeAttachment(o.id, fileId)
    ElMessage.success('已删除，可重新上传')
    await load()
  } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '删除失败') }
}
// 🆕 #5 资料/产物管理弹窗（已完成单）：
//   shipprep=发货准备(说明书/铭牌, 产物 order_output) / design=设计资料更换(CAD激光图纸/外购附图, 接单产物 order_start_output)
type ResMode = 'shipprep' | 'design'
const resVisible = ref(false)
const resId = ref<number | null>(null)
const resMode = ref<ResMode>('shipprep')
const resOrder = computed(() => orders.value.find(o => o.id === resId.value) || null)
const resTitle = computed(() => resMode.value === 'shipprep' ? '发货准备' : '设计资料更换')
const resSections = computed(() => resMode.value === 'shipprep'
  ? (dept.value === 'electric'   // 🆕 #197 电工发货准备 = 电路图
      ? [{ k: 'circuit', label: '电路图 (PDF)', btn: '上传电路图' }]
      : [{ k: 'manual', label: '产品说明书 (Word)', btn: '上传说明书' }, { k: 'nameplate', label: '铭牌 (CAD)', btn: '上传铭牌' }])
  : [{ k: 'sheetpkg', label: 'CAD激光图纸', btn: '上传CAD激光图纸' }, { k: 'outsource_img', label: '外购附图', btn: '上传外购附图' }, { k: 'coldwork_pkg', label: '冷作图纸', btn: '上传冷作图纸' }, { k: 'fitter_pkg', label: '钳工图纸', btn: '上传钳工图纸' }])
function openRes(o: DeptOrder, mode: ResMode) { resId.value = o.id; resMode.value = mode; resVisible.value = true }
function resFiles(o: DeptOrder, kind: string) {
  return (resMode.value === 'design' ? o.start_files : o.output_files).filter(f => f.kind === kind)
}
async function resPick(o: DeptOrder, kind: string) {
  const input = document.createElement('input'); input.type = 'file'
  input.onchange = async () => {
    const files = Array.from(input.files || []); if (!files.length) return
    try {
      if (resMode.value === 'design') await ordersApi.startUpload(o.id, kind, files)
      else await ordersApi.outputUpload(o.id, kind, files)
      // 🆕 #303/#294：设计资料更换与电工电路图的新文件=待推送；说明书/铭牌维持原口径
      const gated = resMode.value === 'design' || (dept.value === 'electric' && kind === 'circuit')
      ElMessage.success(gated ? '已上传（待推送，需点「推送」下发下游）' : '已上传'); await load()
    } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '上传失败') }
  }
  input.click()
}
async function doShipPrepDone(o: DeptOrder | null) {
  if (!o) return
  try {
    const r: any = await ordersApi.shipPrepDone(o.id)
    ElMessage.success(r?.message || '已标记发货准备完成')
    await load()
  } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '操作失败') }
}
// 🆕 发货清单：设计部上传发货清单文件 → 推送仓库备货，仓库备货完成后自动通知物流
async function pickShipList(o: DeptOrder | null) {
  if (!o) return
  const input = document.createElement('input')
  input.type = 'file'; input.accept = '.xlsx,.xls,.pdf,.doc,.docx,image/*'
  input.onchange = async () => {
    const f = input.files?.[0]; if (!f) return
    try {
      await ordersApi.shipListUpload(o.id, f)
      ElMessage.success('发货清单已上传并推送仓库')
      await load()
    } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '上传失败') }
  }
  input.click()
}
// 🆕 #5 打包下载：复用已有的 openPack(row) / packVisible / AttachmentPackDialog（含合同技术资料 + 上传资料）

// 🆕 #4 合同技术资料在线预览（图片/PDF/Excel/Word；doc/dwg 自动下载兜底）
const previewRef = ref<InstanceType<typeof AttachmentPreview>>()
function preview(f: OrderAttachment) { previewRef.value?.open(f) }

// 🆕 #1 对合同技术资料提修订意见 → 推送对应销售员
const revVisible = ref(false)
const revOrder = ref<DeptOrder | null>(null)
const revReason = ref('')
const revSubmitting = ref(false)
function openRevision(o: DeptOrder) { revOrder.value = o; revReason.value = ''; revVisible.value = true }
async function submitRevision() {
  if (!revOrder.value) return
  if (!revReason.value.trim()) { ElMessage.warning('请填写修订意见'); return }
  revSubmitting.value = true
  try {
    const r: any = await ordersApi.revisionRequest(revOrder.value.id, revReason.value.trim())
    ElMessage.success(r?.message || '修订意见已提交')
    revVisible.value = false
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '提交失败')
  } finally { revSubmitting.value = false }
}

// 🆕 钣金装配表可编辑预览（钣金组/装配组/封板组共用；#287 封板组也可编辑）
const viewVisible = ref(false)
const viewTitle = ref('')
const viewRow = ref<GroupProjectRow | null>(null)
const canEditSheet = computed(() => isSheetmetal.value || isAssembler.value || isSealing.value || isLead.value || isMgr.value)
function viewSheet(row: GroupProjectRow) {
  if (!row.sheetmetal_datasheet_id) { ElMessage.info('该项目暂无钣金装配表'); return }
  viewTitle.value = `${row.code} · 钣金装配表`
  viewRow.value = row
  viewVisible.value = true
}

// 🆕 反馈#258 装配组：「外协加工」列改编辑外协加工表（复用 SheetmetalGrid，权限同钣金装配表）
const outSheetVisible = ref(false)
const outSheetTitle = ref('')
const outSheetId = ref<number | null>(null)
const outSheetCode = ref('')
function viewOutsourceSheet(row: GroupProjectRow) {
  if (!row.outsource_datasheet_id) { ElMessage.info('该项目暂无外协加工表'); return }
  outSheetTitle.value = `${row.code} · 外协加工`
  outSheetId.value = row.outsource_datasheet_id
  outSheetCode.value = row.code
  outSheetVisible.value = true
}

// 反馈#230：封板组不再单列「激光件清单」(工人反馈不要),原查看/编辑激光件清单入口已移除。
function syncRouteQuery() {
  const qCode = typeof route.query.code === 'string' ? route.query.code.trim() : ''
  if (qCode) {
    searchQuery.value = qCode
    const ym = qCode.match(/^(\d{4})-/)
    if (ym && ym[1] && ym[1] !== yearFilter.value) yearFilter.value = ym[1]
  }
}
watch(dept, () => { activeTab.value = ''; syncRouteQuery(); load() })
onMounted(() => { syncRouteQuery(); load() })

// ---- 工作台搜索 ----
const searchQuery = ref('')
function matchSearch(o: DeptOrder) {
  if (!searchQuery.value) return true
  const q = searchQuery.value.toLowerCase()
  return (o.project_code || '').toLowerCase().includes(q) ||
         (o.project_name || '').toLowerCase().includes(q)
}
// ---- 工人视角数据（只显示派给自己的订单，兼容多角色账号） ----
const myUid = computed(() => auth.user?.id)
function isMyOrder(o: DeptOrder) { return o.worker_id === myUid.value }
const myPending  = computed(() => orders.value.filter(o => o.status === 'assigned'    && isMyOrder(o) && matchSearch(o)))
const myWorking  = computed(() => orders.value.filter(o => o.status === 'in_progress' && isMyOrder(o) && matchSearch(o)))
const myDone     = computed(() => (designMonth.value ? completedMonthOrders.value : orders.value)
  .filter(o => o.status === 'done' && isMyOrder(o) && matchSearch(o)))
// ---- 负责人视角数据 ----
const pendingAssign = computed(() => orders.value.filter(o => o.status === 'pending_assign' && matchSearch(o)))

// 🆕 #334/#335 顶部「状态」下拉改为**客户端过滤，且只作用于不按状态分 tab 的列表**（任务跟踪/厂内制作/外协订单）。
//   起因：2026-07-30 把后端 proj_status 从「项目状态」改成「任务单状态」（cfcc21a，本身是对的，
//   修的是"筛选与状态列对不上"），但工作台一次取数要供多个 tab 用——下拉默认「进行中」时后端
//   直接 `DeptOrder.status != done`，把已完成的单在服务端就删光了，客户端的 myDone 只能恒为空。
//   陈立新名下 29 条、赵仁辉 5 条已完成设计单因此全部看不见。
//   现在：取数不带状态，「我的订单(待接单/进行中/已完成)」与「待分派」各自按 status 分 tab、
//   不受下拉影响（同一维度两个控件本就是设计错误）；下拉只收窄下面这个全量列表。
const statusFiltered = computed(() => {
  if (designMonth.value) return completedMonthOrders.value
  const s = projStatusFilter.value
  if (!s) return orders.value
  return orders.value.filter(o => s === '已完成' ? o.status === 'done' : o.status !== 'done')
})
const trackingList = computed(() => statusFiltered.value.filter(matchSearch))
const renameOrder = ref<DeptOrder | null>(null)
const renameValue = ref('')
const renameVisible = ref(false)
const renaming = ref(false)
function openRename(row: DeptOrder) {
  renameOrder.value = row
  renameValue.value = row.project_name
  renameVisible.value = true
}
async function saveProjectName() {
  const row = renameOrder.value
  const name = renameValue.value.trim()
  if (!row || !name || name === row.project_name || renaming.value) return
  renaming.value = true
  try {
    const project = await projectsApi.update(row.project_id, { name, expected_name: row.project_name })
    for (const order of orders.value) {
      if (order.project_id === project.id) order.project_name = project.name
    }
    renameVisible.value = false
    ElMessage.success('项目名称已保存，项目目录已同步')
  } catch (error: any) {
    // 统一请求拦截器展示保存失败原因。项目已变化时刷新行，再由用户核对。
    if ([404, 409].includes(error.response?.status)) {
      renameVisible.value = false
      await load()
    }
  } finally {
    renaming.value = false
  }
}

// #477–478 与外协订单共用当前负责人和工作台筛选，保留已离职人员的历史单。
const workerTabs = computed(() => {
  if (!options.value || !(isLead.value || isMgr.value)) return []
  const external = new Set(options.value.outsource_workers?.map(w => w.id))
  if (myUid.value && external.has(myUid.value)) return []
  const inHouse: DeptOrder[] = []
  const outsourced: DeptOrder[] = []
  for (const order of trackingList.value) {
    if (order.dept !== dept.value || order.worker_id == null ||
        order.status === 'pending_assign' || order.status === 'voided') continue
    if (external.has(order.worker_id)) outsourced.push(order)
    else inHouse.push(order)
  }
  const tabs = []
  if (dept.value === 'electric') tabs.push({ name: 'inHouse', label: '厂内制作', rows: inHouse })
  if (external.size) tabs.push({ name: 'outsource', label: '外协订单', rows: outsourced })
  return tabs
})

// #479 按份保存，批量选择时只需重试失败的文件。
const uploadingOrderId = ref<number | null>(null)
function pickOutsourceFiles(row: DeptOrder) {
  const input = document.createElement('input')
  input.type = 'file'
  input.multiple = true
  input.onchange = async () => {
    const files = Array.from(input.files || [])
    if (!files.length || uploadingOrderId.value !== null) return
    uploadingOrderId.value = row.id
    const failed: string[] = []
    try {
      for (const file of files) {
        try {
          await ordersApi.uploadOutsourceFile(row.id, file)
        } catch {
          failed.push(file.name)
        }
      }
      if (failed.length) ElMessage.warning(`未上传成功：${failed.join('、')}`)
      else ElMessage.success(`${row.project_code} 已上传 ${files.length} 份外协资料`)
      await load()
    } finally {
      uploadingOrderId.value = null
    }
  }
  input.click()
}
async function removeOutsourceFile(file: OrderAttachment) {
  try {
    await ElMessageBox.confirm(`确认移除外协资料「${file.name}」？`, '移除资料', { type: 'warning' })
  } catch { return }
  await ordersApi.removeOutsourceFile(file.id)
  await load()
}

// ---- 接单（填时间开始） ----
const startDates = ref<Record<number, { start: string; due: string }>>({})
function dateOf(o: DeptOrder) {
  if (!startDates.value[o.id]) {
    startDates.value[o.id] = { start: new Date().toISOString().slice(0, 10), due: '' }
  }
  return startDates.value[o.id]
}
async function doStart(o: DeptOrder) {
  const d = dateOf(o)
  if (!d.start || !d.due) { ElMessage.warning('请填写开始与预计完成日期'); return }
  await ordersApi.start(o.id, d.start, d.due)
  ElMessage.success('已开始' + (dept.value !== 'produce' ? '，已回传项目目录' : ''))
  await load()
}

// ---- 接单后上传（图纸包/采购清单） ----
// 🆕 #303 上传与推送分离：上传后文件为「待推送」(pushed=0)，点「推送」才下发下游并推消息
const pushState = ref<Record<number, Record<string, number>>>({})
function unpushedOf(o: DeptOrder, kind: string): number {
  return pushState.value[o.id]?.[kind] || 0
}
const pushing = ref('')
async function doStartPush(o: DeptOrder, kind: string, label: string) {
  pushing.value = `${o.id}:${kind}`
  try {
    const r = await ordersApi.startPush(o.id, kind)
    ElMessage.success(r?.message || `已推送${label}到下游`)
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '推送失败')
  } finally {
    pushing.value = ''
  }
}
// 🆕 图纸区分态显示：无文件=待上传；有未推送=待推送 N（醒目推送按钮）；全部已推送=已推送 N
function startSecText(o: DeptOrder, kind: string, total: number): string {
  if (!total) return '待上传'
  const n = unpushedOf(o, kind)
  return n ? `待推送 ${n}` : `已推送 ${total}`
}
function startSecVariant(o: DeptOrder, kind: string, total: number): 'success' | 'warn' | 'danger' {
  if (!total) return 'warn'
  return unpushedOf(o, kind) ? 'danger' : 'success'
}
async function pickStartUpload(o: DeptOrder, kind: string) {
  const input = document.createElement('input')
  input.type = 'file'
  input.multiple = true
  input.onchange = async () => {
    const files = Array.from(input.files || [])
    if (!files.length) return
    await ordersApi.startUpload(o.id, kind, files)
    // 🆕 #303：上传只进「待推送」，需再点「推送」才下发下游
    ElMessage.success('已上传（待推送，点「推送」下发下游）')
    await load()
  }
  input.click()
}
async function removeAtt(o: DeptOrder, att: OrderAttachment) {
  // #68 移除已上传资料（可能已推送下游）为破坏性操作，二次确认
  try {
    await ElMessageBox.confirm(
      `移除已上传的「${att.name}」？该资料可能已推送下游部门。`, '移除文件', { type: 'warning' })
  } catch { return }
  await ordersApi.removeAttachment(o.id, att.id)
  ElMessage.success('已移除')
  await load()
}
function startFilesOf(o: DeptOrder, kind: string) {
  return o.start_files.filter(f => f.kind === kind)
}

// ---- 完成弹窗 ----
const completeVisible = ref(false)
const completeOrder = ref<DeptOrder | null>(null)
const notifyUserId = ref<number | null>(null)
const completing = ref(false)
function openComplete(o: DeptOrder) {
  completeOrder.value = o
  notifyUserId.value = null
  completeVisible.value = true
}
function outputFilesOf(kind: string) {
  return completeOrder.value?.output_files.filter(f => f.kind === kind) || []
}
async function pickOutputUpload(kind: string) {
  const o = completeOrder.value
  if (!o) return
  const input = document.createElement('input')
  input.type = 'file'
  input.onchange = async () => {
    const files = Array.from(input.files || [])
    if (!files.length) return
    await ordersApi.outputUpload(o.id, kind, files)
    const fresh = await ordersApi.list(dept.value)
    orders.value = fresh
    completeOrder.value = fresh.find(x => x.id === o.id) || o
    ElMessage.success('产物已上传')
  }
  input.click()
}
async function doComplete() {
  const o = completeOrder.value
  if (!o) return
  if (!notifyUserId.value) { ElMessage.warning(options.value?.notify_label || '请选择通知人'); return }
  // 🆕 #4 已放开必传产物校验：产物按需可选，不再拦截完成
  completing.value = true
  try {
    const r: any = await ordersApi.complete(o.id, notifyUserId.value)
    ElMessage.success(r.message || '已完成')
    completeVisible.value = false
    await load()
  } finally {
    completing.value = false
  }
}

// ---- 负责人：分派 / 作废 / 换人 / 改回 ----
function handleTrackCmd(cmd: string, row: DeptOrder) {
  if (cmd === 'dispatch') openDispatch(row)
  else if (cmd === 'reassign') openReassign(row)
  else if (cmd === 'reopen') doReopen(row)
  else if (cmd === 'void') doVoid(row)
  else if (cmd === 'delete') doDelete(row)
}
const assignSel = ref<Record<number, number | null>>({})
const assigning = ref<number | null>(null)
async function doAssign(o: DeptOrder) {
  const wid = assignSel.value[o.id]
  if (!wid) { ElMessage.warning('请选择分派对象'); return }
  assigning.value = o.id
  try {
    const r: any = await ordersApi.assign(o.id, wid)
    ElMessage.success(r.message || '已分派')
    await load()
  } finally { assigning.value = null }
}
async function doVoid(o: DeptOrder) {
  await ElMessageBox.confirm(`确认作废 ${o.project_code} 的任务单？作废后留痕，管理层将收到通知。`, '作废单号', { type: 'warning' })
  await ordersApi.void(o.id)
  ElMessage.success('已作废并通知管理层')
  await load()
}
async function doReopen(o: DeptOrder) {
  await ElMessageBox.confirm('改回进行中将清除完成日期（已推送下游的资料联动撤回）', '改回进行中', { type: 'warning' })
  await ordersApi.reopen(o.id)
  ElMessage.success('已改回进行中')
  await load()
}
async function doDelete(o: DeptOrder) {
  await ElMessageBox.confirm(
    `确认彻底删除 ${o.project_code} 的任务单？将一并删除其上传附件，且不可恢复（区别于「作废」留痕）。`,
    '删除任务单', { type: 'warning', confirmButtonText: '删除', confirmButtonClass: 'el-button--danger' })
  await ordersApi.del(o.id)
  ElMessage.success('已删除任务单')
  await load()
}

const reassignVisible = ref(false)
const reassignOrder = ref<DeptOrder | null>(null)
const reassignWid = ref<number | null>(null)
function openReassign(o: DeptOrder) {
  reassignOrder.value = o
  reassignWid.value = null
  reassignVisible.value = true
}

// 🆕 管理层改预计完成时间（设计/电工任务跟踪表内直接改）
async function doEditDue(o: DeptOrder, due: string) {
  if (!due || due === o.due_date) return
  try {
    await ordersApi.editDue(o.id, due)
    ElMessage.success('已更新预计完成时间')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '更新失败')
  }
}
const reassigning = ref(false)
async function doReassign() {
  const o = reassignOrder.value
  if (!o || !reassignWid.value) { ElMessage.warning('请选择转交对象'); return }
  reassigning.value = true
  try {
    const r: any = await ordersApi.reassign(o.id, reassignWid.value)
    ElMessage.success(r.message || '已转交')
    reassignVisible.value = false
    await load()
  } finally { reassigning.value = false }
}
const reassignCandidates = computed(() =>
  (options.value?.workers || []).filter(w => w.id !== reassignOrder.value?.worker_id))

// ---- 展示工具 ----
function effClass(o: DeptOrder) {
  if (o.eff_pct == null) return ''
  return o.eff_pct >= 100 ? 'eff-good' : 'eff-bad'
}
const deptName = computed(() => options.value?.dept_name || '')

// 🆕 M14 部门报表（负责人/管理层）
const reportVisible = ref(false)
const report = ref<DeptReport | null>(null)
const reportMonth = ref('')  // YYYY-MM，空=全年
async function openReport() {
  report.value = await reportsApi.dept(dept.value, yearFilter.value, reportMonth.value || undefined)
  reportVisible.value = true
}

// 🆕 M07 设计部「查库存」只读
const stockVisible = ref(false)

// ===== 🆕 设计师请购单（与仓库采购申请同一后端流程/推送）=====
interface PreqLine { item_name: string; spec: string; qty: number | null; project_code: string; notes: string }
interface PreqRow { id: number; status: string; notes?: string | null; created_at: string
  need_date?: string | null; need_days?: number | null   // 🆕 #401 需求时间
  buyer_name?: string | null; handler_name?: string | null; reject_reason?: string | null
  lines: { item_name: string; spec?: string | null; qty?: number | null; project_code?: string | null; notes?: string | null }[]
  attachments?: { id: number; name: string }[] }   // 🆕 #245/#246 直传文件
const PREQ_STATUS: Record<string, string> = { pending: '待处理', done: '已处理', rejected: '已驳回' }
const preqList = ref<PreqRow[]>([])
const preqLoading = ref(false)
async function loadPurchReqs() {
  preqLoading.value = true
  try { preqList.value = (await http.get<PreqRow[]>('/purchase-mgmt/purchase-requests')).data }
  catch { preqList.value = [] } finally { preqLoading.value = false }
}
function blankPreqLine(): PreqLine { return { item_name: '', spec: '', qty: null, project_code: '', notes: '' } }
const preqVisible = ref(false)
const preqSaving = ref(false)
const preqForm = reactive({ buyer_id: '' as number | '', need_date: '', notes: '', lines: [blankPreqLine()] as PreqLine[] })
// 🆕 #245/#246 请购单二选一：'lines'=逐行填明细，'file'=直接上传文件（电气清单等）
const preqMode = ref<'lines' | 'file'>('lines')
const preqFiles = ref<{ id: number; name: string }[]>([])
const preqUploading = ref(false)
const preqBuyers = ref<{ id: number; name: string }[]>([])
async function loadPreqBuyers() {
  try { preqBuyers.value = (await http.get<{ id: number; name: string }[]>('/purchase-mgmt/buyers')).data }
  catch { preqBuyers.value = [] }
}
function openPurchReq() {
  preqForm.buyer_id = ''; preqForm.need_date = ''; preqForm.notes = ''; preqForm.lines = [blankPreqLine()]
  preqMode.value = 'lines'; preqFiles.value = []
  if (!preqBuyers.value.length) loadPreqBuyers()
  preqVisible.value = true
}
function addPreqLine() { preqForm.lines.push(blankPreqLine()) }
function removePreqLine(i: number) { preqForm.lines.splice(i, 1); if (!preqForm.lines.length) preqForm.lines.push(blankPreqLine()) }
// 🆕 #245/#246 上传文件（可多个）——先传附件拿 id，提交时随请购单带上
function pickPreqFile() {
  const input = document.createElement('input')
  input.type = 'file'; input.accept = '.xls,.xlsx,.pdf,.doc,.docx,.png,.jpg,.jpeg,.webp,.csv'; input.multiple = true
  input.onchange = async () => {
    const files = Array.from(input.files || [])
    if (!files.length) return
    preqUploading.value = true
    try {
      for (const f of files) {
        const fd = new FormData()
        fd.append('file', f); fd.append('biz_type', 'purchase_request')
        const r = await http.post<{ id: number; name: string }>('/attachments', fd)
        preqFiles.value.push({ id: r.data.id, name: r.data.name })
      }
    } catch { /* 拦截器已提示 */ } finally { preqUploading.value = false }
  }
  input.click()
}
function removePreqFile(i: number) { preqFiles.value.splice(i, 1) }
async function submitPurchReq() {
  const payload: any = { buyer_id: preqForm.buyer_id || null, need_date: preqForm.need_date || null,
                        notes: preqForm.notes || null, lines: [], attachment_ids: [] }
  if (preqMode.value === 'file') {
    if (!preqFiles.value.length) { ElMessage.error('请先上传采购文件'); return }
    payload.attachment_ids = preqFiles.value.map(f => f.id)
  } else {
    const lines = preqForm.lines.filter(l => l.item_name.trim())
    if (!lines.length) { ElMessage.error('请至少填写一行要采购的物料（名称必填）'); return }
    payload.lines = lines.map(l => ({ item_name: l.item_name.trim(), spec: l.spec || null, qty: l.qty, project_code: l.project_code || null, notes: l.notes || null }))
  }
  preqSaving.value = true
  try {
    await http.post('/purchase-mgmt/purchase-requests', payload)
    ElMessage.success(preqForm.buyer_id ? '请购单已提交，已通知该采购员' : '请购单已提交，采购部会收到通知')
    preqVisible.value = false
    await loadPurchReqs()
  } catch { /* handled */ } finally { preqSaving.value = false }
}
async function deletePurchReq(row: PreqRow) {
  try { await ElMessageBox.confirm(`删除请购单 #${row.id}？`, '提示', { type: 'warning' }) } catch { return }
  try { await http.delete(`/purchase-mgmt/purchase-requests/${row.id}`); ElMessage.success('已删除'); await loadPurchReqs() } catch { /* handled */ }
}
function preqStatusVariant(s: string): 'warn' | 'success' | 'danger' {
  return s === 'done' ? 'success' : s === 'rejected' ? 'danger' : 'warn'
}
watch(activeTab, (v) => { if (v === 'preq') loadPurchReqs() })
</script>

<template>
  <div>
    <div class="page-header">
      <div>
        <h1>{{ deptName }}工作台</h1>
        <div class="desc">
          销售/管理层下单 → 负责人分派 → {{ isWorker ? '接单填时间 → 完成（' + (options?.sheet_check ? '五表校验/' : '') + '通知/产物）→ 推送下游' : '跟踪进度与完成效率' }}
        </div>
      </div>
      <div class="spacer"></div>
      <el-input v-model="searchQuery" placeholder="搜索项目编号/名称" clearable size="large" style="width:200px" />
      <el-select v-model="yearFilter" size="large" style="width:112px" @change="load">
        <el-option v-for="y in yearOptions" :key="y" :label="y + '年'" :value="y" />
      </el-select>
      <el-select v-if="dept !== 'design' || designMonthTab" v-model="monthFilter" size="large" style="width:110px" clearable
                 :aria-label="dept === 'design' ? '完成月份' : '月份'" :placeholder="dept === 'design' ? '完成月份' : '全部月份'"
                 @change="dept === 'design' ? loadCompletedMonth() : load()">
        <el-option v-for="m in monthOptions" :key="m.v" :label="m.l" :value="m.v" />
      </el-select>
      <!-- 🆕 #334/#335 只作用于「任务跟踪 / 厂内制作 / 外协订单」；「我的订单」三个 tab 本身就是状态维度，不受它影响 -->
      <el-tooltip :content="dept === 'electric' ? '按任务单状态筛选任务跟踪、厂内制作和外协订单' : '按任务单状态筛选任务跟踪'"
                  placement="bottom">
        <!-- @change 必须留：生产部三个组(钣金/装配/封板)仍按 group_done 走服务端筛选，需要重新取数 -->
        <el-select v-model="shownStatus" :disabled="filterByCompletion" size="large" style="width:100px" @change="load">
          <el-option label="进行中" value="进行中" />
          <el-option label="已完成" value="已完成" />
          <el-option label="全部" value="" />
        </el-select>
      </el-tooltip>
      <el-select v-if="(isLead || isMgr) && !isProduce" v-model="workerFilter" size="large"
                 style="width:140px" clearable filterable placeholder="全部负责人" @change="load">
        <el-option v-for="w in options?.workers || []" :key="w.id" :label="w.name" :value="w.id" />
      </el-select>
      <el-button v-if="canSpare" type="primary" @click="openSpare">备机下单</el-button>
      <el-button v-if="dept === 'design'" @click="stockVisible = true">查库存(只读)</el-button>
      <el-button v-if="isLead || isMgr" type="primary" plain @click="openReport">{{ deptName }}报表</el-button>
      <PageRefresh :load="load" />
    </div>

    <el-dialog v-model="renameVisible" title="修改项目名称" width="min(440px, 94vw)"
               :close-on-click-modal="false" :close-on-press-escape="!renaming" :show-close="!renaming">
      <el-form label-position="top" @submit.prevent="saveProjectName">
        <el-form-item :label="renameOrder?.project_code + ' 项目名称'">
          <el-input v-model="renameValue" maxlength="255" show-word-limit :disabled="renaming" />
        </el-form-item>
      </el-form>
      <span class="muted">保存后，项目目录和该项目的部门任务将显示新名称。</span>
      <template #footer>
        <el-button :disabled="renaming" @click="renameVisible = false">取消</el-button>
        <el-button type="primary" :loading="renaming" :disabled="!renameValue.trim() || renameValue.trim() === renameOrder?.project_name"
                   @click="saveProjectName">保存</el-button>
      </template>
    </el-dialog>

    <!-- ===== 备机下单（设计部/管理层） ===== -->
    <el-dialog v-model="spareVisible" title="备机下单" width="560px" :close-on-click-modal="false">
      <el-alert type="info" :closable="false" style="margin-bottom: 12px"
                title="备机不走销售台账；下单后建项目并推送所选部门待分派，同样进入项目目录/详单。" />
      <el-form label-position="top">
        <div style="display:flex; gap:12px">
          <el-form-item label="项目编号" required style="flex:1">
            <el-input v-model="spareForm.code" placeholder="如 2026-058B" maxlength="64" clearable />
          </el-form-item>
          <el-form-item label="设备名称" required style="flex:1">
            <el-input v-model="spareForm.name" placeholder="如 100L真空乳化机(备机)" />
          </el-form-item>
        </div>
        <div style="display:flex; gap:12px">
          <el-form-item label="数量" style="flex:0 0 160px">
            <el-input-number v-model="spareForm.qty" :min="1" :controls="false" style="width:80px" />
            <el-select v-model="spareForm.unit" style="width:64px; margin-left:6px">
              <el-option label="台" value="台" /><el-option label="套" value="套" />
            </el-select>
          </el-form-item>
          <el-form-item label="派往部门" required style="flex:1">
            <el-checkbox-group v-model="spareForm.depts">
              <el-checkbox value="design">📐 设计部</el-checkbox>
              <el-checkbox value="electric">⚡ 电工部</el-checkbox>
              <el-checkbox value="produce">🏭 生产部</el-checkbox>
            </el-checkbox-group>
          </el-form-item>
        </div>
        <!-- 🆕 #433 下单时间 / 交付时间：回写项目一览「签订日期」「交货日期」，与销售下单同一列 -->
        <div style="display:flex; gap:12px">
          <el-form-item label="下单时间" style="flex:1">
            <el-date-picker v-model="spareForm.sign_date" type="date" value-format="YYYY-MM-DD" placeholder="选择下单日期" style="width:100%" />
          </el-form-item>
          <el-form-item label="交付时间" style="flex:1">
            <el-date-picker v-model="spareForm.deliver_date" type="date" value-format="YYYY-MM-DD" placeholder="选择交付日期（选填）" style="width:100%" />
          </el-form-item>
        </div>
        <el-form-item label="下单要求">
          <el-input v-model="spareForm.req_text" type="textarea" :rows="2" placeholder="技术要求/交底说明（选填）" />
        </el-form-item>
        <!-- 🆕 #5 合同技术资料：随附给各部门任务单（下发资料） -->
        <el-form-item label="合同技术资料（选填，随附各部门任务）">
          <input type="file" multiple @change="onPickSpareFiles" style="display:block" />
          <div v-if="spareFiles.length" class="tc-files" style="margin-top:6px">
            <el-tag v-for="(f, i) in spareFiles" :key="i" size="small" effect="plain" closable
                    @close="spareFiles.splice(i, 1)">{{ f.name }}</el-tag>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="spareVisible = false">取消</el-button>
        <el-button type="primary" :loading="spareSubmitting" @click="submitSpare">确认下单</el-button>
      </template>
    </el-dialog>

    <!-- ===== 部门工作台：负责人(待分派/跟踪) + 工人(待办/已完成) 并存；多角色用户全部显示 ===== -->
    <template v-if="isWorker || isLead || isMgr || isSheetmetal || isSealing">
      <el-tabs v-model="activeTab">
        <!-- ===== 待接单 tab ===== -->
        <el-tab-pane v-if="isWorker && !isProduce" :label="`我的订单（待接单 ${myPending.length}）`" name="pending">
          <EmptyHint v-if="!loading && myPending.length === 0" text="暂无待接单任务" />
          <div v-else class="todo-grid" v-loading="loading">
            <el-card v-for="o in myPending" :key="o.id" shadow="hover"
                     class="todo-card" :class="{ urgent: o.overdue }">
              <div class="tc-head work-card-head">
                <span class="tc-code">{{ o.project_code }}</span>
                <StatusPill :text="ORDER_STATUS_TEXT[o.status]" :variant="PILL_VARIANT[ORDER_STATUS_TAG[o.status]] || 'muted'" />
                <StatusPill v-if="o.overdue" text="已超预计" variant="danger" />
              </div>
              <div class="tc-name">{{ o.project_name }}</div>
              <div v-if="o.req_text" class="tc-req">📌 {{ o.req_text }}</div>
              <el-button v-if="o.outsource_files?.length" link size="small" type="primary" :icon="Document"
                         @click="openPack(o)">外协资料（{{ o.outsource_files.length }}）</el-button>
              <div v-if="o.input_files.length" class="tc-files">
                <el-tag v-for="f in o.input_files" :key="f.id" size="small" effect="plain"
                        class="file-chip" style="cursor:pointer" @click="preview(f)">
                  <el-icon><View /></el-icon>{{ f.name }}<el-icon class="dl" @click.stop="downloadAttachment(f)"><Download /></el-icon>
                </el-tag>
              </div>
              <div class="tc-dates">
                <div class="fd">
                  <label>{{ options?.start_label }}</label>
                  <el-date-picker v-model="dateOf(o).start" type="date" value-format="YYYY-MM-DD" size="small" style="width: 100%" />
                </div>
                <div class="fd">
                  <label>{{ options?.end_label }}</label>
                  <el-date-picker v-model="dateOf(o).due" type="date" value-format="YYYY-MM-DD" size="small" style="width: 100%" />
                </div>
              </div>
              <div class="tc-hint">时间一经填写本人不可改（仅管理层可改）</div>
              <el-button type="primary" size="small" @click="doStart(o)">开始</el-button>
            </el-card>
          </div>
        </el-tab-pane>

        <!-- ===== 进行中 tab ===== -->
        <el-tab-pane v-if="isWorker && !isProduce" :label="`我的订单（进行中 ${myWorking.length}）`" name="working">
          <EmptyHint v-if="!loading && myWorking.length === 0" text="暂无进行中任务" />
          <div v-else class="todo-grid" v-loading="loading">
            <el-card v-for="o in myWorking" :key="o.id" shadow="hover"
                     class="todo-card" :class="{ urgent: o.overdue }">
              <div class="tc-head work-card-head">
                <span class="tc-code">{{ o.project_code }}</span>
                <StatusPill :text="ORDER_STATUS_TEXT[o.status]" :variant="PILL_VARIANT[ORDER_STATUS_TAG[o.status]] || 'muted'" />
                <StatusPill v-if="o.overdue" text="已超预计" variant="danger" />
              </div>
              <div class="tc-name">{{ o.project_name }}</div>
              <div v-if="o.req_text" class="tc-req">📌 {{ o.req_text }}</div>

              <el-button v-if="o.outsource_files?.length" link size="small" type="primary" :icon="Document"
                         @click="openPack(o)">外协资料（{{ o.outsource_files.length }}）</el-button>
              <div v-if="o.input_files.length" class="tc-files">
                <el-tag v-for="f in o.input_files" :key="f.id" size="small" effect="plain"
                        class="file-chip" style="cursor:pointer" @click="preview(f)">
                  <el-icon><View /></el-icon>{{ f.name }}<el-icon class="dl" @click.stop="downloadAttachment(f)"><Download /></el-icon>
                </el-tag>
              </div>
              <!-- 🆕 #1 对合同技术资料提修订意见（设计/电工，进行中）→ 推送对应销售 -->
              <div v-if="(dept === 'design' || dept === 'electric') && o.status === 'in_progress' && o.input_files.length" style="margin:4px 0">
                <el-button size="small" link type="warning" @click="openRevision(o)">对技术资料提修订意见</el-button>
              </div>

              <!-- 🆕 #6 电工部：标准件清单只读引用（待接单/进行中卡片均显示） -->
              <div v-if="dept === 'electric' && o.standard_datasheet_id" style="margin:6px 0">
                <el-button size="small" plain :icon="Document" @click="openStdSheet(o)">查看标准件清单（只读）</el-button>
              </div>

              <!-- 进行中：起始上传 + 完成（v-if 让 Vue 编译为片段，避免裸 template 被当作惰性 DOM <template> 元素而不渲染） -->
              <template v-if="o.status === 'in_progress'">
                <div class="tc-kv">
                  {{ options?.start_label }}：<b>{{ fmtDate(o.start_date) }}</b>
                  ｜ {{ options?.end_label }}：<b>{{ fmtDate(o.due_date) }}</b>
                </div>

                <div v-for="so in options?.start_outputs || []" :key="so.k" class="up-sec">
                  <div class="up-h">
                    <el-icon><UploadFilled /></el-icon> {{ so.label }}
                    <span style="margin-left: auto">
                      <!-- 🆕 #303 上传与推送分离：待上传 / 待推送 N(醒目) / 已推送 N -->
                      <StatusPill
                        :text="startSecText(o, so.k, startFilesOf(o, so.k).length)"
                        :variant="startSecVariant(o, so.k, startFilesOf(o, so.k).length)" />
                    </span>
                  </div>
                  <div class="up-b">
                    <div v-if="startFilesOf(o, so.k).length" class="tc-files">
                      <el-tag v-for="f in startFilesOf(o, so.k)" :key="f.id" size="small" effect="plain" class="file-chip">
                        <span @click="downloadAttachment(f)" style="cursor: pointer">{{ f.name }}</span>
                        <el-icon class="rm" @click="removeAtt(o, f)"><Close /></el-icon>
                      </el-tag>
                    </div>
                    <div style="display:flex; gap:8px">
                      <el-button size="small" plain type="primary" :icon="UploadFilled" @click="pickStartUpload(o, so.k)">
                        {{ startFilesOf(o, so.k).length ? '继续添加' : '上传' }}{{ so.label }}
                      </el-button>
                      <el-button v-if="unpushedOf(o, so.k)" size="small" type="warning" :icon="Promotion"
                                 :loading="pushing === `${o.id}:${so.k}`" @click="doStartPush(o, so.k, so.label)">
                        推送{{ so.label }}到下游
                      </el-button>
                    </div>
                  </div>
                </div>

                <!-- 🆕 设计部：五个数据表导入（🆕 2026-07-27 逐张单独上传；一个 Excel 一次导入五表保留为次要入口） -->
                <div v-if="options?.sheet_check" class="up-sec">
                  <div class="up-h">
                    📋 五个数据表导入
                    <span style="margin-left:auto">
                      <StatusPill :text="sheetsReady(o.project_id) ? '已齐全' : '未齐全'"
                                  :variant="sheetsReady(o.project_id) ? 'success' : 'warn'" />
                    </span>
                  </div>
                  <div class="up-b">
                    <div v-for="s in sheetStatus[o.project_id] || []" :key="s.name" class="sheet-row">
                      <span class="sheet-name">{{ s.name }}</span>
                      <span class="sheet-st" :class="{ ok: s.imported }">
                        {{ s.imported ? '已导入 ' + fmtDate(s.imported_at) : '未导入' }}
                      </span>
                      <el-button size="small" plain type="primary" :icon="UploadFilled"
                                 :loading="importingSheet === `${o.project_id}:${s.name}`"
                                 @click="importOneSheet(o, s)">上传</el-button>
                    </div>
                    <el-button size="small" link type="primary"
                               :loading="importingPid === o.project_id" @click="importTemplateTables(o)">
                      上传一个 Excel 导入五表
                    </el-button>
                    <div class="tc-hint">可以逐张单独上传，也可以一个含「钣金装配/标准件清单/外协加工/不锈钢原料下料单/激光件清单」五 sheet 的 Excel 一次导入；先导入先用，不要求五表齐全。</div>
                  </div>
                </div>

                <!-- 设计部：点「设计完成」即完成并计考核；说明书/铭牌为发货准备，选填、不影响考核 -->
                <template v-if="dept === 'design'">
                  <!-- 🆕 #5 说明书/铭牌不再在进行中上传，移到「已完成」tab 的发货准备里 -->
                  <el-button type="primary" size="small" :icon="Check"
                             :disabled="!canDesignDone(o)" :loading="markingDesignDone === o.id"
                             @click="doDesignDone(o)">设计完成</el-button>
                  <div class="tc-hint">{{ canDesignDone(o) ? '设计完成后到「已完成」tab 做发货准备（传说明书/铭牌）与资料更换' : '需订单进行中才能完成' }}</div>
                </template>
                <!-- 电工部两步完成流 -->
                <template v-else-if="dept === 'electric'">
                  <!-- 🆕 #294 电路图前置：进行中即可上传（上传后待推送，点「推送」才下发物流） -->
                  <div class="up-sec">
                    <div class="up-h">
                      <el-icon><UploadFilled /></el-icon> 电路图 (PDF)
                      <span style="margin-left:auto">
                        <StatusPill :text="startSecText(o, 'circuit', cardOutputFiles(o,'circuit').length)"
                                    :variant="startSecVariant(o, 'circuit', cardOutputFiles(o,'circuit').length)" />
                      </span>
                    </div>
                    <div class="up-b">
                      <div v-if="cardOutputFiles(o,'circuit').length" class="tc-files">
                        <!-- 反馈#344（宋朴）：电路图会改，要能删了重传。
                             接单资料那一块（上面 startFilesOf）早就有删除，电路图这块漏了。
                             删除走 removeCardOutput，与「资料管理」弹窗里同一个端点。 -->
                        <el-tag v-for="f in cardOutputFiles(o,'circuit')" :key="f.id" size="small" effect="plain" class="file-chip">
                          <span @click="downloadAttachment(f)" style="cursor:pointer">{{ f.name }}</span>
                          <el-icon class="rm" title="删除后可重新上传" @click.stop="removeCardOutput(o, f.id)"><Close /></el-icon>
                        </el-tag>
                      </div>
                      <div style="display:flex; gap:8px">
                        <el-button size="small" plain type="primary" :icon="UploadFilled" @click="pickCardOutputUpload(o,'circuit')">
                          {{ cardOutputFiles(o,'circuit').length ? '继续添加' : '上传电路图' }}
                        </el-button>
                        <el-button v-if="unpushedOf(o, 'circuit')" size="small" type="warning" :icon="Promotion"
                                   :loading="pushing === `${o.id}:circuit`" @click="doStartPush(o, 'circuit', '电路图')">
                          推送电路图到物流
                        </el-button>
                      </div>
                    </div>
                  </div>
                  <!-- 🆕 电工三步流：主板完成 → 电路完成 → 上传电路图。
                       原来那段「发货准备完成」是死代码（接线完成已经把单子置 done，
                       那个分支只有存量老单能走到），一并删掉。 -->
                  <div class="estep">
                    <span class="estep-i" :class="{ on: o.mainboard_done_flag }">1 主板</span>
                    <span class="estep-l"></span>
                    <span class="estep-i" :class="{ on: o.electric_done_flag }">2 安装调试</span>
                    <span class="estep-l"></span>
                    <span class="estep-i" :class="{ on: o.has_circuit }">3 电路图</span>
                  </div>
                  <!-- 第一步：主板完成 = 结考核 -->
                  <template v-if="!o.mainboard_done_flag">
                    <el-button type="primary" size="small" :icon="Check"
                               :loading="markingMainboardDone === o.id"
                               @click="doMainboardDone(o)">主板完成</el-button>
                    <div class="tc-hint">点了就按今天计考核（效率/逾期都按这一步算）</div>
                  </template>
                  <!-- 第二步：电路完成 = 部门完成、发货闸门放行 -->
                  <template v-else>
                    <el-tag type="success" size="small" style="margin-bottom:8px">
                      ✅ 主板已完成（{{ o.done_date }} 计考核）
                    </el-tag>
                    <el-button type="success" size="small" :icon="Check"
                               :loading="markingElectricDone === o.id"
                               @click="doElectricDone(o)">安装调试完成</el-button>
                    <div class="tc-hint">
                      点完本项目才可发货；<b v-if="!o.has_circuit" style="color:var(--el-color-warning)">电路图还没传</b>
                      <span v-else>电路图已传 ✅</span>
                    </div>
                  </template>
                </template>
                <!-- 其他部门：原完成按钮 -->
                <el-button v-else type="success" size="small" :icon="Check" @click="openComplete(o)">完成…</el-button>
              </template>
            </el-card>
          </div>
        </el-tab-pane>

        <el-tab-pane v-if="isWorker && !isProduce" :label="`我的订单（已完成 ${myDone.length}）`" name="done">
          <el-table show-overflow-tooltip :data="myDone" stripe v-loading="loading || loadingMonth" max-height="calc(100vh - 240px)" :scrollbar-always-on="true">
            <el-table-column label="项目编号" min-width="112">
              <template #default="{ row }"><b>{{ row.project_code }}</b></template>
            </el-table-column>
            <el-table-column prop="project_name" label="项目名称" min-width="180" show-overflow-tooltip />
            <el-table-column prop="start_date" :label="options?.start_label" min-width="116">
              <template #default="{ row }">{{ fmtDate(row.start_date) }}</template>
            </el-table-column>
            <el-table-column prop="due_date" :label="options?.end_label" min-width="116">
              <template #default="{ row }">{{ fmtDate(row.due_date) }}</template>
            </el-table-column>
            <el-table-column prop="done_date" label="完成" min-width="116">
              <template #default="{ row }">{{ fmtDate(row.done_date) }}</template>
            </el-table-column>
            <el-table-column label="完成效率" min-width="100">
              <template #default="{ row }">
                <span v-if="row.eff_pct != null" :class="effClass(row)">{{ row.eff_pct }}%</span>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column label="上传资料/产物" min-width="150" align="center">
              <template #default="{ row }">
                <span class="muted">共 {{ uploadedCount(row) }} 个</span>
                <el-button size="small" link type="primary" :icon="Download" style="margin-left:8px"
                           :disabled="!uploadedCount(row)"
                           @click="openPack(row)">打包下载</el-button>
              </template>
            </el-table-column>
            <el-table-column v-if="dept === 'electric'" label="标准件清单" min-width="116" align="center">
              <template #default="{ row }">
                <el-button v-if="row.standard_datasheet_id" size="small" link type="primary" :icon="Document" @click="openStdSheet(row)">查看</el-button>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="通知" min-width="110">
              <template #default="{ row }">{{ row.notify_user_name ? '📲 ' + row.notify_user_name : '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" :width="dept === 'design' ? 300 : (dept === 'electric' ? 240 : 130)" fixed="right" :show-overflow-tooltip="false">
              <template #default="{ row }">
                <template v-if="dept === 'design'">
                  <el-button size="small" type="success" plain @click="openRes(row, 'shipprep')">
                    发货准备{{ row.ship_prep_done ? ' ✓' : '' }}
                  </el-button>
                  <el-button size="small" type="warning" plain @click="openRes(row, 'design')">设计资料更换</el-button>
                </template>
                <!-- 🆕 #197 电工：接线完成即完成，电路图在这里补传(发货准备口径) -->
                <template v-else-if="dept === 'electric'">
                  <el-button size="small" type="success" plain @click="openRes(row, 'shipprep')">
                    发货准备{{ row.ship_prep_done ? ' ✓' : '' }}
                  </el-button>
                </template>
                <el-button size="small" :icon="RefreshLeft" @click="doReopen(row)">改回进行中</el-button>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !loadingMonth && !myDone.length" text="还没有已完成的任务" size="sm" />
        </el-tab-pane>
        <!-- ===== 负责人 / 管理层：待分派 + 任务跟踪 ===== -->
        <el-tab-pane v-if="isLead || isMgr" :label="`待分派 (${pendingAssign.length})`" name="assign">
          <EmptyHint v-if="!loading && pendingAssign.length === 0" text="暂无待分派任务" />
          <div v-else class="todo-grid" v-loading="loading">
            <el-card v-for="o in pendingAssign" :key="o.id" shadow="hover" class="todo-card assign">
              <div class="tc-head work-card-head">
                <span class="tc-code">{{ o.project_code }}</span>
                <StatusPill text="待分派" variant="info" />
              </div>
              <div class="tc-name">{{ o.project_name }}</div>
              <div v-if="o.req_text" class="tc-req">📌 {{ o.req_text }}</div>
              <div v-if="o.input_files.length" class="tc-files">
                <el-tag v-for="f in o.input_files" :key="f.id" size="small" effect="plain"
                        class="file-chip" style="cursor:pointer" @click="preview(f)">
                  <el-icon><View /></el-icon>{{ f.name }}<el-icon class="dl" @click.stop="downloadAttachment(f)"><Download /></el-icon>
                </el-tag>
              </div>
              <!-- 🆕 生产部：派发到钣金组+装配组（取代单人分派） -->
              <div v-if="isProduce" class="assign-bar">
                <el-button type="primary" size="small" :icon="Promotion" @click="openDispatch(o)">派发钣金/装配/封板</el-button>
                <el-button size="small" @click="doVoid(o)">作废单号</el-button>
              </div>
              <div v-else class="assign-bar">
                <el-select v-model="assignSel[o.id]" placeholder="分派给…" size="small" style="flex: 1">
                  <el-option v-for="w in options?.workers || []" :key="w.id" :label="w.name" :value="w.id" />
                </el-select>
                <el-button type="primary" size="small" :icon="Check" :loading="assigning === o.id" @click="doAssign(o)">分派</el-button>
                <el-button size="small" @click="doVoid(o)">作废单号</el-button>
              </div>
            </el-card>
          </div>
        </el-tab-pane>

        <el-tab-pane v-if="isLead || isMgr" label="任务跟踪" name="track">
          <el-table show-overflow-tooltip :data="trackingList" stripe v-loading="loading || loadingMonth" max-height="calc(100vh - 240px)" :scrollbar-always-on="true">
            <!-- 🆕 #385 全流程进度同步到所有带项目编号的部门：主管盯进度时最需要看
                 上下游卡在哪一环，不用再切到销售台账去查 -->
            <el-table-column label="项目编号" min-width="152">
              <template #default="{ row }">
                <b>{{ row.project_code }}</b>
                <ProjectFlowButton :project-id="row.project_id" :code="row.project_code" />
              </template>
            </el-table-column>
            <el-table-column prop="project_name" label="项目名称" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <div class="track-project-name">
                  <span :title="row.project_name">{{ row.project_name }}</span>
                  <el-button v-if="dept === 'design' && row.can_rename_project" link type="primary" :icon="EditPen"
                             title="修改项目名称" aria-label="修改项目名称" @click="openRename(row)" />
                </div>
              </template>
            </el-table-column>
            <el-table-column label="材料库位" min-width="120">
              <template #default="{ row }">
                <span v-if="row.material_locations && row.material_locations.length">
                  <el-tag v-for="l in row.material_locations" :key="l" size="small" type="warning" effect="plain" style="margin:1px 3px 1px 0">{{ l }}</el-tag>
                </span>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column :label="isProduce ? '派发' : '负责人'" min-width="110">
              <template #default="{ row }">
                <template v-if="isProduce">
                  {{ row.status === 'pending_assign' ? '待派发' : (row.status === 'done' ? '钣金/装配已完成' : '已派发钣金/装配') }}
                </template>
                <template v-else>{{ row.worker_name || '待分派' }}</template>
              </template>
            </el-table-column>
            <el-table-column label="合同技术资料" min-width="130" align="center">
              <template #default="{ row }">
                <el-button v-if="row.input_files.length" size="small" link type="primary" :icon="View"
                           @click="row.input_files.length === 1 ? preview(row.input_files[0]) : openPack(row)">
                  预览{{ row.input_files.length > 1 ? '(' + row.input_files.length + ')' : '' }}
                </el-button>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="上传资料" min-width="110" align="center">
              <template #default="{ row }">
                <el-tag v-if="uploadedCount(row)" size="small" type="success" effect="light" round>已收到 {{ uploadedCount(row) }}</el-tag>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" min-width="100" align="center">
              <template #default="{ row }">
                <StatusPill :text="ORDER_STATUS_TEXT[row.status]" :variant="PILL_VARIANT[ORDER_STATUS_TAG[row.status]] || 'muted'" />
              </template>
            </el-table-column>
            <el-table-column prop="start_date" :label="options?.start_label" min-width="118">
              <template #default="{ row }">{{ row.start_date ? fmtDate(row.start_date) : '—' }}</template>
            </el-table-column>
            <el-table-column :label="options?.end_label" :min-width="isProduce ? 150 : 132">
              <template #default="{ row }">
                <!-- 🆕 生产部：钣金/装配两组各自的预计完成 -->
                <div v-if="isProduce" style="display:flex;flex-direction:column;gap:2px;font-size:12px;line-height:1.35;">
                  <span>钣金 {{ pgDue(row, 'sheetmetal') }}</span>
                  <span>装配 {{ pgDue(row, 'assembly') }}</span>
                  <span v-if="hasGroup(row, 'sealing')">封板 {{ pgDue(row, 'sealing') }}</span>
                </div>
                <!-- 🆕 设计/电工：管理层可直接改预计完成(不受本人锁定) -->
                <el-date-picker v-else-if="isMgr" :model-value="row.due_date || ''" type="date"
                                value-format="YYYY-MM-DD" size="small" style="width: 132px" placeholder="设预计完成"
                                @update:model-value="(v: string | null) => { if (v) doEditDue(row, v) }" />
                <template v-else>{{ row.due_date ? fmtDate(row.due_date) : '—' }}</template>
              </template>
            </el-table-column>
            <el-table-column label="完成" :min-width="isProduce ? 150 : 120">
              <template #default="{ row }">
                <div v-if="isProduce" style="display:flex;flex-direction:column;gap:2px;font-size:12px;line-height:1.35;">
                  <span>钣金 {{ pgDone(row, 'sheetmetal') }}</span>
                  <span>装配 {{ pgDone(row, 'assembly') }}</span>
                  <span v-if="hasGroup(row, 'sealing')">封板 {{ pgDone(row, 'sealing') }}</span>
                </div>
                <template v-else>{{ row.done_date ? fmtDate(row.done_date) : '—' }}</template>
              </template>
            </el-table-column>
            <el-table-column label="完成效率" min-width="100">
              <template #default="{ row }">
                <span v-if="row.eff_pct != null" :class="effClass(row)">{{ row.eff_pct }}%</span>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column label="资料" min-width="104" align="center">
              <template #default="{ row }">
                <el-button size="small" link type="primary" @click="openPack(row)">预览/下载</el-button>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="110" fixed="right" align="center" :show-overflow-tooltip="false">
              <template #default="{ row }">
                <!-- #480 操作按钮收进隐藏式下拉菜单；保留各角色/状态原有动作 -->
                <el-dropdown trigger="click" placement="bottom-end"
                             @command="(cmd: string) => handleTrackCmd(cmd, row)">
                  <el-button size="small"
                             :type="isProduce && !['done', 'voided'].includes(row.status) && missingGroups(row).length ? 'warning' : 'default'">
                    操作<el-icon class="el-icon--right"><ArrowDown /></el-icon>
                  </el-button>
                  <template #dropdown>
                    <el-dropdown-menu>
                      <!-- 🆕 反馈#399 的续：补派/改派分组 -->
                      <el-dropdown-item v-if="isProduce && !['done', 'voided'].includes(row.status)" command="dispatch">
                        <el-icon><Promotion /></el-icon>
                        {{ missingGroups(row).length ? `补派${missingGroups(row).join('/')}` : '改派分组' }}
                      </el-dropdown-item>
                      <el-dropdown-item v-if="['assigned', 'in_progress'].includes(row.status) && !isProduce" command="reassign">
                        <el-icon><SwitchIcon /></el-icon>换人
                      </el-dropdown-item>
                      <el-dropdown-item v-if="row.status === 'done'" command="reopen">
                        <el-icon><RefreshLeft /></el-icon>改回
                      </el-dropdown-item>
                      <el-dropdown-item v-if="!['done', 'voided'].includes(row.status)" command="void" divided
                                        style="color: var(--el-color-danger)">
                        作废
                      </el-dropdown-item>
                      <!-- 🆕 管理层直接删除任务单（含已作废残留）：彻底删除、不留痕 -->
                      <el-dropdown-item v-if="isMgr" command="delete"
                                        :divided="!(!['done', 'voided'].includes(row.status))"
                                        style="color: var(--el-color-danger)">
                        <el-icon><Delete /></el-icon>删除
                      </el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <!-- #477–479 负责人和管理层按分派结果分组，订单资料沿用同一预览入口。 -->
        <el-tab-pane v-for="group in workerTabs" :key="group.name" :name="group.name"
                     :label="`${group.label} (${group.rows.length})`">
          <EmptyHint v-if="!loading && !loadingMonth && !group.rows.length" :text="`暂无符合条件的${group.label}任务`" />
          <el-table v-else class="grp-x-table" show-overflow-tooltip :data="group.rows" stripe v-loading="loading || loadingMonth"
                    max-height="calc(100vh - 260px)" :scrollbar-always-on="true">
            <el-table-column label="项目编号" min-width="108">
              <template #default="{ row }"><b>{{ row.project_code }}</b></template>
            </el-table-column>
            <el-table-column prop="project_name" label="项目名称" min-width="140" show-overflow-tooltip />
            <el-table-column label="负责人" min-width="62">
              <template #default="{ row }">{{ row.worker_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="状态" min-width="72" align="center">
              <template #default="{ row }">
                <StatusPill :text="ORDER_STATUS_TEXT[row.status]" :variant="PILL_VARIANT[ORDER_STATUS_TAG[row.status]] || 'muted'" />
              </template>
            </el-table-column>
            <el-table-column :label="options?.start_label" min-width="98">
              <template #default="{ row }">{{ row.start_date ? fmtDate(row.start_date) : '—' }}</template>
            </el-table-column>
            <el-table-column :label="options?.end_label" min-width="120">
              <template #default="{ row }">{{ row.due_date ? fmtDate(row.due_date) : '—' }}</template>
            </el-table-column>
            <el-table-column :label="options?.done_label" min-width="98">
              <template #default="{ row }">{{ fmtDate(dept === 'electric' ? row.wire_done_date : row.done_date) }}</template>
            </el-table-column>
            <el-table-column label="完成效率" min-width="72">
              <template #default="{ row }">
                <span v-if="row.eff_pct != null" :class="effClass(row)">{{ row.eff_pct }}%</span>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column v-if="group.name === 'outsource' && dept === 'electric'" label="外协资料"
                             width="106" class-name="group-actions" align="center" :show-overflow-tooltip="false">
              <template #default="{ row }">
                <el-button link type="primary" size="small" :icon="UploadFilled"
                           :loading="uploadingOrderId === row.id" :disabled="uploadingOrderId !== null"
                           @click="pickOutsourceFiles(row)">上传</el-button>
                <el-popover v-if="row.outsource_files?.length" trigger="click" placement="bottom-end" :width="320">
                  <template #reference>
                    <el-button link size="small" type="primary">{{ row.outsource_files.length }} 份</el-button>
                  </template>
                  <div v-for="file in row.outsource_files" :key="file.id" class="outsource-file">
                    <el-button link type="primary" :title="file.name" @click="preview(file)">{{ file.name }}</el-button>
                    <el-button v-if="isMgr || file.uploaded_by === myUid" link size="small" :icon="Delete"
                               :aria-label="`移除${file.name}`" @click="removeOutsourceFile(file)" />
                  </div>
                </el-popover>
              </template>
            </el-table-column>
            <el-table-column label="资料" min-width="86" align="center" class-name="group-actions">
              <template #default="{ row }">
                <el-button size="small" link type="primary" @click="openPack(row)">预览/下载</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <el-tab-pane v-if="isProduce && (isSheetmetal || isLead || isMgr)" :label="`钣金组 (${sheetmetalRows.length})`" name="sm">
          <div class="grp-filter">
            <span class="muted small">按人员筛选：</span>
            <el-select v-model="smWorkerFilter" placeholder="全部人员" clearable filterable size="small" style="width:160px">
              <el-option v-for="w in smWorkers" :key="w" :label="w" :value="w" />
            </el-select>
            <span class="muted small">共 {{ smRowsView.length }} 项</span>
          </div>
          <el-table class="grp-x-table" show-overflow-tooltip :data="smRowsView" stripe v-loading="loading" max-height="calc(100vh - 300px)" :scrollbar-always-on="true">
            <el-table-column type="index" label="#" width="30" align="center" />
            <el-table-column label="项目编号" min-width="80"><template #default="{ row }"><b class="code">{{ row.code }}</b></template></el-table-column>
            <el-table-column prop="name" label="项目名称" min-width="106" show-overflow-tooltip />
            <el-table-column label="设计师" min-width="50" align="center"><template #default="{ row }">{{ row.designer || '—' }}</template></el-table-column>
            <el-table-column label="材料库位" min-width="64">
              <template #default="{ row }">
                <span v-if="row.material_locations && row.material_locations.length">
                  <el-tag v-for="l in row.material_locations" :key="l" size="small" type="warning" effect="plain" style="margin:1px 3px 1px 0">{{ l }}</el-tag>
                </span>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="派给" min-width="57" align="center">
              <template #default="{ row }">
                {{ row.worker_name || '—' }}
                <el-button v-if="(isLead || isMgr) && !row.group_done" size="small" link type="primary"
                           @click="openGroupReassign(row, 'sheetmetal')">换人</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="钣金装配表" min-width="82" align="center">
              <template #default="{ row }">
                <template v-if="row.sheetmetal_datasheet_id">
                  <!-- 反馈#383/#384：原来是纯图标按钮（文字藏在悬停提示里），而隔壁「外协加工」列
                       是「编辑外协加工表」文字——同一张表两种风格，一个要猜一个不用猜。
                       统一成「编辑」+图标：一眼知道能点、点了干什么。完成态保留绿勾。 -->
                  <el-button size="small" link type="primary" :icon="EditPen" @click="viewSheet(row)">做排产表</el-button>
                  <el-icon v-if="row.sheetmetal_done" color="var(--success,#10b981)" style="margin-left:2px"><CircleCheck /></el-icon>
                </template>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <!-- 🆕 2026-09-29 反馈#439（赵仁辉）：钣金组「CAD激光图纸」这一列去掉，这份图纸不再推钣金组。
                 7/22 加的「sheetpkg 同步推钣金组」一并撤掉（orders_router.start_push）。
                 CAD激光图纸照常推采购（激光域）和封板组，封板组 tab 那一列没动。 -->
            <!-- 🆕 #269/#295 冷作图纸：设计部上传推送钣金组（状态 + 打包下载抽屉） -->
            <el-table-column class-name="group-actions" label="冷作图纸" min-width="72" align="center">
              <template #default="{ row }">
                <!-- 文件不罗列在列表中：状态 + 打包下载（开抽屉预览/勾选/打包 zip） -->
                <StatusPill :text="(row.coldwork_files || []).length ? `已推送 ${(row.coldwork_files || []).length}` : '待推送'"
                            :variant="(row.coldwork_files || []).length ? 'success' : 'muted'" />
                <el-button v-if="(row.coldwork_files || []).length" size="small" link type="primary" :icon="Download"
                           title="预览 / 打包下载" @click="openCellPack(row, row.coldwork_files, '冷作图纸')">打包下载</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-time" label="图纸上传时间" min-width="82" align="center">
              <template #default="{ row }">
                <span title="最近一份已推送图纸的上传时间（北京时间）">{{ fmtDateTime(row.drawing_uploaded_at, '—', 'Asia/Shanghai') }}</span>
              </template>
            </el-table-column>
            <el-table-column label="派单时间" min-width="76" align="center">
              <template #default="{ row }">{{ row.dispatch_date ? fmtDate(row.dispatch_date) : '—' }}</template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="钣金完成" min-width="77" align="center">
              <template #default="{ row }">
                <StatusPill :text="row.group_done ? '已完成' : '进行中'" :variant="row.group_done ? 'success' : 'danger'" />
                <span v-if="row.group_done && row.done_date" class="muted small">{{ fmtDate(row.done_date) }}</span>
                <el-button size="small" :type="row.group_done ? 'default' : 'success'" link @click="toggleGroupDone(row)">
                  {{ row.group_done ? '撤销' : '标记完成' }}
                </el-button>
              </template>
            </el-table-column>
            <el-table-column label="设备倒计时" min-width="72" align="center">
              <template #default="{ row }">
                <span :class="{ 'eff-bad': row.device_countdown_days < 0 }"
                      :title="row.delivery_date ? '交货日期 ' + row.delivery_date : '尚未填写交货日期'">
                  {{ deviceCountdown(row.device_countdown_days) }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !smRowsView.length" text="暂无派发给钣金组的项目" size="sm" />
        </el-tab-pane>

        <!-- ===== 🆕 生产部-装配组 tab（被派发项目 + 标准件清单/外协加工 备齐状态） ===== -->
        <el-tab-pane v-if="isProduce && (isAssembler || isLead || isMgr)" :label="`装配组 (${assemblyRows.length})`" name="asm">
          <div class="grp-filter">
            <span class="muted small">按人员筛选：</span>
            <el-select v-model="asmWorkerFilter" placeholder="全部人员" clearable filterable size="small" style="width:160px">
              <el-option v-for="w in asmWorkers" :key="w" :label="w" :value="w" />
            </el-select>
            <span class="muted small">共 {{ asmRowsView.length }} 项</span>
          </div>
          <el-table class="grp-x-table" show-overflow-tooltip :data="asmRowsView" stripe v-loading="loading" max-height="calc(100vh - 300px)" :scrollbar-always-on="true">
            <el-table-column type="index" label="#" width="30" align="center" />
            <el-table-column label="项目编号" min-width="80"><template #default="{ row }"><b class="code">{{ row.code }}</b></template></el-table-column>
            <el-table-column prop="name" label="项目名称" min-width="106" show-overflow-tooltip />
            <el-table-column label="设计师" min-width="50" align="center"><template #default="{ row }">{{ row.designer || '—' }}</template></el-table-column>
            <el-table-column label="材料库位" min-width="64">
              <template #default="{ row }">
                <span v-if="row.material_locations && row.material_locations.length">
                  <el-tag v-for="l in row.material_locations" :key="l" size="small" type="warning" effect="plain" style="margin:1px 3px 1px 0">{{ l }}</el-tag>
                </span>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="派给" min-width="57" align="center">
              <template #default="{ row }">
                {{ row.worker_name || '—' }}
                <el-button v-if="(isLead || isMgr) && !row.group_done" size="small" link type="primary"
                           @click="openGroupReassign(row, 'assembly')">换人</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="钣金装配表" min-width="82" align="center">
              <template #default="{ row }">
                <template v-if="row.sheetmetal_datasheet_id">
                  <!-- 反馈#383/#384：统一成「编辑」+图标，与隔壁「外协加工」列一致（原来是纯图标） -->
                  <el-button size="small" link type="primary" :icon="EditPen" @click="viewSheet(row)">装配排产表</el-button>
                </template>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="标准件清单" min-width="68" align="center">
              <template #default="{ row }"><StatusPill :text="row.standard_ready ? '已备齐' : '进行中'" :variant="row.standard_ready ? 'success' : 'danger'" /></template>
            </el-table-column>
            <!-- 🆕 反馈#258：外协加工列改「编辑外协加工表」（支持预览+编辑），参考钣金组的钣金装配表列 -->
            <el-table-column class-name="group-actions" label="外协加工" min-width="82" align="center">
              <template #default="{ row }">
                <template v-if="row.outsource_datasheet_id">
                  <!-- 🆕 反馈#449：与「装配排产表」统一成「图标+文字」，不再一个有色有图标、一个纯文字 -->
                  <el-button size="small" link type="primary" :icon="EditPen" @click="viewOutsourceSheet(row)">
                    外协排产表<el-icon v-if="row.outsource_ready" color="var(--success,#10b981)" style="margin-left:2px"><CircleCheck /></el-icon>
                  </el-button>
                </template>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <!-- 🆕 #304 钳工图纸：设计部上传推送装配组（钳工=装配组的人不设独立组；状态 + 打包下载抽屉，交互同钣金组 CAD激光图纸列） -->
            <el-table-column class-name="group-actions" label="钳工图纸" min-width="72" align="center">
              <template #default="{ row }">
                <!-- 文件不罗列在列表中：状态 + 打包下载（开抽屉预览/勾选/打包 zip） -->
                <StatusPill :text="(row.fitter_files || []).length ? `已推送 ${(row.fitter_files || []).length}` : '待推送'"
                            :variant="(row.fitter_files || []).length ? 'success' : 'muted'" />
                <el-button v-if="(row.fitter_files || []).length" size="small" link type="primary" :icon="Download"
                           title="预览 / 打包下载" @click="openCellPack(row, row.fitter_files, '钳工图纸')">打包下载</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-time" label="图纸上传时间" min-width="82" align="center">
              <template #default="{ row }">
                <span title="最近一份已推送图纸的上传时间（北京时间）">{{ fmtDateTime(row.drawing_uploaded_at, '—', 'Asia/Shanghai') }}</span>
              </template>
            </el-table-column>
            <el-table-column label="派单时间" min-width="76" align="center">
              <template #default="{ row }">{{ row.dispatch_date ? fmtDate(row.dispatch_date) : '—' }}</template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="装配完成" min-width="77" align="center">
              <template #default="{ row }">
                <StatusPill :text="row.group_done ? '已完成' : '进行中'" :variant="row.group_done ? 'success' : 'danger'" />
                <span v-if="row.group_done && row.done_date" class="muted small">{{ fmtDate(row.done_date) }}</span>
                <el-button size="small" :type="row.group_done ? 'default' : 'success'" link @click="toggleGroupDone(row)">
                  {{ row.group_done ? '撤销' : '标记完成' }}
                </el-button>
              </template>
            </el-table-column>
            <el-table-column label="设备倒计时" min-width="72" align="center">
              <template #default="{ row }">
                <span :class="{ 'eff-bad': row.device_countdown_days < 0 }"
                      :title="row.delivery_date ? '交货日期 ' + row.delivery_date : '尚未填写交货日期'">
                  {{ deviceCountdown(row.device_countdown_days) }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !assemblyRows.length" text="暂无派发给装配组的项目" size="sm" />
          <!-- grp-filter 样式 -->
        </el-tab-pane>

        <!-- ===== 🆕 反馈#209 生产部-封板组 tab（被派发项目 + 激光件清单/CAD激光图纸 = 推送激光图） ===== -->
        <el-tab-pane v-if="isProduce && (isSealing || isLead || isMgr)" :label="`封板组 (${sealingRows.length})`" name="seal">
          <div class="grp-filter">
            <span class="muted small">按人员筛选：</span>
            <el-select v-model="sealWorkerFilter" placeholder="全部人员" clearable filterable size="small" style="width:160px">
              <el-option v-for="w in sealWorkers" :key="w" :label="w" :value="w" />
            </el-select>
            <span class="muted small">共 {{ sealRowsView.length }} 项</span>
          </div>
          <el-table class="grp-x-table" show-overflow-tooltip :data="sealRowsView" stripe v-loading="loading" max-height="calc(100vh - 300px)" :scrollbar-always-on="true">
            <el-table-column type="index" label="#" width="30" align="center" />
            <el-table-column label="项目编号" min-width="80"><template #default="{ row }"><b class="code">{{ row.code }}</b></template></el-table-column>
            <el-table-column prop="name" label="项目名称" min-width="106" show-overflow-tooltip />
            <el-table-column label="设计师" min-width="50" align="center"><template #default="{ row }">{{ row.designer || '—' }}</template></el-table-column>
            <el-table-column label="材料库位" min-width="64">
              <template #default="{ row }">
                <span v-if="row.material_locations && row.material_locations.length">
                  <el-tag v-for="l in row.material_locations" :key="l" size="small" type="warning" effect="plain" style="margin:1px 3px 1px 0">{{ l }}</el-tag>
                </span>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="派给" min-width="57" align="center">
              <template #default="{ row }">
                {{ row.worker_name || '—' }}
                <el-button v-if="(isLead || isMgr) && !row.group_done" size="small" link type="primary"
                           @click="openGroupReassign(row, 'sealing')">换人</el-button>
              </template>
            </el-table-column>
            <!-- 反馈#230：封板组工人反馈「激光件清单(编辑)」列不要,已去掉;保留下面设计推送资料分列 -->
            <!-- 🆕 反馈#224 设计推送资料分列：钣金装配表 / CAD激光图纸(待推送-已推送N) / 机架横梁图 -->
            <!-- 🆕 反馈#287：封板组也可「编辑装配表」（同钣金组，复用同一 SheetmetalGrid 弹窗）；无编辑权限角色维持「查看」 -->
            <el-table-column class-name="group-actions" label="钣金装配表" min-width="82" align="center">
              <template #default="{ row }">
                <!-- 反馈#287：封板组也可「编辑装配表」，无编辑权限角色维持「查看」。
                     反馈#383/#384：文字不再藏在悬停提示里，统一成「文字+图标」。 -->
                <el-button v-if="row.sheetmetal_datasheet_id" size="small" link type="primary"
                           :icon="canEditSheet ? EditPen : View" @click="viewSheet(row)">
                  {{ canEditSheet ? '编辑装配表' : '查看装配表' }}
                </el-button>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="CAD激光图纸" min-width="76" align="center">
              <template #default="{ row }">
                <!-- 文件不罗列在列表中：状态 + 打包下载（开抽屉预览/勾选/打包 zip） -->
                <StatusPill :text="(row.laser_files || []).length ? `已推送 ${(row.laser_files || []).length}` : '待推送'"
                            :variant="(row.laser_files || []).length ? 'success' : 'muted'" />
                <el-button v-if="(row.laser_files || []).length" size="small" link type="primary" :icon="Download"
                           title="预览 / 打包下载" @click="openCellPack(row, row.laser_files, 'CAD激光图纸')">打包下载</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="机架 / 横梁图" min-width="76" align="center">
              <template #default="{ row }">
                <!-- 文件不罗列在列表中：状态 + 打包下载（开抽屉预览/勾选/打包 zip） -->
                <StatusPill :text="(row.sealing_files || []).length ? `已推送 ${(row.sealing_files || []).length}` : '待推送'"
                            :variant="(row.sealing_files || []).length ? 'success' : 'muted'" />
                <el-button v-if="(row.sealing_files || []).length" size="small" link type="primary" :icon="Download"
                           title="预览 / 打包下载" @click="openCellPack(row, row.sealing_files, '机架横梁图')">打包下载</el-button>
              </template>
            </el-table-column>
            <el-table-column class-name="group-time" label="图纸上传时间" min-width="82" align="center">
              <template #default="{ row }">
                <span title="最近一份已推送图纸的上传时间（北京时间）">{{ fmtDateTime(row.drawing_uploaded_at, '—', 'Asia/Shanghai') }}</span>
              </template>
            </el-table-column>
            <el-table-column label="派单时间" min-width="76" align="center">
              <template #default="{ row }">{{ row.dispatch_date ? fmtDate(row.dispatch_date) : '—' }}</template>
            </el-table-column>
            <el-table-column class-name="group-actions" label="封板完成" min-width="77" align="center">
              <template #default="{ row }">
                <StatusPill :text="row.group_done ? '已完成' : '进行中'" :variant="row.group_done ? 'success' : 'danger'" />
                <span v-if="row.group_done && row.done_date" class="muted small">{{ fmtDate(row.done_date) }}</span>
                <el-button size="small" :type="row.group_done ? 'default' : 'success'" link @click="toggleGroupDone(row)">
                  {{ row.group_done ? '撤销' : '标记完成' }}
                </el-button>
              </template>
            </el-table-column>
            <el-table-column label="设备倒计时" min-width="72" align="center">
              <template #default="{ row }">
                <span :class="{ 'eff-bad': row.device_countdown_days < 0 }"
                      :title="row.delivery_date ? '交货日期 ' + row.delivery_date : '尚未填写交货日期'">
                  {{ deviceCountdown(row.device_countdown_days) }}
                </span>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !sealingRows.length" text="暂无派发给封板组的项目" size="sm" />
        </el-tab-pane>

        <!-- 🆕 设计师请购单：列清单推给采购员（与仓库采购申请同一流程） -->
        <el-tab-pane v-if="dept === 'design' || dept === 'electric' || dept === 'produce'" label="请购单" name="preq">
          <div style="display:flex;gap:10px;margin-bottom:10px;align-items:center;flex-wrap:wrap">
            <span class="muted" style="font-size:13px">要买的东西列成清单推送给采购员，处理进度在下方列表查看。</span>
            <span style="flex:1" />
            <el-button type="primary" :icon="Plus" @click="openPurchReq">提请购单</el-button>
          </div>
          <el-table show-overflow-tooltip :data="preqList" v-loading="preqLoading" stripe size="small" max-height="calc(100vh - 320px)" :scrollbar-always-on="true">
            <el-table-column type="expand">
              <template #default="{ row }">
                <!-- 🆕 #245/#246 直传文件（可下载） -->
                <div v-if="row.attachments && row.attachments.length" style="margin:6px 12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                  <span class="muted small">采购文件：</span>
                  <el-button v-for="a in row.attachments" :key="a.id" size="small" link type="primary" @click="downloadAttachment(a)">{{ a.name }}</el-button>
                </div>
                <el-table v-if="row.lines && row.lines.length" show-overflow-tooltip :data="row.lines" size="small" border style="margin:6px 12px">
                  <el-table-column type="index" label="#" width="44" />
                  <el-table-column label="名称" prop="item_name" min-width="140" />
                  <el-table-column label="规格" min-width="120"><template #default="{ row: l }">{{ l.spec || '—' }}</template></el-table-column>
                  <el-table-column label="数量" width="90" align="right"><template #default="{ row: l }">{{ l.qty ?? '—' }}</template></el-table-column>
                  <el-table-column label="项目" width="110"><template #default="{ row: l }">{{ l.project_code || '—' }}</template></el-table-column>
                  <el-table-column label="备注" min-width="120"><template #default="{ row: l }">{{ l.notes || '—' }}</template></el-table-column>
                </el-table>
              </template>
            </el-table-column>
            <el-table-column label="申请编号" width="90"><template #default="{ row }">#{{ row.id }}</template></el-table-column>
            <el-table-column label="物料" min-width="200"><template #default="{ row }">
              <span v-if="row.lines && row.lines.length">{{ row.lines.map((l: any) => l.item_name).slice(0, 3).join('、') }}{{ row.lines.length > 3 ? ` 等${row.lines.length}项` : '' }}</span>
              <span v-else-if="row.attachments && row.attachments.length" class="muted">📎 上传文件（{{ row.attachments.length }}）</span>
              <span v-else class="muted">—</span>
            </template></el-table-column>
            <el-table-column label="指定采购员" width="100"><template #default="{ row }"><b v-if="row.buyer_name">{{ row.buyer_name }}</b><span v-else class="muted">未指定</span></template></el-table-column>
            <el-table-column label="状态" width="96" align="center"><template #default="{ row }"><StatusPill :text="PREQ_STATUS[row.status] || row.status" :variant="preqStatusVariant(row.status)" /></template></el-table-column>
            <el-table-column label="处理" min-width="150"><template #default="{ row }"><span v-if="row.status === 'done'" class="muted">{{ row.handler_name }} 已处理</span><span v-else-if="row.status === 'rejected'" style="color:var(--el-color-danger)">驳回：{{ row.reject_reason || '—' }}</span><span v-else class="muted">等待采购处理</span></template></el-table-column>
            <el-table-column label="提交时间" width="104"><template #default="{ row }">{{ (row.created_at || '').slice(0, 10) }}</template></el-table-column>
            <el-table-column label="操作" width="70" align="center" fixed="right" :show-overflow-tooltip="false"><template #default="{ row }"><el-button size="small" link type="danger" @click="deletePurchReq(row)">删除</el-button></template></el-table-column>
            <template #empty><EmptyHint text="暂无请购单，点「提请购单」开始" size="sm" /></template>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </template>

    <EmptyHint v-else text="你没有本工作台权限" :icon="Lock" />

    <!-- 🆕 v3 M13 问题反馈面板（生产部=装配提交/主管审批；设计部=设计师接收） -->
    <!-- 🆕 2026-08-30：补上电工部。后端 2026-07-26 就把提交权限开给了 electrician/electric_lead
         （feedback_router._FEEDBACK_ROLES），但这里的条件一直漏了 'electric'——
         权限开了、入口没给，电工部三个人一条问题反馈都提不了（线上 11 条全是生产的人提的），
         夏锟只好把工作问题提到「系统反馈」入口去（#419）。 -->
    <FeedbackPanel v-if="dept === 'produce' || dept === 'design' || dept === 'electric'" :key="dept" />

    <!-- 🆕 M07 设计师查库存 -->
    <StockQueryDialog v-if="dept === 'design'" v-model="stockVisible" />

    <!-- 🆕 M14 部门报表弹窗 -->
    <el-dialog v-model="reportVisible" :title="`${report?.dept_name || ''}报表（仅本部门数据）`" width="1080px" top="6vh" class="v3-scroll-dialog">
      <!-- 筛选栏 -->
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
        <span style="font-size:13px;color:var(--el-text-color-secondary)">筛选：</span>
        <el-select v-model="yearFilter" size="small" style="width:90px" @change="openReport">
          <el-option v-for="y in yearOptions" :key="y" :label="y + '年'" :value="y" />
        </el-select>
        <el-date-picker v-model="reportMonth" type="month" value-format="YYYY-MM" placeholder="全年"
                        clearable size="small" style="width:120px" @change="openReport" />
        <span style="font-size:12px;color:var(--el-text-color-secondary)">留空=全年统计</span>
      </div>
      <div v-if="report">
        <div class="kpi-grid">
          <div class="kpi is-primary"><div class="kpi-v">{{ report.total }}</div><div class="kpi-l">任务总数</div></div>
          <div class="kpi is-good"><div class="kpi-v">{{ report.done }}</div><div class="kpi-l">已完成</div></div>
          <div v-if="!isProduce" class="kpi" :class="report.overdue ? 'is-bad' : ''"><div class="kpi-v">{{ report.overdue }}</div><div class="kpi-l">逾期</div></div>
          <div v-if="!isProduce" class="kpi"><div class="kpi-v">{{ report.ontime_rate != null ? report.ontime_rate + '%' : '—' }}</div><div class="kpi-l">按时率 · 均效率 {{ report.avg_eff != null ? report.avg_eff + '%' : '—' }}</div></div>
        </div>
        <el-table show-overflow-tooltip :data="report.workers" size="small" stripe style="margin-top:10px" max-height="calc(100vh - 240px)" :scrollbar-always-on="true">
          <el-table-column prop="worker_name" label="人员" min-width="100" />
          <el-table-column prop="total" label="任务数" width="80" />
          <el-table-column prop="done" label="完成" width="70" />
          <el-table-column v-if="!isProduce" prop="ontime" label="按时" width="70" />
          <el-table-column v-if="!isProduce" label="逾期" width="70"><template #default="{ row }">{{ row.over }}</template></el-table-column>
          <el-table-column v-if="!isProduce" label="按时率" width="80"><template #default="{ row }">{{ row.rate != null ? row.rate + '%' : '—' }}</template></el-table-column>
          <el-table-column v-if="!isProduce" label="平均效率" width="90"><template #default="{ row }"><span :class="row.avg_eff == null ? '' : row.avg_eff >= 100 ? 'eff-good' : 'eff-bad'">{{ row.avg_eff != null ? row.avg_eff + '%' : '—' }}</span></template></el-table-column>
        </el-table>
        <div v-if="!isProduce" class="sec-title" style="margin-top:16px">逾期任务（{{ report.overdue_items.length }}）</div>
        <el-table show-overflow-tooltip v-if="!isProduce && report.overdue_items.length" :data="report.overdue_items" size="small" max-height="calc(100vh - 240px)" :scrollbar-always-on="true">
          <el-table-column prop="worker_name" label="人员" width="100" />
          <el-table-column prop="code" label="项目编号" width="120" />
          <el-table-column prop="name" label="项目名称" min-width="160" show-overflow-tooltip />
          <el-table-column prop="due_date" label="预计" width="110">
            <template #default="{ row }">{{ fmtDate(row.due_date) }}</template>
          </el-table-column>
          <el-table-column prop="done_date" label="实际" width="110">
            <template #default="{ row }">{{ fmtDate(row.done_date) }}</template>
          </el-table-column>
          <el-table-column v-if="!isProduce" label="逾期" width="90"><template #default="{ row }">超 {{ row.over_days }} 天</template></el-table-column>
        </el-table>
        <EmptyHint v-else-if="!isProduce" text="本月无逾期任务" size="sm" />
      </div>
    </el-dialog>

    <!-- ===== 完成弹窗（设计部第二步时仅选通知人；其他部门保持原完整流程） ===== -->
    <el-dialog v-model="completeVisible"
               :title="(dept === 'design' && completeOrder?.design_done_flag) || (dept === 'electric' && completeOrder?.electric_done_flag)
                 ? `✓ 发货准备 · ${completeOrder?.project_code || ''}（${deptName}）`
                 : `✓ 完成任务 · ${completeOrder?.project_code || ''}（${deptName}）`"
               width="560px">
      <el-alert v-if="options?.sheet_check && !(dept === 'design' && completeOrder?.design_done_flag)"
                type="info" :closable="false" style="margin-bottom: 14px"
                title="完成前将校验五个数据表均已通过 Excel 导入（项目详情页头「导入 Excel」）" />
      <el-form label-position="top">
        <el-form-item :label="`${options?.notify_label}（必选，企业微信/站内通知）`" required>
          <el-select v-model="notifyUserId" placeholder="选择通知人" size="large" style="width: 100%">
            <el-option v-for="u in options?.notify_pool || []" :key="u.id" :label="u.name" :value="u.id" />
          </el-select>
        </el-form-item>
        <!-- 两步流第二步时产物已在卡片上传，弹窗不再重复显示 -->
        <el-form-item v-if="options?.outputs.length
                            && !(dept === 'design' && completeOrder?.design_done_flag)
                            && !(dept === 'electric' && completeOrder?.electric_done_flag)"
                      label="上传产物（完成后按目标推送下游）">
          <div class="out-rows">
            <div v-for="ot in options?.outputs || []" :key="ot.k" class="out-row">
              <span class="ol">{{ ot.label }}<span class="opt-hint">（可选）</span></span>
              <el-tag v-for="f in outputFilesOf(ot.k)" :key="f.id" size="small" type="success" effect="plain"><el-icon><Check /></el-icon> {{ f.name }}</el-tag>
              <el-button size="small" plain type="primary" :icon="UploadFilled" @click="pickOutputUpload(ot.k)">上传</el-button>
            </div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="completeVisible = false">取消</el-button>
        <el-button type="success" :loading="completing" @click="doComplete">
          {{ (dept === 'design' && completeOrder?.design_done_flag) || (dept === 'electric' && completeOrder?.electric_done_flag)
            ? '确认发货准备' : '确认完成' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- ===== 换人弹窗（M17 防离职） ===== -->
    <el-dialog v-model="reassignVisible" :title="`更换负责人 · ${reassignOrder?.project_code || ''}`" width="480px">
      <el-alert type="warning" :closable="false" style="margin-bottom: 14px"
                title="用于人员离职/请假：任务转交同部门他人，时间与已传产物保留，新负责人接续；设计/电工换人将回传项目目录" />
      <el-form label-position="top">
        <el-form-item label="当前负责人">
          <el-input :model-value="reassignOrder?.worker_name || '—'" disabled />
        </el-form-item>
        <el-form-item label="转交给" required>
          <el-select v-model="reassignWid" placeholder="选择同部门人员" style="width: 100%">
            <el-option v-for="w in reassignCandidates" :key="w.id" :label="w.name" :value="w.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reassignVisible = false">取消</el-button>
        <el-button type="primary" :loading="reassigning" @click="doReassign">确认转交</el-button>
      </template>
    </el-dialog>

    <!-- ===== 🆕 #194 组任务换人弹窗 ===== -->
    <el-dialog v-model="grpReVisible" :title="`换人 · ${grpReRow?.code || ''}（${GROUP_LABEL[grpReGroup] || ''}）`" width="380px">
      <el-form label-position="top">
        <el-form-item :label="`当前负责人：${grpReRow?.worker_name || '—'}，改派给`" required>
          <el-select v-model="grpReWid" filterable placeholder="选择新负责人" style="width:100%">
            <el-option v-for="w in dispatchOpts[grpReGroup]" :key="w.id" :label="w.name" :value="w.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="grpReVisible = false">取消</el-button>
        <el-button type="primary" @click="submitGroupReassign">确认换人</el-button>
      </template>
    </el-dialog>

    <!-- ===== 🆕 生产派发弹窗（派给钣金组+装配组） ===== -->
    <el-dialog v-model="dispatchVisible"
               :title="`🚀 ${dispatchOrder && (dispatchOrder.produce_groups || []).length ? '补派 / 改派分组' : '派发生产任务'} · ${dispatchOrder?.project_code || ''}`"
               width="460px">
      <el-alert type="info" :closable="false" style="margin-bottom: 14px"
                title="钣金组、装配组、封板组可各自选派，至少选择一组；钣金/装配两组完成即视为生产完成（可发货），封板组为可选组，派了则也须完成。" />
      <!-- 🆕 补派场景：已派的组把人预填出来了，动它就是改派；空的那组填上人就是补派 -->
      <el-alert v-if="dispatchOrder && (dispatchOrder.produce_groups || []).length"
                type="warning" :closable="false" show-icon style="margin-bottom: 14px"
                :title="`这张单已派：${(dispatchOrder.produce_groups || []).map(g => g.name + '·' + (g.worker_name || '未指派')).join('，')}。下面已把人预填好，只补空着的那组即可；改动已有的人=改派。`" />
      <el-form label-position="top">
        <el-form-item label="派给 · 生产部-钣金组（可不选）">
          <el-select v-model="dispatchSmWid" placeholder="不派发钣金组则留空" clearable style="width: 100%">
            <el-option v-for="w in dispatchOpts.sheetmetal" :key="w.id" :label="w.name" :value="w.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="派给 · 生产部-装配组（可不选）">
          <el-select v-model="dispatchAsmWid" placeholder="不派发装配组则留空" clearable style="width: 100%">
            <el-option v-for="w in dispatchOpts.assembly" :key="w.id" :label="w.name" :value="w.id" />
          </el-select>
        </el-form-item>
        <!-- 🆕 反馈#209 封板组（可选） -->
        <el-form-item label="派给 · 生产部-封板组（可不选，激光图会推送给该组）">
          <el-select v-model="dispatchSealWid" placeholder="不派发封板组则留空" clearable style="width: 100%">
            <el-option v-for="w in dispatchOpts.sealing" :key="w.id" :label="w.name" :value="w.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dispatchVisible = false">取消</el-button>
        <el-button type="primary" :icon="Promotion" :loading="dispatching" @click="doDispatch">确认派发</el-button>
      </template>
    </el-dialog>

    <!-- ===== 钣金装配表可编辑预览（钣金组/装配组/封板组） ===== -->
    <el-dialog v-model="viewVisible" :title="viewTitle" width="90vw" destroy-on-close>
      <SheetmetalGrid
        v-if="viewRow?.sheetmetal_datasheet_id"
        :datasheetId="viewRow.sheetmetal_datasheet_id"
        :projectCode="viewRow.code"
        :canEdit="canEditSheet"
      />
    </el-dialog>

    <!-- ===== 🆕 反馈#258 装配组：外协加工 可预览编辑 ===== -->
    <el-dialog v-model="outSheetVisible" :title="outSheetTitle" width="90vw" destroy-on-close>
      <SheetmetalGrid
        v-if="outSheetId"
        :datasheetId="outSheetId"
        :projectCode="outSheetCode"
        :canEdit="canEditSheet"
      />
    </el-dialog>


    <!-- 🆕 #9 任务跟踪：资料预览 + 打包下载 -->
    <AttachmentPackDialog v-model="packVisible" :title="packTitle" :zipname="packZipname" :groups="packGroups" />
    <!-- 🆕 #4 合同技术资料在线预览 -->
    <AttachmentPreview ref="previewRef" />

    <!-- 🆕 #6 电工部：标准件清单只读引用 -->
    <el-dialog v-model="stdVisible" :title="stdTitle" width="90vw" destroy-on-close>
      <SheetmetalGrid
        v-if="stdRow?.standard_datasheet_id"
        :datasheetId="stdRow.standard_datasheet_id"
        :projectCode="stdRow.project_code"
        :canEdit="false"
      />
    </el-dialog>

    <!-- 🆕 #5 资料/产物管理：发货准备(说明书/铭牌/发货清单) 或 设计资料更换(CAD激光图纸/外购附图) -->
    <el-dialog v-model="resVisible" :title="`${resTitle} · ${resOrder?.project_code || ''}`" width="600px">
      <el-alert type="info" :closable="false" style="margin-bottom: 14px"
                :title="resMode === 'shipprep'
                  ? '补传 / 替换 产品说明书、铭牌（发货资料，选填、不计考核）。文件上点 × 删除后可重新上传替换。备齐后点「发货准备完成」通知物流。（电工电路图：上传后为待推送，需点「推送」才下发物流）'
                  : '更换 CAD激光图纸 / 外购附图：上传新文件，旧文件点 × 删除即替换。新上传的文件为「待推送」，需点「推送」才会同步下游（采购部/生产各组）。'" />
      <template v-if="resOrder">
        <div class="up-sec" v-for="g in resSections" :key="g.k">
          <div class="up-h">
            <el-icon><UploadFilled /></el-icon> {{ g.label }}
            <!-- 🆕 #303 更换的新文件同样待推送，点推送才下去 -->
            <span v-if="unpushedOf(resOrder, g.k)" style="margin-left:auto">
              <StatusPill :text="`待推送 ${unpushedOf(resOrder, g.k)}`" variant="danger" />
            </span>
          </div>
          <div class="up-b">
            <div v-if="resFiles(resOrder, g.k).length" class="tc-files">
              <el-tag v-for="f in resFiles(resOrder, g.k)" :key="f.id" size="small" effect="plain"
                      class="file-chip" closable @close="removeCardOutput(resOrder!, f.id)">
                <span @click="downloadAttachment(f)" style="cursor:pointer">{{ f.name }}</span>
              </el-tag>
            </div>
            <div style="display:flex; gap:8px">
              <el-button size="small" plain :icon="UploadFilled" @click="resPick(resOrder!, g.k)">
                {{ resFiles(resOrder, g.k).length ? '继续添加' : g.btn }}
              </el-button>
              <el-button v-if="unpushedOf(resOrder, g.k)" size="small" type="warning" :icon="Promotion"
                         :loading="pushing === `${resOrder.id}:${g.k}`" @click="doStartPush(resOrder!, g.k, g.label)">
                推送到下游
              </el-button>
            </div>
          </div>
        </div>
        <!-- 🆕 发货清单：上传发货清单 -> 推送仓库备货 -> 仓库备货完成 -> 物流可见 -->
        <!-- 反馈#211：电工发货准备只传电路图,不需要发货清单(发货清单由设计部上传) -->
        <div v-if="resMode === 'shipprep' && dept !== 'electric'" class="up-sec">
          <div class="up-h"><el-icon><Van /></el-icon> 发货清单（上传后推送仓库备货）</div>
          <div class="up-b">
            <div class="tc-hint" style="margin:0 0 2px">上传发货清单文件，自动推送到仓库；仓库可下载/打印并备货，备货完成后物流即可见。可重复上传替换。</div>
            <el-button size="small" plain type="primary" :icon="UploadFilled" @click="pickShipList(resOrder)">上传发货清单</el-button>
            <el-tag v-if="resOrder!.packlist_status === 'requested'" type="warning" effect="light" style="margin-top:6px">⏳ 已上传，等待仓库备货</el-tag>
            <el-tag v-else-if="resOrder!.packlist_status === 'ready'" type="success" effect="light" style="margin-top:6px">✅ 仓库已备货完成，物流可见</el-tag>
          </div>
        </div>
      </template>
      <template #footer>
        <el-tag v-if="resMode === 'shipprep' && resOrder?.ship_prep_done" type="success" effect="plain" style="margin-right:auto">✅ 已标记发货准备完成</el-tag>
        <el-button @click="resVisible = false">关闭</el-button>
        <el-button v-if="resMode === 'shipprep'" type="success" :icon="Check" @click="doShipPrepDone(resOrder)">发货准备完成</el-button>
      </template>
    </el-dialog>

    <!-- 🆕 #1 提技术资料修订意见 -->
    <el-dialog v-model="revVisible" :title="`技术资料修订意见 · ${revOrder?.project_code || ''}`" width="520px">
      <el-alert type="warning" :closable="false" style="margin-bottom: 12px"
                title="把合同技术资料里需要修改的地方写清楚，提交后会推送给该项目对应的销售员，由销售更换技术资料。" />
      <el-input v-model="revReason" type="textarea" :rows="5" maxlength="1000" show-word-limit
                placeholder="例如：A3 图纸尺寸与合同不符，应为 …；缺少 XX 部件的外购图……" />
      <template #footer>
        <el-button @click="revVisible = false">取消</el-button>
        <el-button type="warning" :loading="revSubmitting" @click="submitRevision">提交并通知销售</el-button>
      </template>
    </el-dialog>
  </div>
    <!-- 🆕 设计师提请购单弹窗 -->
    <el-dialog v-model="preqVisible" title="提请购单" width="min(880px, 96vw)" top="5vh">
      <el-form label-position="top" style="margin-bottom:6px">
        <div style="display:flex;gap:18px;flex-wrap:wrap">
          <el-form-item label="指定采购员（推送给他；不选则通知全体采购员）">
            <el-select v-model="preqForm.buyer_id" filterable clearable placeholder="选择采购员" style="width:320px">
              <el-option v-for="b in preqBuyers" :key="b.id" :label="b.name" :value="b.id" />
            </el-select>
          </el-form-item>
          <!-- 🆕 反馈#401（李新新）：没有需求时间，采购不知道你急不急，也没法凑单 -->
          <el-form-item label="需求时间（什么时候要用）">
            <el-date-picker v-model="preqForm.need_date" type="date" value-format="YYYY-MM-DD"
                            placeholder="选择日期（选填）" style="width:200px" />
            <div class="muted small" style="line-height:1.5;margin-top:2px">
              填了采购好安排：不急的可以攒一起凑单，急的优先下单
            </div>
          </el-form-item>
        </div>
      </el-form>
      <!-- 🆕 #245/#246 二选一：逐行填 或 直接上传文件 -->
      <el-radio-group v-model="preqMode" style="margin-bottom:10px">
        <el-radio-button value="lines">逐行填写</el-radio-button>
        <el-radio-button value="file">上传文件</el-radio-button>
      </el-radio-group>

      <template v-if="preqMode === 'lines'">
        <el-alert type="info" :closable="false" style="margin-bottom:10px" title="列出要采购的物料（名称必填，规格/数量/项目/备注选填）。" />
        <div style="display:flex;align-items:center;justify-content:space-between;margin:4px 0 8px">
          <span style="font-weight:600;font-size:14px">采购物料（{{ preqForm.lines.length }} 行）</span>
          <el-button size="small" :icon="Plus" @click="addPreqLine">添加一行</el-button>
        </div>
        <el-table show-overflow-tooltip :data="preqForm.lines" size="small" border max-height="46vh">
          <el-table-column type="index" label="#" width="44" align="center" />
          <el-table-column label="名称 *" min-width="160"><template #default="{ row }"><el-input v-model="row.item_name" placeholder="物料名称" /></template></el-table-column>
          <el-table-column label="规格型号" min-width="140"><template #default="{ row }"><el-input v-model="row.spec" placeholder="规格/型号" /></template></el-table-column>
          <el-table-column label="数量" width="110"><template #default="{ row }"><el-input-number v-model="row.qty" :min="0" :controls="false" style="width:100%" /></template></el-table-column>
          <el-table-column label="项目编号" width="120"><template #default="{ row }"><el-input v-model="row.project_code" placeholder="选填" /></template></el-table-column>
          <el-table-column label="备注" min-width="120"><template #default="{ row }"><el-input v-model="row.notes" placeholder="选填" /></template></el-table-column>
          <el-table-column label="操作" width="60" align="center" fixed="right" :show-overflow-tooltip="false"><template #default="{ $index }"><el-button size="small" link type="danger" :icon="Delete" @click="removePreqLine($index)" /></template></el-table-column>
        </el-table>
      </template>

      <template v-else>
        <el-alert type="info" :closable="false" style="margin-bottom:10px" title="直接上传采购文件（电气清单等 Excel/PDF/图片，可多个），不用逐行填。采购员在采购申请里能下载。" />
        <el-button :icon="UploadFilled" :loading="preqUploading" @click="pickPreqFile">选择文件</el-button>
        <div v-if="preqFiles.length" style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
          <div v-for="(f, i) in preqFiles" :key="f.id" style="display:flex;align-items:center;gap:8px">
            <el-tag type="success" effect="plain">📎 {{ f.name }}</el-tag>
            <el-button size="small" link type="danger" :icon="Delete" @click="removePreqFile(i)" />
          </div>
        </div>
      </template>

      <el-input v-model="preqForm.notes" type="textarea" :rows="2" placeholder="整单备注（选填）" style="margin-top:12px" />
      <template #footer>
        <el-button @click="preqVisible = false">取消</el-button>
        <el-button type="primary" :loading="preqSaving" @click="submitPurchReq">提交申请</el-button>
      </template>
    </el-dialog>
</template>

<style scoped>
.track-project-name { display: flex; align-items: center; gap: 4px; }
.track-project-name span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.track-project-name .el-button { flex: none; }
.todo-grid {
  display: grid;
  /* #71 窄屏(<412px)不再横向溢出：min(380px,100%) 让单列可收缩 */
  grid-template-columns: repeat(auto-fill, minmax(min(380px, 100%), 1fr));
  gap: 14px;
}
/* 🆕 #299 卡片边框加深+轻阴影：笔记本低对比屏也能看清订单卡片边界（scoped 仅本组件，不动全局） */
.todo-card { border: 1px solid #cbd5e1; border-left: 4px solid var(--primary, #2563eb); border-radius: 10px; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10); }
.todo-card.urgent { border-left-color: var(--danger); }
.todo-card.assign { border-left-color: var(--warning); }
.tc-head { display: flex; align-items: center; gap: 8px; margin-bottom: 4px; }
.tc-code { font-size: 16px; font-weight: 700; color: var(--primary, #2563eb); }
.tc-name { color: var(--el-text-color-secondary); font-size: 13px; margin-bottom: 8px; }
.tc-req {
  background: var(--el-fill-color-light);
  border-left: 3px solid var(--primary, #2563eb);
  padding: 7px 10px; font-size: 12.5px; border-radius: 0 6px 6px 0; margin: 8px 0;
}
.outsource-file { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 4px 0; }
.outsource-file > :first-child { min-width: 0; white-space: normal; text-align: left; overflow-wrap: anywhere; }
.tc-files { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.file-chip { cursor: pointer; }
.file-chip .dl, .file-chip .rm { margin-left: 4px; }
.file-chip .rm { color: var(--danger); }
.tc-dates { display: flex; gap: 10px; margin: 10px 0 4px; }
.tc-dates .fd { flex: 1; }
.tc-dates label { font-size: 12px; color: var(--el-text-color-secondary); display: block; margin-bottom: 4px; }
.tc-hint { font-size: 11.5px; color: var(--el-text-color-placeholder); margin: 2px 0 8px; }
/* 🆕 电工三步流进度条：一眼看出卡在哪一步 */
.estep { display: flex; align-items: center; gap: 4px; margin: 4px 0 8px; }
.estep-i {
  font-size: 11px; padding: 2px 7px; border-radius: 999px;
  background: var(--el-fill-color-light); color: var(--el-text-color-secondary);
  border: 1px solid var(--el-border-color-lighter); white-space: nowrap;
}
.estep-i.on { background: #16a34a; border-color: #16a34a; color: #fff; }
.estep-l { flex: 1; height: 1px; background: var(--el-border-color-lighter); min-width: 6px; }
.tc-kv { font-size: 12.5px; color: var(--el-text-color-secondary); margin: 6px 0 10px; }
.tc-kv b { color: var(--el-text-color-primary); }
.up-sec {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px; margin-bottom: 10px; overflow: hidden;
}
.up-h {
  display: flex; align-items: center; gap: 6px;
  padding: 7px 12px; background: var(--el-fill-color-light);
  font-size: 12.5px; font-weight: 600;
  border-bottom: 1px solid var(--el-border-color-lighter);
}
.up-b { padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; align-items: flex-start; }
.sheet-row { display: flex; align-items: center; gap: 10px; width: 100%; }
.sheet-row .sheet-name { font-size: 12.5px; }
.sheet-row .sheet-st { margin-left: auto; font-size: 12px; color: var(--el-text-color-placeholder); }
.sheet-row .sheet-st.ok { color: var(--success); }
.assign-bar { display: flex; gap: 8px; margin-top: 10px; align-items: center; }
.eff-good { color: var(--success); font-weight: 700; }
.eff-bad { color: var(--danger); font-weight: 700; }
.out-rows { display: flex; flex-direction: column; gap: 8px; width: 100%; }
.out-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.out-row .ol { font-size: 13px; min-width: 130px; }
.req-star { color: var(--danger); font-size: 12px; margin-left: 4px; }
.opt-hint { color: var(--el-text-color-secondary); font-size: 12px; margin-left: 4px; }
.grp-filter { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.grp-filter .muted { color: var(--el-text-color-secondary); }
.grp-filter .small { font-size: 12px; }
/* 分组表按内容分配宽度。状态、下载和完成操作可换行，窄窗口仍能横向浏览。 */
.grp-x-table :deep(.el-table__cell .cell) { min-width: 0; padding-inline: 4px; }
.grp-x-table :deep(th.el-table__cell .cell),
.grp-x-table :deep(td.group-time .cell) { white-space: normal; word-break: normal; line-height: 1.35; }
.grp-x-table :deep(td.group-actions .cell) {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: center;
  gap: 2px 4px; white-space: normal; line-height: 1.35;
}
.grp-x-table :deep(.group-actions .el-button.is-link) { padding: 1px 0 !important; margin: 0; }
.grp-x-table :deep(.group-actions .el-button .el-icon + span) { margin-left: 2px; }
.grp-x-table :deep(.v-pill) { gap: 3px; padding-inline: 5px; }
/* 🆕 反馈#288：分组 tab 表格横向滚动条常驻——macOS overlay 滚动条不 hover 看不到。
   el-table 内部 el-scrollbar 用 --hidden-default 抑制原生滚动条、改用它自家的自定义细条；
   这里恢复原生横条（显式高度/底色），并隐藏自定义细条避免双条。scoped 仅本组件的分组表生效。 */
.grp-x-table :deep(.el-scrollbar__wrap) { overflow-x: auto; scrollbar-width: auto; /* Firefox 恢复原生条 */ }
.grp-x-table :deep(.el-scrollbar__wrap--hidden-default::-webkit-scrollbar) { display: block; height: 13px; }
.grp-x-table :deep(.el-scrollbar__wrap::-webkit-scrollbar-track) { background: #eef1f5; }
.grp-x-table :deep(.el-scrollbar__wrap::-webkit-scrollbar-thumb) { background: #b4bcc8; border-radius: 8px; }
.grp-x-table :deep(.el-scrollbar__bar) { display: none; }
</style>
