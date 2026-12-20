<script setup lang="ts">
/**
 * 智能体门户（可定制）。
 *
 * 为什么要有这一页：只给一个对话框，等于逼所有人打字。手机上打字本来就烦，
 * 管理层更不会为了看个数去敲一行问题。门户把他常做的事摆成可点入口。
 *
 * 定制化：卡片配置按人存在服务端（user_settings.portal_tiles）。
 * 能摆什么由服务端目录说了算（原则三 能力可枚举）——用户只能挑选、排序，
 * 以及把自己常问的话沉淀成一张自定义卡；自定义卡本质只是一句预置提问，
 * 点下去仍走 /agent/chat，不会凭配置多出任何数据访问路径。
 */
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { http, errText } from './http'
import { toast, uiConfirm, uiPrompt, uiActions } from './ui'
import { clearSession, displayName } from './session'
import H5PipelineNoteSheet, { type H5PipelineItem } from './H5PipelineNoteSheet.vue'

interface Tile {
  key: string; label: string; desc?: string; glyph?: string
  tone?: string; q: string; custom?: boolean; kind?: string | null
  tool?: string | null; card?: string | null
}

const router = useRouter()
const pending = ref({ count: 0, amount_total: 0, blocked: 0 })
const tiles = ref<Tile[]>([])
const catalog = ref<Tile[]>([])
const limits = ref({ max_tiles: 12, max_label: 10, max_question: 120 })
const loading = ref(true)
// 今天该管的 3 件事：进来就看见，不用先想「该问什么」。
// 后端 /agent/briefing/me 已经排过序、带了「为什么是它」。
interface BriefItem { title: string; why: string; action: string; card: string; ref: number
  /** 没有 card 的条目（比如仓库缺料）点了要问什么。见 briefing.py 的 "ask" */
  ask?: string }
const brief = ref<{ items: BriefItem[]; rest: number } | null>(null)
// 🆕 首页第一条强制置顶：在制机器输送线（不可在「定制」里删除）
interface H5PipelineBoard {
  items: H5PipelineItem[]
  counts: { bad: number; warn: number; ok: number; total: number }
  mine_counts: { bad: number; warn: number; ok: number; total: number }
  pinned?: H5PipelineItem | null
  is_manager: boolean
}
const plBoard = ref<H5PipelineBoard | null>(null)
const plSheetOpen = ref(false)
const plSheetItem = ref<H5PipelineItem | null>(null)
const plSheetStage = ref<string | null>(null)
const plSheetKind = ref<'self' | 'upstream'>('self')

const PL_SEG_COLOR: Record<string, string> = {
  done: '#a7d8bf', ok: '#2A7A52', warn: '#A96A08', bad: '#C4362F', idle: '#cfd5dd',
}
const plShowCard = computed(() => {
  if (!plBoard.value || !plBoard.value.items.length) return false
  return plBoard.value.is_manager
    ? (plBoard.value.counts.bad + plBoard.value.counts.warn > 0 || plBoard.value.counts.total > 0)
    : (plBoard.value.mine_counts.total > 0 || plBoard.value.counts.bad > 0)
})
const plIsOwnerMode = computed(() =>
  Boolean(plBoard.value && !plBoard.value.is_manager && plBoard.value.mine_counts.total > 0),
)
const plCards = computed<H5PipelineItem[]>(() => {
  if (!plBoard.value) return []
  if (plIsOwnerMode.value) {
    return plBoard.value.items.filter(x => x.is_mine).slice(0, 2)
  }
  const urgent = plBoard.value.items.filter(x => x.level !== 'ok')
  return (urgent.length ? urgent : plBoard.value.items).slice(0, 3)
})
async function loadPipeline() {
  try {
    plBoard.value = (await http.get('/pipeline/board')).data
  } catch { /* 不拖垮首页 */ }
}
function openPlSheet(it: H5PipelineItem, kind: 'self' | 'upstream') {
  plSheetItem.value = it
  plSheetStage.value = !plBoard.value?.is_manager && it.my_stage ? it.my_stage : it.blocker_stage
  plSheetKind.value = kind
  plSheetOpen.value = true
}
const editing = ref(false)
const saving = ref(false)
const err = ref('')

