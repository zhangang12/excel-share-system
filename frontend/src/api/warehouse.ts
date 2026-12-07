import { http } from './index'

// 🆕 v3 M07 仓库组
export interface WhMaterial {
  id: number; code?: string | null; category_id?: number | null; category_path?: string | null; name: string; spec?: string | null
  category?: string | null; material_grade?: string | null; unit: string; location?: string | null
  unit_price?: number | null            // 🆕 需求三：参考单价
  stock_value?: number | null           // 🆕 需求三：库存总价=现存×单价
  safety_stock: number; init_stock: number; status: string; stock: number; low: boolean
  custom_values?: Record<string, any>   // 🆕 自定义字段值
  project_id?: number | null; project_code?: string | null  // 🆕 出库反显：按项目入库的关联项目（仅单一项目时有值）
  project_codes?: string[]   // 🆕 这个料被哪些项目收过货（全部）；出库下拉靠它标识
  // 🆕 #373/#374：有过挂项目编号的入库 = 项目物料。库存总览/库存金额都不显示它——
  //   它的钱在收货那一刻就已经算进项目材料成本了，再当公司库存就是同一笔钱数两遍。
  is_project_material?: boolean
}
// 🆕 仓库物料自定义字段定义（跟采购 R6 同一套）
export interface WhCustomField {
  id: number; label: string; ftype: string; options: string[]
  required: boolean; show_in_list: boolean; sort_order: number; enabled: boolean
}
export interface WhTxn {
  id: number; material_id: number; material_name: string; spec?: string | null
  biz_date: string; direction: string; qty: number
  unit_price?: number | null; amount?: number | null
  source?: string | null; party?: string | null
  project_id?: number | null; project_code?: string | null; ref_no: string
  location?: string | null   // 🆕 库位(入=放到哪/出=从哪领)
  is_reversal: boolean; reversed: boolean; created_at: string
}
export interface WhTxnList {
  rows: WhTxn[]
  total: number   // 按当前条件命中的总数
  shown: number   // 本次真正返回了几条（total>shown 说明被截断了，要提示用户）
}
// 🆕 库位主数据（仓库维护;采购下单/出入库共用取值）
export interface WhLocation {
  id: number; name: string; note?: string | null
  sort_order: number; enabled: boolean; mat_count: number
  // 🆕 #204 占用/空闲(由库存驱动)
  occupied?: boolean
  occupied_items?: { name: string; spec?: string | null; stock: number }[]
}
export interface WhSummaryRow {
  material_id: number; name: string; spec?: string | null; unit: string
  opening: number; in_qty: number; out_qty: number; closing: number
}

// 🆕 #9 发货清单项
export interface ShipListItem { id: number; name: string; created_at: string; uploaded_by?: number | null }
export interface ShipListFile { id: number; name: string }

// 🆕 发货清单目录行：设计部推送（含文件），仓库据此备货 → 点「已备齐」通知物流
export interface ShipListPendingRow {
  project_id: number; code: string; name: string
  requested_at?: string | null; requested_by_name?: string | null
  packlist_status: 'requested' | 'ready'
  ready_at?: string | null; ready_by_name?: string | null
  files: ShipListFile[]
  photos?: ShipListItem[]
}

export const whApi = {
  shipLists: (pid: number) => http.get<ShipListItem[]>(`/wh/ship-list/${pid}`).then((r) => r.data),
  deleteShipList: (aid: number) => http.delete<{ message: string }>(`/wh/ship-list/item/${aid}`).then((r) => r.data),
  shipListPending: (status: 'requested' | 'ready' | 'all' = 'requested') =>
    http.get<ShipListPendingRow[]>('/wh/ship-list/pending', { params: { status } }).then((r) => r.data),
  shipListReady: (projectId: number) =>
    http.post<{ message: string }>(`/wh/ship-list/${projectId}/ready`).then((r) => r.data),
  uploadPacklistPhoto: (projectId: number, file: File) => {
    const form = new FormData()
    form.append('biz_type', 'wh_packlist_photo')
    form.append('biz_id', String(projectId))
    form.append('file', file)
    return http.post<ShipListItem>('/attachments', form).then(r => r.data)
  },
  removePacklistPhoto: (id: number) => http.delete(`/attachments/${id}`),
  // kw 现在搜 名称/规格/编码/单位/库位/材质；另可按库位精确筛、只看低于安全库存
  materials: (params?: { kw?: string; location?: string; low_only?: boolean } | string) => {
    const p = typeof params === 'string' ? { kw: params } : (params || {})
    return http.get<{ materials: WhMaterial[]; total: number; low_count: number }>(
      '/wh/materials', { params: p }).then((r) => r.data)
  },
  createMaterial: (data: Partial<WhMaterial>) => http.post('/wh/materials', data).then((r) => r.data),
  updateMaterial: (id: number, data: Partial<WhMaterial>) => http.put(`/wh/materials/${id}`, data).then((r) => r.data),
  deleteMaterial: (id: number) => http.delete<{ message: string }>(`/wh/materials/${id}`).then((r) => r.data),
  // 🆕 物料自定义字段
  customFields: () => http.get<WhCustomField[]>('/wh/material-custom-fields').then((r) => r.data),
  createCustomField: (data: Partial<WhCustomField>) => http.post('/wh/material-custom-fields', data).then((r) => r.data),
  updateCustomField: (id: number, data: Partial<WhCustomField>) => http.put(`/wh/material-custom-fields/${id}`, data).then((r) => r.data),
  deleteCustomField: (id: number) => http.delete(`/wh/material-custom-fields/${id}`).then((r) => r.data),
  // 🆕 搜索改在服务端做：原来只拿最近 200 条、前端在这堆里过滤，
  //    生产上流水 1083 条，能搜到的最早只到昨天——入完料第二天就搜不着了。
  txns: (params?: {
    direction?: string; material_id?: number
    kw?: string; date_from?: string; date_to?: string; limit?: number
  }) => http.get<WhTxnList>('/wh/txns', { params }).then((r) => r.data),
  // 🆕 库位管理
  locations: (enabledOnly = false) =>
    http.get<WhLocation[]>('/wh/locations', { params: { enabled_only: enabledOnly } }).then((r) => r.data),
  createLocation: (data: Partial<WhLocation>) => http.post('/wh/locations', data).then((r) => r.data),
  updateLocation: (id: number, data: Partial<WhLocation>) => http.put(`/wh/locations/${id}`, data).then((r) => r.data),
  deleteLocation: (id: number) => http.delete(`/wh/locations/${id}`).then((r) => r.data),
  createTxn: (data: any) => http.post('/wh/txns', data).then((r) => r.data),
  reverse: (id: number) => http.post(`/wh/txns/${id}/reverse`).then((r) => r.data),
  summary: (period: string) => http.get<WhSummaryRow[]>('/wh/summary', { params: { period } }).then((r) => r.data),
  // 🆕 需求二：物料需求一键领用出库
  issueDemand: (projectId: number, lines: { material_id: number; qty: number }[]) =>
    http.post<{ message: string }>(`/wh/demand/${projectId}/issue`, { lines }).then((r) => r.data),
  // 🆕 需求十五：一键清空（试运行数据清理）
  clearAll: (confirm: string) => http.post<{ message: string }>('/wh/clear-all', { confirm }).then((r) => r.data),
}
