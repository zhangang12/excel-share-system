<script setup lang="ts">
// 🆕 v3 物流发货部：发货看板 + D5 闸门 + 收货信息 + 确认发货回传销售台账
import { ref, onMounted, reactive, computed } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Van, Edit, Clock, Phone, Location } from '@element-plus/icons-vue'
import { http } from '@/api'
import { fmtDateTime, fmtMoney } from '@/utils/format'
import { useAuthStore } from '@/stores/auth'
import { downloadAttachment } from '@/api/orders'
import ProjectFlowButton from '@/components/ProjectFlowButton.vue'   // 🆕 #385 全流程进度同步到各部门
import EmptyHint from '@/components/EmptyHint.vue'
import FilePicker from '@/components/FilePicker.vue'
import StatusPill from '@/components/StatusPill.vue'
import AttachmentPackDialog from '@/components/AttachmentPackDialog.vue'
import PageRefresh from '@/components/PageRefresh.vue'   // 反馈#359：每个页面都有刷新

interface DeptState { state: string; label: string }
interface AttOut { id: number; name: string }
interface BoardRow {
  id: number
  project_id: number
  code: string
  name: string
  status: 'pending' | 'shipped'
  shipped_at?: string | null
  design_files: AttOut[]
  electric_files: AttOut[]
  design_state: DeptState
  electric_state: DeptState
  produce_state: DeptState
  ship_list_files: AttOut[]
  packlist_status: 'none' | 'requested' | 'ready'
  receiver_name?: string | null
  receiver_company?: string | null
  receiver_phone?: string | null
  receiver_addr?: string | null
  ship_doc_name?: string | null
  ship_doc_id?: number | null
  freight_cost?: number | null
  freight_payer?: string | null
  freight_note?: string | null
  shipment_note?: string | null
  can_ship: boolean
  gate_missing: string[]
}

const route = useRoute()
const auth = useAuthStore()
// 🆕 反馈#394（王芹）「增加强制发货的功能」——功能 #367 就做了，**但当时只改了后端**：
//   `logistics_router` 里 can_force 已含 logistics 角色，前端「强制」按钮却还挂着 v-if="isMgr"，
//   物流的人根本看不见这个按钮，等于没做。改权限记得两边一起看。
const canManageShipment = computed(() => auth.isAdmin || auth.hasRole('logistics'))
const loading = ref(false)
const rows = ref<BoardRow[]>([])

// 🆕 #10 发货资料 预览 / 打包下载
const packVisible = ref(false)
const packTitle = ref('')
const packZipname = ref('发货资料')
const packGroups = ref<{ label: string; items: { id: number; name: string }[] }[]>([])
function openPack(row: BoardRow) {
  packTitle.value = `${row.code} 发货资料`
  packZipname.value = `${row.code}_发货资料`
  packGroups.value = [
    { label: '说明书/铭牌', items: (row.design_files || []).map(f => ({ id: f.id, name: f.name })) },
    { label: '电路图', items: (row.electric_files || []).map(f => ({ id: f.id, name: f.name })) },
    { label: '仓库发货清单', items: (row.ship_list_files || []).map(f => ({ id: f.id, name: f.name })) },
  ]
  packVisible.value = true
}

const curYear = String(new Date().getFullYear())
const yearFilter = ref(curYear)
const keyword = ref(typeof route.query.code === 'string' ? route.query.code.trim() : '')
const filteredRows = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  if (!q) return rows.value
  return rows.value.filter(r => `${r.code} ${r.name}`.toLowerCase().includes(q))
})
const yearOptions = computed(() => { const y = parseInt(curYear); return [y - 1, y, y + 1].map(String) })
// 🆕 筛选口径：发货状态（未发货 / 已发货 / 空=全部）。默认「未发货」——物流每天要处理的就是这批。
const shipStatusFilter = ref('未发货')
const shipMonth = ref('')
function changeShipMonth() {
  if (shipMonth.value) shipStatusFilter.value = '已发货'
  return load()
}
function changeShipStatus() {
  if (shipStatusFilter.value !== '已发货') shipMonth.value = ''
  return load()
}