const greet = computed(() => {
  const h = new Date().getHours()
  return h < 6 ? '夜里好' : h < 12 ? '早上好' : h < 18 ? '下午好' : '晚上好'
})
const amountText = computed(() =>
  '¥' + pending.value.amount_total.toLocaleString('zh-CN', { maximumFractionDigits: 0 }))

/** 审批卡单独渲染成大卡，不混在网格里 */
const approveTile = computed(() => tiles.value.find((t) => t.kind === 'approve'))
const gridTiles = computed(() => tiles.value.filter((t) => t.kind !== 'approve'))
/** 目录里还没摆上门户的 */
function openBrief(it: BriefItem) {
  // ⚠️ card 为 null 时不能照跳：H5ChatView 要求 card 是**非空串**才走卡片通道，
  //    跳过去等于什么也不发生 —— 首页「补货 ›」以前就是这么一个死链
  //    （2026-08-18 用户点出来的）。没有 card 就走对话，把问题带过去。
  if (it.card) return router.push({ path: '/chat', query: { card: it.card } })
  if (it.ask) return router.push({ name: 'chat', query: { q: it.ask } })
  router.push({ name: 'chat', query: { q: it.title } })
}

const addable = computed(() => {
  const on = new Set(tiles.value.map((t) => t.key))
  return catalog.value.filter((c) => !on.has(c.key))
})

async function load() {
  try {
    const [p, c, b] = await Promise.all([
      http.get('/agent/cards/pending').catch(() => ({ data: null })),
      http.get('/agent/portal'),
      // 简报挂了不能把整个首页拖垮，单独兜住
      http.get('/agent/briefing/me').catch(() => ({ data: null })),
    ])
    if (p.data) pending.value = { count: p.data.count, amount_total: p.data.amount_total, blocked: p.data.blocked }
    if (b.data && b.data.items?.length) brief.value = { items: b.data.items, rest: b.data.rest }
    tiles.value = c.data.tiles
    catalog.value = c.data.catalog
    limits.value = c.data.limits
  } catch (e: any) {
    err.value = errText(e, '门户加载失败')
  } finally { loading.value = false }
}

async function save() {
  saving.value = true; err.value = ''
  try {
    // 只回传 key 与自定义卡的 label/q，其余字段服务端会重新填，不用带
    const payload = tiles.value.map((t) =>
      t.custom ? { key: t.key, label: t.label, q: t.q, custom: true } : { key: t.key })
    const { data } = await http.put('/agent/portal', { tiles: payload })
    tiles.value = data.tiles
    editing.value = false
  } catch (e: any) { err.value = errText(e, '保存失败') } finally { saving.value = false }
}

async function reset() {
  if (!(await uiConfirm({ title: '恢复默认门户？', message: '你的自定义卡会被清掉。',
                          confirmText: '恢复默认', danger: true }))) return
  saving.value = true
  try {
    const { data } = await http.delete('/agent/portal')
    tiles.value = data.tiles
  } catch (e: any) { err.value = errText(e, '恢复失败') } finally { saving.value = false }
}

function addTile(c: Tile) {
  if (tiles.value.length >= limits.value.max_tiles) { err.value = `最多摆 ${limits.value.max_tiles} 张`; return }
  tiles.value.push({ ...c })
}
function removeTile(i: number) { tiles.value.splice(i, 1) }
function moveTile(i: number, d: number) {
  const j = i + d
  if (j < 0 || j >= tiles.value.length) return
  const [x] = tiles.value.splice(i, 1)
  tiles.value.splice(j, 0, x)
}
async function addCustom() {
  const label = (await uiPrompt({ title: '新卡片标题',
    placeholder: `${limits.value.max_label} 字以内`, required: true,
    maxlength: limits.value.max_label }))?.trim()
  if (!label) return
  const q = (await uiPrompt({ title: '点这张卡时要问的话', textarea: true,
    required: true, placeholder: '例如：这个月销售额多少？' }))?.trim()
  if (!q) return
  if (tiles.value.length >= limits.value.max_tiles) { err.value = `最多摆 ${limits.value.max_tiles} 张`; return }
  tiles.value.push({ key: `custom:new${Date.now()}`, label, q, custom: true, glyph: '问', tone: 'blue', desc: q })
}

