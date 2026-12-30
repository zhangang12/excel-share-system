<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import logoUrl from '@/assets/logo.png'
import { ElMessage, ElMessageBox, ElNotification } from 'element-plus'
import {
  Fold, Expand, ArrowLeft, Timer,
  FolderOpened, User, OfficeBuilding, Document, DataLine,
  Key, SwitchButton, Grid, Lock, Refresh,
  Suitcase, EditPen, Lightning, SetUp, Scissor, ShoppingCart,
  Box, Van, Money, Service, TrendCharts, Bell, Stamp, ChatDotRound, ChatLineRound,
  Aim, Checked, Collection, Avatar, MagicStick, Monitor, CircleCheck, Connection,
} from '@element-plus/icons-vue'
import { messagesApi } from '@/api/messages'
import { userFeedbackApi } from '@/api/userFeedback'
import HelperFloating from '@/components/HelperFloating.vue'
import ManagementTodoFloating from '@/components/ManagementTodoFloating.vue'
import PipelineTopBar from '@/components/PipelineTopBar.vue'
import { useIdleLogout, clearIdleLogoutNotice } from '@/composables/useIdleLogout'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

// 🆕 v3：新增部门菜单的图标映射（菜单本体由后端 /api/auth/menus 下发）
const MENU_ICONS: Record<string, any> = {
  sales: Suitcase, leads: Aim, design: EditPen, electric: Lightning, produce: SetUp,
  quality: CircleCheck,
  sheet: Scissor, purchase: ShoppingCart, warehouse: Box, logistics: Van,
  pipeline: Connection,
  finance: Money, aftersales: Service, report: TrendCharts, messages: Bell,
  approve: Stamp, wxbind: ChatDotRound, 'user-feedback': ChatLineRound, oa: Checked,
  hr: Avatar,   // 🆕 人事部
  agent: MagicStick,   // 🆕 AI 助手（只读问数，全员可见；数据域按菜单门控）
  desktop: Monitor,    // 🆕 桌面端在线版本统计
  'gate-config': Key,  // 🆕 外网登录闸门配置
}
const ADMIN_EXTRA = ['approve', 'wxbind', 'user-feedback', 'desktop', 'gate-config']
// 业务部门菜单（排除 messages 单独放底部、管理组的归管理组）
const bizMenus = computed(() =>
  auth.deptMenus.filter(m => !['messages', ...ADMIN_EXTRA].includes(m.key)))
const adminExtraMenus = computed(() =>
  auth.deptMenus.filter(m => ADMIN_EXTRA.includes(m.key)))

// 🆕 未读消息角标（轻量轮询，60s）
const unread = ref(0)
let unreadTimer: number | undefined
async function refreshUnread() {
  if (!auth.isLoggedIn || !auth.hasMenu('messages')) return
  try { unread.value = await messagesApi.unreadCount() } catch { /* 静默 */ }
}
// 🆕 消息中心标已读后即时清零角标（监听 MessagesView 派发的事件，免等 60s 轮询）
function onMessagesRead() { unread.value = 0 }

// 🆕 登录后检查用户反馈的「处理意见回复」，右下角弹窗提醒查看
async function checkFeedbackReplies() {
  if (!auth.isLoggedIn) return
  try {
    const rows = await userFeedbackApi.myUnreadReplies()
    if (!rows.length) return
    const n = ElNotification({
      title: '反馈处理回复',
      message: `您有 ${rows.length} 条反馈已收到处理意见回复，点击查看`,
      type: 'success',
      position: 'bottom-right',
      duration: 0,
      onClick: () => { window.dispatchEvent(new Event('pms:open-my-feedback')); n.close() },
    })
  } catch { /* 静默 */ }
}

const collapsed = ref(localStorage.getItem('pms_sidebar_collapsed') === '1')
function toggleCollapse() {
  collapsed.value = !collapsed.value
  localStorage.setItem('pms_sidebar_collapsed', collapsed.value ? '1' : '0')
}

const activeKey = computed(() => route.name as string)
function go(name: string) { router.push({ name }) }

