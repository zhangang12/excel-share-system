import { createRouter, createWebHistory, createWebHashHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const router = createRouter({
  // 桌面客户端（file:// 加载，构建时注入 VITE_API_BASE）必须用 hash 模式：
  // file:// 下初始 URL 是磁盘路径，HTML5 history 匹配不到任何路由会白屏；
  // 浏览器/docker 构建保持 history 模式不变。
  history: import.meta.env.VITE_API_BASE ? createWebHashHistory() : createWebHistory(),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: () => import('@/views/LoginView.vue'),
      meta: { public: true },
    },
    {
      path: '/',
      component: () => import('@/layouts/MainLayout.vue'),
      redirect: '/overview',
      children: [
        {
          path: 'projects',
          name: 'projects',
          component: () => import('@/views/ProjectsView.vue'),
        },
        {
          path: 'overview',
          name: 'overview',
          component: () => import('@/views/OverviewView.vue'),
        },
        {
          path: 'projects/:id',
          name: 'project-detail',
          component: () => import('@/views/ProjectDetailView.vue'),
        },
        {
          path: 'admin/users',
          name: 'admin-users',
          component: () => import('@/views/admin/UsersView.vue'),
          // 用户管理对 admin 和 manager 开放（admin 用户已被后端过滤掉）
        },
        {
          path: 'admin/permissions',
          name: 'admin-perms',
          component: () => import('@/views/admin/PermissionMatrixView.vue'),
          // admin 和 manager 都能访问，不用 requireAdmin
        },
        {
          path: 'admin/audit',
          name: 'admin-audit',
          component: () => import('@/views/admin/AuditView.vue'),
          // admin 和 manager 都能访问（后端 /api/admin/audit 用 require_admin_or_manager）
        },
        {
          path: 'admin/dict',
          name: 'dict-admin',
          component: () => import('@/views/admin/DictSettingsView.vue'),
          // 🆕 字典设置：admin+manager；物料类别/单位/材质/供应商分类/订单编号
        },
        // ===== 🆕 v3 增量模块路由（菜单可见性由后端 /api/auth/menus 决定，meta.menuKey 守卫） =====
        {
          path: 'messages',
          name: 'messages',
          component: () => import('@/views/MessagesView.vue'),
          meta: { menuKey: 'messages' },
        },
        {
          path: 'admin/wxbind',
          name: 'wxbind',
          component: () => import('@/views/admin/WxBindView.vue'),
          meta: { menuKey: 'wxbind' },
        },
        // 🆕 部门工作台（设计/电工/生产共用一个视图，按路由名区分部门）
        ...(['design', 'electric', 'produce'] as string[]).map((key) => ({
          path: `dept/${key}`,
          name: key,
          component: () => import('@/views/DeptWorkbenchView.vue'),
          meta: { menuKey: key },
        })),
        {
          path: 'dept/quality',
          name: 'quality',
          component: () => import('@/views/QualityView.vue'),
          meta: { menuKey: 'quality' },
        },
        {
          path: 'sales',
          name: 'sales',
          component: () => import('@/views/SalesView.vue'),
          meta: { menuKey: 'sales' },
        },
        {
          path: 'sales-leads',
          name: 'leads',
          component: () => import('@/views/SalesLeadsView.vue'),
          meta: { menuKey: 'leads' },
        },
        {
          path: 'logistics',
          name: 'logistics',
          component: () => import('@/views/LogisticsView.vue'),
          meta: { menuKey: 'logistics' },
        },
        {
          path: 'pipeline',
          name: 'pipeline',
          component: () => import('@/views/PipelineView.vue'),
          meta: { menuKey: 'pipeline' },
        },
        {
          path: 'sheet',
          name: 'sheet',
          component: () => import('@/views/SheetMetalView.vue'),
          meta: { menuKey: 'sheet' },
        },
        {
          path: 'purchase',
          redirect: '/purchase-mgmt',
        },
        {
          path: 'purchase-mgmt',
          name: 'purchase_mgmt',
          component: () => import('@/views/PurchaseMgmtView.vue'),
          meta: { menuKey: 'purchase_mgmt' },
        },
        {
          path: 'finance',
          name: 'finance',
          component: () => import('@/views/FinanceView.vue'),
          meta: { menuKey: 'finance' },
        },
        {
          path: 'aftersales',
          name: 'aftersales',
          component: () => import('@/views/AfterSalesView.vue'),
          meta: { menuKey: 'aftersales' },
        },
        {
          path: 'hr',
          name: 'hr',
          component: () => import('@/views/HrView.vue'),
          meta: { menuKey: 'hr' },   // 🆕 人事部一期
        },
        {
          path: 'report',
          name: 'report',
          component: () => import('@/views/ReportView.vue'),
          meta: { menuKey: 'report' },
        },
        {
          path: 'warehouse',
          name: 'warehouse',
          component: () => import('@/views/WarehouseView.vue'),
          meta: { menuKey: 'warehouse' },
        },
        {
          path: 'oa',
          name: 'oa',
          component: () => import('@/views/OaView.vue'),
          meta: { menuKey: 'oa' },
        },
        {
          path: 'admin/approve',
          name: 'approve',
          component: () => import('@/views/admin/ApproveView.vue'),
          meta: { menuKey: 'approve' },
        },
        {
          path: 'admin/user-feedback',
          name: 'user-feedback',  // 与 menuKey 一致以便 MainLayout.go('user-feedback') 直接跳
          component: () => import('@/views/admin/UserFeedbackView.vue'),
          meta: { menuKey: 'user-feedback' },
        },
        {
          path: 'agent',
          name: 'agent',  // 🆕 Agent 助手（只读问数 POC）；菜单 key=agent，仅 admin/manager 下发
          component: () => import('@/views/AgentView.vue'),
          meta: { menuKey: 'agent' },
        },
        {
          path: 'admin/desktop',
          name: 'desktop',  // 🆕 桌面端在线版本统计（只读）；菜单 key=desktop，仅 admin/manager 下发
          component: () => import('@/views/admin/DesktopClientsPage.vue'),
          meta: { menuKey: 'desktop' },
        },
        {
          path: 'admin/gate-config',
          name: 'gate-config',  // 🆕 外网登录验证码闸门配置；菜单 key=gate-config，仅 admin/manager 下发
          component: () => import('@/views/admin/GateConfigView.vue'),
          meta: { menuKey: 'gate-config' },
        },
      ],
    },
    {
      path: '/pipeline/screen',
      name: 'pipeline-screen',
      component: () => import('@/views/PipelineScreenView.vue'),
      meta: { menuKey: 'pipeline' },
    },
  ],
})