/**
 * 有 card 的走卡片通道（能查也能动手）；其余走对话（LLM 流式）。
 * 直答那条通道保留但门户不用——绕过模型的话它就是个普通报表页。
 */
const ask = (t: Tile) => {
  if (editing.value) return
  const query: Record<string, string> = { q: t.q }
  if (t.card) query.card = t.card
  router.push({ name: 'chat', query })
}
const openChat = () => router.push({ name: 'chat' })
async function logout() {
  // 🆕 原来点一下 ··· 直接退出——误触就要重新登录，加一道确认
  if (!(await uiConfirm({ title: '退出登录？', confirmText: '退出', danger: true }))) return
  clearSession()
  router.replace('/login')
}
// 🆕 2026-09-23：「···」从「直接退出」改成两项菜单。
//   推广到全公司后手机是绝大多数人唯一的入口，改密码不能只有电脑上能做。
async function openMore() {
  const pick = await uiActions({
    title: displayName.value || '我',
    actions: [
      { key: 'pwd', label: '修改密码' },
      { key: 'out', label: '退出登录', danger: true },
    ],
  })
  if (pick === 'pwd') return router.push({ name: 'password' })
  if (pick === 'out') return logout()
}
// 🆕 #382 待办角标：只取个数，失败静默（首页不该因为一个角标报错）
// 2026-09-19 待办页对齐网页版后，角标口径也对齐：别人交办的 + 自己记的，合成一个数
// （业务 2026-08-12 在网页版拍过同样的板，见 ManagementTodoFloating）
const todoCount = ref(0)
async function loadTodoCount() {
  let n = 0
  try { n += (await http.get<{ count: number }>('/personal-todos/count')).data.count } catch { /* 静默 */ }
  try { n += (await http.get<{ count: number }>('/management-todos/mine/count')).data.count } catch { /* 静默 */ }
  todoCount.value = n
}

function refreshOnReturn() {
  // 🆕 切后台再回来 / 从别的页面返回：角标、待批数与置顶输送线悄悄刷新，不打扰
  if (document.visibilityState === 'visible') { loadTodoCount(); load(); loadPipeline() }
}
onMounted(() => {
  load(); loadTodoCount(); loadPipeline()
  document.addEventListener('visibilitychange', refreshOnReturn)
})
onUnmounted(() => document.removeEventListener('visibilitychange', refreshOnReturn))
</script>