// 🆕 #487：从「输送线看板」点进分项业务页后，顶部显示返回条，一键回到原输送线并恢复展开
const fromPipeline = computed(() =>
  route.query.from === 'pipeline' && route.name !== 'pipeline' && route.name !== 'pipeline-screen',
)
const pipelineBackCode = computed(() =>
  typeof route.query.pcode === 'string' ? route.query.pcode : '',
)
function backToPipeline() {
  const query: Record<string, string> = {}
  if (typeof route.query.pid === 'string' && route.query.pid) query.open = route.query.pid
  if (typeof route.query.ptab === 'string' && route.query.ptab) query.tab = route.query.ptab
  if (route.query.pspare === '1') query.spare = '1'
  router.push({ path: '/pipeline', query })
}

async function logout() {
  clearIdleLogoutNotice()
  await auth.logout()
  router.push('/login')
}

// 用户首字母（头像）
const initials = computed(() => {
  const n = auth.user?.full_name || auth.user?.username || '?'
  return n.charAt(0).toUpperCase()
})

// 改密对话框
const changePwdVisible = ref(false)
const pwdForm = ref({ old: '', new1: '', new2: '' })
const pwdLoading = ref(false)

// 🆕 无操作自动退出（按个人配置，默认 30 分钟，退出前 60 秒倒计时提醒）
const {
  idleMinutes,
  warningVisible: idleWarnVisible,
  remainingSeconds: idleWarnRemain,
  warnTotalSeconds: idleWarnTotal,
  savingTimeout: idleSaving,
  keepAlive: keepIdleAlive,
  logoutNow: idleLogoutNow,
  saveIdleTimeout,
} = useIdleLogout()

const IDLE_PRESETS = [
  { label: '15 分钟', value: 15 },
  { label: '30 分钟（默认）', value: 30 },
  { label: '60 分钟', value: 60 },
  { label: '120 分钟', value: 120 },
  { label: '240 分钟', value: 240 },
]
const idleDialogVisible = ref(false)
const idleFormEnabled = ref(true)
const idleFormMinutes = ref(30)

const idleTooltip = computed(() =>
  idleMinutes.value > 0
    ? `无操作自动退出：${idleMinutes.value} 分钟（点击设置）`
    : '无操作自动退出：已关闭（点击设置）',
)
const idleWarnPct = computed(() => {
  const total = Math.max(1, idleWarnTotal.value)
  return Math.max(0, Math.min(100, Math.round((idleWarnRemain.value / total) * 100)))
})

function openIdleSettings() {
  idleFormEnabled.value = idleMinutes.value > 0
  idleFormMinutes.value = idleMinutes.value > 0 ? idleMinutes.value : 30
  idleDialogVisible.value = true
}

async function submitIdleSettings() {
  const target = idleFormEnabled.value ? Math.max(1, Math.min(480, Math.round(idleFormMinutes.value || 30))) : 0
  const ok = await saveIdleTimeout(target)
  if (ok) idleDialogVisible.value = false
}

// 🆕 桌面端：主动检查更新（浏览器端 pmsDesktop 为 undefined，按钮不渲染）
const desktop = window.pmsDesktop
const updateChecking = ref(false)
function checkDesktopUpdate() {
  if (!desktop?.checkUpdate || updateChecking.value) return
  updateChecking.value = true
  ElMessage.info('正在检查更新…')
  desktop.checkUpdate()
}

// 🆕 反馈#360（赵仁辉）：「下载有问题，不知道下载到哪里了」。
//   客户端其实一直有固定的下载目录，也弹了系统通知——但：
//   ① Windows 通知被静音/免打扰时，那条通知等于不存在，人只看到"点了没反应"；
//   ② 改下载位置的入口在**菜单栏**里，而窗口是 autoHideMenuBar，菜单根本看不见。
//   所以这里做两件事：下完在应用内弹提示（带「打开文件夹」），
//   以及把「下载位置」搬到左下角，跟改密码/退出放一起。
const downloadDir = ref('')
function openDownloadFolder(p: string) { desktop?.showInFolder?.(p) }
async function changeDownloadDir() {
  if (!desktop?.pickDownloadDir) return
  const dir = await desktop.pickDownloadDir()
  if (dir) { downloadDir.value = dir; ElMessage.success(`下载位置已改为 ${dir}`) }
}