router.beforeEach((to) => {
  const auth = useAuthStore()
  if (to.meta.public) return true
  if (!auth.isLoggedIn) return { name: 'login' }
  if (to.meta.requireAdmin && !auth.isAdmin) return { name: 'overview' }
  // 🆕 v3 菜单级守卫：菜单已加载且目标菜单不可见 → 跳第一个可见菜单
  const mk = to.meta.menuKey as string | undefined
  if (mk && auth.menus !== null && !auth.hasMenu(mk)) {
    return fallbackRoute(auth)
  }
  // 🆕 v3 详单闸门：无详单权限不可进项目详情/详单页
  if ((to.name === 'project-detail' || to.name === 'projects')
      && auth.menus !== null && !auth.canViewDetail) {
    return fallbackRoute(auth)
  }
  // 🆕 反馈#208：概览=项目目录页，无 catalog 菜单者(如纯人事/售后)不落在概览，跳其首个可见菜单
  if (to.name === 'overview' && auth.menus !== null && !auth.hasMenu('catalog')) {
    return fallbackRoute(auth)
  }
  return true
})

// 无权访问时跳到第一个可见菜单（仿原型 render 兜底）
function fallbackRoute(auth: ReturnType<typeof useAuthStore>) {
  const first = auth.menus?.[0]?.key
  if (!first) return { name: 'overview' }
  if (first === 'catalog') return { name: 'overview' }
  if (first === 'list') return { name: 'projects' }
  return { name: first }
}

export default router
