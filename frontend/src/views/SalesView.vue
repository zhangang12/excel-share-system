<script setup lang="ts">
// 🆕 v3 销售部：销售项目统计台账（§十三 19 列）+ 销售下单 + 上传合同 + 开票申请/审批
import { ref, computed, onMounted, reactive, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Stamp, Download, Check, ChatLineSquare, Clock, Paperclip, Document, Close, MoreFilled, Operation, UploadFilled, DocumentCopy, CircleClose, Select, EditPen } from '@element-plus/icons-vue'
import { http } from '@/api'
import { useAuthStore } from '@/stores/auth'
import { salesApi, fmtMoney, type SalesLedgerRow, type SalesLedgerTotals, type SalesSpareOption } from '@/api/sales'
import { downloadAttachment, ordersApi } from '@/api/orders'
import { projectsApi } from '@/api/projects'
import { moneyParser } from '@/utils/money'   // 🆕 金额审计：粘贴 "1,280,000" 不再被截成 1
import { reportsApi, type SalesReport } from '@/api/reports'
import EmptyHint from '@/components/EmptyHint.vue'
import StatusPill from '@/components/StatusPill.vue'
import FilePicker from '@/components/FilePicker.vue'
import WorkflowGraph from '@/components/WorkflowGraph.vue'
import { collabApi, type Workflow } from '@/api/collab'
import { fmtDate } from '@/utils/format'
import PageRefresh from '@/components/PageRefresh.vue'   // 反馈#359：每个页面都有刷新

const auth = useAuthStore()
const allView = computed(() => auth.hasRole('admin', 'manager', 'sales_lead'))
// 🆕 编辑权限放开给所有销售员：主管/管理层可编辑全部；销售员可编辑本人负责的台账行
function canEdit(row: SalesLedgerRow): boolean {
  return allView.value || row.sales_uid === auth.user?.id
}

// 🆕 收款金额格式化：0 显示 ¥0（销售已填 0 也要显示），仅 null/undefined 显示 —
// （区别于 fmtMoney 把 0 当空值显示 —）
function fmtPay(n?: number | null): string {
  if (n === null || n === undefined || Number.isNaN(n)) return '—'
  return '¥' + Number(n).toLocaleString('zh-CN', { maximumFractionDigits: 0 })
}

// 🆕 不开票判定：税票为 "0"(新)或 "/"(历史)；用于隐藏开票申请/合并开票入口
function isNoInvoice(tax?: string | null): boolean {
  return tax === '0' || tax === '/'
}

const loading = ref(false)
const rows = ref<SalesLedgerRow[]>([])
const totals = ref<SalesLedgerTotals | null>(null)
// 🆕 反馈#446（赵仁辉）：合计条默认收起，点按钮才显示（原来固定在视口底部，一直占一条）
const totalsVisible = ref(false)
const filters = reactive({ kw: '', cust_type: '', contract: '', sales_uid: undefined as number | undefined, balance_month: '' })

const curYear = String(new Date().getFullYear())
const listYear = ref(curYear)
const listYearOptions = computed(() => {
  const y = parseInt(curYear)
  return [y - 1, y, y + 1].map(String)
})

// 销售员筛选下拉：用真实销售员名单（salesStaff，分页后不能再从当前页 rows 聚合）
const salesOptions = computed(() => salesStaff.value)

// 🆕 编辑弹窗「选择销售员」用真实用户名单（拥有 sales/sales_lead 角色的在职用户），
// 修复新建销售员未挂台账前选不到；管理层/主管才需要，登录后拉一次
const salesStaff = ref<{ id: number; name: string }[]>([])

// 🆕 客户单位联想：历史客户名清单 + autocomplete 过滤（输入简称 → 补全全称）
const customerOptions = ref<string[]>([])
async function loadCustomers() {
  try { customerOptions.value = await salesApi.customers() } catch { /* 联想非关键，失败忽略 */ }
}
function queryCustomers(q: string, cb: (arr: { value: string }[]) => void) {
  const kw = (q || '').trim().toLowerCase()
  const list = kw ? customerOptions.value.filter(n => n.toLowerCase().includes(kw)) : customerOptions.value
  cb(list.slice(0, 30).map(v => ({ value: v })))
}
// 🆕 设备名称联想：跟客户单位同一个做法
const equipmentNameOptions = ref<string[]>([])
async function loadEquipmentNames() {
  try { equipmentNameOptions.value = await salesApi.equipmentNames() } catch { /* 联想非关键，失败忽略 */ }
}
function queryEquipmentNames(q: string, cb: (arr: { value: string }[]) => void) {
  const kw = (q || '').trim().toLowerCase()
  const list = kw ? equipmentNameOptions.value.filter(n => n.toLowerCase().includes(kw)) : equipmentNameOptions.value
  cb(list.slice(0, 30).map(v => ({ value: v })))
}
async function loadSalesStaff() {
  if (!allView.value) return
  try { salesStaff.value = await salesApi.salespeople() } catch { /* 静默 */ }
}
// 编辑下拉选项：真实名单 + 兜底当前已分配的人（防止其被停用后名字消失）
const editSalesOptions = computed(() => {
  const list = salesStaff.value.slice()
  const r = editRow.value
  if (r?.sales_uid && r.sales_name && !list.some((s) => s.id === r.sales_uid)) {
    list.unshift({ id: r.sales_uid, name: `${r.sales_name}（已停用）` })
  }
  return list
})



// 操作列折叠：收起时只剩 ⋯ 图标（省版面），展开时显示 编辑+流程+⋯
const opCompact = ref(localStorage.getItem('sales_op_compact') === '1')
function toggleOpCompact() {
  opCompact.value = !opCompact.value
  localStorage.setItem('sales_op_compact', opCompact.value ? '1' : '0')
}

// 适屏模式：缩小字号+列宽，让所有列在一屏内显示无需横向滚动
const fitScreen = ref(localStorage.getItem('sales_fit_screen') === '1')
function toggleFitScreen() {
  fitScreen.value = !fitScreen.value
  localStorage.setItem('sales_fit_screen', fitScreen.value ? '1' : '0')
}
// 列宽辅助：适屏时返回 compact 值，否则返回 normal 值
function cw(normal: number, compact: number): number {
  return fitScreen.value ? compact : normal
}

