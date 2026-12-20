<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { ElMessage } from 'element-plus'
import { pipelineApi, STAGE_OPTIONS, type PipelineItem } from '@/api/pipeline'

const props = defineProps<{
  modelValue: boolean
  item: PipelineItem | null
  defaultStage?: string | null
  defaultKind?: 'self' | 'upstream'
}>()
const emit = defineEmits<{
  (e: 'update:modelValue', v: boolean): void
  (e: 'saved'): void
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (v: boolean) => emit('update:modelValue', v),
})

const stage = ref('design')
const kind = ref<'self' | 'upstream'>('self')
const promisedDate = ref('')
const upstreamStage = ref('')
const note = ref('')
const saving = ref(false)

const activeStageChoices = computed(() => {
  if (!props.item) return STAGE_OPTIONS
  const active = props.item.stages.filter(s => ['bad', 'warn', 'ok'].includes(s.state))
  return active.length ? active.map(s => ({ key: s.key, label: s.label })) : STAGE_OPTIONS
})

const upstreamChoices = computed(() => STAGE_OPTIONS.filter(s => s.key !== stage.value))

watch(() => props.modelValue, (open) => {
  if (!open || !props.item) return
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
  if (kind.value === 'self' && !promisedDate.value && !note.value.trim()) {
    ElMessage.warning('请填写承诺完成日期或一句话说明')
    return
  }
  if (kind.value === 'upstream') {
    if (!upstreamStage.value) {
      ElMessage.warning('请选择卡住你的上游环节')
      return
    }
    if (!note.value.trim()) {
      ElMessage.warning('请填写一句话卡点说明，方便上游立刻处理')
      return
    }
  }
  saving.value = true
  try {
    await pipelineApi.saveNote(props.item.project_id, {
      stage: stage.value,
      kind: kind.value,
      promised_date: kind.value === 'self' ? (promisedDate.value || null) : null,
      upstream_stage: kind.value === 'upstream' ? upstreamStage.value : null,
      note: note.value.trim() || null,
    })
    ElMessage.success(kind.value === 'upstream' ? '已记录卡点并通知上游负责人' : '已保存进度承诺')
    visible.value = false
    window.dispatchEvent(new Event('pms:pipeline-updated'))
    emit('saved')
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '提交失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog v-model="visible" :title="`卡点说明 · ${item?.code || ''} ${item?.name || ''}`" width="460px" destroy-on-close>
    <el-form label-position="top">
      <el-form-item label="说明环节">
        <el-select v-model="stage" style="width: 100%">
          <el-option v-for="o in activeStageChoices" :key="o.key" :label="o.label" :value="o.key" />
        </el-select>
      </el-form-item>

      <el-form-item label="当前情况">
        <el-radio-group v-model="kind">
          <el-radio-button value="self">本部门在赶（填承诺日）</el-radio-button>
          <el-radio-button value="upstream">被上游卡住（转告上游）</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item v-if="kind === 'self'" label="承诺完成日期">
        <el-date-picker
          v-model="promisedDate"
          type="date"
          value-format="YYYY-MM-DD"
          placeholder="选择预计完成日期"
          style="width: 100%"
        />
      </el-form-item>

      <el-form-item v-else label="卡在哪个上游环节">
        <el-select v-model="upstreamStage" placeholder="选择上游部门" style="width: 100%">
          <el-option v-for="o in upstreamChoices" :key="o.key" :label="o.label" :value="o.key" />
        </el-select>
      </el-form-item>

      <el-form-item :label="kind === 'upstream' ? '一句话卡点原因（将同步发给上游负责人）' : '进度说明（选填）'">
        <el-input
          v-model="note"
          type="textarea"
          :rows="2"
          maxlength="200"
          show-word-limit
          :placeholder="kind === 'upstream' ? '例：等设计改图——搅拌桨长度' : '例：等供应商减速机到货，预计周三齐套'"
        />
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="submit">
        {{ kind === 'upstream' ? '提交并通知上游' : '保存承诺' }}
      </el-button>
    </template>
  </el-dialog>
</template>
