import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { authApi, type MenuItem } from '@/api/auth'
import type { User } from '@/types'

// 🆕 2026-08-29 王利利白屏事故：localStorage 里被写进了字符串 "undefined"
//   （JSON.stringify(undefined) 返回 undefined，setItem 把它强转成 "undefined" 存进去——
//   断网时接口数据没到手就存，正好踩中），而这里是**全应用最先执行的代码**，
//   JSON.parse 一炸 store 初始化就死，Vue 挂载不了 = 整窗白屏，清缓存重装都救不回。
//   读写两头都设防：读到解析不了的一律当没有并顺手清掉；写 undefined/null 改为删 key。
function lsGetJson<T>(key: string): T | null {
  try {
    const v = localStorage.getItem(key)
    if (!v || v === 'undefined' || v === 'null') return null
    return JSON.parse(v) as T
  } catch {
    try { localStorage.removeItem(key) } catch { /* 清不掉也别拦启动 */ }
    return null
  }
}
export function lsSetJson(key: string, val: unknown): void {
  try {
    if (val === undefined || val === null) localStorage.removeItem(key)
    else localStorage.setItem(key, JSON.stringify(val))
  } catch { /* 存储满/被禁不致命 */ }
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string>(localStorage.getItem('pms_token') || '')
  const user = ref<User | null>(lsGetJson<User>('pms_user'))
  // 🆕 v3：后端下发的可见菜单（null=尚未加载，此时按老默认渲染避免闪烁）
  const menus = ref<MenuItem[] | null>(lsGetJson<MenuItem[]>('pms_menus'))
  const canViewDetail = ref<boolean>(
    localStorage.getItem('pms_can_view_detail') !== '0',
  )

  const isLoggedIn = computed(() => !!token.value)

  // 🆕 多角色：用户全部角色 code（含锚点，去重）
  function roleCodes(): string[] {
    const u = user.value
    if (!u) return []
    const set = new Set<string>(u.role_codes || [])
    if (u.role_code) set.add(u.role_code)
    return [...set]
  }
  // 🆕 是否拥有 codes 中任一角色（并集判断）——前端按钮显隐统一走它
  function hasRole(...codes: string[]): boolean {
    const mine = new Set(roleCodes())
    return codes.some((c) => mine.has(c))
  }

  const isAdmin = computed(() => hasRole('admin', 'manager'))

  // 🆕 #7 二级菜单(tab)按账号授权：某 tab 是否对当前账号隐藏。管理层不受限(始终可见)。
  //   key 形如 "finance:pay_payment"（menuKey:tabName）。
  function tabHidden(menuKey: string, tabName: string): boolean {
    if (hasRole('admin', 'manager')) return false
    return (user.value?.hidden_tabs || []).includes(`${menuKey}:${tabName}`)
  }
  function tabVisible(menuKey: string, tabName: string): boolean { return !tabHidden(menuKey, tabName) }
  const mustChangePassword = computed(() => !!user.value?.password_must_change)

  // 🆕 是否可见某菜单：菜单未加载时 catalog/list 按老默认放行（老角色无感知）
  function hasMenu(key: string): boolean {
    if (menus.value === null) return key === 'catalog' || key === 'list'
    return menus.value.some((m) => m.key === key)
  }

  // 🆕 业务部门菜单（新增模块；排除老的 catalog/list 与管理组）
  const deptMenus = computed<MenuItem[]>(() => {
    if (!menus.value) return []
    // 🆕 2026-09-29 'feedback-entry' / 'todo-send' 是功能开关不是页面（见后端 menus.CAPABILITY_KEYS），侧栏跳过
    const skip = new Set(['catalog', 'list', 'admin-users', 'admin-perms', 'admin-audit', 'dict-admin',
                          'feedback-entry', 'todo-send'])
    return menus.value.filter((m) => !skip.has(m.key))
  })

  async function fetchMenus() {
    if (!token.value) return
    try {
      const resp = await authApi.menus()
      menus.value = resp.menus
      canViewDetail.value = resp.can_view_detail
      lsSetJson('pms_menus', resp.menus)
      localStorage.setItem('pms_can_view_detail', resp.can_view_detail ? '1' : '0')
    } catch { /* 接口失败保持现状（老默认），不阻塞页面 */ }
  }

  async function login(username: string, password: string) {
    const resp = await authApi.login(username, password)
    token.value = resp.access_token
    user.value = resp.user
    localStorage.setItem('pms_token', resp.access_token)
    lsSetJson('pms_user', resp.user)
    localStorage.setItem('pms_last_active_at', String(Date.now()))
    localStorage.removeItem('pms_idle_logout_notice')
    menus.value = null  // 🆕 切换账号清菜单缓存，登录后重新拉取
    localStorage.removeItem('pms_menus')
    await fetchMenus()
  }

  async function fetchMe() {
    if (!token.value) return null
    try {
      const me = await authApi.me()
      user.value = me
      lsSetJson('pms_user', me)
      return me
    } catch {
      logout()
      return null
    }
  }

  async function changePassword(oldPwd: string, newPwd: string) {
    await authApi.changePassword(oldPwd, newPwd)
    if (user.value) {
      user.value.password_must_change = false
      lsSetJson('pms_user', user.value)
    }
  }

  function logout() {
    const oldToken = token.value || localStorage.getItem('pms_token') || ''
    token.value = ''
    user.value = null
    menus.value = null
    localStorage.removeItem('pms_token')
    localStorage.removeItem('pms_user')
    localStorage.removeItem('pms_menus')
    localStorage.removeItem('pms_can_view_detail')
    // 用退出前快照的 token 通知后端，避免先清 localStorage 导致 /auth/logout 无头触发 401
    if (oldToken) {
      authApi.logout(oldToken).catch(() => { /* ignore */ })
    }
  }

  return { token, user, isLoggedIn, isAdmin, mustChangePassword,
           menus, canViewDetail, hasMenu, deptMenus, fetchMenus,
           hasRole, roleCodes, tabHidden, tabVisible,
           login, fetchMe, changePassword, logout }
})