<template>
  <div class="wrap">
    <div class="panel">
      <header class="hd">
        <div class="ttl">
          <div class="t1">同辉项目管理智能体</div>
          <div class="t2"><i class="dot"></i>在线 · {{ displayName }}</div>
        </div>
        <template v-if="editing">
          <button class="tbtn" :disabled="saving" @click="reset">恢复默认</button>
          <button class="tbtn primary" :disabled="saving" @click="save">
            {{ saving ? '保存中…' : '完成' }}
          </button>
        </template>
        <template v-else>
          <!-- 🆕 #382 个人待办入口：独立一页，不挤占首页内容区 -->
          <button class="tbtn" @click="router.push({ name: 'todos' })">
            待办<b v-if="todoCount > 0" class="tdot">{{ todoCount > 99 ? '99+' : todoCount }}</b>
          </button>
          <button class="tbtn" @click="editing = true">定制</button>
          <button class="more" @click="openMore" aria-label="更多">···</button>
        </template>
      </header>

      <main class="scroll">
        <div v-if="!editing" class="hero">
          <div class="ht">{{ greet }}，{{ displayName }}</div>
          <div class="hs">点一下就看，不用打字</div>
        </div>
        <div v-else class="edithint">拖不了就用箭头调顺序；「+ 常问的话」把你自己的问题存成卡片</div>

        <p v-if="err" class="err">{{ err }}</p>

        <!-- 🆕 第一条强制置顶：在制机器输送线（打开即见，不可通过定制移除） -->
        <section
          v-if="plShowCard && !editing && plBoard"
          class="pl-pin"
          :class="{ 'pl-pin--red': plIsOwnerMode && plBoard.mine_counts.bad > 0 }"
        >
          <div class="pl-pin-hd">
            <span class="pl-pin-ttl">{{ plIsOwnerMode ? '卡在你这里' : '在制机器' }}</span>
            <span class="pl-pin-stat">
              <template v-if="plIsOwnerMode">
                <b class="pl-red">{{ plBoard.mine_counts.bad }} 红</b> ·
                <b class="pl-warn">{{ plBoard.mine_counts.warn }} 黄</b>
              </template>
              <template v-else>
                <b class="pl-red">{{ plBoard.counts.bad }} 红</b> ·
                <b class="pl-warn">{{ plBoard.counts.warn }} 黄</b> ·
                共 {{ plBoard.counts.total }} 台
              </template>
            </span>
          </div>

          <div v-for="(it, idx) in plCards" :key="it.project_id" class="pl-row">
            <div class="pl-row-top" @click="router.push({ name: 'pipeline' })">
              <div class="pl-r1">
                <span class="pl-code">{{ it.code }} {{ it.name }}</span>
                <span class="pl-tag" :class="`pl-tag--${plIsOwnerMode ? (it.my_stage_level || it.level) : it.level}`">
                  {{ (plIsOwnerMode ? (it.my_stage_level || it.level) : it.level) === 'bad' ? '红灯' : (plIsOwnerMode ? (it.my_stage_level || it.level) : it.level) === 'warn' ? '黄灯' : '正常' }}
                </span>
              </div>
              <div class="pl-r2">
                <template v-if="plIsOwnerMode && it.my_stage_label">
                  {{ it.my_stage_label }}已停
                  <b :class="(it.my_stage_level || it.level) === 'bad' ? 'pl-red' : 'pl-warn'">
                    {{ (it.my_stage_days ?? it.blocker_days ?? 0).toFixed(1) }} 天
                  </b>
                  <span v-if="it.deliver_date"> · 交期 {{ it.deliver_date.slice(5) }}</span>
                </template>
                <template v-else-if="it.level !== 'ok'">
                  卡在 <b :class="it.level === 'bad' ? 'pl-red' : 'pl-warn'">{{ it.blocker_label }} · {{ it.blocker_owner }}</b>
                  <template v-if="it.blocker_days != null"> 已 {{ it.blocker_days.toFixed(1) }} 天</template>
                </template>
                <template v-else>
                  <span class="pl-good">各站正常推进中</span>
                </template>
              </div>
              <div class="pl-seg7">
                <span v-for="s in it.stages" :key="s.key" :style="{ background: PL_SEG_COLOR[s.state] || '#cfd5dd' }"></span>
              </div>
            </div>

            <!-- 置顶第 1 条直接给负责人两个核心按钮：被上游卡住 / 填完成日期 -->
            <div v-if="idx === 0 && (plIsOwnerMode || it.level !== 'ok')" class="pl-ops">
              <button type="button" class="pl-btn-ghost" @click.stop="openPlSheet(it, 'upstream')">被上游卡住</button>
              <button type="button" class="pl-btn-primary" @click.stop="openPlSheet(it, 'self')">填完成日期</button>
            </div>
          </div>

          <button type="button" class="pl-more" @click="router.push({ name: 'pipeline' })">
            查看全部 {{ plBoard.counts.total }} 台 ›
          </button>
        </section>

        <!-- 今天该管的：排过序、带理由，比「有多少件待办」有用得多 -->
        <section v-if="brief && !editing" class="brief">
          <div class="bh">今天该管的 {{ brief.items.length }} 件</div>
          <button v-for="(it, i) in brief.items" :key="i" class="brow" @click="openBrief(it)">
            <span class="bno">{{ i + 1 }}</span>
            <span class="bmain">
              <span class="bt">{{ it.title }}</span>
              <span class="bw">{{ it.why }}</span>
            </span>
            <span class="bact">{{ it.action }} ›</span>
          </button>
          <div v-if="brief.rest" class="brest">另有 {{ brief.rest }} 项，问我「还有什么」</div>
        </section>

        <!-- 等你签字：唯一「要动手」的入口，单独做大 -->
        <template v-if="approveTile">
          <button v-if="pending.count && !editing" class="sign" @click="ask(approveTile)">
            <div class="sk">{{ approveTile.label }}</div>
            <div class="sv">{{ amountText }}</div>
            <div class="chips">
              <span class="h5-pill h5-pill--blue">{{ pending.count }} 件待办</span>
              <span v-if="pending.blocked" class="h5-pill h5-pill--warn">
                {{ pending.blocked }} 件需他人处理
              </span>
            </div>
            <span class="go">去处理 ›</span>
          </button>
          <div v-else-if="!editing && !loading" class="clear">
            <span class="tick">✓</span>没有待你签字的单子
          </div>
        </template>

        <div class="list" :class="{ edit: editing }">
          <div v-for="t in gridTiles" :key="t.key" class="cell">
            <button class="row" :class="{ dim: editing }" @click="ask(t)">
              <!-- 🆕 glyph/tone 是 portal.py 一直在下发的，之前没渲染——
                   逾期红、尾款琥珀、到货绿：该急的自己跳出来 -->
              <span class="rgl" :class="`t-${t.tone || 'blue'}`">{{ t.glyph || '问' }}</span>
              <span class="rtx">
                <span class="rl">{{ t.label }}</span>
                <span class="rd">{{ t.desc }}</span>
              </span>
              <span class="rgo">›</span>
            </button>
            <div v-if="editing" class="ops">
              <button @click="moveTile(tiles.indexOf(t), -1)" aria-label="上移">↑</button>
              <button @click="moveTile(tiles.indexOf(t), 1)" aria-label="下移">↓</button>
              <button class="del" @click="removeTile(tiles.indexOf(t))" aria-label="移除">×</button>
            </div>
          </div>
        </div>

        <template v-if="editing">
          <div class="gh">还能加这些</div>
          <div class="addlist">
            <button v-for="c in addable" :key="c.key" class="additem" @click="addTile(c)">
              <span class="rgl sm" :class="`t-${c.tone || 'blue'}`">{{ c.glyph || '问' }}</span>
              <span class="atx">
                <span class="al">{{ c.label }}</span>
                <span class="ad">{{ c.desc }}</span>
              </span>
              <span class="aplus">+</span>
            </button>
            <button class="additem custom" @click="addCustom">
              <span class="rgl sm t-blue">问</span>
              <span class="atx">
                <span class="al">常问的话</span>
                <span class="ad">把你自己的问题存成一张卡</span>
              </span>
              <span class="aplus">+</span>
            </button>
          </div>
        </template>
      </main>

      <footer v-if="!editing" class="ft">
        <button class="askbar" @click="openChat">
          <span>问点别的…</span>
          <span class="send">↑</span>
        </button>
      </footer>
    </div>

    <H5PipelineNoteSheet
      :open="plSheetOpen"
      :item="plSheetItem"
      :default-stage="plSheetStage"
      :default-kind="plSheetKind"
      @close="plSheetOpen = false"
      @saved="loadPipeline"
    />
  </div>