async function submitChangePwd() {
  if (!pwdForm.value.old || !pwdForm.value.new1) {
    ElMessage.warning('请填写完整'); return
  }
  if (pwdForm.value.new1 !== pwdForm.value.new2) {
    ElMessage.warning('两次新密码不一致'); return
  }
  if (pwdForm.value.new1.length < 6) {
    ElMessage.warning('新密码至少 6 位'); return
  }
  pwdLoading.value = true
  try {
    await auth.changePassword(pwdForm.value.old, pwdForm.value.new1)
    ElMessage.success('密码已修改')
    changePwdVisible.value = false
    pwdForm.value = { old: '', new1: '', new2: '' }
  } finally {
    pwdLoading.value = false
  }
}

onMounted(async () => {
  if (auth.isLoggedIn && !auth.user) await auth.fetchMe()
  if (auth.mustChangePassword) {
    ElMessageBox.alert('为了账号安全，首次登录请先修改密码', '强制改密', {
      confirmButtonText: '去修改', type: 'warning',
    }).then(() => { changePwdVisible.value = true })
  }
  // 🆕 v3：拉取可见菜单 + 未读消息轮询
  await auth.fetchMenus()
  refreshUnread()
  unreadTimer = window.setInterval(refreshUnread, 60_000)
  window.addEventListener('pms:messages-read', onMessagesRead)
  checkFeedbackReplies()   // 🆕 登录后提醒未读的反馈处理回复
  // 🆕 桌面端：订阅手动检查更新的状态回推（downloaded 时主进程会弹原生重启对话框，无需前端提示）
  desktop?.onUpdateStatus?.((s) => {
    if (s.status === 'available') ElMessage.info(`发现新版本 v${s.version}，正在后台下载…`)
    else if (s.status === 'not-available') ElMessage.success(`当前已是最新版本（v${desktop.version}）`)
    else if (s.status === 'error') ElMessage.error(s.message ? `检查更新失败：${s.message}` : '检查更新失败，请稍后再试')
    if (!['checking', 'available'].includes(s.status)) updateChecking.value = false
  })
  // 🆕 #360 下载完在应用内给反馈——不依赖系统通知
  desktop?.getDownloadDir?.().then(d => { downloadDir.value = d || '' }).catch(() => { /* 老客户端没有这个 IPC */ })
  desktop?.onDownloadDone?.((d) => {
    if (!d?.ok) { ElMessage.error(`下载失败：${d?.name || '文件'}`); return }
    downloadDir.value = d.dir || downloadDir.value
    ElNotification({
      title: '下载完成',
      dangerouslyUseHTMLString: true,
      message: `<div style="word-break:break-all">${escHtml(d.name)}</div>`
        + `<div style="color:var(--el-text-color-secondary);font-size:12px;margin-top:4px;word-break:break-all">${escHtml(d.dir)}</div>`
        + '<div style="margin-top:6px"><b style="cursor:pointer;color:var(--el-color-primary)" data-open="1">打开文件夹</b></div>',
      type: 'success',
      duration: 8000,
      onClick: () => openDownloadFolder(d.path),
    })
  })
})

// 通知里带的是文件名/路径，都是用户数据，拼进 HTML 前先转义
function escHtml(s: string) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c] as string))
}

onUnmounted(() => {
  if (unreadTimer) window.clearInterval(unreadTimer)
  window.removeEventListener('pms:messages-read', onMessagesRead)
})
</script>