let latestBoardRequest = 0
async function load() {
  const request = ++latestBoardRequest
  loading.value = true
  try {
    const { data } = await http.get<BoardRow[]>('/logistics/board', {
      params: { year: yearFilter.value, ship_status: shipStatusFilter.value || undefined,
                ship_month: shipMonth.value ? `${yearFilter.value}-${shipMonth.value}` : undefined }
    })
    if (request === latestBoardRequest) rows.value = data
  } finally {
    if (request === latestBoardRequest) loading.value = false
  }
}
onMounted(load)

function stateTag(s: DeptState): 'success' | 'primary' | 'info' {
  return s.state === 'done' ? 'success' : s.state === 'doing' ? 'primary' : 'info'
}

// 收货信息编辑
const rcvVisible = ref(false)
const rcvRow = ref<BoardRow | null>(null)
const rcvForm = reactive({ name: '', company: '', phone: '', addr: '' })
async function openReceiver(r: BoardRow) {
  rcvRow.value = r
  rcvForm.name = r.receiver_name || ''
  rcvForm.company = r.receiver_company || ''
  rcvForm.phone = r.receiver_phone || ''
  rcvForm.addr = r.receiver_addr || ''
  rcvVisible.value = true
  // 🆕 C4/#121：本条没填收货人 → 同编号兄弟已填的自动带出（可再改）
  if (!rcvForm.name && !rcvForm.company) {
    if (siblingRcv.value) { applySibling(true); return }
    // 🆕 #142：看板里没兄弟时(兄弟可能已发货不在当前看板)，服务端跨全部项目再查一次
    try {
      const { data } = await http.get<{ found: boolean; name?: string; company?: string; phone?: string; addr?: string }>(
        '/logistics/receiver-by-code', { params: { code: r.code } })
      if (data?.found && (data.name || data.company)) {
        rcvForm.name = data.name || ''; rcvForm.company = data.company || ''
        rcvForm.phone = data.phone || ''; rcvForm.addr = data.addr || ''
        ElMessage.success(`已自动带出同编号 ${codeBase(r.code)} 的收货信息`)
      }
    } catch { /* 自动带出非关键，失败忽略 */ }
  }
}
// 同数字编号兄弟项目（去末尾字母后缀，如 2026-060B/2026-060A → 2026-060）
function codeBase(code?: string | null) { return (code || '').replace(/[A-Za-z]+$/, '') }
// 找同编号、已填收货信息的兄弟，供自动/一键复用
const siblingRcv = computed(() => {
  const r = rcvRow.value
  if (!r) return null
  const base = codeBase(r.code)
  return rows.value.find(x => x.id !== r.id && x.receiver_name && codeBase(x.code) === base) || null
})
function applySibling(auto = false) {
  const s = siblingRcv.value
  if (!s) return
  rcvForm.name = s.receiver_name || ''
  rcvForm.company = s.receiver_company || ''
  rcvForm.phone = s.receiver_phone || ''
  rcvForm.addr = s.receiver_addr || ''
  ElMessage.success(`${auto ? '已自动带出' : '已复用'} 同编号 ${s.code} 的收货信息`)
}
const savingRcv = ref(false)
async function saveReceiver() {
  if (!rcvRow.value) return
  savingRcv.value = true
  try {
    await http.put(`/logistics/${rcvRow.value.id}/receiver`, { ...rcvForm })
    ElMessage.success('收货信息已保存（修改留痕）')
    rcvVisible.value = false
    await load()
  } finally { savingRcv.value = false }
}

// 🆕 #201 物料运输费录入
const frVisible = ref(false)
const frRow = ref<BoardRow | null>(null)
const frForm = reactive({ freight_cost: null as number | null, freight_payer: '我方', freight_note: '' })
const savingFr = ref(false)
function openFreight(r: BoardRow) {
  frRow.value = r
  frForm.freight_cost = r.freight_cost ?? null
  frForm.freight_payer = r.freight_payer || '我方'
  frForm.freight_note = r.freight_note || ''
  frVisible.value = true
}
async function saveFreight() {
  if (!frRow.value) return
  savingFr.value = true
  try {
    await http.put(`/logistics/${frRow.value.id}/freight`, { ...frForm })
    ElMessage.success('物料运输费已保存')
    frVisible.value = false
    await load()
  } catch (e: any) { ElMessage.error(e?.response?.data?.detail || '保存失败') } finally { savingFr.value = false }
}