</template>

<style scoped>
/* 🆕 #382 待办入口角标 */
.tdot {
  display: inline-block; min-width: 16px; height: 16px; line-height: 16px;
  padding: 0 4px; margin-left: 4px; border-radius: 999px;
  background: #dc2626; color: #fff; font-size: 11px; font-weight: 700; text-align: center;
}
.brief {
  background: rgba(255,255,255,.7); border: 1px solid rgba(255,255,255,.85);
  border-radius: var(--h5-r-panel); box-shadow: var(--h5-sh-raised);
  padding: 14px 4px 6px; margin-bottom: 14px;
}
.bh { font-size: 12.5px; color: var(--h5-ink-3); padding: 0 14px 8px; font-weight: 500 }
.brow {
  width: 100%; display: flex; align-items: flex-start; gap: 10px; text-align: left;
  border: 0; background: none; padding: 11px 14px; cursor: pointer;
}
.brow + .brow { border-top: 1px solid rgba(24,32,50,.06) }
.bno {
  flex: none; width: 18px; height: 18px; border-radius: 50%; margin-top: 1px;
  background: var(--h5-grad-btn); color: #fff; font: 600 11px/18px var(--h5-font);
  text-align: center;
}
.bmain { flex: 1; min-width: 0 }
.bt { display: block; font-size: 14px; font-weight: 600; color: var(--h5-ink); line-height: 1.4 }
/* 理由是这张卡的价值所在，别截断成一行 */
.bw { display: block; font-size: 11.5px; color: var(--h5-ink-3); line-height: 1.5; margin-top: 3px }
.bact { flex: none; font-size: 12px; color: var(--h5-blue); font-weight: 500; margin-top: 1px }
.brest { font-size: 11.5px; color: var(--h5-ink-4); padding: 8px 14px 6px }
.wrap { min-height: 100vh; min-height: 100dvh; background: var(--h5-bg); display: flex; justify-content: center }
.panel {
  width: 100%; max-width: 440px; height: 100vh; height: 100dvh;
  display: flex; flex-direction: column;
  background: var(--h5-panel); background-image: var(--h5-screen-wash), var(--h5-panel);
}
.hd {
  flex: none; display: flex; align-items: center; gap: 10px;
  padding: calc(var(--h5-safe-top) + 16px) 18px 10px;   /* 🆕 2026-09-22 状态栏高度统一走 --h5-safe-top */
}
.ttl { flex: 1; min-width: 0 }
.t1 { font-size: 15px; font-weight: 700; color: var(--h5-ink); letter-spacing: .2px }
.t2 { font-size: 11.5px; color: var(--h5-ink-3); margin-top: 3px; display: flex; align-items: center; gap: 5px }
.dot { width: 6px; height: 6px; border-radius: 50%; background: var(--h5-good); display: block }
.more {
  width: 34px; height: 34px; border-radius: 50%; flex: none; cursor: pointer;
  border: 1px solid rgba(255,255,255,.8); background: rgba(255,255,255,.55);
  color: var(--h5-ink-3); font-size: 15px; line-height: 1;
}

