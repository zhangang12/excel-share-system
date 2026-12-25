import { http } from './index'

export interface PipelineStageNote {
  id: number
  stage: string
  kind: 'self' | 'upstream'
  upstream_stage?: string | null
  upstream_label?: string | null
  promised_date?: string | null
  note?: string | null
  by_name?: string | null
  created_at?: string | null
}

export interface PipelineStage {
  key: string
  label: string
  state: 'done' | 'ok' | 'warn' | 'bad' | 'idle'
  owner: string
  owner_ids: number[]
  days?: number | null
  threshold_yellow?: number | null
  threshold_red?: number | null
  overdue_due_date?: string | null
  note?: PipelineStageNote | null
}

export interface PipelineItem {
  project_id: number
  code: string
  name: string
  order_date?: string | null
  deliver_date?: string | null
  level: 'bad' | 'warn' | 'ok'
  worst_idx: number
  blocker_stage: string
  blocker_label: string
  blocker_owner: string
  blocker_days?: number | null
  is_mine: boolean
  my_stage?: string | null
  my_stage_label?: string | null
  my_stage_level?: 'bad' | 'warn' | 'ok' | null
  my_stage_days?: number | null
  active_note?: PipelineStageNote | null
  stages: PipelineStage[]
}

export interface PipelineDeptSummary {
  key: string
  label: string
  bad: number
  warn: number
  ok: number
  total: number
  avg_days: number
}

export interface PipelineCounts {
  bad: number
  warn: number
  ok: number
  total: number
}

export interface PipelineBoard {
  items: PipelineItem[]
  dept_summary: PipelineDeptSummary[]
  counts: PipelineCounts
  mine_counts: PipelineCounts
  pinned?: PipelineItem | null
  thresholds: Record<string, { yellow: number; red: number }>
  threshold_labels: Record<string, string>
  is_manager: boolean
  updated_at: string
}

export interface PipelineBreakdownItem {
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
  days?: number | null
  due_date?: string | null
}

export interface PipelineBreakdownSection {
  key: 'design' | 'purchase' | 'produce' | 'electric' | 'quality' | 'ship'
  label: string
  state: 'done' | 'ok' | 'warn' | 'bad' | 'idle'
  owner?: string | null
  summary: string
  pct: number
  in_progress_pct: number
  items: PipelineBreakdownItem[]
}

export interface PipelineBreakdown {
  project_id: number
  code: string
  name: string
  updated_at: string
  sections: PipelineBreakdownSection[]
}

export const STAGE_OPTIONS = [
  { key: 'order', label: '下单' },
  { key: 'design', label: '设计' },
  { key: 'purchase', label: '采购' },
  { key: 'produce', label: '生产' },
  { key: 'electric', label: '电工' },
  { key: 'quality', label: '质检' },
  { key: 'ship', label: '发货' },
]

export const pipelineApi = {
  getBoard(params?: { scope?: 'all' | 'mine'; dept?: string; level?: string; include_spare?: boolean }): Promise<PipelineBoard> {
    return http.get<PipelineBoard>('/pipeline/board', { params }).then(r => r.data)
  },
  getBreakdown(projectId: number): Promise<PipelineBreakdown> {
    return http.get<PipelineBreakdown>(`/pipeline/${projectId}/breakdown`).then(r => r.data)
  },
  saveNote(
    projectId: number,
    data: {
      stage: string
      kind: 'self' | 'upstream'
      upstream_stage?: string | null
      promised_date?: string | null
      note?: string | null
    },
  ): Promise<PipelineStageNote> {
    return http.post<PipelineStageNote>(`/pipeline/${projectId}/note`, data).then(r => r.data)
  },
  urge(projectId: number, stage?: string): Promise<{ message: string }> {
    return http.post<{ message: string }>(`/pipeline/${projectId}/urge`, { stage }).then(r => r.data)
  },
  getConfig(): Promise<{ thresholds: Record<string, { yellow: number; red: number }>; labels: Record<string, string> }> {
    return http.get('/pipeline/config').then(r => r.data)
  },
  saveConfig(thresholds: Record<string, { yellow: number; red: number }>): Promise<{ message: string }> {
    return http.put<{ message: string }>('/pipeline/config', { thresholds }).then(r => r.data)
  },
}
