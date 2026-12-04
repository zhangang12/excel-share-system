import { http } from './index'

export interface QualityReport {
  id: number
  name: string
  uploaded_by: number | null
}

export interface QualityTask {
  task_id: number
  code: string
  name: string
  assembly_done_at: string | null
  quality_done_at: string | null
  quality_done_by: string | null
  reports: QualityReport[]
}

export const qualityApi = {
  list: () => http.get<QualityTask[]>('/quality/tasks').then(r => r.data),
  uploadReport: (taskId: number, file: File) => {
    const body = new FormData()
    body.append('biz_type', 'quality_report')
    body.append('biz_id', String(taskId))
    body.append('file', file)
    return http.post('/attachments', body)
  },
  removeReport: (id: number) => http.delete(`/attachments/${id}`),
  setDone: (taskId: number, done: boolean) =>
    http.post<{ message: string }>(`/quality/tasks/${taskId}/done`, { done }).then(r => r.data),
}