.scroll { flex: 1; overflow-y: auto; padding: 4px 16px 12px; -webkit-overflow-scrolling: touch }

.hero { padding: 6px 4px 16px }
.ht { font-size: 20px; font-weight: 700; color: var(--h5-ink); letter-spacing: .2px }
.hs { font-size: 12.5px; color: var(--h5-ink-3); margin-top: 3px }

.sign {
  display: block; width: 100%; text-align: left; position: relative; cursor: pointer;
  background: rgba(255,255,255,.62); backdrop-filter: blur(20px) saturate(1.4);
  border: 1px solid rgba(255,255,255,.85); border-radius: var(--h5-r-panel);
  box-shadow: var(--h5-sh-raised); padding: 18px 20px; font-family: inherit;
}
.sk { font-size: 12px; color: var(--h5-ink-3) }
.sv {
  font-size: 28px; font-weight: 700; color: var(--h5-ink); letter-spacing: -.5px;
  line-height: 1.2; margin-top: 2px; font-variant-numeric: tabular-nums;
}
.chips { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap }
.h5-pill--warn { color: var(--h5-warn); background: rgba(169,106,8,.13) }
.go { position: absolute; right: 18px; bottom: 18px; font-size: 12px; color: var(--h5-blue); font-weight: 600 }