async function editShipmentNote(row: BoardRow) {
  const result = await ElMessageBox.prompt('发货备注', `编辑备注 · ${row.code}`, {
    inputType: 'textarea', inputValue: row.shipment_note ?? '',
    inputValidator: value => (value || '').length <= 500 || '备注最多 500 字',
    confirmButtonText: '保存', cancelButtonText: '取消',
  }).catch(() => null)
  if (!result) return
  const note = (result.value || '').trim()
  if (note === (row.shipment_note ?? '')) return
  await http.put(`/logistics/${row.id}/note`, { shipment_note: note })
  await load()
  ElMessage.success('发货备注已保存')
}

// 确认发货
const shipVisible = ref(false)
const shipRow = ref<BoardRow | null>(null)
const shipFile = ref<File | null>(null)
const shipping = ref(false)
function openShip(r: BoardRow) {
  shipRow.value = r
  shipFile.value = null
  shipVisible.value = true
}
function pickShipFile(e: Event) {
  const f = (e.target as HTMLInputElement).files?.[0]
  if (f) shipFile.value = f
}
async function confirmShip(force = false) {
  const r = shipRow.value
  if (!r) return
  if (!shipFile.value) { ElMessage.warning('请上传发货单'); return }
  shipping.value = true
  try {
    const fd = new FormData()
    fd.append('file', shipFile.value)
    fd.append('force', String(force))
    const resp = await http.post(`/logistics/${r.id}/ship`, fd)
    ElMessage.success((resp.data as any).message || '已发货')
    shipVisible.value = false
    await load()
  } finally {
    shipping.value = false
  }
}
</script>

