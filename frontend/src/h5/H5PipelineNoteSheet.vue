<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { http, errText } from './http'
import { toast } from './ui'

export interface H5Stage {
  key: string
  label: string
  state: string
  owner: string
  days?: number | null
  note?: {
    id: number; stage: string; kind: 'self' | 'upstream'
    upstream_stage?: string | null; upstream_label?: string | null
    promised_date?: string | null; note?: string | null
    by_name?: string | null; created_at?: string | null
  } | null
}

export interface H5PipelineItem {
  project_id: number
  code: string
  name: string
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
  active_note?: H5Stage['note']
  stages: H5Stage[]
}

const ALL_STAGES = [
  { key: 'order', label: '下单' },
  { key: 'design', label: '设计' },
  { key: 'purchase', label: '采购' },
  { key: 'produce', label: '生产' },
  { key: 'electric', label: '电工' },
  { key: 'quality', label: '质检' },
  { key: 'ship', label: '发货' },
]

const props = defineProps<{
  open: boolean
  item: H5PipelineItem | null
  defaultStage?: string | null
  defaultKind?: 'self' | 'upstream'
}>()
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'saved'): void
}>()

const stage = ref('produce')
const kind = ref<'self' | 'upstream'>('self')
const promisedDate = ref('')
const upstreamStage = ref('')
const note = ref('')
const saving = ref(false)
const err = ref('')

const stageChoices = computed(() => {
  if (!props.item) return ALL_STAGES
  const act = props.item.stages.filter(s => ['bad', 'warn', 'ok'].includes(s.state))
  return act.length ? act.map(s => ({ key: s.key, label: s.label })) : ALL_STAGES
})
const upstreamChoices = computed(() => ALL_STAGES.filter(s => s.key !== stage.value))

watch(() => props.open, (v) => {
  if (!v || !props.item) return
  err.value = ''
  const pick = props.defaultStage || props.item.my_stage || props.item.blocker_stage || 'design'
  stage.value = pick
  const existing = props.item.stages.find(s => s.key === pick)?.note || props.item.active_note
  kind.value = props.defaultKind || (existing?.kind === 'upstream' ? 'upstream' : 'self')
  promisedDate.value = existing?.promised_date || ''
  upstreamStage.value = existing?.upstream_stage || ''
  note.value = existing?.note || ''
})

async function submit() {
  if (!props.item) return
  err.value = ''
  if (kind.value === 'self' && !promisedDate.value && !note.value.trim()) {
    err.value = '请填写承诺完成日期或一句话说明'
    return
  }
  if (kind.value === 'upstream') {
    if (!upstreamStage.value) { err.value = '请选择卡住你的上游环节'; return }
    if (!note.value.trim()) { err.value = '请填写一句话原因，方便上游处理'; return }
  }
  saving.value = true
  try {
    await http.post(`/pipeline/${props.item.project_id}/note`, {
      stage: stage.value,
      kind: kind.value,
      promised_date: kind.value === 'self' ? (promisedDate.value || null) : null,
      upstream_stage: kind.value === 'upstream' ? upstreamStage.value : null,
      note: note.value.trim() || null,
    })
    toast(kind.value === 'upstream' ? '已记录并通知上游负责人' : '已保存完成日期')
    emit('saved')
    emit('close')
  } catch (e: any) {
    err.value = errText(e, '提交失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div v-if="open && item" class="mask" @click.self="emit('close')">
    <div class="sheet">
      <div class="sh-hd">
        <div>
          <div class="sh-ttl">{{ item.code }} {{ item.name }}</div>
          <div class="sh-sub">卡点说明 · 实时同步大屏与管理层</div>
        </div>
        <button type="button" class="sh-x" @click="emit('close')">×</button>
      </div>

      <div class="sh-body">
        <div class="seg">
          <button type="button" :class="{ on: kind === 'self' }" @click="kind = 'self'">填完成日期</button>
          <button type="button" :class="{ on: kind === 'upstream' }" @click="kind = 'upstream'">被上游卡住</button>
        </div>

        <label class="fld">
          <span>所属环节</span>
          <select v-model="stage">
            <option v-for="o in stageChoices" :key="o.key" :value="o.key">{{ o.label }}</option>
          </select>
        </label>

        <label v-if="kind === 'self'" class="fld">
          <span>承诺完成日期</span>
          <input v-model="promisedDate" type="date" />
        </label>

        <label v-else class="fld">
          <span>卡在哪个上游环节</span>
          <select v-model="upstreamStage">
            <option value="">请选择上游部门</option>
            <option v-for="o in upstreamChoices" :key="o.key" :value="o.key">{{ o.label }}</option>
          </select>
        </label>

        <label class="fld">
          <span>{{ kind === 'upstream' ? '一句话卡点原因（自动通知上游）' : '进度说明（选填）' }}</span>
          <textarea
            v-model="note"
            rows="2"
            maxlength="200"
            :placeholder="kind === 'upstream' ? '例：等设计改图——搅拌桨长度' : '例：等减速机到货，预计周三齐套'"
          />
        </label>

        <p v-if="err" class="sh-err">{{ err }}</p>

        <button type="button" class="h5-btn" :disabled="saving" @click="submit">
          {{ saving ? '提交中…' : (kind === 'upstream' ? '提交并通知上游' : '保存承诺') }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mask {
  position: fixed; inset: 0; z-index: 90;
  background: rgba(15, 23, 42, .42); backdrop-filter: blur(4px);
  display: flex; align-items: flex-end; justify-content: center;
}
.sheet {
  width: 100%; max-width: 440px;
  background: linear-gradient(160deg, #F6F8FB, #ECEFF5);
  border-radius: 24px 24px 0 0;
  padding: 18px 18px calc(env(safe-area-inset-bottom, 0px) + 18px);
  box-shadow: 0 -10px 30px rgba(15, 23, 42, .18);
  animation: h5FadeUp .18s ease-out;
}
.sh-hd { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 14px }
.sh-ttl { font-size: 15px; font-weight: 700; color: var(--h5-ink) }
.sh-sub { font-size: 11.5px; color: var(--h5-ink-3); margin-top: 2px }
.sh-x {
  width: 30px; height: 30px; border-radius: 50%; border: 0;
  background: rgba(255,255,255,.8); color: var(--h5-ink-2); font-size: 18px; cursor: pointer;
}
.sh-body { display: flex; flex-direction: column; gap: 12px }
.seg {
  display: grid; grid-template-columns: 1fr 1fr; gap: 6px;
  background: rgba(255,255,255,.6); padding: 4px; border-radius: 12px;
}
.seg button {
  border: 0; border-radius: 9px; padding: 9px 10px; background: transparent;
  font: 600 13px var(--h5-font); color: var(--h5-ink-2); cursor: pointer;
}
.seg button.on {
  background: var(--h5-grad-btn); color: #fff; box-shadow: var(--h5-sh-btn-sm);
}
.fld { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--h5-ink-2); font-weight: 500 }
.fld select, .fld input, .fld textarea {
  width: 100%; box-sizing: border-box;
  border: 1px solid rgba(24,32,50,.12); background: rgba(255,255,255,.9);
  border-radius: 12px; padding: 10px 12px;
  font: 400 14px var(--h5-font); color: var(--h5-ink);
}
.sh-err {
  margin: 0; font-size: 12px; color: var(--h5-danger);
  background: rgba(196,54,47,.1); border-radius: 10px; padding: 8px 10px;
}
</style>