<template>
  <div class="layout" :class="{ collapsed }">
    <aside class="sidebar">
      <!-- 顶部 brand + 折叠按钮 -->
      <div class="brand">
        <div class="brand-logo">
          <img :src="logoUrl" alt="同辉智能" />
        </div>
        <span v-if="!collapsed" class="brand-text">同辉项目管理</span>
        <button
          type="button"
          class="collapse-btn"
          @click.stop.prevent="toggleCollapse"
          :title="collapsed ? '展开' : '折叠'"
        >
          <el-icon v-if="collapsed"><Expand /></el-icon>
          <el-icon v-else><Fold /></el-icon>
        </button>
      </div>

      <!-- 导航 -->
      <nav>
        <a v-if="auth.hasMenu('catalog')" :class="{ active: activeKey === 'overview' }" @click="go('overview')">
          <el-icon class="nav-icon"><DataLine /></el-icon>
          <span v-if="!collapsed">项目目录</span>
        </a>
        <a v-if="auth.hasMenu('list')" :class="{ active: activeKey === 'projects' }" @click="go('projects')">
          <el-icon class="nav-icon"><FolderOpened /></el-icon>
          <span v-if="!collapsed">项目详单</span>
        </a>

        <!-- 🆕 v3 业务部门菜单（后端按角色下发） -->
        <a v-for="m in bizMenus" :key="m.key"
           :class="{ active: activeKey === m.key }" @click="go(m.key)">
          <el-icon class="nav-icon"><component :is="MENU_ICONS[m.key] || Grid" /></el-icon>
          <span v-if="!collapsed">{{ m.label }}</span>
        </a>

        <!-- 🆕 字典设置：按账号菜单配置可见（一级菜单由后端下发，不再无条件放开） -->
        <a v-if="auth.hasMenu('dict-admin')" :class="{ active: activeKey === 'dict-admin' }" @click="go('dict-admin')">
          <el-icon class="nav-icon"><Collection /></el-icon>
          <span v-if="!collapsed">字典设置</span>
        </a>

        <!-- 🆕 消息中心（带未读角标） -->
        <a v-if="auth.hasMenu('messages')"
           :class="{ active: activeKey === 'messages' }" @click="go('messages')">
          <el-icon class="nav-icon"><Bell /></el-icon>
          <span v-if="!collapsed">消息中心</span>
          <span v-if="unread > 0" class="nav-badge">{{ unread > 99 ? '99+' : unread }}</span>
        </a>

        <!-- 管理组：管理层全量；非管理层被按账号授予管理组菜单(如 hr 的企微绑定)时，仅显示已授权项 -->
        <template v-if="auth.isAdmin || adminExtraMenus.length">
          <div v-if="!collapsed" class="section-title">管理</div>
          <div v-else class="section-divider"></div>

          <a v-if="auth.hasMenu('admin-users')" :class="{ active: activeKey === 'admin-users' }" @click="go('admin-users')">
            <el-icon class="nav-icon"><User /></el-icon>
            <span v-if="!collapsed">用户</span>
          </a>
          <a v-if="auth.hasMenu('admin-perms')" :class="{ active: activeKey === 'admin-perms' }" @click="go('admin-perms')">
            <el-icon class="nav-icon"><Lock /></el-icon>
            <span v-if="!collapsed">权限管理</span>
          </a>
          <a v-if="auth.hasMenu('admin-audit')" :class="{ active: activeKey === 'admin-audit' }" @click="go('admin-audit')">
            <el-icon class="nav-icon"><Document /></el-icon>
            <span v-if="!collapsed">操作审计</span>
          </a>
          <!-- 字典设置在业务菜单区渲染（见上，hasMenu 驱动） -->
          <!-- 🆕 v3 管理组新菜单（导出审批/企微绑定） -->
          <a v-for="m in adminExtraMenus" :key="m.key"
             :class="{ active: activeKey === m.key }" @click="go(m.key)">
            <el-icon class="nav-icon"><component :is="MENU_ICONS[m.key] || Grid" /></el-icon>
            <span v-if="!collapsed">{{ m.label }}</span>
          </a>
        </template>
      </nav>

      <!-- 底部用户区 -->
      <div class="footer" :class="{ collapsed }">
        <div class="user-row">
          <div class="avatar">{{ initials }}</div>
          <div v-if="!collapsed" class="user-info">
            <div class="uname">{{ auth.user?.full_name || auth.user?.username }}</div>
            <div class="ubadges">
              <span v-for="rn in (auth.user?.role_names?.length ? auth.user.role_names : [auth.user?.role_name])"
                    :key="rn || ''" class="badge primary">{{ rn }}</span>
              </div>
          </div>
        </div>
        <div class="footer-actions" :class="{ collapsed }">
          <el-tooltip v-if="desktop" :content="`检查更新（当前 v${desktop.version}）`" placement="top">
            <button class="icon-btn" :disabled="updateChecking" @click="checkDesktopUpdate">
              <el-icon :class="{ 'is-loading': updateChecking }"><Refresh /></el-icon>
            </button>
          </el-tooltip>
          <!-- 🆕 #360：下载位置原来只在**菜单栏**里，而窗口 autoHideMenuBar，用户找不到 -->
          <el-tooltip v-if="desktop?.pickDownloadDir" placement="top"
                      :content="`下载位置：${downloadDir || '系统下载目录'}（点击更改）`">
            <button class="icon-btn" @click="changeDownloadDir">
              <el-icon><FolderOpened /></el-icon>
            </button>
          </el-tooltip>
          <el-tooltip :content="idleTooltip" placement="top">
            <button
              class="icon-btn"
              :class="{ active: idleMinutes > 0 }"
              aria-label="自动退出设置"
              @click="openIdleSettings"
            >
              <el-icon><Timer /></el-icon>
            </button>
          </el-tooltip>
          <el-tooltip content="修改密码" placement="top">
            <button class="icon-btn" @click="changePwdVisible = true">
              <el-icon><Key /></el-icon>
            </button>
          </el-tooltip>
          <el-tooltip content="退出登录" placement="top">
            <button class="icon-btn danger" @click="logout">
              <el-icon><SwitchButton /></el-icon>
            </button>
          </el-tooltip>
        </div>
      </div>
    </aside>

    <main class="main">
      <PipelineTopBar />
      <div v-if="fromPipeline" class="pipeline-back-bar">
        <button type="button" class="pipeline-back-btn" @click="backToPipeline">
          <el-icon><ArrowLeft /></el-icon>
          <span>返回输送线看板</span>
        </button>
        <span v-if="pipelineBackCode" class="pipeline-back-ctx">
          当前查看：<b>{{ pipelineBackCode }}</b> 关联分项
        </span>
      </div>
      <router-view />
    </main>

    <!-- 改密 -->
    <el-dialog
      v-model="changePwdVisible" title="修改密码" width="440px"
      :close-on-click-modal="!auth.mustChangePassword"
      :show-close="!auth.mustChangePassword">
      <el-form label-position="top">
        <el-form-item label="原密码">
          <el-input v-model="pwdForm.old" type="password" show-password size="large" />
        </el-form-item>
        <el-form-item label="新密码（至少 6 位）">
          <el-input v-model="pwdForm.new1" type="password" show-password size="large" />
        </el-form-item>
        <el-form-item label="再次输入新密码">
          <el-input v-model="pwdForm.new2" type="password" show-password size="large" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="changePwdVisible = false" :disabled="auth.mustChangePassword">取消</el-button>
        <el-button type="primary" :loading="pwdLoading" @click="submitChangePwd">确定</el-button>
      </template>
    </el-dialog>

    <!-- 🆕 无操作自动退出时长设置（按当前账号保存，跨设备同步） -->
    <el-dialog
      v-model="idleDialogVisible"
      title="无操作自动退出设置"
      width="460px"
      append-to-body
    >
      <div class="idle-cfg">
        <div class="idle-cfg-row">
          <div>
            <div class="idle-cfg-label">开启无操作自动退出</div>
            <div class="idle-cfg-sub">长时间离开电脑未操作时自动安全退出登录</div>
          </div>
          <el-switch v-model="idleFormEnabled" />
        </div>

        <template v-if="idleFormEnabled">
          <div class="idle-cfg-sec">
            <div class="idle-cfg-label">快捷选择</div>
            <div class="idle-presets">
              <button
                v-for="p in IDLE_PRESETS"
                :key="p.value"
                type="button"
                class="idle-preset-btn"
                :class="{ on: idleFormMinutes === p.value }"
                @click="idleFormMinutes = p.value"
              >
                {{ p.label }}
              </button>
            </div>
          </div>

          <div class="idle-cfg-sec">
            <div class="idle-cfg-label">自定义时长（1 ~ 480 分钟）</div>
            <div class="idle-custom-row">
              <el-input-number
                v-model="idleFormMinutes"
                :min="1"
                :max="480"
                :step="5"
                controls-position="right"
              />
              <span class="idle-unit">分钟无操作后自动退出</span>
            </div>
          </div>
        </template>

        <div class="idle-cfg-note">
          • 仅对电脑网页端与桌面客户端生效（自动豁免车间大屏与手机端）。<br />
          • 到达设定时长前 {{ Math.min(60, Math.floor(((idleFormEnabled ? idleFormMinutes : 30) * 60) / 2)) }} 秒会弹窗倒计时提醒，移动鼠标或点「继续使用」即取消。<br />
          • 设置随当前账号保存，更换电脑或浏览器登录同样生效。
        </div>
      </div>
      <template #footer>
        <el-button @click="idleDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="idleSaving" @click="submitIdleSettings">保存设置</el-button>
      </template>
    </el-dialog>

    <!-- 🆕 自动退出前 60 秒倒计时提醒 -->
    <el-dialog
      v-model="idleWarnVisible"
      title="即将自动退出登录"
      width="420px"
      class="idle-logout-dialog"
      append-to-body
      :close-on-click-modal="false"
      :close-on-press-escape="false"
      :show-close="false"
    >
      <div class="idle-warn-body">
        <div class="idle-warn-count">
          <span class="idle-warn-num">{{ idleWarnRemain }}</span>
          <span class="idle-warn-sec">秒</span>
        </div>
        <div class="idle-warn-msg">
          您已长时间未操作（设定 <b>{{ idleMinutes }} 分钟</b>），系统将在倒计时结束后自动安全退出。
        </div>
        <div class="idle-warn-bar">
          <span class="idle-warn-bar-fill" :style="{ width: idleWarnPct + '%' }"></span>
        </div>
        <div class="idle-warn-tip">在页面移动鼠标、按键或点击「继续使用」即可取消退出</div>
      </div>
      <template #footer>
        <el-button @click="idleLogoutNow('manual')">立即退出</el-button>
        <el-button type="primary" @click="keepIdleAlive(true)">继续使用</el-button>
      </template>
    </el-dialog>

    <!-- 🆕 全局用户反馈小助手。2026-09-15 老板定：右下角「反馈」按钮只对管理层显示；
         组件仍对所有人挂载，普通同事收到回复时登录弹窗的「查看」照样能打开「我的反馈」 -->
    <!-- 🆕 2026-09-29 反馈#441：反馈按钮默认仍只给管理层（老板 9/15 定），
         「用户管理」里给谁勾了「反馈入口」谁就也能看到 -->
    <HelperFloating :show-fab="auth.isAdmin || auth.hasMenu('feedback-entry')" />
    <!-- 🆕 管理层待办浮动挂件（全部人可见收件箱；管理层可下发/监控） -->
    <ManagementTodoFloating />
  </div>