// 🆕 分页（性能优化：后端按编号自然序分页，前端不再整表渲染/排序）
const page = ref(1)
const pageSize = ref(50)
const total = ref(0)
async function load() {
  loading.value = true
  try {
    const j = await salesApi.ledger({
      kw: filters.kw || undefined,
      cust_type: filters.cust_type || undefined,
      contract: filters.contract || undefined,
      sales_uid: filters.sales_uid,
      balance_month: filters.balance_month || undefined,
      year: listYear.value || undefined,
      page: page.value,
      page_size: pageSize.value,
    })
    rows.value = j.rows   // 后端已按编号自然序返回，无需再客户端排序
    totals.value = j.totals || null
    total.value = j.total ?? j.rows.length
  } finally {
    loading.value = false
  }
}
// 🆕 导出销售台账为 Excel（销售主管/管理员）；按当前筛选导出全部匹配行
const exporting = ref(false)
async function exportLedger() {
  exporting.value = true
  try {
    const blob = await salesApi.exportLedger({
      kw: filters.kw || undefined,
      cust_type: filters.cust_type || undefined,
      contract: filters.contract || undefined,
      sales_uid: filters.sales_uid,
      balance_month: filters.balance_month || undefined,
      year: listYear.value || undefined,
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url; a.download = `销售台账${listYear.value ? '_' + listYear.value : ''}.xlsx`
    document.body.appendChild(a); a.click(); a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    ElMessage.success('已导出')
  } catch { ElMessage.error('导出失败') } finally { exporting.value = false }
}

// 改筛选 → 回到第 1 页再查；翻页 → 直接查
function reload() { page.value = 1; load() }

// 🆕 #95 修改项目编号（下错更正）：销售主管/管理层可改，后端校验唯一并留痕。
// 改 Project.code 即全局生效（台账/各部门任务/项目一览均 JOIN 自 project）。
async function openEditCode(row: SalesLedgerRow) {
  try {
    const { value } = await ElMessageBox.prompt(
      '修改后将同步更新项目目录、各部门任务单与台账显示。请输入新的项目编号：',
      `修改项目编号 · ${row.code}`,
      { inputValue: row.code, inputPattern: /\S/, inputErrorMessage: '项目编号不能为空',
        confirmButtonText: '保存', cancelButtonText: '取消' },
    )
    const newCode = value.trim()
    if (!newCode || newCode === row.code) return
    await projectsApi.update(row.project_id, { code: newCode })
    ElMessage.success(`项目编号已改为 ${newCode}`)
    await load()
  } catch (e: any) {
    if (e === 'cancel' || e === 'close') return
    ElMessage.error(e?.response?.data?.detail || '修改失败')
  }
}
function onPage(p: number) { page.value = p; load() }
function onSize(s: number) { pageSize.value = s; page.value = 1; load() }   // 改每页条数 → 回第 1 页
onMounted(() => { load(); loadSalesStaff(); loadCustomers(); loadEquipmentNames() })

// ===== 销售下单 =====
const orderVisible = ref(false)
const ordering = ref(false)
const openingOrder = ref(false)
const orderForm = reactive({
  code: '', name: '', qty: 1, unit: '台', customer: '', cust_type: '经销商', contract: '有',
  spare_project_id: null as number | null, spare_qty: 0,
  amount: 0, tax_rate: '13%', prepay: 0, prepay_note: '', before_ship: 0, before_ship_note: '',
  ship_receivable: 0,
  balance: 0, balance_date: '', depts: ['design', 'electric', 'produce'], req_text: '',
  receiver: { name: '', company: '', phone: '', addr: '' },
})
// 🆕 年度选项：选年份后按该年生成下一个编号（如 2027 → 2027-001），可跨年提前建档
const orderYear = ref(String(new Date().getFullYear()))
const yearOptions = computed(() => {
  const y = new Date().getFullYear()
  return [String(y), String(y + 1), String(y + 2)]
})
async function onYearChange() {
  try { orderForm.code = await salesApi.nextCode(orderYear.value) } catch { /* 留空人工填 */ }
}
// draftEditLid: null=新建下单；有值=修改被退回的草稿(走 draft-resubmit)
const draftEditLid = ref<number | null>(null)
const spareOptions = ref<SalesSpareOption[]>([])
const spareLoading = ref(false)
const spareLoadFailed = ref(false)
const lastSpareLabel = ref('')
let autoEquipmentName = ''
const selectedSpare = computed(() => spareOptions.value.find(s => s.project_id === orderForm.spare_project_id))
let spareRequest = 0
async function loadSpares() {
  const request = ++spareRequest
  spareOptions.value = []
  spareLoadFailed.value = false
  spareLoading.value = true
  try {
    const options = await salesApi.spareOptions(draftEditLid.value)
    if (request === spareRequest) spareOptions.value = options
  } catch {
    if (request === spareRequest) spareLoadFailed.value = true
  } finally {
    if (request === spareRequest) spareLoading.value = false
  }
}
function chooseSpare() {
  const spare = selectedSpare.value
  orderForm.spare_qty = spare ? 1 : 0
  lastSpareLabel.value = spare ? `${spare.code} · ${spare.name}` : ''
  if (spare) {
    orderForm.unit = spare.unit
    if (!orderForm.name.trim() || orderForm.name === autoEquipmentName) {
      orderForm.name = spare.name
      autoEquipmentName = spare.name
    }
  } else {
    orderForm.spare_project_id = null
    autoEquipmentName = ''
  }
}
async function openOrder() {
  openingOrder.value = true
  try {
    // 🆕 编号人工输入, 但自动带出最新建议编号作默认值(可改);年度默认当年
    orderYear.value = String(new Date().getFullYear())
    let suggested = ''
    try { suggested = await salesApi.nextCode(orderYear.value) } catch { /* 拿不到就留空人工填 */ }
    draftEditLid.value = null
    Object.assign(orderForm, {
      code: suggested, name: '', qty: 1, unit: '台', customer: '', cust_type: '经销商', contract: '有',
      spare_project_id: null, spare_qty: 0,
      amount: 0, tax_rate: '13%', prepay: 0, prepay_note: '', before_ship: 0, before_ship_note: '',
      ship_receivable: 0,
      balance: 0, balance_date: '', depts: ['design', 'electric', 'produce'], req_text: '',
      receiver: { name: '', company: '', phone: '', addr: '' },
    })
    lastSpareLabel.value = ''
    autoEquipmentName = ''
    void loadSpares()
    orderFiles.value = []
    orderVisible.value = true
  } finally {
    openingOrder.value = false
  }
}
// 🆕 修改被退回的下单草稿：预填表单(含暂存的派单信息)后重新提交审批
function openDraftEdit(r: SalesLedgerRow) {
  draftEditLid.value = r.id
  const po: any = r.pending_order || {}
  Object.assign(orderForm, {
    code: r.code, name: r.name, qty: r.qty || 1, unit: r.unit || '台',
    spare_project_id: r.spare_project_id ?? null, spare_qty: r.spare_qty ?? 0,
    customer: r.customer || '', cust_type: r.cust_type || '经销商',
    contract: r.contract || '有', amount: r.amount || 0,
    tax_rate: r.tax_rate === '/' ? '0' : (r.tax_rate || '13%'),
    prepay: r.prepay || 0, prepay_note: '', before_ship: r.before_ship || 0, before_ship_note: '',
    ship_receivable: r.ship_receivable || 0, balance: r.balance || 0, balance_date: r.balance_date || '',
    depts: Array.isArray(po.depts) ? [...po.depts] : ['design'],
    req_text: po.req_text || '',
    receiver: { name: po.receiver?.name || '', company: po.receiver?.company || '', phone: po.receiver?.phone || '', addr: po.receiver?.addr || '' },
  })
  lastSpareLabel.value = [r.spare_code, r.spare_name].filter(Boolean).join(' · ')
  autoEquipmentName = ''
  void loadSpares()
  orderFiles.value = []
  orderVisible.value = true
}
// 🆕 下单资料（多选，PDF/Word/Excel）——下单后随附给各派往部门任务单
const orderFileInput = ref<HTMLInputElement | null>(null)
const orderFiles = ref<File[]>([])
function onPickOrderFiles(e: Event) {
  const fs = Array.from((e.target as HTMLInputElement).files || [])
  if (fs.length) orderFiles.value.push(...fs)
  ;(e.target as HTMLInputElement).value = ''  // 允许再次选同名文件/追加
}
function fmtFileSize(n: number): string {
  if (n < 1024) return n + ' B'
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB'
  return (n / 1024 / 1024).toFixed(2) + ' MB'
}

// 🆕 C4/#121：填/改项目编号后，按同数字编号(忽略末尾A/B/C)自动带出上次收货信息（已填则不覆盖）
async function autofillReceiverByCode() {
  const code = orderForm.code.trim()
  if (!code || orderForm.receiver.name || orderForm.receiver.company) return
  try {
    const r = await salesApi.receiverByCode(code)
    if (r.found) {
      orderForm.receiver.name = r.name || ''
      orderForm.receiver.company = r.company || ''
      orderForm.receiver.phone = r.phone || ''
      orderForm.receiver.addr = r.addr || ''
      ElMessage.success('已按同编号自动带出收货信息，可修改')
    }
  } catch { /* 静默 */ }
}

// 🆕 #151：选/填客户后，按同一家客户自动带出上次收货信息（已填则不覆盖）
async function autofillReceiverByCustomer() {
  const cust = (orderForm.customer || '').trim()
  if (!cust || orderForm.receiver.name || orderForm.receiver.company) return
  try {
    const r = await salesApi.receiverByCustomer(cust)
    if (r.found) {
      orderForm.receiver.name = r.name || ''
      orderForm.receiver.company = r.company || ''
      orderForm.receiver.phone = r.phone || ''
      orderForm.receiver.addr = r.addr || ''
      ElMessage.success('已按同客户自动带出收货信息，可修改')
    }
  } catch { /* 静默 */ }
}

async function submitOrder() {
  if (!orderForm.code.trim()) { ElMessage.warning('请填写项目编号'); return }
  if (!orderForm.name.trim()) { ElMessage.warning('请填写设备名称'); return }
  if (orderForm.spare_project_id) {
    if (spareLoading.value || spareLoadFailed.value) { ElMessage.warning('请先刷新备机余量'); return }
    const spare = selectedSpare.value
    if (!spare) { ElMessage.warning('所选备机已不可调用，请重新选择或清除'); return }
    if (!Number.isInteger(orderForm.spare_qty) || orderForm.spare_qty < 1 ||
        orderForm.spare_qty > spare.available_qty || orderForm.spare_qty > orderForm.qty) {
      ElMessage.warning('调用数量须为正整数，且不能超过备机余量和订单数量'); return
    }
  }
  ordering.value = true
  try {
    // 🆕 修改被退回的草稿 → 重新提交审批
    if (draftEditLid.value) {
      const r = await salesApi.draftResubmit(draftEditLid.value, { ...orderForm })
      // 追加的下单资料继续暂存，审批通过后随附各部门任务
      if (orderFiles.value.length && r.ledger_id) {
        try { await salesApi.pendingFiles(r.ledger_id, orderFiles.value.slice()) } catch { /* 静默 */ }
      }
      ElMessage.success(`已重新提交审批（${r.code}），等待销售主管审批`)
      orderVisible.value = false
      draftEditLid.value = null
      await load()
      return
    }
    const r = await salesApi.createOrder({ ...orderForm })
    if (r.order_state === 'pending') {
      if (orderFiles.value.length && r.ledger_id) {
        // 🆕 下单资料暂存，审批通过后自动转挂各部门任务单
        try {
          await salesApi.pendingFiles(r.ledger_id, orderFiles.value.slice())
          ElMessage.success(`下单已提交待审批（${r.code}），资料(${orderFiles.value.length})已暂存，审批通过后自动随附各部门任务`)
        } catch {
          ElMessage.warning(`下单已提交待审批（${r.code}），但资料暂存失败，可在审批通过后到部门任务单补传`)
        }
      } else {
        ElMessage.success(`下单已提交（${r.code}），等待销售主管审批`)
      }
    } else if (!r.order_ids.length) {
      if (orderFiles.value.length) ElMessage.warning(`调货单 ${r.code} 已生效，已生成发货待办。未选派往部门，下单资料未上传。`)
      else ElMessage.success(`调货单 ${r.code} 已生效，已生成发货待办`)
    } else if (orderFiles.value.length) {
      // 🆕 下单资料随附：传到每个生成的部门任务单(order_input)，接单负责人即可见
      const files = orderFiles.value.slice()
      try {
        await Promise.all(r.order_ids.map(oid => ordersApi.inputUpload(oid, files)))
        ElMessage.success(`已下单 ${r.code}，资料(${files.length})已随附给 ${r.order_ids.length} 个部门任务`)
      } catch {
        ElMessage.warning(`已下单 ${r.code}，但部分资料上传失败，可到对应部门任务单补传`)
      }
    } else {
      ElMessage.success(`已下单 ${r.code}，已推送各部门负责人分派`)
    }
    orderVisible.value = false
    await load()
  } catch (err: any) {
    // 另一张单可能抢先占用余量；保留销售已填内容，刷新可选备机供重新提交。
    if (err?.response?.status === 409 && orderForm.spare_project_id) await loadSpares()
  } finally {
    ordering.value = false
  }
}

// ===== 编辑（主管/管理层） =====
const editVisible = ref(false)
const editRow = ref<SalesLedgerRow | null>(null)
const editForm = reactive<any>({})
// 🆕 #3 收件信息（编辑弹窗内合并维护）/ #2 更换技术资料
const editRcv = reactive({ name: '', company: '', phone: '', addr: '' })
const editRcvShipped = ref(false)
const replacingTech = ref(false)
async function openEdit(r: SalesLedgerRow) {
  editRow.value = r
  Object.assign(editForm, {
    name: r.name, customer: r.customer || '', cust_type: r.cust_type || '经销商',
    contract: r.contract, amount: r.amount, tax_rate: r.tax_rate === '/' ? '0' : (r.tax_rate || '13%'),
    prepay: r.prepay, before_ship: r.before_ship, ship_receivable: r.ship_receivable,
    balance: r.balance, balance_date: r.balance_date || '',
    sign_date: r.sign_date || '', deliver_date: r.deliver_date || '',
    sales_uid: r.sales_uid ?? undefined,
  })
  Object.assign(editRcv, { name: '', company: '', phone: '', addr: '' })
  editRcvShipped.value = false
  editVisible.value = true
  // 预填当前收件信息
  try {
    const rc = await salesApi.getReceiver(r.id)
    Object.assign(editRcv, { name: rc.name, company: rc.company || '', phone: rc.phone, addr: rc.addr })
    editRcvShipped.value = rc.shipped
  } catch { /* 静默 */ }
}
async function submitEdit() {
  if (!editRow.value) return
  await salesApi.updateLedger(editRow.value.id, { ...editForm })
  // 同步收件信息（已发货则后端会拒绝，这里跳过避免报错）
  // ⚠️ 原来这里 catch 完就照样弹「已保存」——收件信息没存上却告诉人存上了。
  //    台账本身已经存了，所以不当成整体失败，但必须说清哪部分没成。
  // 具体原因由 api/index.ts 的全局拦截器弹，这里只负责纠正「已保存」这个结论。
  let rcvFailed = false
  if (!editRcvShipped.value) {
    try {
      await salesApi.updateReceiver(editRow.value.id, { ...editRcv })
    } catch { rcvFailed = true }
  }
  if (rcvFailed) ElMessage.warning('台账已保存，但收件信息没保存上')
  else ElMessage.success('已保存')
  editVisible.value = false
  await load()
}
// 🆕 #2 更换技术资料：选文件 → 替换该项目所有部门下发资料
function replaceTechFiles() {
  const row = editRow.value
  if (!row) return
  const input = document.createElement('input')
  input.type = 'file'; input.multiple = true
  input.onchange = async () => {
    const fs = Array.from(input.files || []); if (!fs.length) return
    replacingTech.value = true
    try {
      const r: any = await salesApi.replaceTechFiles(row.id, fs)  // 捕获 row 引用，避免弹窗切换后 editRow 变更
      ElMessage.success(r?.message || '已更换技术资料')
    } catch (e: any) {
      ElMessage.error(e?.response?.data?.detail || '更换失败')
    } finally { replacingTech.value = false }
  }
  input.click()
}

// ===== 🆕 收款批注（预付 / 发货前付，支持插入时间戳） =====
const noteVisible = ref(false)
const noteRow = ref<SalesLedgerRow | null>(null)
const noteField = ref<'prepay' | 'before_ship' | 'balance'>('prepay')
const noteText = ref('')
const noteSaving = ref(false)
const noteInputRef = ref<any>(null)
const noteFieldLabel = computed(() => (noteField.value === 'prepay' ? '预付' : noteField.value === 'before_ship' ? '发货前付' : '尾款到账'))

// 🆕 反馈#453（赵仁辉）：收款批注可插入截图/附件。
//   存通用 attachments 表（biz_type=sales_note，biz_id=台账 id，kind=prepay/before_ship/balance），不加新列。
type NoteAtt = { id: number; name: string; ext?: string | null; kind?: string | null }
const noteAtts = ref<NoteAtt[]>([])
const noteNewFiles = ref<File[]>([])
const noteAttUrls = ref<Record<number, string>>({})
const noteFileRef = ref<HTMLInputElement | null>(null)
const NOTE_IMG_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp'])
function noteIsImg(a: NoteAtt): boolean {
  return NOTE_IMG_EXTS.has((a.ext || a.name.split('.').pop() || '').toLowerCase())
}
function clearNoteAttUrls() {
  Object.values(noteAttUrls.value).forEach(u => URL.revokeObjectURL(u))
  noteAttUrls.value = {}
}
async function loadNoteAtts() {
  clearNoteAttUrls()
  noteAtts.value = []
  const r = noteRow.value
  if (!r) return
  try {
    const { data } = await http.get<NoteAtt[]>('/attachments', {
      params: { biz_type: 'sales_note', biz_id: r.id },
    })
    noteAtts.value = (data || []).filter(a => a.kind === noteField.value)
    for (const a of noteAtts.value) {
      if (!noteIsImg(a)) continue
      try {
        const blob = await http.get(`/attachments/${a.id}/download`, { responseType: 'blob' })
        noteAttUrls.value[a.id] = URL.createObjectURL(blob.data as Blob)
      } catch { /* 缩略图加载失败不影响下载 */ }
    }
  } catch { /* 附件非关键，失败忽略 */ }
}
function openNoteFilePicker() { noteFileRef.value?.click() }
function onNoteFilesPicked(e: Event) {
  const fs = Array.from((e.target as HTMLInputElement).files || [])
  if (fs.length) noteNewFiles.value.push(...fs)
  ;(e.target as HTMLInputElement).value = ''
}
function removeNoteNewFile(i: number) { noteNewFiles.value.splice(i, 1) }
async function removeNoteAtt(a: NoteAtt) {
  try { await ElMessageBox.confirm(`删除附件「${a.name}」？`, '删除附件', { type: 'warning' }) } catch { return }
  await http.delete(`/attachments/${a.id}`)
  await loadNoteAtts()
}
function closeNote() { noteVisible.value = false; clearNoteAttUrls() }
async function uploadNoteFiles() {
  const r = noteRow.value
  if (!r || !noteNewFiles.value.length) return
  for (const f of noteNewFiles.value) {
    const fd = new FormData()
    fd.append('file', f)
    fd.append('biz_type', 'sales_note')
    fd.append('biz_id', String(r.id))
    fd.append('kind', noteField.value)
    if (r.project_id) fd.append('project_id', String(r.project_id))
    await http.post('/attachments', fd)
  }
  noteNewFiles.value = []
}

function openNote(r: SalesLedgerRow, field: 'prepay' | 'before_ship' | 'balance') {
  noteRow.value = r
  noteField.value = field
  noteText.value = (field === 'prepay' ? r.prepay_note : field === 'before_ship' ? r.before_ship_note : r.balance_note) || ''
  noteNewFiles.value = []
  noteVisible.value = true
  void loadNoteAtts()
}
function nowStamp(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
function insertNow() {
  const stamp = `【${nowStamp()}】`
  const ta: HTMLTextAreaElement | undefined = noteInputRef.value?.textarea
  if (ta && typeof ta.selectionStart === 'number') {
    const s = ta.selectionStart, e = ta.selectionEnd
    noteText.value = noteText.value.slice(0, s) + stamp + noteText.value.slice(e)
    nextTick(() => {
      ta.focus()
      const pos = s + stamp.length
      ta.setSelectionRange(pos, pos)
    })
  } else {
    // 退化：追加到末尾（带换行分隔）
    noteText.value = (noteText.value ? noteText.value.replace(/\s*$/, '') + '\n' : '') + stamp
  }
}
async function saveNote() {
  if (!noteRow.value) return
  noteSaving.value = true
  try {
    await uploadNoteFiles()
    await salesApi.paymentNote(noteRow.value.id, noteField.value, noteText.value)
    // 本地同步，避免整表重载
    const v = noteText.value.trim() || null
    if (noteField.value === 'prepay') {
      noteRow.value.prepay_note = v
    } else if (noteField.value === 'balance') {
      noteRow.value.balance_note = v   // 🆕 反馈#233：有到账批注→尾款日期显示"/"
      // 🆕 #332 与后端一致：插到款时间=尾款已收→尾款清零（合同额存 balance_contract）；删批注→还原
      if (v) {
        if (noteRow.value.balance) noteRow.value.balance_contract = noteRow.value.balance
        noteRow.value.balance = 0
      } else if (noteRow.value.balance_contract != null) {
        noteRow.value.balance = noteRow.value.balance_contract
        noteRow.value.balance_contract = null
      }
    } else {
      noteRow.value.before_ship_note = v
      // 与后端一致：发货前付有批注=货款收讫→发货款应收清零；删批注=未收→应收恢复为发货前付金额
      noteRow.value.ship_receivable = v ? 0 : (noteRow.value.before_ship || 0)
    }
    ElMessage.success('批注已保存')
    closeNote()
  } finally {
    noteSaving.value = false
  }
}

// ===== 🆕 全流程工作流（销售可查自己项目的全览，后端放行） =====
const wfVisible = ref(false)
const wfLoading = ref(false)
const wfData = ref<Workflow | null>(null)
const wfCode = ref('')
async function openWorkflow(r: SalesLedgerRow) {
  wfCode.value = r.code
  wfData.value = null
  wfVisible.value = true
  wfLoading.value = true
  try {
    wfData.value = await collabApi.workflow(r.project_id)
  } finally {
    wfLoading.value = false
  }
}

// ===== 上传合同 =====
const contractVisible = ref(false)
const contractRow = ref<SalesLedgerRow | null>(null)
const contractForm = reactive({ sign_date: '', deliver_date: '', file: null as File | null })
function openContract(r: SalesLedgerRow) {
  contractRow.value = r
  contractForm.sign_date = r.sign_date || ''
  contractForm.deliver_date = r.deliver_date || ''
  contractForm.file = null
  contractVisible.value = true
}
function pickContractFile(e: Event) {
  const f = (e.target as HTMLInputElement).files?.[0]
  if (f) contractForm.file = f
}
async function submitContract() {
  const r = contractRow.value
  if (!r) return
  if (!contractForm.sign_date || !contractForm.deliver_date) { ElMessage.warning('请填写合同签订日期与交货日期'); return }
  // 🆕 反馈#454：合同文件改为可后补，不再强制选择
  await salesApi.uploadContract(r.id, contractForm.file, contractForm.sign_date, contractForm.deliver_date)
  ElMessage.success(contractForm.file ? '合同已上传，下单/交货日期已回写台账' : '日期已保存，合同文件可稍后补传')
  contractVisible.value = false
  await load()
}

// ===== 开票申请 =====
const invoiceApplyVisible = ref(false)
const invoiceApplyRow = ref<SalesLedgerRow | null>(null)
const invoiceApplyFile = ref<File | null>(null)
const invoiceApplying = ref(false)

function applyInvoice(r: SalesLedgerRow) {
  invoiceApplyRow.value = r
  invoiceApplyFile.value = null
  invoiceApplyVisible.value = true
}

async function submitInvoiceApply() {
  if (!invoiceApplyFile.value) { ElMessage.warning('请先上传开票申请表'); return }
  invoiceApplying.value = true
  try {
    // 🆕 #333 直接用后端返回的 message：主管提交是「已同步至财务部待开票」、销售员才是
    //   「等待销售主管审批」，写死一句会对主管报错误的流向
    const r = await salesApi.invoiceApply(invoiceApplyRow.value!.id, invoiceApplyFile.value)
    ElMessage.success(r?.message || '开票申请已提交')
    invoiceApplyVisible.value = false
    await load()
  } catch {
    // 🆕 #333 不再重复弹：http 拦截器（api/index.ts）已经把后端 detail 弹过一次了，
    //   这里再 ElMessage.error 会出现两条一模一样的红条（截图里就是这个现象）
  } finally {
    invoiceApplying.value = false
  }
}

// ===== 🆕 合并开票申请（同客户多项目，一份申请 + 一张合并发票） =====
const mergeVisible = ref(false)
const mergeSelected = ref<SalesLedgerRow[]>([])
const mergeFile = ref<File | null>(null)
const mergeSubmitting = ref(false)
const mergeTableRef = ref()
// 可合并的项目：未进入开票流且非「不开票」
const mergeEligible = computed(() => rows.value.filter((r) => !r.invoice_state && !isNoInvoice(r.tax_rate)))
const mergeAmount = computed(() => mergeSelected.value.reduce((s, r) => s + (r.amount || 0), 0))
// 同客户约束：选中首个后，其它客户的行不可勾选（实现「002A/002B 同客户」口径）
function mergeSelectable(row: SalesLedgerRow) {
  if (!mergeSelected.value.length) return true
  return (row.customer || '') === (mergeSelected.value[0].customer || '')
}
// selectable 在选中变化时不一定即时重算，这里在 selection-change 兜底剔除跨客户勾选
let mergeSelGuard = false
function onMergeSel(sel: SalesLedgerRow[]) {
  if (mergeSelGuard) return
  if (sel.length <= 1) { mergeSelected.value = [...sel]; return }
  const cust = sel[0].customer || ''
  const bad = sel.filter((r) => (r.customer || '') !== cust)
  if (bad.length) {
    mergeSelGuard = true
    bad.forEach((r) => mergeTableRef.value?.toggleRowSelection(r, false))
    nextTick(() => { mergeSelGuard = false })
    ElMessage.warning('合并开票只能勾选同一客户的项目')
    mergeSelected.value = sel.filter((r) => (r.customer || '') === cust)
    return
  }
  mergeSelected.value = [...sel]
}
function openMerge() {
  mergeSelected.value = []
  mergeFile.value = null
  mergeVisible.value = true
  nextTick(() => mergeTableRef.value?.clearSelection?.())
}
function pickMergeFile() {
  const input = document.createElement('input')
  input.type = 'file'
  input.accept = '.pdf,.xls,.xlsx,.doc,.docx'
  input.onchange = () => { mergeFile.value = input.files?.[0] || null }
  input.click()
}
async function submitMerge() {
  if (mergeSelected.value.length < 2) { ElMessage.warning('请至少勾选 2 个同客户项目'); return }
  if (!mergeFile.value) { ElMessage.warning('请上传合并开票申请表'); return }
  mergeSubmitting.value = true
  try {
    await salesApi.invoiceApplyMerge(mergeSelected.value.map((r) => r.id), mergeFile.value)
    ElMessage.success(`合并开票申请已提交（${mergeSelected.value.length} 个项目），等待销售主管审批`)
    mergeVisible.value = false
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '提交失败')
  } finally {
    mergeSubmitting.value = false
  }
}

// ===== 开票审批（主管）：单项目 + 🆕 合并批次混合展示 =====
const approvalVisible = ref(false)
const approvals = ref<SalesLedgerRow[]>([])
// 把审批列表按 invoice_batch_id 归组：合并批次显示为一组（一次通过/驳回），单项目各自一组
const approvalGroups = computed(() => {
  const singles: any[] = []
  const batches = new Map<number, SalesLedgerRow[]>()
  for (const r of approvals.value) {
    if (r.invoice_batch_id) {
      if (!batches.has(r.invoice_batch_id)) batches.set(r.invoice_batch_id, [])
      batches.get(r.invoice_batch_id)!.push(r)
    } else singles.push(r)
  }
  const groups = singles.map((r) => ({
    key: `s${r.id}`, isBatch: false, batchId: null as number | null, count: 1,
    codes: r.code, customer: r.customer, sales_name: r.sales_name, amount: r.amount || 0,
    apply_file_id: r.invoice_apply_file_id, apply_file_name: r.invoice_apply_file_name,
    ledgerId: r.id,
  }))
  for (const [bid, rs] of batches) {
    groups.push({
      key: `b${bid}`, isBatch: true, batchId: bid, count: rs.length,
      codes: rs.map((x) => x.code).join('、'), customer: rs[0].customer, sales_name: rs[0].sales_name,
      amount: rs.reduce((s, x) => s + (x.amount || 0), 0),
      apply_file_id: rs[0].invoice_apply_file_id, apply_file_name: rs[0].invoice_apply_file_name,
      ledgerId: rs[0].id,
    })
  }
  return groups
})
async function openApprovals() {
  approvals.value = (await salesApi.invoiceApprovals()).rows
  approvalVisible.value = true
}
async function approveGroup(g: any, ok: boolean) {
  if (!ok) {
    // 驳回会删除已上传的开票申请表（不可逆），加二次确认
    try {
      await ElMessageBox.confirm(
        g.isBatch
          ? `驳回后将删除该合并开票申请表（${g.count} 个项目一并退回），销售需重新申请。确认驳回？`
          : '驳回后将删除该开票申请表，销售需重新申请。确认驳回？',
        '开票驳回', { type: 'warning' })
    } catch { return }
  }
  if (g.isBatch) {
    if (ok) await salesApi.invoiceBatchApprove(g.batchId)
    else await salesApi.invoiceBatchReject(g.batchId)
  } else {
    if (ok) await salesApi.invoiceApprove(g.ledgerId)
    else await salesApi.invoiceReject(g.ledgerId)
  }
  ElMessage.success(ok ? '已通过，已推送财务部开票' : '已驳回')
  approvals.value = (await salesApi.invoiceApprovals()).rows
  await load()
}

// ===== 管理员直接标记已开票（历史存量补录） =====
async function adminMarkInvoiced(r: SalesLedgerRow) {
  try {
    await ElMessageBox.confirm(
      `确认将「${r.code} ${r.name}」标记为已开票？此操作跳过正常开票流程，适用于历史存量数据补录。`,
      '管理员标记已开票', { type: 'warning', confirmButtonText: '确认标记' })
  } catch { return }
  try {
    const res = await salesApi.adminMarkInvoiced(r.id)
    ElMessage.success(res.message || '已标记为已开票')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  }
}

// ===== 🆕 订单作废（销售员申请 → 负责人审批；负责人点即一键直接作废） =====
async function applyVoid(r: SalesLedgerRow) {
  let reason = ''
  try {
    const { value } = await ElMessageBox.prompt(
      allView.value
        ? `确认作废订单「${r.code} ${r.name}」？通过后将同步移除项目目录、详单及各部门流程（软删可追溯）。请填写作废原因：`
        : `申请作废订单「${r.code} ${r.name}」，提交后需销售负责人审批。请填写作废原因：`,
      '订单作废',
      { inputPlaceholder: '作废原因（必填）', inputPattern: /\S+/, inputErrorMessage: '请填写作废原因',
        confirmButtonText: allView.value ? '确认作废' : '提交申请', type: 'warning' },
    )
    reason = value
  } catch { return }
  try {
    const res = await salesApi.voidApply(r.id, reason.trim())
    ElMessage.success(res.message || '已提交')
    await load()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '操作失败')
  }
}

// ===== 🆕 作废审批（负责人） =====
const voidApprovalVisible = ref(false)
const voidApprovals = ref<SalesLedgerRow[]>([])
async function openVoidApprovals() {
  voidApprovals.value = (await salesApi.voidApprovals()).rows
  voidApprovalVisible.value = true
}
async function approveVoid(r: SalesLedgerRow, ok: boolean) {
  if (!ok) {
    try {
      await ElMessageBox.confirm('驳回后订单恢复有效，销售可重新申请。确认驳回？', '作废驳回', { type: 'warning' })
    } catch { return }
    await salesApi.voidReject(r.id)
  } else {
    try {
      await ElMessageBox.confirm(
        `通过后将作废订单「${r.code}」并同步移除项目目录、详单及各部门流程（软删可追溯）。确认通过？`,
        '确认作废', { type: 'warning' })
    } catch { return }
    await salesApi.voidApprove(r.id)
  }
  ElMessage.success(ok ? '已通过，订单已作废' : '已驳回')
  voidApprovals.value = (await salesApi.voidApprovals()).rows
  await load()
}

// ===== 🆕 下单审批（销售主管）+ 放弃草稿 =====
const orderApprovalVisible = ref(false)
const orderApprovalRows = ref<SalesLedgerRow[]>([])
async function openOrderApprovals() {
  orderApprovalRows.value = (await salesApi.orderApprovals()).rows
  orderApprovalVisible.value = true
}
async function approveOrder(r: SalesLedgerRow, ok: boolean) {
  if (ok) {
    try {
      await ElMessageBox.confirm(`通过后将正式创建并推送「${r.code}」各部门任务与发货待办。确认通过？`,
        '确认下单', { type: 'warning' })
    } catch { return }
    await salesApi.orderApprove(r.id)
  } else {
    let reason = ''
    try {
      const { value } = await ElMessageBox.prompt('请填写驳回原因（可留空），将通知销售修改后重新提交：',
        '驳回下单', { inputType: 'textarea', confirmButtonText: '驳回', inputValue: '' })
      reason = value || ''
    } catch { return }
    await salesApi.orderReject(r.id, reason.trim())
  }
  ElMessage.success(ok ? '已通过，各部门任务已派发' : '已驳回，已通知销售修改后重新提交')
  orderApprovalRows.value = (await salesApi.orderApprovals()).rows
  await load()
}
async function discardOrder(r: SalesLedgerRow) {
  try {
    await ElMessageBox.confirm(`放弃下单「${r.code} ${r.name}」？该下单尚未生效，放弃后将删除。`,
      '放弃下单', { type: 'warning' })
  } catch { return }
  await salesApi.orderDiscard(r.id)
  ElMessage.success('已放弃该下单')
  await load()
}

// 🆕 M14 销售报表
const reportVisible = ref(false)
const report = ref<SalesReport | null>(null)
async function openReport() {
  report.value = await reportsApi.sales()
  reportVisible.value = true
}
</script>

<template>
  <div>
    <div class="page-header">
      <div>
        <h1>销售部</h1>
        <div class="desc">销售项目统计台账 · {{ allView ? '全部' : '我的' }} · 一项目一行；编号自动生成；开票申请→主管审批→财务开票回传</div>
      </div>
      <div class="spacer"></div>
      <el-button v-if="allView" type="primary" plain @click="openReport">销售报表</el-button>
      <el-button v-if="allView" :icon="Download" :loading="exporting" @click="exportLedger">导出Excel</el-button>
      <el-button v-if="allView" :icon="Stamp" @click="openApprovals">开票审批</el-button>
      <el-button v-if="allView" :icon="Select" @click="openOrderApprovals">下单审批</el-button>
      <el-button v-if="allView" :icon="CircleClose" @click="openVoidApprovals">作废审批</el-button>
      <el-button :icon="DocumentCopy" @click="openMerge">合并开票</el-button>
      <el-button type="primary" :icon="Plus" :loading="openingOrder" @click="openOrder">销售下单</el-button>
      <PageRefresh :load="() => { load(); loadSalesStaff(); loadCustomers(); loadEquipmentNames() }" />
    </div>

    <el-card shadow="never" style="margin-bottom: 12px">
      <div class="filter-bar">
        <el-select v-model="listYear" size="default" style="width: 100px" @change="reload">
          <el-option v-for="y in listYearOptions" :key="y" :label="y + '年'" :value="y" />
        </el-select>
        <el-input v-model="filters.kw" placeholder="搜索 编号/设备/客户" clearable style="width: 220px" @change="reload" />
        <el-select v-if="allView" v-model="filters.sales_uid" placeholder="销售员(全部)" clearable style="width: 150px" @change="reload">
          <el-option v-for="s in salesOptions" :key="s.id" :label="s.name" :value="s.id" />
        </el-select>
        <el-select v-model="filters.cust_type" placeholder="客户分类(全部)" clearable style="width: 150px" @change="reload">
          <el-option label="经销商" value="经销商" />
          <el-option label="终端客户" value="终端客户" />
        </el-select>
        <el-select v-model="filters.contract" placeholder="合同(全部)" clearable style="width: 120px" @change="reload">
          <el-option label="有" value="有" />
          <el-option label="无" value="无" />
        </el-select>
        <el-date-picker v-model="filters.balance_month" type="month" value-format="YYYY-MM"
                        placeholder="尾款月份" clearable style="width: 150px" @change="reload" />
        <span class="muted">共 {{ total }} 个项目</span>
        <span class="spacer" style="flex:1"></span>
        <!-- 🆕 反馈#446：合计条默认收起，点这里才显示 -->
        <el-button v-if="totals" :type="totalsVisible ? 'primary' : ''" @click="totalsVisible = !totalsVisible">
          {{ totalsVisible ? '收起合计' : '显示合计' }}
        </el-button>
        <el-tooltip :content="fitScreen ? '关闭适屏模式，恢复正常宽度' : '适屏模式：缩小列宽与字号，所有列在一屏内显示'" placement="top">
          <el-button :type="fitScreen ? 'primary' : ''" @click="toggleFitScreen">适屏</el-button>
        </el-tooltip>
        <el-tooltip :content="opCompact ? '展开操作列' : '收起操作列'" placement="top">
          <el-button :icon="Operation" @click="toggleOpCompact">{{ opCompact ? '展开' : '收起操作列' }}</el-button>
        </el-tooltip>
      </div>
    </el-card>

    <el-card shadow="never" :class="{ 'fit-screen-card': fitScreen }">
      <el-table show-overflow-tooltip :data="rows" stripe v-loading="loading" :show-summary="false"
                max-height="calc(100vh - 290px)" :scrollbar-always-on="true">
        <el-table-column type="index" label="#" :width="cw(48, 36)" fixed />
        <el-table-column label="项目编号" :width="cw(120, 92)" fixed>
          <template #default="{ row }">
            <b class="code">{{ row.code }}</b>
            <el-icon v-if="allView && row.order_state !== 'pending' && row.order_state !== 'draft'"
                     class="edit-code-btn" title="修改项目编号（下错可更正）" @click="openEditCode(row)"><EditPen /></el-icon>
          </template>
        </el-table-column>
        <el-table-column prop="name" label="设备名称" :min-width="cw(150, 100)" show-overflow-tooltip>
          <template #default="{ row }">
            <span>{{ row.name }}</span>
            <el-tooltip v-if="row.revision_open" :content="'技术资料待修订：' + (row.revision_reason || '')" placement="top">
              <el-tag size="small" type="danger" effect="dark" round style="margin-left:6px; cursor:pointer"
                      @click.stop="openEdit(row)">待修订</el-tag>
            </el-tooltip>
            <div v-if="row.spare_project_id" class="spare-source">备机 {{ row.spare_code }} · {{ row.spare_qty }} {{ row.spare_unit }}</div>
          </template>
        </el-table-column>
        <el-table-column prop="customer" label="客户单位" :min-width="cw(130, 90)" show-overflow-tooltip>
          <template #default="{ row }">{{ row.customer || '—' }}</template>
        </el-table-column>
        <el-table-column label="客户分类" :width="cw(92, 68)">
          <template #default="{ row }">
            <el-tag v-if="row.cust_type" size="small" :type="row.cust_type === '经销商' ? 'primary' : 'success'" effect="plain">{{ row.cust_type }}</el-tag>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="订单类别" :width="cw(150, 80)">
          <template #default="{ row }">
            <el-tag size="small"
                    :type="row.order_type === '调货订单' ? 'warning' : 'info'"
                    effect="plain">
              {{ fitScreen ? (row.order_type === '调货订单' ? '调货' : '工厂') : (row.order_type || '工厂制作订单') }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="销售" :width="cw(80, 56)">
          <template #default="{ row }">{{ row.sales_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="下单日期" :width="cw(108, 82)">
          <template #default="{ row }">{{ fmtDate(row.sign_date) }}</template>
        </el-table-column>
        <el-table-column label="交货日期" :width="cw(108, 82)">
          <template #default="{ row }">{{ fmtDate(row.deliver_date) }}</template>
        </el-table-column>
        <el-table-column label="合同" :width="cw(86, 60)">
          <template #default="{ row }">
            <span v-if="row.contract_file_id" class="ct-cell">
              <StatusPill text="已签" variant="success" />
              <el-tooltip content="下载合同" placement="top">
                <el-icon class="ct-dl" @click="downloadAttachment({ id: row.contract_file_id!, name: row.contract_file_name || '合同' })">
                  <Download />
                </el-icon>
              </el-tooltip>
            </span>
            <StatusPill v-else-if="row.contract === '有'" text="有" variant="success" />
            <StatusPill v-else text="无" variant="muted" />
          </template>
        </el-table-column>
        <el-table-column label="金额" :width="cw(100, 80)" align="right">
          <template #default="{ row }">{{ fmtPay(row.amount) }}</template>
        </el-table-column>
        <el-table-column prop="tax_rate" label="税票" :width="cw(70, 48)">
          <template #default="{ row }">{{ row.tax_rate || '—' }}</template>
        </el-table-column>
        <el-table-column label="发票情况" :width="cw(124, 92)" align="center">
          <template #default="{ row }">
            <div class="inv-cell">
              <template v-if="row.invoice_state === 'invoiced'">
                <StatusPill text="已开票" variant="success" />
                <el-button v-if="row.invoice_file_id && !fitScreen" size="small" link type="primary" class="inv-dl"
                           @click="downloadAttachment({ id: row.invoice_file_id!, name: row.invoice_file_name || '发票' })">
                  <el-icon><Download /></el-icon><span>下载发票</span>
                </el-button>
              </template>
              <StatusPill v-else-if="row.invoice_state === 'applying'" :text="fitScreen ? '待审批' : '待主管审批'" variant="warn" />
              <StatusPill v-else-if="row.invoice_state === 'pending_invoice'" :text="fitScreen ? '待开票' : '待财务开票'" variant="primary" />
              <StatusPill v-else-if="row.amount" text="未开票" variant="muted" />
              <span v-else class="muted">—</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="预付" :width="cw(106, 82)" align="right">
          <template #default="{ row }">
            <div class="pay-cell">
              <span>{{ fmtPay(row.prepay) }}</span>
              <el-tooltip placement="top" :show-after="150">
                <template #content>
                  <div class="note-pop">{{ row.prepay_note || '点击添加收款批注（可插入时间）' }}</div>
                </template>
                <el-icon class="note-ico" :class="{ 'has-note': row.prepay_note }" @click="openNote(row, 'prepay')">
                  <ChatLineSquare />
                </el-icon>
              </el-tooltip>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="发货前付" :width="cw(106, 82)" align="right">
          <template #default="{ row }">
            <div class="pay-cell">
              <span>{{ fmtPay(row.before_ship) }}</span>
              <el-tooltip placement="top" :show-after="150">
                <template #content>
                  <div class="note-pop">{{ row.before_ship_note || '点击添加收款批注（可插入时间）' }}</div>
                </template>
                <el-icon class="note-ico" :class="{ 'has-note': row.before_ship_note }" @click="openNote(row, 'before_ship')">
                  <ChatLineSquare />
                </el-icon>
              </el-tooltip>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="发货款应收" :width="cw(100, 78)" align="right">
          <template #default="{ row }">{{ fmtPay(row.ship_receivable) }}</template>
        </el-table-column>
        <el-table-column label="尾款" :width="cw(106, 82)" align="right">
          <template #default="{ row }">
            <div class="pay-cell">
              <!-- 🆕 #332 到账后尾款清零；合同尾款额留在 balance_contract，鼠标悬停可查，不至于查无对证 -->
              <el-tooltip v-if="row.balance_contract" placement="top" :show-after="150"
                          :content="`已到账，合同尾款 ${fmtPay(row.balance_contract)}（删除尾款批注可还原）`">
                <span class="muted">{{ fmtPay(row.balance) }}</span>
              </el-tooltip>
              <span v-else>{{ fmtPay(row.balance) }}</span>
              <!-- 🆕 反馈#233：尾款到账批注(可插入时间);有批注→尾款日期显示"/" -->
              <el-tooltip placement="top" :show-after="150">
                <template #content>
                  <div class="note-pop">{{ row.balance_note || '点击添加尾款到账批注（可插入时间）' }}</div>
                </template>
                <el-icon class="note-ico" :class="{ 'has-note': row.balance_note }" @click="openNote(row, 'balance')">
                  <ChatLineSquare />
                </el-icon>
              </el-tooltip>
            </div>
          </template>
        </el-table-column>
        <el-table-column :label="fitScreen ? '发货日期' : '发货日期 📦'" :width="cw(105, 80)">
          <template #default="{ row }">
            <el-tooltip content="物流发货部确认发货时自动回传，销售不可填" placement="top">
              <span>{{ fmtDate(row.ship_date) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="尾款日期" :width="cw(118, 80)">
          <!-- 🆕 反馈#233：尾款已到账(有到账批注)则尾款日期显示"/" -->
          <template #default="{ row }">
            <span v-if="row.balance_note" class="muted" title="尾款已到账（见尾款批注）">/</span>
            <span v-else>{{ fmtDate(row.balance_date) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" :width="(fitScreen || opCompact) ? 52 : 150" fixed="right" align="center" :show-overflow-tooltip="false">
          <template #default="{ row }">
            <!-- 收起：只显示 ⋯ -->
            <el-dropdown v-if="opCompact || fitScreen" trigger="click" placement="bottom-end">
              <el-button size="small" text :icon="MoreFilled" class="op-more" />
              <template #dropdown>
                <el-dropdown-menu>
                  <template v-if="row.order_state === 'pending'">
                    <el-dropdown-item disabled>待审批</el-dropdown-item>
                    <el-dropdown-item divided @click="discardOrder(row)">放弃下单</el-dropdown-item>
                  </template>
                  <template v-else-if="row.order_state === 'draft'">
                    <el-dropdown-item @click="openDraftEdit(row)">修改重提</el-dropdown-item>
                    <el-dropdown-item divided @click="discardOrder(row)">放弃下单</el-dropdown-item>
                  </template>
                  <template v-else>
                    <el-dropdown-item v-if="canEdit(row)" @click="openEdit(row)">编辑</el-dropdown-item>
                    <el-dropdown-item @click="openWorkflow(row)">流程</el-dropdown-item>
                    <el-dropdown-item @click="openContract(row)">{{ row.contract_file_id ? '换合同' : '上传合同' }}</el-dropdown-item>
                    <el-dropdown-item v-if="!row.invoice_state && !isNoInvoice(row.tax_rate)" @click="applyInvoice(row)">开票申请</el-dropdown-item>
                    <el-dropdown-item v-if="allView && row.invoice_state !== 'invoiced' && !isNoInvoice(row.tax_rate)" @click="adminMarkInvoiced(row)">标记已开票</el-dropdown-item>
                    <el-dropdown-item v-if="row.void_state === 'applying'" disabled divided>作废待审批</el-dropdown-item>
                    <el-dropdown-item v-else divided style="color: var(--el-color-danger)" @click="applyVoid(row)">{{ allView ? '作废订单' : '申请作废' }}</el-dropdown-item>
                  </template>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
            <!-- 展开：编辑+流程固定，其余收进 ⋯ -->
            <div v-else class="op-cell">
              <template v-if="row.order_state === 'pending'">
                <el-tag size="small" type="info" effect="plain">待审批</el-tag>
                <el-button size="small" link class="op-del" @click="discardOrder(row)">放弃</el-button>
              </template>
              <template v-else-if="row.order_state === 'draft'">
                <el-tag size="small" type="warning" effect="plain">已退回</el-tag>
                <el-button size="small" link class="op-main" @click="openDraftEdit(row)">修改重提</el-button>
                <el-button size="small" link class="op-del" @click="discardOrder(row)">放弃</el-button>
              </template>
              <template v-else>
                <el-button v-if="canEdit(row)" size="small" link type="primary" @click="openEdit(row)">编辑</el-button>
                <el-button size="small" link @click="openWorkflow(row)">流程</el-button>
                <el-dropdown trigger="click" placement="bottom-end">
                  <el-button size="small" text :icon="MoreFilled" class="op-more" />
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item @click="openContract(row)">{{ row.contract_file_id ? '换合同' : '上传合同' }}</el-dropdown-item>
                      <el-dropdown-item v-if="!row.invoice_state && !isNoInvoice(row.tax_rate)" @click="applyInvoice(row)">开票申请</el-dropdown-item>
                      <el-dropdown-item v-if="allView && row.invoice_state !== 'invoiced' && !isNoInvoice(row.tax_rate)" @click="adminMarkInvoiced(row)">标记已开票</el-dropdown-item>
                      <el-dropdown-item v-if="row.void_state === 'applying'" disabled divided>作废待审批</el-dropdown-item>
                      <el-dropdown-item v-else divided style="color: var(--el-color-danger)" @click="applyVoid(row)">{{ allView ? '作废订单' : '申请作废' }}</el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </template>
            </div>
          </template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!loading && !rows.length"
                 :text="filters.kw || filters.cust_type || filters.contract || filters.sales_uid ? '没有符合筛选条件的项目' : (allView ? '暂无销售项目' : '你还没有销售项目，点右上「销售下单」开始')" />

      <!-- 合计行（仅主管/管理层；🆕 反馈#446 默认收起，点「显示合计」才出现） -->
      <div v-if="totals && totalsVisible" class="totals-bar">
        <span>合计（{{ totals.count }} 个项目）</span>
        <span>金额 <b>{{ fmtMoney(totals.amount) }}</b></span>
        <span>未开票 <b class="warn">{{ fmtMoney(totals.uninvoiced) }}</b></span>
        <span>预付 <b>{{ fmtMoney(totals.prepay) }}</b></span>
        <span>发货前付 <b>{{ fmtMoney(totals.before_ship) }}</b></span>
        <span>发货款应收 <b>{{ fmtMoney(totals.ship_receivable) }}</b></span>
        <span>尾款 <b>{{ fmtMoney(totals.balance) }}</b></span>
      </div>

      <!-- 🆕 分页（后端分页）+ 每页条数选择（最大 200） -->
      <div v-if="total > 20" class="pager" :style="{ paddingBottom: totalsVisible ? '66px' : '12px' }">
        <el-pagination background layout="prev, pager, next, sizes, jumper, ->, total"
                       :total="total" :page-size="pageSize" :page-sizes="[20, 50, 100, 200]"
                       :current-page="page" @current-change="onPage" @size-change="onSize" />
      </div>
    </el-card>

    <!-- ===== 销售下单 / 修改重提 ===== -->
    <el-dialog v-model="orderVisible" :title="draftEditLid ? '修改重提下单' : '销售下单'" width="640px" :close-on-click-modal="false" class="v3-scroll-dialog">
      <el-alert :type="draftEditLid ? 'warning' : 'info'" :closable="false" style="margin-bottom: 14px"
                :title="draftEditLid ? '修改被退回的下单，提交后重新进入销售主管审批' : '下单日期/交货日期在「上传合同」时填写；发货日期由物流部确认发货时自动回传'" />
      <el-form label-position="top">
        <div class="fsec">📋 项目信息</div>
        <div class="frow">
          <el-form-item label="年度" style="flex: 0 0 110px">
            <el-select v-model="orderYear" @change="onYearChange" :disabled="!!draftEditLid">
              <el-option v-for="y in yearOptions" :key="y" :label="y + '年'" :value="y" />
            </el-select>
          </el-form-item>
          <el-form-item label="项目编号（可改）" required style="flex: 1">
            <el-input v-model="orderForm.code" placeholder="如 2026-057 / 2026-050C" maxlength="64" clearable :disabled="!!draftEditLid" @change="autofillReceiverByCode" />
          </el-form-item>
          <el-form-item label="设备名称" required style="flex: 1">
            <el-autocomplete v-model="orderForm.name" :fetch-suggestions="queryEquipmentNames"
                             placeholder="如 300L真空乳化机，输入联想历史设备名" clearable style="width:100%" />
          </el-form-item>
          <el-form-item label="数量" style="flex: 0 0 150px">
            <el-input-number v-model="orderForm.qty" :min="1" :controls="false" style="width: 80px" />
            <el-select v-model="orderForm.unit" :disabled="!!orderForm.spare_project_id" style="width: 64px; margin-left: 6px">
              <el-option label="台" value="台" /><el-option label="套" value="套" />
            </el-select>
          </el-form-item>
        </div>
        <div class="fsec">备机调用 <span class="muted">（选填）</span></div>
        <div class="frow">
          <el-form-item label="备机编号" style="flex: 2">
            <el-select v-model="orderForm.spare_project_id" filterable clearable style="width: 100%"
                       :loading="spareLoading" :disabled="!orderForm.spare_project_id && !spareOptions.length"
                       :placeholder="spareLoading ? '正在读取备机余量' : spareLoadFailed ? '读取备机失败' : spareOptions.length ? '选择已下单的备机' : '暂无可调用的备机'"
                       @change="chooseSpare">
              <el-option v-if="orderForm.spare_project_id && !selectedSpare" :value="orderForm.spare_project_id"
                         :label="lastSpareLabel || '原选备机'" disabled />
              <el-option v-for="spare in spareOptions" :key="spare.project_id" :value="spare.project_id"
                         :label="`${spare.code} · ${spare.name}（可调 ${spare.available_qty} ${spare.unit}）`" />
            </el-select>
            <el-button v-if="spareLoadFailed" link type="primary" @click="loadSpares">重新读取余量</el-button>
            <span v-else-if="orderForm.spare_project_id && !spareLoading && !selectedSpare" class="spare-warning">该备机已不可调用，请重新选择或清除。</span>
          </el-form-item>
          <el-form-item v-if="selectedSpare" label="调用数量" style="flex: 1">
            <el-input-number v-model="orderForm.spare_qty" :min="1" :max="Math.min(selectedSpare.available_qty, orderForm.qty || 1)"
                             :precision="0" controls-position="right" aria-label="调用数量" style="width: 100%">
              <template #suffix>{{ selectedSpare.unit }}</template>
            </el-input-number>
            <span class="spare-source">当前可用 {{ selectedSpare.available_qty }} {{ selectedSpare.unit }}，提交后剩 {{ selectedSpare.available_qty - (orderForm.spare_qty || 0) }} {{ selectedSpare.unit }}</span>
          </el-form-item>
        </div>
        <div class="fsec">🤝 客户与合同</div>
        <div class="frow">
          <el-form-item label="客户单位" style="flex: 1">
            <el-autocomplete v-model="orderForm.customer" :fetch-suggestions="queryCustomers"
                             placeholder="输入简称联想历史客户全称" clearable style="width:100%"
                             @select="autofillReceiverByCustomer" @blur="autofillReceiverByCustomer" />
          </el-form-item>
          <el-form-item label="客户分类" style="flex: 1">
            <el-select v-model="orderForm.cust_type" style="width: 100%">
              <el-option label="经销商" value="经销商" /><el-option label="终端客户" value="终端客户" />
            </el-select>
          </el-form-item>
        </div>
        <div class="frow">
          <el-form-item label="合同" style="flex: 1">
            <el-select v-model="orderForm.contract" style="width: 100%">
              <el-option label="有" value="有" /><el-option label="无" value="无" />
            </el-select>
          </el-form-item>
          <el-form-item label="金额(元)" style="flex: 1">
            <el-input-number v-model="orderForm.amount" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" />
          </el-form-item>
          <el-form-item label="税票" style="flex: 1">
            <el-select v-model="orderForm.tax_rate" style="width: 100%">
              <el-option label="13%" value="13%" /><el-option label="0（不开票）" value="0" />
            </el-select>
          </el-form-item>
        </div>
        <div class="fsec">💰 收款（选填）</div>
        <div class="frow">
          <el-form-item label="预付" style="flex: 1"><el-input-number v-model="orderForm.prepay" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
          <el-form-item label="发货前付" style="flex: 1"><el-input-number v-model="orderForm.before_ship" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
          <el-form-item label="发货款应收" style="flex: 1"><el-input-number v-model="orderForm.ship_receivable" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
        </div>
        <div class="frow">
          <el-form-item label="尾款" style="flex: 1"><el-input-number v-model="orderForm.balance" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" @change="() => { if (!orderForm.balance) orderForm.balance_date = '' }" /></el-form-item>
          <el-form-item label="尾款日期" style="flex: 1">
            <el-date-picker v-model="orderForm.balance_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" :disabled="!orderForm.balance" placeholder="尾款为0时无需填" />
          </el-form-item>
        </div>
        <div class="fsec">🛠 派单</div>
        <el-form-item label="派往部门（可多选，可不选）">
          <div style="width: 100%">
            <el-checkbox-group v-model="orderForm.depts">
              <el-checkbox value="design">📐 设计部</el-checkbox>
              <el-checkbox value="electric">⚡ 电工部</el-checkbox>
              <el-checkbox value="produce">🏭 生产部</el-checkbox>
            </el-checkbox-group>
            <div v-if="!orderForm.depts.length" class="muted" style="font-size: 12px; margin-top: 4px">
              ⓘ 未选任何部门 = 调货订单：不流转生产，仅创建发货待办同步发货部
            </div>
          </div>
        </el-form-item>
        <el-form-item label="下单要求">
          <el-input v-model="orderForm.req_text" type="textarea" :rows="2" placeholder="技术要求/交底说明" />
        </el-form-item>
        <el-form-item label="下单资料（PDF / Word / Excel，可多选）">
          <div style="width: 100%">
            <div class="up-box" @click="orderFileInput?.click()">
              <el-icon><Paperclip /></el-icon>
              <span class="up-box-t">选择文件上传</span>
              <small class="up-box-s">下单后随附给所选部门任务单，负责人接单即可见</small>
            </div>
            <input ref="orderFileInput" type="file" multiple
                   accept=".pdf,.doc,.docx,.xls,.xlsx,.jpg,.jpeg,.png" hidden @change="onPickOrderFiles" />
            <div v-if="orderFiles.length" class="up-list">
              <div v-for="(f, i) in orderFiles" :key="i" class="up-item">
                <el-icon class="up-item-ico"><Document /></el-icon>
                <span class="up-name" :title="f.name">{{ f.name }}</span>
                <span class="up-size">{{ fmtFileSize(f.size) }}</span>
                <el-icon class="up-rm" @click="orderFiles.splice(i, 1)"><Close /></el-icon>
              </div>
            </div>
          </div>
        </el-form-item>
        <div class="fsec">📍 收货信息 <span class="muted" style="font-size:12px;font-weight:400">（同客户 / 同数字编号可自动带出上次收货信息）</span></div>
        <div class="frow">
          <el-form-item label="收货人" style="flex: 1"><el-input v-model="orderForm.receiver.name" placeholder="联系人" /></el-form-item>
          <el-form-item label="收货单位" style="flex: 1"><el-input v-model="orderForm.receiver.company" placeholder="公司/单位" /></el-form-item>
          <el-form-item label="联系电话" style="flex: 1"><el-input v-model="orderForm.receiver.phone" /></el-form-item>
        </div>
        <el-form-item label="收货地址"><el-input v-model="orderForm.receiver.addr" placeholder="省市区 + 详细地址" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="orderVisible = false">取消</el-button>
        <el-button type="primary" :loading="ordering" @click="submitOrder">下单</el-button>
      </template>
    </el-dialog>

    <!-- ===== 编辑台账 ===== -->
    <el-dialog v-model="editVisible" :title="`编辑台账 · ${editRow?.code || ''}`" width="560px" class="v3-scroll-dialog">
      <el-form label-position="top">
        <div class="frow">
          <el-form-item label="设备名称" style="flex: 1">
            <el-autocomplete v-model="editForm.name" :fetch-suggestions="queryEquipmentNames"
                             placeholder="如 300L真空乳化机，输入联想历史设备名" clearable style="width:100%" />
          </el-form-item>
          <el-form-item label="客户单位" style="flex: 1">
            <el-autocomplete v-model="editForm.customer" :fetch-suggestions="queryCustomers"
                             placeholder="输入简称联想历史客户全称" clearable style="width:100%" />
          </el-form-item>
        </div>
        <div class="frow">
          <el-form-item label="客户分类" style="flex: 1">
            <el-select v-model="editForm.cust_type" style="width: 100%">
              <el-option label="经销商" value="经销商" /><el-option label="终端客户" value="终端客户" />
            </el-select>
          </el-form-item>
          <el-form-item label="合同" style="flex: 1">
            <el-select v-model="editForm.contract" style="width: 100%">
              <el-option label="有" value="有" /><el-option label="无" value="无" />
            </el-select>
          </el-form-item>
          <el-form-item label="金额(元)" style="flex: 1"><el-input-number v-model="editForm.amount" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
          <el-form-item label="税票" style="flex: 1">
            <el-select v-model="editForm.tax_rate" style="width: 100%">
              <el-option label="13%" value="13%" /><el-option label="0（不开票）" value="0" />
            </el-select>
          </el-form-item>
        </div>
        <div class="frow">
          <el-form-item v-if="allView" label="销售员" style="flex: 1">
            <el-select v-model="editForm.sales_uid" filterable clearable placeholder="选择销售员" style="width: 100%">
              <el-option v-for="s in editSalesOptions" :key="s.id" :label="s.name" :value="s.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="下单日期（合同签订）" style="flex: 1">
            <el-date-picker v-model="editForm.sign_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>
          <el-form-item label="交货日期" style="flex: 1">
            <el-date-picker v-model="editForm.deliver_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>
        </div>
        <div class="frow">
          <el-form-item label="预付" style="flex: 1"><el-input-number v-model="editForm.prepay" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
          <el-form-item label="发货前付" style="flex: 1"><el-input-number v-model="editForm.before_ship" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
          <el-form-item label="发货款应收" style="flex: 1"><el-input-number v-model="editForm.ship_receivable" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" /></el-form-item>
        </div>
        <div class="frow">
          <el-form-item label="尾款" style="flex: 1"><el-input-number v-model="editForm.balance" :min="0" :precision="2" :controls="false" :parser="moneyParser" style="width: 100%" @change="() => { if (!editForm.balance) editForm.balance_date = '' }" /></el-form-item>
          <el-form-item label="尾款日期" style="flex: 1">
            <el-date-picker v-model="editForm.balance_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" :disabled="!editForm.balance" placeholder="尾款为0时无需填" />
          </el-form-item>
        </div>

        <!-- 🆕 #3 收件信息（合并维护，保存时同步物流发货部） -->
        <div class="fsec">📍 收件信息（同步物流发货部）</div>
        <div v-if="editRcvShipped" class="muted small" style="margin-bottom:6px">该项目已发货，收件信息不可修改。</div>
        <div class="frow">
          <el-form-item label="收货人" style="flex: 1"><el-input v-model="editRcv.name" :disabled="editRcvShipped" placeholder="联系人" /></el-form-item>
          <el-form-item label="收货单位" style="flex: 1"><el-input v-model="editRcv.company" :disabled="editRcvShipped" placeholder="公司/单位" /></el-form-item>
          <el-form-item label="联系电话" style="flex: 1"><el-input v-model="editRcv.phone" :disabled="editRcvShipped" /></el-form-item>
        </div>
        <el-form-item label="收货地址"><el-input v-model="editRcv.addr" :disabled="editRcvShipped" placeholder="省市区 + 详细地址" /></el-form-item>

        <!-- 🆕 #2 更换技术资料（替换该项目所有部门下发资料） -->
        <div class="fsec">📎 合同技术资料</div>
        <el-alert v-if="editRow?.revision_open" type="warning" :closable="false" style="margin-bottom: 8px"
                  :title="'⚠️ 待修订意见：' + (editRow?.revision_reason || '')"
                  description="更换技术资料后该意见自动标记已处理，并回通知提出人。" />
        <el-form-item>
          <el-button :icon="UploadFilled" :loading="replacingTech" @click="replaceTechFiles">更换技术资料</el-button>
          <span class="muted small" style="margin-left:8px">上传新文件后将替换该项目所有部门任务单的「合同技术资料/下发资料」</span>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" @click="submitEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- ===== 🆕 收款批注（预付 / 发货前付） ===== -->
    <el-dialog v-model="noteVisible" :title="`${noteFieldLabel}收款批注 · ${noteRow?.code || ''}`" width="560px" append-to-body
               @closed="clearNoteAttUrls">
      <el-alert type="info" :closable="false" style="margin-bottom: 12px"
                title="记录该笔款项的收款时间、金额、方式等；点「插入当前时间」可在光标处快速插入时间戳；截图/附件可一起保存" />
      <el-input ref="noteInputRef" v-model="noteText" type="textarea" :rows="6" resize="none"
                placeholder="如：【2026-06-16 14:30】收到预付款 3 万元（微信转账，已对账）" />
      <div style="margin-top: 10px; display:flex; align-items:center; gap:8px; flex-wrap:wrap">
        <el-button size="small" :icon="Clock" @click="insertNow">插入当前时间</el-button>
        <el-button size="small" :icon="Paperclip" @click="openNoteFilePicker">插入截图/附件</el-button>
        <span class="muted" style="font-size: 12px">时间格式：YYYY-MM-DD HH:mm</span>
        <input ref="noteFileRef" type="file" accept="image/*,.pdf" multiple hidden @change="onNoteFilesPicked" />
      </div>
      <!-- 已保存附件：图片显示缩略图，其它显示文件名 -->
      <div v-if="noteAtts.length || noteNewFiles.length" class="note-att-wrap">
        <div v-for="a in noteAtts" :key="a.id" class="note-att">
          <img v-if="noteAttUrls[a.id]" :src="noteAttUrls[a.id]" :alt="a.name" @click="downloadAttachment(a)" />
          <span v-else class="note-att-name" @click="downloadAttachment(a)">{{ a.name }}</span>
          <el-icon class="note-att-del" title="删除附件" @click="removeNoteAtt(a)"><Close /></el-icon>
        </div>
        <div v-for="(f, i) in noteNewFiles" :key="`new-${i}-${f.name}`" class="note-att note-att--new">
          <span class="note-att-name">{{ f.name }}</span>
          <el-icon class="note-att-del" title="移除" @click="removeNoteNewFile(i)"><Close /></el-icon>
        </div>
      </div>
      <template #footer>
        <el-button @click="closeNote">取消</el-button>
        <el-button type="primary" :loading="noteSaving" @click="saveNote">保存</el-button>
      </template>
    </el-dialog>

    <!-- ===== 🆕 全流程工作流 ===== -->
    <el-dialog v-model="wfVisible" :title="`全流程进度 · ${wfCode}`" width="92%" top="5vh" append-to-body>
      <div v-loading="wfLoading" style="min-height: 200px">
        <WorkflowGraph v-if="wfData" :wf="wfData" />
      </div>
    </el-dialog>

    <!-- ===== 上传合同 ===== -->
    <el-dialog v-model="contractVisible" :title="`上传合同 · ${contractRow?.code || ''}`" width="500px">
      <el-alert type="info" :closable="false" style="margin-bottom: 14px"
                title="合同签订日期 = 下单日期；提交后两日期自动回写台账与项目目录。合同文件可先不传，收到后再补。" />
      <el-form label-position="top">
        <div class="frow">
          <el-form-item label="合同签订日期（=下单日期）" required style="flex: 1">
            <el-date-picker v-model="contractForm.sign_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>
          <el-form-item label="交货日期" required style="flex: 1">
            <el-date-picker v-model="contractForm.deliver_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item label="合同文件（可后补）">
          <FilePicker v-model="contractForm.file" accept=".pdf,.doc,.docx,.jpg,.png" placeholder="合同文件可稍后补传（PDF/Word/图片）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="contractVisible = false">取消</el-button>
        <el-button type="primary" @click="submitContract">提交</el-button>
      </template>
    </el-dialog>

    <!-- ===== 开票申请 ===== -->
    <el-dialog v-model="invoiceApplyVisible"
               :title="`🧾 开票申请 · ${invoiceApplyRow?.code || ''}`"
               width="480px" @close="invoiceApplyFile = null">
      <el-alert type="info" :closable="false" style="margin-bottom: 16px"
                :title="allView ? '主管/管理员提交后直接同步至财务部待开票列表，无需额外审批' : '上传后提交给销售主管审批，审批通过后同步至财务部待开票列表'" />
      <el-descriptions :column="2" border size="small" style="margin-bottom: 16px">
        <el-descriptions-item label="项目编号">{{ invoiceApplyRow?.code }}</el-descriptions-item>
        <el-descriptions-item label="设备名称">{{ invoiceApplyRow?.name }}</el-descriptions-item>
        <el-descriptions-item label="客户单位">{{ invoiceApplyRow?.customer }}</el-descriptions-item>
        <el-descriptions-item label="金额">{{ invoiceApplyRow?.amount ? '¥' + Number(invoiceApplyRow.amount).toLocaleString() : '—' }}</el-descriptions-item>
      </el-descriptions>
      <el-form label-position="top">
        <el-form-item label="开票申请表" required>
          <FilePicker v-model="invoiceApplyFile"
                      accept=".pdf,.xls,.xlsx,.doc,.docx"
                      placeholder="选择开票申请表（PDF / Excel / Word）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="invoiceApplyVisible = false">取消</el-button>
        <el-button type="primary" :loading="invoiceApplying" @click="submitInvoiceApply">
          提交申请
        </el-button>
      </template>
    </el-dialog>

    <!-- ===== 销售报表 ===== -->
    <el-dialog v-model="reportVisible" title="销售部报表" width="880px" class="v3-scroll-dialog">
      <div v-if="report">
        <!-- 经营概览：合同总额为核心，已/待开票语义配色 -->
        <div class="sec-title">经营概览</div>
        <div class="kpi-grid">
          <div class="kpi is-primary"><div class="kpi-v">{{ fmtMoney(report.total_amount) }}</div><div class="kpi-l">合同总额 · {{ report.project_count }} 个项目</div></div>
          <div class="kpi is-good"><div class="kpi-v">{{ fmtMoney(report.invoiced_amount) }}</div><div class="kpi-l">已开票额</div></div>
          <div class="kpi is-warn"><div class="kpi-v">{{ fmtMoney(report.uninvoiced_amount) }}</div><div class="kpi-l">待开票额</div></div>
          <div class="kpi"><div class="kpi-v">{{ report.shipped_count }} / {{ report.project_count }}</div><div class="kpi-l">已发货项目</div></div>
        </div>
        <!-- 关键率用进度条而非干巴巴百分比 -->
        <div style="margin-top:14px">
          <div class="rate-bar"><span class="rb-label">开票完成率</span><div class="rb-track"><div class="rb-fill good" :style="{ width: (report.invoice_rate || 0) + '%' }"></div></div><span class="rb-val">{{ report.invoice_rate ?? 0 }}%</span></div>
          <div class="rate-bar"><span class="rb-label">合同覆盖率</span><div class="rb-track"><div class="rb-fill" :style="{ width: (report.contract_rate || 0) + '%' }"></div></div><span class="rb-val">{{ report.contract_rate ?? 0 }}%</span></div>
        </div>
        <div class="sec-title">销售员业绩</div>
        <el-table show-overflow-tooltip :data="report.by_salesperson" size="small" stripe>
          <el-table-column prop="name" label="销售员" min-width="100" />
          <el-table-column prop="count" label="项目数" width="80" />
          <el-table-column label="合同额" width="120" align="right"><template #default="{ row }">{{ fmtMoney(row.amount) }}</template></el-table-column>
          <el-table-column label="已开票额" width="120" align="right"><template #default="{ row }">{{ fmtMoney(row.invoiced) }}</template></el-table-column>
          <el-table-column label="已发货" width="80"><template #default="{ row }">{{ row.shipped }}</template></el-table-column>
          <el-table-column label="占比" width="70"><template #default="{ row }">{{ row.pct }}%</template></el-table-column>
        </el-table>
        <el-row :gutter="14" style="margin-top:8px">
          <el-col :span="12">
            <div class="sec-title">客户分类</div>
            <el-table show-overflow-tooltip :data="report.by_cust_type" size="small">
              <el-table-column prop="type" label="分类" /><el-table-column prop="count" label="项目" width="70" />
              <el-table-column label="金额" align="right"><template #default="{ row }">{{ fmtMoney(row.amount) }}</template></el-table-column>
            </el-table>
          </el-col>
          <el-col :span="12">
            <div class="sec-title">开票状态</div>
            <el-table show-overflow-tooltip :data="report.by_invoice_state" size="small">
              <el-table-column prop="label" label="状态" /><el-table-column prop="count" label="项目" width="70" />
              <el-table-column label="金额" align="right"><template #default="{ row }">{{ fmtMoney(row.amount) }}</template></el-table-column>
            </el-table>
          </el-col>
        </el-row>
        <div class="sec-title">收款计划汇总</div>
        <div class="rcv-row">
          <span>预付 <b>{{ fmtMoney(report.receivables.prepay) }}</b></span>
          <span>发货前付 <b>{{ fmtMoney(report.receivables.before_ship) }}</b></span>
          <span>发货款应收 <b>{{ fmtMoney(report.receivables.ship_receivable) }}</b></span>
          <span>尾款 <b>{{ fmtMoney(report.receivables.balance) }}</b></span>
        </div>
      </div>
    </el-dialog>

    <!-- ===== 开票审批（主管）：单项目 + 🆕 合并批次 ===== -->
    <el-dialog v-model="approvalVisible" title="开票审批" width="900px" class="v3-scroll-dialog">
      <EmptyHint v-if="!approvalGroups.length" text="暂无待审批的开票申请" size="sm" />
      <el-table show-overflow-tooltip v-else :data="approvalGroups" row-key="key" stripe>
        <el-table-column label="项目编号" min-width="160">
          <template #default="{ row }">
            <el-tag v-if="row.isBatch" size="small" type="warning" effect="plain" style="margin-right:4px">合并{{ row.count }}</el-tag>
            <span>{{ row.codes }}</span>
          </template>
        </el-table-column>
        <el-table-column label="客户" min-width="140">
          <template #default="{ row }">{{ row.customer || '—' }}</template>
        </el-table-column>
        <el-table-column label="销售" width="84">
          <template #default="{ row }">{{ row.sales_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="金额" width="110" align="right">
          <template #default="{ row }">{{ fmtMoney(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="申请表" min-width="100">
          <template #default="{ row }">
            <el-tooltip v-if="row.apply_file_id" :content="row.apply_file_name" placement="top">
              <el-button size="small" link type="primary"
                         @click="downloadAttachment({ id: row.apply_file_id, name: row.apply_file_name || '申请表' })">
                📎 申请表
              </el-button>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="190" fixed="right" :show-overflow-tooltip="false">
          <template #default="{ row }">
            <el-button size="small" type="success" :icon="Check" @click="approveGroup(row, true)">通过</el-button>
            <el-button size="small" @click="approveGroup(row, false)">驳回</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-dialog>

    <!-- ===== 🆕 合并开票申请（同客户多项目，一份申请 + 一张合并发票） ===== -->
    <el-dialog v-model="mergeVisible" title="合并开票申请" width="780px" class="v3-scroll-dialog">
      <el-alert type="info" :closable="false" show-icon style="margin-bottom: 10px"
                title="勾选同一客户的多个项目合并开票：选中首个项目后，其它客户的项目将不可勾选。上传一份合并开票申请表，主管审批通过后由财务开具一张合并发票。" />
      <el-table show-overflow-tooltip ref="mergeTableRef" :data="mergeEligible" stripe max-height="380" @selection-change="onMergeSel">
        <el-table-column type="selection" width="46" :selectable="mergeSelectable" />
        <el-table-column prop="code" label="项目编号" width="120" />
        <el-table-column prop="name" label="设备名称" min-width="150" />
        <el-table-column label="客户单位" min-width="120">
          <template #default="{ row }">{{ row.customer || '—' }}</template>
        </el-table-column>
        <el-table-column label="金额" width="110" align="right">
          <template #default="{ row }">{{ fmtMoney(row.amount) }}</template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!mergeEligible.length" text="暂无可合并开票的项目（需未开票且税票非「不开票」）" size="sm" />
      <div class="merge-foot">
        <div class="merge-sum">
          <template v-if="mergeSelected.length">
            已选 <b>{{ mergeSelected.length }}</b> 个 · 客户「{{ mergeSelected[0].customer || '—' }}」 · 合计 <b>{{ fmtMoney(mergeAmount) }}</b>
          </template>
          <span v-else class="muted">请勾选 2 个及以上同客户项目</span>
        </div>
        <div class="merge-up" @click="pickMergeFile">
          <el-icon><UploadFilled /></el-icon>
          <span>{{ mergeFile ? mergeFile.name : '点击选择合并开票申请表' }}</span>
        </div>
      </div>
      <template #footer>
        <el-button @click="mergeVisible = false">取消</el-button>
        <el-button type="primary" :loading="mergeSubmitting"
                   :disabled="mergeSelected.length < 2 || !mergeFile" @click="submitMerge">
          提交合并申请
        </el-button>
      </template>
    </el-dialog>

    <!-- ===== 🆕 作废审批（销售负责人） ===== -->
    <el-dialog v-model="voidApprovalVisible" title="订单作废审批" width="720px" class="v3-scroll-dialog">
      <el-alert type="warning" :closable="false" show-icon style="margin-bottom: 10px"
                title="通过后将作废订单并同步移除项目目录、项目详单及各部门流程（软删可追溯，必要时管理层可恢复）。" />
      <EmptyHint v-if="!voidApprovals.length" text="暂无待审批的作废申请" size="sm" />
      <el-table show-overflow-tooltip v-else :data="voidApprovals" stripe>
        <el-table-column prop="code" label="项目编号" width="110" />
        <el-table-column prop="name" label="设备名称" min-width="130" />
        <el-table-column label="销售" width="84">
          <template #default="{ row }">{{ row.sales_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="金额" width="100" align="right">
          <template #default="{ row }">{{ fmtMoney(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="作废原因" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.void_reason || '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="156" fixed="right" :show-overflow-tooltip="false">
          <template #default="{ row }">
            <el-button size="small" type="danger" @click="approveVoid(row, true)">通过作废</el-button>
            <el-button size="small" @click="approveVoid(row, false)">驳回</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-dialog>

    <!-- ===== 🆕 下单审批（销售主管） ===== -->
    <el-dialog v-model="orderApprovalVisible" title="销售下单审批" width="960px" top="6vh" class="v3-scroll-dialog">
      <el-alert type="info" :closable="false" show-icon style="margin-bottom: 10px"
                title="通过后才正式创建并推送各部门任务与物流发货待办；退回则销售可修改后重新提交。" />
      <EmptyHint v-if="!orderApprovalRows.length" text="暂无待审批的下单" size="sm" />
      <el-table show-overflow-tooltip v-else :data="orderApprovalRows" stripe style="width: 100%">
        <el-table-column prop="code" label="项目编号" width="110" />
        <el-table-column prop="name" label="设备名称" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.name }}
            <div v-if="row.spare_project_id" class="spare-source">备机 {{ row.spare_code }} · {{ row.spare_qty }} {{ row.spare_unit }}</div>
          </template>
        </el-table-column>
        <el-table-column label="客户" min-width="140" show-overflow-tooltip>
          <template #default="{ row }">{{ row.customer || '—' }}</template>
        </el-table-column>
        <el-table-column label="销售" width="90">
          <template #default="{ row }">{{ row.sales_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="金额" width="110" align="right">
          <template #default="{ row }">{{ fmtMoney(row.amount) }}</template>
        </el-table-column>
        <el-table-column label="派往" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">{{ (row.pending_order?.depts || []).map((d:string)=>({design:'设计',electric:'电工',produce:'生产'}[d]||d)).join('、') || '调货(仅发货)' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="180" fixed="right" :show-overflow-tooltip="false">
          <template #default="{ row }">
            <el-button size="small" type="success" :icon="Check" @click="approveOrder(row, true)">通过</el-button>
            <el-button size="small" type="danger" plain :icon="Close" @click="approveOrder(row, false)">驳回</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-dialog>
  </div>
</template>

<style scoped>
.filter-bar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.muted { color: var(--el-text-color-secondary); font-size: 13px; }
.spare-source, .spare-warning { font-size: 12px; line-height: 1.6; }
.spare-source { color: var(--el-text-color-secondary); }
.spare-warning { color: var(--el-color-warning-dark-2); }
.code { color: var(--primary, #2563eb); white-space: nowrap; }
.edit-code-btn { cursor: pointer; color: var(--el-text-color-secondary); margin-left: 4px; vertical-align: -2px; font-size: 13px; }
.edit-code-btn:hover { color: var(--primary, #2563eb); }
.dl-icon { cursor: pointer; color: var(--primary, #2563eb); margin-left: 4px; vertical-align: -2px; }
/* 🆕 v4 操作列: 主操作蓝色, 次操作灰色 hover 才蓝, 中点 · 分隔 */
.op-cell { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
.op-cell .el-button.is-link { padding: 3px 4px !important; height: auto !important; font-size: 13px; }
.op-cell .op-main { color: var(--primary, #2563eb); font-weight: 500; }
.op-cell .op-sub :deep(span) { color: var(--text-3, #9ca3af) !important; transition: color .12s; }
.op-cell .op-sub:hover :deep(span) { color: var(--primary, #2563eb) !important; }
/* 🆕 作废操作：默认灰、hover 转危险红 */
.op-cell .op-del :deep(span) { color: var(--text-3, #9ca3af) !important; transition: color .12s; }
.op-cell .op-del:hover :deep(span) { color: var(--el-color-danger, #f56c6c) !important; }
.op-del { color: var(--text-3, #9ca3af); }
.op-del:hover { color: var(--el-color-danger, #f56c6c); }
.op-cell .op-sep { color: var(--text-4, #d1d5db); font-size: 11px; user-select: none; }
/* 🆕 操作列收起态：⋯ 触发按钮 */
.op-more { color: var(--text-3, #9ca3af); font-size: 18px; padding: 4px 6px; }
.op-more:hover { color: var(--primary, #2563eb); }
/* 🆕 销售下单·下单资料多选上传 */
.up-box {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 4px; padding: 14px; width: 100%;
  border: 1px dashed var(--border, #d1d5db); border-radius: 8px;
  color: var(--text-3, #9ca3af); cursor: pointer; transition: all .15s;
}
.up-box:hover { border-color: var(--primary, #2563eb); color: var(--primary, #2563eb); background: rgba(37,99,235,.03); }
.up-box-t { font-size: 13.5px; font-weight: 500; }
.up-box-s { font-size: 12px; color: var(--text-4, #cbd5e1); }
/* 🆕 合并开票弹窗底部：已选汇总 + 申请表上传 */
.merge-foot { display: flex; align-items: center; gap: 14px; margin-top: 12px; }
.merge-sum { font-size: 13px; color: var(--el-text-color-regular); }
.merge-sum b { color: var(--primary, #2563eb); }
.merge-up {
  flex: 1; display: flex; align-items: center; justify-content: center; gap: 6px;
  padding: 10px; border: 1px dashed var(--border, #d1d5db); border-radius: 8px;
  color: var(--text-3, #9ca3af); cursor: pointer; transition: all .15s; font-size: 13px;
}
.merge-up:hover { border-color: var(--primary, #2563eb); color: var(--primary, #2563eb); background: rgba(37,99,235,.03); }
.up-list { margin-top: 8px; display: flex; flex-direction: column; gap: 6px; }
.up-item {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 10px; border: 1px solid var(--border-light, #eef0f3); border-radius: 6px;
  background: var(--el-fill-color-light); font-size: 13px;
}
.up-item-ico { color: var(--primary, #2563eb); flex-shrink: 0; }
.up-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-1); }
.up-size { font-size: 12px; color: var(--text-3, #9ca3af); flex-shrink: 0; font-variant-numeric: tabular-nums; }
.up-rm { color: var(--text-3, #9ca3af); cursor: pointer; flex-shrink: 0; padding: 2px; border-radius: 4px; transition: all .12s; }
.up-rm:hover { background: rgba(239,68,68,.1); color: var(--danger, #ef4444); }
/* 🆕 预付/发货前付列: 金额 + 收款批注图标(有批注高亮蓝) */
.pay-cell { display: inline-flex; align-items: center; gap: 6px; justify-content: flex-end; width: 100%; }
.pay-cell .note-ico {
  font-size: 14px; color: var(--text-4, #cbd5e1); cursor: pointer;
  flex-shrink: 0; transition: color .15s;
}
.pay-cell .note-ico:hover { color: var(--primary, #2563eb); }
.pay-cell .note-ico.has-note { color: var(--primary, #2563eb); }
.note-pop { max-width: 280px; white-space: pre-line; line-height: 1.6; font-size: 12.5px; }
/* 🆕 v4 合同列: pill + 旁挂下载图标 */
.ct-cell { display: inline-flex; align-items: center; gap: 6px; }
.ct-cell .ct-dl { cursor: pointer; color: var(--text-3, #9ca3af); font-size: 14px; transition: color .12s; }
.ct-cell .ct-dl:hover { color: var(--primary, #2563eb); }
.totals-bar {
  display: flex; gap: 22px; flex-wrap: wrap;
  position: fixed; bottom: 0; left: var(--sidebar-w); right: 0; z-index: 100;
  padding: 10px 20px; margin-top: 0;
  background: var(--el-bg-color); border-top: 1px solid var(--el-border-color-light);
  box-shadow: 0 -2px 8px rgba(0,0,0,.06);
  font-size: 13px; color: var(--el-text-color-secondary);
}
.layout.collapsed .totals-bar { left: var(--sidebar-w-collapsed); }
.totals-bar b { color: var(--el-text-color-primary); }
/* 🆕 #150：合计条是固定在视口底部的，给分页/末行留出净空，避免被盖住看不全 */
.pager { display: flex; justify-content: flex-end; margin-top: 12px; padding-bottom: 66px; }
.totals-bar .warn { color: var(--warning); }
/* 🆕 反馈#453：收款批注附件缩略图 */
.note-att-wrap { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.note-att { position: relative; display: inline-flex; align-items: center; padding: 4px; border: 1px solid var(--el-border-color-light); border-radius: 6px; background: var(--el-fill-color-lighter); font-size: 12px; }
.note-att img { width: 64px; height: 64px; object-fit: cover; border-radius: 4px; cursor: pointer; display: block; }
.note-att-name { max-width: 120px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; color: var(--el-color-primary); padding: 0 4px; }
.note-att-del { position: absolute; top: -6px; right: -6px; background: #fff; border-radius: 50%; cursor: pointer; color: var(--el-color-danger); font-size: 12px; padding: 1px; box-shadow: 0 0 2px rgba(0,0,0,.2); }
.note-att--new { border-style: dashed; }
.fsec {
  font-size: 13px; font-weight: 600; color: var(--el-text-color-primary);
  border-left: 3px solid var(--primary, #2563eb);
  padding-left: 8px; margin: 6px 0 12px;
}
.frow { display: flex; gap: 12px; flex-wrap: wrap; }
.frow > * { flex: 1; min-width: 140px; }
.rcv-row { display: flex; gap: 24px; flex-wrap: wrap; padding: 12px 14px; background: var(--el-fill-color-light); border-radius: 8px; font-size: 13px; }
.rcv-row b { color: var(--el-text-color-primary); }
/* 发票情况单元格：标签 + 下载链接纵向居中、紧凑 */
.inv-cell { display: flex; flex-direction: column; align-items: center; gap: 3px; }
.inv-dl { height: auto; padding: 0; font-size: 12px; }
.inv-dl :deep(.el-icon) { margin-right: 2px; }
/* 适屏模式：缩小表格字号与 padding，所有列在一屏内显示 */
.fit-screen-card :deep(.el-table__cell) { padding: 2px 3px !important; }
.fit-screen-card :deep(.el-table__cell .cell) { font-size: 11.5px; line-height: 1.5; padding: 0 4px; }
.fit-screen-card :deep(.el-tag) { font-size: 10.5px; padding: 0 4px; height: 18px; line-height: 18px; }
.fit-screen-card :deep(.el-table__header .cell) { font-size: 11px; }
</style>
