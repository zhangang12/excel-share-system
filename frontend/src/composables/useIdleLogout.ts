/**
 * 🆕 PC 网页端 & 桌面客户端：无操作自动退出登录（按用户配置，默认 30 分钟，退出前 60 秒倒计时提醒）。
 *
 * 设计要点：
 * - 仅挂载在 MainLayout.vue：天然覆盖所有 PC 业务页，天然豁免登录页、车间大屏（/pipeline/screen）与独立构建的手机 H5/APP；
 * - 只追踪真实用户交互（pointerdown / keydown / wheel / touchstart / input / mousemove），忽略后台 60s 轮询请求；
 * - 基于真实时间戳 Date.now() - lastActiveAt 判断（不累加 tick），电脑休眠/合盖唤醒后立即生效；
 * - 通过 localStorage 同步 lastActiveAt / 超时设置 / 登出事件，多标签页不会互相误踢，且任一页退出其余页同步回登录页；
 * - 退出前最后 60 秒（配置为 1 分钟时为最后 30 秒）弹窗倒计时提醒，移动鼠标（弹窗外）、按键、滚轮或点「继续使用」立即取消。
 */
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import { authApi } from '@/api/auth'

export const IDLE_DEFAULT_MINUTES = 30
export const IDLE_LAST_ACTIVE_KEY = 'pms_last_active_at'
export const IDLE_LOGOUT_NOTICE_KEY = 'pms_idle_logout_notice'

export interface IdleLogoutNotice {
  minutes: number
  at: number
}

export function touchIdleActivity(now = Date.now()): void {
  try {
    localStorage.setItem(IDLE_LAST_ACTIVE_KEY, String(now))
  } catch { /* 存储不可用不致命 */ }
}

export function clearIdleLogoutNotice(): void {
  try {
    localStorage.removeItem(IDLE_LOGOUT_NOTICE_KEY)
  } catch { /* ignore */ }
}