</template>

<style scoped>
.layout { min-height: 100vh; }

.sidebar {
  position: fixed; top: 0; bottom: 0; left: 0;
  width: var(--sidebar-w);
  /* 🆕 卡片化V2：navy 竖向微渐变 + navy 色右缘投影，侧栏「浮」在页面上 */
  background: linear-gradient(175deg, #1b3049 0%, #16293f 45%, #122236 100%);
  color: var(--sidebar-text);
  display: flex; flex-direction: column;
  z-index: 100;
  transition: width .25s cubic-bezier(.4,0,.2,1);
  box-shadow: 4px 0 24px rgba(18,34,54,.35);
}
.layout.collapsed .sidebar { width: var(--sidebar-w-collapsed); }

/* Brand */
.brand {
  padding: 20px 16px 16px;
  display: flex; align-items: center; gap: 12px;
  border-bottom: 1px solid rgba(255,255,255,.06);
  overflow: hidden; white-space: nowrap;
  min-height: 76px;
}
.brand-logo {
  width: 38px; height: 38px; flex-shrink: 0;
  background: rgba(255,255,255,.08);
  border: 1px solid rgba(255,255,255,.12);
  border-radius: 10px;
  display: flex; align-items: center; justify-content: center;
  box-shadow: 0 4px 12px rgba(0,0,0,.25);
}
.brand-logo img { width: 28px; height: 28px; object-fit: contain; }
.brand-text {
  flex: 1;
  font-size: 17px; font-weight: 600; color: white;
  letter-spacing: .5px;
}

/* Collapse btn —— 放在 brand 内部，固定位置不漂移 */
.collapse-btn {
  flex-shrink: 0;
  width: 30px; height: 30px;
  background: rgba(255,255,255,.08);
  border: none;
  color: var(--sidebar-text-light);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  outline: none;
  transition: background .15s, color .15s;
}
.collapse-btn:hover { background: rgba(255,255,255,.16); color: white; }
.collapse-btn:active { background: rgba(255,255,255,.22); }
.collapse-btn .el-icon { font-size: 16px; }
.layout.collapsed .brand { padding: 20px 0; justify-content: center; }
.layout.collapsed .brand .collapse-btn {
  position: absolute; top: 80px;
  width: 28px; height: 28px;
  background: white; color: var(--text-2);
  box-shadow: 0 2px 8px rgba(0,0,0,.12);
  right: -14px;
}
.layout.collapsed .brand .collapse-btn:hover {
  background: var(--primary); color: var(--brand-navy);
}

/* Nav */
nav { flex: 1; overflow-y: auto; padding: 12px 12px; }
nav a {
  display: flex; align-items: center; gap: 12px;
  padding: 11px 14px;
  margin-bottom: 4px;
  color: var(--sidebar-text);
  font-size: 14px; font-weight: 500;
  cursor: pointer;
  white-space: nowrap; overflow: hidden;
  border-radius: 10px;
  transition: background .18s, color .18s, transform .12s;
}
/* 🆕 卡片化V2：hover 轻推 2px、按下回缩——给鼠标一个「碰到了」的手感 */
nav a:hover {
  background: var(--sidebar-bg-hover);
  color: var(--sidebar-text-active);
  transform: translateX(2px);
}
nav a:active { transform: translateX(2px) scale(.98); }
/* 选中态：金雾渐变圆片 + 顶部高光 + 自身投影（替代原来的左侧金条） */
nav a.active {
  background: linear-gradient(135deg, rgba(200,162,79,.22), rgba(200,162,79,.10));
  color: var(--sidebar-text-active);
  font-weight: 600;
  box-shadow: inset 0 1px 0 rgba(240,217,154,.25), 0 2px 8px rgba(0,0,0,.25);
}
.nav-icon { font-size: 18px !important; flex-shrink: 0; }

/* 🆕 v3 未读消息角标 */
.nav-badge {
  margin-left: auto;
  min-width: 18px; height: 18px; padding: 0 5px;
  background: #ef4444; color: #fff;
  font-size: 11px; font-weight: 700; line-height: 18px;
  text-align: center; border-radius: 9px;
}

.section-title {
  padding: 16px 16px 6px;
  font-size: 11px; color: var(--sidebar-text-light);
  text-transform: uppercase; letter-spacing: 1.2px;
  font-weight: 600;
}
.section-divider {
  margin: 12px 14px; border-top: 1px solid rgba(255,255,255,.08);
}

/* Footer */
.footer {
  padding: 16px;
  border-top: 1px solid rgba(255,255,255,.06);
}
.footer.collapsed { padding: 12px 8px; }
.user-row { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; }
.avatar {
  width: 38px; height: 38px; flex-shrink: 0;
  background: linear-gradient(135deg, #d8b45f 0%, #c8a24f 55%, #b8862f 100%);
  color: var(--brand-navy);
  border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  font-weight: 700; font-size: 15px;
}
.user-info { flex: 1; overflow: hidden; }
.uname {
  color: white; font-weight: 500; font-size: 14px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  margin-bottom: 3px;
}
.ubadges { display: flex; flex-wrap: wrap; gap: 4px; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 11px;
  background: var(--sidebar-bg-hover);
  color: var(--sidebar-text);
}
.badge.primary { background: rgba(200,162,79,.22); color: #f0d99a; }

.footer-actions { display: flex; gap: 8px; }
.footer-actions.collapsed { flex-direction: column; align-items: center; }
.icon-btn {
  flex: 1; padding: 8px;
  background: transparent;
  color: var(--sidebar-text-light);
  border: 1px solid rgba(255,255,255,.08);
  border-radius: var(--radius-sm);
  cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  font-size: 14px;
  transition: all .15s;
}
.footer-actions.collapsed .icon-btn { flex: none; width: 100%; }
.icon-btn:hover { background: var(--sidebar-bg-hover); color: white; }
.icon-btn.active { color: #f0d99a; border-color: rgba(200,162,79,.28); }
.icon-btn.danger:hover { background: rgba(239,68,68,.2); color: #f87171; }

/* Main */
.main {
  margin-left: var(--sidebar-w);
  min-height: 100vh;
  padding: 28px 32px;
  transition: margin-left .25s cubic-bezier(.4,0,.2,1);
}
.layout.collapsed .main { margin-left: var(--sidebar-w-collapsed); }
/* 🆕 卡片化V2：切菜单时页面轻淡入。不用 <transition>——多根视图会告警且不生效，
   这里靠「路由切换 = 视图根节点重新挂载」触发一次 CSS 动画，多根也各自淡入。
   ⚠️ 只准动 opacity，绝不能动 transform（2026-08-27 生产事故）：
   带 transform 的动画配 fill-mode:both，结束后浏览器保留的是插值出来的
   **单位矩阵 matrix(1,0,0,1,0,0)**——它不是 none，视图根从此永久成为
   position:fixed 的包含块，所有没 append-to-body 的弹窗连遮罩带本体
   都被困在内容区里（生产部报表弹窗遮罩只盖半屏就是它干的）。 */
.main > * { animation: pagefade .18s ease-out; }
@keyframes pagefade { from { opacity: 0; } to { opacity: 1; } }

/* 🆕 #487：输送线分项跳转后的全局返回条 */
.pipeline-back-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 14px;
  margin: 8px 0 14px;
  background: linear-gradient(90deg, #f3f6fb 0%, #faf8f2 100%);
  border: 1px solid #d9e1ec;
  border-left: 3px solid #c8a24f;
  border-radius: 10px;
}
.pipeline-back-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 14px;
  border: none;
  border-radius: 8px;
  background: #16293f;
  color: #f4e2b2;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition: background .15s, transform .1s;
}
.pipeline-back-btn:hover { background: #1f3957; color: #fff; }
.pipeline-back-btn:active { transform: scale(.98); }
.pipeline-back-ctx {
  font-size: 13px;
  color: #4b5563;
}
.pipeline-back-ctx b {
  color: #16293f;
  font-variant-numeric: tabular-nums;
}

/* 🆕 无操作自动退出设置 & 倒计时提醒弹窗 */
.idle-cfg { display: flex; flex-direction: column; gap: 16px; }
.idle-cfg-row {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 12px 14px; border-radius: 10px;
  background: #f8fafc; border: 1px solid #e5e7eb;
}
.idle-cfg-sec { display: flex; flex-direction: column; gap: 8px; }
.idle-cfg-label { font-size: 13.5px; font-weight: 600; color: #16293f; }
.idle-cfg-sub { font-size: 12px; color: #6b7280; margin-top: 2px; }
.idle-presets { display: flex; flex-wrap: wrap; gap: 8px; }
.idle-preset-btn {
  padding: 6px 12px; border-radius: 8px; font-size: 12.5px; font-weight: 500;
  border: 1px solid #d1d5db; background: #fff; color: #374151;
  cursor: pointer; transition: all .15s;
}
.idle-preset-btn:hover { border-color: #c8a24f; color: #16293f; }
.idle-preset-btn.on {
  background: #16293f; border-color: #16293f; color: #f4e2b2; font-weight: 600;
}
.idle-custom-row { display: flex; align-items: center; gap: 10px; }
.idle-unit { font-size: 13px; color: #4b5563; }
.idle-cfg-note {
  font-size: 12px; line-height: 1.75; color: #6b7280;
  padding: 10px 12px; border-radius: 8px;
  background: #faf8f2; border: 1px solid #ece3cc;
}

.idle-warn-body { text-align: center; padding: 6px 4px 2px; }
.idle-warn-count {
  display: inline-flex; align-items: baseline; justify-content: center; gap: 4px;
  min-width: 96px; padding: 10px 20px; margin-bottom: 14px;
  border-radius: 14px;
  background: linear-gradient(135deg, #16293f 0%, #203b5a 100%);
  color: #f4e2b2;
  font-variant-numeric: tabular-nums;
}
.idle-warn-num { font-size: 36px; font-weight: 700; line-height: 1; }
.idle-warn-sec { font-size: 14px; font-weight: 500; opacity: .85; }
.idle-warn-msg { font-size: 14px; line-height: 1.65; color: #1f2937; margin-bottom: 14px; }
.idle-warn-bar {
  height: 6px; border-radius: 999px; background: #e5e7eb; overflow: hidden; margin-bottom: 10px;
}
.idle-warn-bar-fill {
  display: block; height: 100%; border-radius: 999px;
  background: linear-gradient(90deg, #c8a24f, #d97706);
  transition: width .35s linear;
}
.idle-warn-tip { font-size: 12.5px; color: #6b7280; }

/* 小屏笔记本 / 平板：压缩主内容区边距，给表格腾空间 */
@media (max-height: 800px) {
  .main { padding: 12px 18px; }
}
@media (max-width: 1024px) {
  .main { padding: 14px 16px; }
}
</style>