.clear {
  display: flex; align-items: center; gap: 8px; border-radius: var(--h5-r-card);
  background: rgba(42,122,82,.10); color: var(--h5-good);
  padding: 13px 16px; font-size: 13px; font-weight: 500;
}
.tick {
  width: 18px; height: 18px; border-radius: 50%; background: var(--h5-good);
  color: #fff; display: grid; place-items: center; font-size: 11px; flex: none;
}

.gh { font-size: 12px; color: var(--h5-ink-3); padding: 0 4px 8px; font-weight: 500 }
.list { margin-top: 14px; display: flex; flex-direction: column; gap: 8px }
.row {
  display: flex; align-items: center; gap: 12px; width: 100%; text-align: left;
  cursor: pointer; font-family: inherit;
  background: rgba(255,255,255,.66); border: 1px solid rgba(255,255,255,.85);
  border-radius: var(--h5-r-card); box-shadow: var(--h5-sh-card);
  padding: 14px 16px; min-height: 56px;
  transition: transform .14s, box-shadow .14s;
}
.row:active { transform: translateY(1px); box-shadow: none }
/* 🆕 磁贴图标块：tone 定色。浅底深字，醒目但不喧宾夺主 */
.rgl {
  flex: none; width: 36px; height: 36px; border-radius: 11px;
  display: flex; align-items: center; justify-content: center;
  font-size: 15px; font-weight: 700;
  border: 1px solid rgba(255,255,255,.7);
}
.rgl.sm { width: 30px; height: 30px; border-radius: 9px; font-size: 13px }
.t-blue   { background: rgba(76,141,255,.15);  color: var(--h5-blue) }
.t-danger { background: rgba(196,54,47,.11);   color: var(--h5-danger) }
.t-warn   { background: rgba(169,106,8,.11);   color: var(--h5-warn) }
.t-good   { background: rgba(42,122,82,.11);   color: var(--h5-good) }
.rtx { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 3px }
.rl { font-size: 14.5px; font-weight: 600; color: var(--h5-ink) }
.rd { font-size: 11.5px; color: var(--h5-ink-3); line-height: 1.45 }
.rgo { flex: none; color: var(--h5-ink-4); font-size: 17px }