export function readIdleLogoutNotice(maxAgeMs = 15 * 60_000): IdleLogoutNotice | null {
  try {
    const raw = localStorage.getItem(IDLE_LOGOUT_NOTICE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<IdleLogoutNotice>
    if (!parsed || typeof parsed.minutes !== 'number' || typeof parsed.at !== 'number') return null
    if (Date.now() - parsed.at > maxAgeMs) {
      localStorage.removeItem(IDLE_LOGOUT_NOTICE_KEY)
      return null
    }
    return { minutes: parsed.minutes, at: parsed.at }
  } catch {
    return null
  }
}

function prefStorageKey(uid: number | undefined): string {
  return uid ? `pms_idle_minutes_${uid}` : 'pms_idle_minutes_cur'
}

function readCachedMinutes(uid: number | undefined): number {
  try {
    const raw = localStorage.getItem(prefStorageKey(uid))
    if (raw === null || raw === '') return IDLE_DEFAULT_MINUTES
    const n = Number(raw)
    if (!Number.isFinite(n) || n < 0) return IDLE_DEFAULT_MINUTES
    return Math.min(480, Math.floor(n))
  } catch {
    return IDLE_DEFAULT_MINUTES
  }
}

function writeCachedMinutes(uid: number | undefined, minutes: number): void {
  try {
    localStorage.setItem(prefStorageKey(uid), String(minutes))
  } catch { /* ignore */ }
}

function readLastActive(fallback: number): number {
  try {
    const raw = localStorage.getItem(IDLE_LAST_ACTIVE_KEY)
    if (!raw) return fallback
    const n = Number(raw)
    return Number.isFinite(n) && n > 0 ? n : fallback
  } catch {
    return fallback
  }
}

export function useIdleLogout() {
  const router = useRouter()
  const route = useRoute()
  const auth = useAuthStore()

  const idleMinutes = ref<number>(readCachedMinutes(auth.user?.id))
  const warningVisible = ref(false)
  const remainingSeconds = ref(60)
  const savingTimeout = ref(false)

  // 提醒总秒数（常规 60 秒；若用户设为 1 分钟则为 30 秒，留足操作空间）
  const warnTotalSeconds = computed(() => {
    if (idleMinutes.value <= 0) return 60
    return Math.min(60, Math.floor((idleMinutes.value * 60) / 2))
  })

  let lastActiveAt = readLastActive(Date.now())
  let lastThrottleWrite = 0
  let warningOpenedAt = 0
  let warnMouseAnchor: { x: number; y: number } | null = null
  let loggingOut = false
  let tickTimer: number | undefined
  let fetchedForUid: number | null = null

  function isExemptRoute(): boolean {
    return route.name === 'pipeline-screen' || route.name === 'login' || route.path === '/pipeline/screen'
  }

  function syncActiveNow(force = false) {
    const now = Date.now()
    lastActiveAt = now
    if (force || now - lastThrottleWrite >= 2000) {
      lastThrottleWrite = now
      touchIdleActivity(now)
    }
  }

  function keepAlive(showHint = false) {
    const wasWarn = warningVisible.value
    warningVisible.value = false
    warnMouseAnchor = null
    syncActiveNow(true)
    if (showHint && wasWarn) {
      ElMessage.success('已取消自动退出，重新开始计时')
    }
  }

  function logoutNow(reason: 'idle' | 'manual' = 'manual') {
    if (loggingOut) return
    loggingOut = true
    warningVisible.value = false
    warnMouseAnchor = null
    if (reason === 'idle') {
      try {
        localStorage.setItem(
          IDLE_LOGOUT_NOTICE_KEY,
          JSON.stringify({ minutes: idleMinutes.value, at: Date.now() }),
        )
      } catch { /* ignore */ }
    } else {
      clearIdleLogoutNotice()
    }
    auth.logout()
    router.replace(reason === 'idle' ? { name: 'login', query: { reason: 'idle' } } : { name: 'login' })
  }

  function checkIdle() {
    if (loggingOut || !auth.isLoggedIn || isExemptRoute()) {
      warningVisible.value = false
      return
    }
    if (idleMinutes.value <= 0) {
      warningVisible.value = false
      return
    }
    const now = Date.now()
    const lsLast = readLastActive(lastActiveAt)
    // 以 localStorage 为准（跨标签最新活跃时间），并允许外部更新测试/回拨
    lastActiveAt = lsLast
    const timeoutMs = idleMinutes.value * 60_000
    const warnMs = warnTotalSeconds.value * 1000
    const remainingMs = timeoutMs - (now - lastActiveAt)

    if (remainingMs <= 0) {
      logoutNow('idle')
      return
    }
    if (remainingMs <= warnMs) {
      if (!warningVisible.value) {
        warningVisible.value = true
        warningOpenedAt = now
        warnMouseAnchor = null
      }
      remainingSeconds.value = Math.max(1, Math.ceil(remainingMs / 1000))
    } else if (warningVisible.value) {
      // 其它标签页有操作刷新了活跃时间 → 本页自动收起提醒
      warningVisible.value = false
      warnMouseAnchor = null
    }
  }

  function isInsideWarningDialog(target: EventTarget | null): boolean {
    if (!target || !(target instanceof Element)) return false
    return !!target.closest('.idle-logout-dialog')
  }

  function onUserActivity(ev: Event) {
    if (loggingOut || !auth.isLoggedIn || isExemptRoute()) return
    if (warningVisible.value) {
      // 弹窗出现后短暂防抖，避免弹窗挂载瞬间合成事件误取消
      if (Date.now() - warningOpenedAt < 400) return
      if (ev.type === 'mousemove') {
        // 弹窗内部移动鼠标不自动取消，避免用户想去点「立即退出」时弹窗提前消失
        if (isInsideWarningDialog(ev.target)) return
        const me = ev as MouseEvent
        if (!warnMouseAnchor) {
          warnMouseAnchor = { x: me.clientX, y: me.clientY }
          return
        }
        if (Math.hypot(me.clientX - warnMouseAnchor.x, me.clientY - warnMouseAnchor.y) < 24) return
        keepAlive()
        return
      }
      if (ev.type === 'pointerdown' && isInsideWarningDialog(ev.target)) return
      keepAlive()
      return
    }
    syncActiveNow(false)
  }

  function onVisibilityOrFocus() {
    if (document.visibilityState === 'visible') {
      checkIdle()
    }
  }

  function onStorage(ev: StorageEvent) {
    if (ev.key === 'pms_token' && !ev.newValue && auth.isLoggedIn) {
      // 另一标签页触发退出（自动或手动）→ 本标签页同步回登录页
      loggingOut = true
      warningVisible.value = false
      auth.token = ''
      auth.user = null
      auth.menus = null
      const notice = readIdleLogoutNotice()
      router.replace(notice ? { name: 'login', query: { reason: 'idle' } } : { name: 'login' })
      return
    }
    if (ev.key === IDLE_LAST_ACTIVE_KEY && ev.newValue) {
      const n = Number(ev.newValue)
      if (Number.isFinite(n) && n > 0) {
        lastActiveAt = n
        checkIdle()
      }
      return
    }
    if (ev.key === prefStorageKey(auth.user?.id) && ev.newValue !== null) {
      const n = Number(ev.newValue)
      if (Number.isFinite(n) && n >= 0) {
        idleMinutes.value = Math.min(480, Math.floor(n))
        checkIdle()
      }
    }
  }

  async function loadIdleTimeout(force = false) {
    if (!auth.isLoggedIn) return
    const uid = auth.user?.id ?? 0
    if (!force && uid && fetchedForUid === uid) return
    idleMinutes.value = readCachedMinutes(auth.user?.id)
    try {
      const res = await authApi.getIdleTimeout()
      idleMinutes.value = res.idle_logout_minutes
      writeCachedMinutes(auth.user?.id, res.idle_logout_minutes)
      if (uid) fetchedForUid = uid
      checkIdle()
    } catch {
      /* 接口失败沿用本地缓存或默认 30 分钟，不阻塞页面 */
    }
  }

  async function saveIdleTimeout(minutes: number): Promise<boolean> {
    const clean = Math.max(0, Math.min(480, Math.round(minutes)))
    savingTimeout.value = true
    try {
      const res = await authApi.setIdleTimeout(clean)
      idleMinutes.value = res.idle_logout_minutes
      writeCachedMinutes(auth.user?.id, res.idle_logout_minutes)
      keepAlive(false)
      ElMessage.success(
        res.idle_logout_minutes === 0
          ? '已关闭无操作自动退出'
          : `已保存：无操作 ${res.idle_logout_minutes} 分钟后自动退出`,
      )
      return true
    } catch {
      return false
    } finally {
      savingTimeout.value = false
    }
  }

  const EVENTS: (keyof WindowEventMap)[] = [
    'pointerdown', 'keydown', 'wheel', 'touchstart', 'input', 'mousemove',
  ]

  watch(() => auth.user?.id, (uid) => {
    if (uid) loadIdleTimeout(false)
  }, { immediate: true })

  onMounted(() => {
    // 首次升级无历史记录时初始化当前时间，避免老用户一刷新就被误踢
    if (!localStorage.getItem(IDLE_LAST_ACTIVE_KEY)) {
      touchIdleActivity(Date.now())
    }
    lastActiveAt = readLastActive(Date.now())
    for (const evt of EVENTS) {
      window.addEventListener(evt, onUserActivity, { passive: true, capture: true })
    }
    document.addEventListener('visibilitychange', onVisibilityOrFocus)
    window.addEventListener('focus', onVisibilityOrFocus)
    window.addEventListener('storage', onStorage)
    tickTimer = window.setInterval(checkIdle, 1000)
    loadIdleTimeout(false)
    checkIdle()
  })

  onUnmounted(() => {
    for (const evt of EVENTS) {
      window.removeEventListener(evt, onUserActivity, true)
    }
    document.removeEventListener('visibilitychange', onVisibilityOrFocus)
    window.removeEventListener('focus', onVisibilityOrFocus)
    window.removeEventListener('storage', onStorage)
    if (tickTimer) window.clearInterval(tickTimer)
  })

  return {
    idleMinutes,
    warningVisible,
    remainingSeconds,
    warnTotalSeconds,
    savingTimeout,
    keepAlive,
    logoutNow,
    loadIdleTimeout,
    saveIdleTimeout,
  }
}