<template>
  <div>
    <div class="page-header">
      <div class="board-heading">
        <h1>物流发货部</h1>
        <div class="desc">
          新项目自动建发货待办；设计/电工产物汇总，生产显示完成状态；
          <b>发货闸门：已下单任务全部完成才可发（D5）</b>；发货日期自动回传销售台账
        </div>
      </div>
      <el-input v-model="keyword" placeholder="搜索项目编号/名称" clearable size="large" style="width:180px" />
      <el-select v-model="yearFilter" aria-label="年份" size="large" style="width:116px" @change="load">
        <el-option v-for="y in yearOptions" :key="y" :label="y + '年'" :value="y" />
      </el-select>
      <el-select v-model="shipMonth" aria-label="发货月份" placeholder="全部发货月份" size="large"
                 style="width:140px" @change="changeShipMonth">
        <el-option label="全部发货月份" value="" />
        <el-option v-for="m in 12" :key="m" :label="m + '月'" :value="String(m).padStart(2, '0')" />
      </el-select>
      <!-- 🆕 筛选改成「发货状态」：这是发货看板，物流关心的是发没发货，不是项目立项状态。
           旧的「进行中」= 未发货 且 项目状态≠已完成，把 27 张「未发货但项目被标已完成」
           的单挡在两个筛选之外（只有「全部」才看得到），而运费就是在这张表上录的。 -->
      <el-select v-model="shipStatusFilter" aria-label="发货状态" size="large" style="width:110px" @change="changeShipStatus">
        <el-option label="未发货" value="未发货" />
        <el-option label="已发货" value="已发货" />
        <el-option label="全部" value="" />
      </el-select>
      <PageRefresh :load="load" />
    </div>

    <el-card shadow="never">
      <el-table show-overflow-tooltip :data="filteredRows" stripe v-loading="loading" max-height="calc(100vh - 240px)" :scrollbar-always-on="true">
        <!-- 🆕 #385 全流程进度同步到所有带项目编号的部门：物流看到一个编号，
             想知道设计出图没有、仓库备齐没有，不用再挨个 tab 翻 -->
        <el-table-column label="项目" width="150" fixed>
          <template #default="{ row }">
            <b class="code">{{ row.code }}</b>
            <ProjectFlowButton :project-id="row.project_id" :code="row.code" />
          </template>
        </el-table-column>
        <el-table-column prop="name" label="名称" min-width="130" show-overflow-tooltip />
        <el-table-column label="发货时间" width="150">
          <template #default="{ row }">{{ fmtDateTime(row.shipped_at, '—', 'Asia/Shanghai') }}</template>
        </el-table-column>
        <el-table-column label="说明书/铭牌" min-width="120" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.design_files.length" size="small" type="success" effect="light" round>已收到 {{ row.design_files.length }}</el-tag>
            <span v-else class="muted">暂无</span>
          </template>
        </el-table-column>
        <el-table-column label="电路图" min-width="96" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.electric_files.length" size="small" type="success" effect="light" round>已收到 {{ row.electric_files.length }}</el-tag>
            <span v-else class="muted">暂无</span>
          </template>
        </el-table-column>
        <el-table-column label="生产状态" min-width="100">
          <template #default="{ row }">
            <StatusPill :text="row.produce_state.label" :variant="stateTag(row.produce_state)" />
          </template>
        </el-table-column>
        <el-table-column label="仓库发货清单" min-width="116" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.ship_list_files.length" size="small" type="success" effect="light" round>已收到 {{ row.ship_list_files.length }}</el-tag>
            <span v-else class="muted">暂无</span>
          </template>
        </el-table-column>
        <el-table-column label="发货清单备货" min-width="120" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.packlist_status === 'ready'" size="small" type="success" effect="light" round>✅ 已备齐</el-tag>
            <el-tag v-else-if="row.packlist_status === 'requested'" size="small" type="warning" effect="light" round>🔵 进行中</el-tag>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="收货信息" min-width="240">
          <template #default="{ row }">
            <div class="rcv-cell">
              <template v-if="row.receiver_name">
                <div class="rcv-info">
                  <div class="rcv-name">{{ row.receiver_name }}<span v-if="row.receiver_company" class="muted" style="font-weight:400">（{{ row.receiver_company }}）</span></div>
                  <div class="rcv-line">
                    <el-icon class="rcv-ico"><Phone /></el-icon>{{ row.receiver_phone || '—' }}
                  </div>
                  <div class="rcv-line">
                    <el-icon class="rcv-ico"><Location /></el-icon>{{ row.receiver_addr || '—' }}
                  </div>
                </div>
                <el-tooltip content="编辑收货信息" placement="top">
                  <el-button class="rcv-edit" size="small" link :icon="Edit" @click="openReceiver(row)" />
                </el-tooltip>
              </template>
              <template v-else>
                <StatusPill text="待完善" variant="warn" />
                <el-button size="small" link type="primary" :icon="Edit" @click="openReceiver(row)">完善信息</el-button>
              </template>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="96" align="center">
          <template #default="{ row }">
            <StatusPill
              :text="row.status === 'shipped' ? '已发货' : (row.can_ship ? '可发货' : '待齐')"
              :variant="row.status === 'shipped' ? 'success' : (row.can_ship ? 'primary' : 'warn')" />
          </template>
        </el-table-column>
        <el-table-column label="资料" min-width="104" align="center">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openPack(row)">预览/下载</el-button>
          </template>
        </el-table-column>
        <!-- 🆕 #201 物料运输费 -->
        <el-table-column label="运费" min-width="146" align="center">
          <template #default="{ row }">
            <div v-if="row.freight_cost != null || row.freight_payer === '到付'" style="line-height:1.4">
              <b v-if="row.freight_cost != null" style="color:var(--el-color-primary)">{{ fmtMoney(row.freight_cost, '¥0.00') }}</b>
              <span v-else class="muted">金额未填</span>
              <el-tag size="small" :type="row.freight_payer === '到付' ? 'info' : 'warning'" effect="plain" style="margin-left:4px">{{ row.freight_payer || '我方' }}</el-tag>
              <el-button v-if="canManageShipment" size="small" link type="primary" :icon="Edit" aria-label="编辑运费" @click="openFreight(row)" />
            </div>
            <el-button v-else-if="canManageShipment" size="small" link type="primary" :icon="Edit" @click="openFreight(row)">录入</el-button>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column prop="shipment_note" label="备注" min-width="156">
          <template #default="{ row }">
            <el-button v-if="canManageShipment" size="small" link type="primary" :icon="Edit"
                       :aria-label="row.shipment_note ? '编辑备注' : '填写备注'" @click="editShipmentNote(row)">{{ row.shipment_note ? '' : '填写备注' }}</el-button>
            <span>{{ row.shipment_note || (canManageShipment ? '' : '—') }}</span>
          </template>
        </el-table-column>
        <!-- ⚠️ 反馈#397（王芹）「更新了版本还是未看到强制发货的按钮」——按钮**一直都在**，
             是被这一列挤掉了：表格开了全局 `show-overflow-tooltip`，本列 width=200，
             「待部门完成」+「强制发货」两个按钮并排放不下，超出部分直接被省略号吃掉。
             #394 我只改了 v-if 的权限判断，没发现渲染出来根本看不见，等于白改一轮。
             操作列**永远不要**跟着表格吃 show-overflow-tooltip：按钮被截断是完全静默的，
             用户只会以为功能没做。这里显式关掉 + 放宽 + 允许换行，三重保险。 -->
        <el-table-column label="发货闸门" width="252" fixed="right" :show-overflow-tooltip="false">
          <template #default="{ row }">
            <template v-if="row.status === 'shipped'">
              <el-button v-if="row.ship_doc_id" size="small" link type="success"
                         @click="downloadAttachment({ id: row.ship_doc_id!, name: row.ship_doc_name || '发货单' })">
                📎 {{ row.ship_doc_name }}
              </el-button>
            </template>
            <el-button v-else-if="row.can_ship" type="primary" size="small" :icon="Van" @click="openShip(row)">
              已发货（传发货单）
            </el-button>
            <template v-else>
              <div class="gate-cell">
                <el-tooltip :content="`待部门完成：${row.gate_missing.join('、')}`" placement="top">
                  <span><el-button size="small" disabled :icon="Clock">待部门完成</el-button></span>
                </el-tooltip>
                <el-button v-if="canManageShipment" size="small" type="warning" plain @click="openShip(row)">强制发货</el-button>
              </div>
            </template>
          </template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!loading && !rows.length" :text="shipStatusFilter === '已发货' ? '暂无已发货项目' : shipStatusFilter === '未发货' ? '暂无未发货项目' : '暂无项目'" />
    </el-card>

    <!-- 收货信息 -->
    <el-dialog v-model="rcvVisible" :title="`收货信息 · ${rcvRow?.code || ''}`" width="460px">
      <el-alert v-if="siblingRcv" type="info" :closable="false" show-icon style="margin-bottom:12px">
        <template #title>
          同编号项目「{{ siblingRcv.code }}」已有收货信息（{{ siblingRcv.receiver_name }}），
          <el-button link type="primary" style="padding:0" @click="applySibling(false)">点此复用</el-button>
        </template>
      </el-alert>
      <el-form label-position="top">
        <div style="display:flex;gap:12px">
          <el-form-item label="收货人" required style="flex:1"><el-input v-model="rcvForm.name" placeholder="联系人" /></el-form-item>
          <el-form-item label="收货单位" style="flex:1"><el-input v-model="rcvForm.company" placeholder="公司/单位" /></el-form-item>
        </div>
        <el-form-item label="联系电话" required><el-input v-model="rcvForm.phone" /></el-form-item>
        <el-form-item label="收货地址" required><el-input v-model="rcvForm.addr" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="rcvVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingRcv" @click="saveReceiver">保存</el-button>
      </template>
    </el-dialog>

    <!-- 确认发货 -->
    <!-- 🆕 #201 物料运输费弹窗 -->
    <el-dialog v-model="frVisible" :title="`物料运输费 · ${frRow?.code || ''}`" width="420px">
      <el-form label-position="top">
        <el-form-item label="运费金额（元）">
          <el-input-number v-model="frForm.freight_cost" :min="0" :precision="2" :controls="false" style="width:100%" placeholder="可输入 0 元，留空表示金额未填" />
        </el-form-item>
        <el-form-item label="承担方">
          <el-radio-group v-model="frForm.freight_payer">
            <el-radio value="我方">我方承担（计入公司成本/项目毛利）</el-radio>
            <el-radio value="到付">到付（客户承担，不计成本）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="frForm.freight_note" placeholder="选填，如 承运商/车牌" maxlength="128" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="frVisible = false">取消</el-button>
        <el-button type="primary" :loading="savingFr" @click="saveFreight">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="shipVisible" :title="`确认发货 · ${shipRow?.code || ''}`" width="480px">
      <el-alert v-if="shipRow?.receiver_name" type="success" :closable="false" style="margin-bottom: 12px"
                :title="`${shipRow.receiver_name} ｜ ${shipRow.receiver_phone || '—'} ｜ ${shipRow.receiver_addr || '—'}`" />
      <el-alert v-else type="warning" :closable="false" style="margin-bottom: 12px"
                title="⚠ 收货信息待完善，建议先在列表「收货信息」列填写" />
      <!-- 反馈#367：强制发货放给了物流负责人。文案要说清两件事：缺什么、以及这一次会留痕，
           不然人会以为「按钮能点=没问题」，闸门就真的白设了。 -->
      <el-alert v-if="shipRow && !shipRow.can_ship" type="error" :closable="false" style="margin-bottom: 12px"
                :title="`闸门未通过：${shipRow.gate_missing.join('、')} 未完成`"
                :description="'仍要发货的话，点「确认已发货」即为强制发货——会记入操作日志并通知管理层。'"
                show-icon />
      <el-form label-position="top">
        <el-form-item label="发货单（PDF/图片，必传）" required>
          <FilePicker v-model="shipFile" accept=".pdf,.jpg,.jpeg,.png" placeholder="选择发货单（PDF/JPG/PNG）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="shipVisible = false">取消</el-button>
        <el-button type="primary" :loading="shipping"
                   @click="confirmShip(shipRow ? !shipRow.can_ship : false)">
          确认已发货
        </el-button>
      </template>
    </el-dialog>

    <!-- 🆕 #10 发货资料 预览 / 打包下载 -->
    <AttachmentPackDialog v-model="packVisible" :title="packTitle" :zipname="packZipname" :groups="packGroups" />
  </div>