.tbtn {
  flex: none; border: 1px solid rgba(255,255,255,.8); background: rgba(255,255,255,.6);
  color: var(--h5-ink-2); border-radius: var(--h5-r-pill); padding: 7px 14px;
  font: 600 12.5px var(--h5-font); cursor: pointer;
}
.tbtn.primary { background: var(--h5-grad-btn); color: #fff; border: 0; box-shadow: var(--h5-sh-btn-sm) }
.tbtn:disabled { opacity: .5 }
.edithint {
  font-size: 12px; color: var(--h5-ink-3); line-height: 1.6;
  background: rgba(255,255,255,.5); border-radius: var(--h5-r-card); padding: 10px 14px; margin: 6px 0 14px;
}
.err {
  margin: 0 0 12px; font-size: 12px; color: var(--h5-danger);
  background: rgba(196,54,47,.09); border-radius: 10px; padding: 9px 12px;
}
.cell { position: relative }
.list.edit .row { pointer-events: none }
.row.dim { opacity: .82 }
.ops {
  position: absolute; top: 50%; right: 10px; transform: translateY(-50%);
  display: flex; gap: 5px;
}
.ops button {
  width: 24px; height: 24px; border-radius: 50%; border: 1px solid rgba(255,255,255,.9);
  background: rgba(255,255,255,.92); color: var(--h5-ink-2); font-size: 13px;
  line-height: 1; cursor: pointer; padding: 0;
}
.ops .del { color: var(--h5-danger); font-size: 15px }
.addlist { display: flex; flex-direction: column; gap: 8px; padding-bottom: 8px }
.additem {
  display: flex; align-items: center; gap: 11px; width: 100%; text-align: left;
  border: 1px dashed rgba(43,110,246,.35); background: rgba(255,255,255,.5);
  border-radius: var(--h5-r-card); padding: 11px 13px; cursor: pointer; font-family: inherit;
}
.additem.custom { border-style: solid; border-color: rgba(43,110,246,.45) }
.atx { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px }
.al { font-size: 13px; font-weight: 600; color: var(--h5-ink) }
.ad { font-size: 11px; color: var(--h5-ink-3); line-height: 1.5 }
.aplus { flex: none; color: var(--h5-blue); font-size: 17px; font-weight: 700 }

.ft { flex: none; padding: 8px 16px calc(env(safe-area-inset-bottom, 0px) + 14px) }
.askbar {
  display: flex; align-items: center; justify-content: space-between; width: 100%;
  cursor: pointer; font-family: inherit;
  background: rgba(255,255,255,.7); border: 1px solid rgba(255,255,255,.8);
  border-radius: var(--h5-r-pill); padding: 7px 7px 7px 18px;
  font-size: 14px; color: var(--h5-ink-4);
}
.send {
  width: 40px; height: 40px; border-radius: 50%; flex: none; display: grid; place-items: center;
  background: var(--h5-grad-btn); color: #fff; font-size: 16px; font-weight: 700;
  box-shadow: var(--h5-sh-btn-sm);
}

/* 🆕 首页第 1 条置顶输送线卡（h5-tokens.css 原厂玻璃态） */
.pl-pin {
  margin-bottom: 12px;
  background: rgba(255,255,255,.86);
  border: 1px solid rgba(255,255,255,.92);
  border-radius: var(--h5-r-card);
  box-shadow: var(--h5-sh-card);
  padding: 12px;
  display: flex; flex-direction: column; gap: 8px;
}
.pl-pin--red {
  box-shadow: 0 0 0 1.5px rgba(196,54,47,.32), var(--h5-sh-card);
}
.pl-pin-hd { display: flex; align-items: center; justify-content: space-between; padding: 0 2px }
.pl-pin-ttl { font-size: 13px; font-weight: 700; color: var(--h5-ink) }
.pl-pin-stat { font-size: 11.5px; color: var(--h5-ink-2) }
.pl-red { color: var(--h5-danger) }
.pl-warn { color: var(--h5-warn) }
.pl-good { color: var(--h5-good) }

.pl-row {
  background: rgba(255,255,255,.62);
  border: 1px solid rgba(255,255,255,.82);
  border-radius: 12px;
  padding: 10px 11px;
  display: flex; flex-direction: column; gap: 8px;
}
.pl-row-top { display: flex; flex-direction: column; gap: 5px; cursor: pointer }
.pl-r1 { display: flex; align-items: center; justify-content: space-between; gap: 8px }
.pl-code { font-size: 12.5px; font-weight: 700; color: var(--h5-ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
.pl-tag { flex: none; font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 999px }
.pl-tag--bad { background: rgba(196,54,47,.12); color: var(--h5-danger) }
.pl-tag--warn { background: rgba(169,106,8,.13); color: var(--h5-warn) }
.pl-tag--ok { background: rgba(42,122,82,.12); color: var(--h5-good) }
.pl-r2 { font-size: 12px; color: var(--h5-ink-2) }
.pl-seg7 { display: flex; gap: 3px; padding-top: 1px }
.pl-seg7 span { flex: 1; height: 5px; border-radius: 3px }

.pl-ops { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; padding-top: 2px }
.pl-btn-ghost {
  background: rgba(255,255,255,.88); border: 1px solid rgba(43,110,246,.28); color: var(--h5-blue);
  border-radius: 10px; padding: 8px 6px; font: 600 12.5px var(--h5-font); cursor: pointer;
}
.pl-btn-primary {
  background: var(--h5-grad-btn); border: 0; color: #fff;
  border-radius: 10px; padding: 8px 6px; font: 600 12.5px var(--h5-font);
  box-shadow: var(--h5-sh-btn-sm); cursor: pointer;
}
.pl-more {
  border: 0; background: none; color: var(--h5-blue);
  font: 600 12px var(--h5-font); padding: 2px 0; cursor: pointer; text-align: center;
}
</style>
