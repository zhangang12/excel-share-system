import { http } from './index'
import type { Project, ProjectMember } from '@/types'

export const projectsApi = {
  list: (q?: string, status?: string, year?: string) => {
    const params: Record<string, string> = {}
    if (q) params.q = q
    if (status) params.status = status
    if (year) params.year = year
    return http.get<Project[]>('/projects', { params }).then(r => r.data)
  },
  get: (id: number) => http.get<Project>(`/projects/${id}`).then(r => r.data),
  create: (data: { code: string; name: string; description?: string; status?: string; manager_id?: number | null }) =>
    http.post<Project>('/projects', data).then(r => r.data),
  update: (id: number, data: Partial<Project> & { expected_name?: string }) =>
    http.put<Project>(`/projects/${id}`, data).then(r => r.data),
  remove: (id: number) =>
    http.delete<{ message: string }>(`/projects/${id}`).then(r => r.data),
  voidSpare: (id: number) =>
    http.post<{ message: string }>(`/projects/${id}/void-spare`).then(r => r.data),

  // 更新项目头表单个字段（数量 / 销售 / 设计师 / 电器 / 下单日期 / 交货日期 / 制表日期）
  // is_overview=true → 写到 __o__<key>（一览独立存储），与项目详情完全解耦
  updateHeaderCell: (id: number, key: string, value: string | null, is_overview = false) =>
    http.put<{ message: string }>(`/projects/${id}/header-cell`, { key, value, is_overview })
      .then(r => r.data),

  // 成员
  listMembers: (id: number) =>
    http.get<ProjectMember[]>(`/projects/${id}/members`).then(r => r.data),
  addMember: (id: number, user_id: number, permission: 'edit'|'view') =>
    http.post<ProjectMember>(`/projects/${id}/members`, { user_id, permission }).then(r => r.data),
  addMembersBatch: (id: number, user_ids: number[], permission: 'edit'|'view') =>
    http.post<ProjectMember[]>(`/projects/${id}/members/batch`,
      { user_ids, permission }).then(r => r.data),
  updateMember: (id: number, mid: number, permission: 'edit'|'view') =>
    http.put<ProjectMember>(`/projects/${id}/members/${mid}`, { user_id: 0, permission }).then(r => r.data),
  removeMember: (id: number, mid: number) =>
    http.delete<{ message: string }>(`/projects/${id}/members/${mid}`).then(r => r.data),
}