</template>

<style scoped>
.board-heading { flex: 1 1 320px; }
/* 🆕 #397 发货闸门操作列：两个按钮放得下就并排，放不下自动换行，绝不被裁掉 */
.gate-cell { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.code { color: var(--primary, #2563eb); }
.muted { color: var(--el-text-color-secondary); font-size: 12.5px; }
.fc { cursor: pointer; margin: 2px 4px 2px 0; }
.rcv { font-size: 12.5px; line-height: 1.5; }

/* 🆕 v4 收货信息 cell: 已填→紧凑姓名/电话/地址 + 右上 hover 编辑;未填→pill+完善按钮 */
.rcv-cell {
  display: flex; align-items: flex-start; gap: 8px;
  padding: 2px 0;
  position: relative;
}
.rcv-info { flex: 1; min-width: 0; line-height: 1.55; }
.rcv-name {
  font-weight: 500;
  color: var(--el-text-color-primary);
  font-size: 13.5px;
  margin-bottom: 2px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.rcv-line {
  display: flex; align-items: center; gap: 5px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.rcv-ico {
  font-size: 12px; color: var(--text-4, #cbd5e1); flex-shrink: 0;
}
.rcv-edit {
  flex-shrink: 0;
  opacity: 0; transition: opacity .15s;
  color: var(--el-text-color-secondary);
  align-self: flex-start;
}
.rcv-edit:hover { color: var(--primary, #2563eb); }
.el-table__row:hover .rcv-edit { opacity: 1; }
</style>
