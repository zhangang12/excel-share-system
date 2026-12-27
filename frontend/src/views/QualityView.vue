<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { Search } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { qualityApi, type QualityTask } from '@/api/quality'
import { downloadAttachment } from '@/api/orders'
import { useAuthStore } from '@/stores/auth'
import PageRefresh from '@/components/PageRefresh.vue'
import { fmtDateTime } from '@/utils/format'

const route = useRoute()
const tasks = ref<QualityTask[]>([])
const loading = ref(false)
const savingId = ref<number | null>(null)
const showDone = ref(false)
const keyword = ref(typeof route.query.code === 'string' ? route.query.code.trim() : '')
const auth = useAuthStore()
const reportInput = ref<HTMLInputElement>()
let uploadTaskId: number | null = null
const pendingCount = computed(() => tasks.value.filter(task => !task.quality_done_at).length)
const visibleTasks = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  return tasks.value.filter(task =>
    Boolean(task.quality_done_at) === showDone.value &&
    `${task.code} ${task.name}`.toLowerCase().includes(q),
  )
})

async function load() {
  loading.value = true
  try {
    tasks.value = await qualityApi.list()
  } finally {
    loading.value = false
  }
}

async function changeTask(taskId: number, action: () => Promise<string>) {
  if (savingId.value !== null) return
  savingId.value = taskId
  try {
    ElMessage.success(await action())
  } catch {
    // HTTP 拦截器展示操作失败原因，刷新以同步其他质检员的操作。
  } finally {
    try { await load() } finally { savingId.value = null }
  }
}

function toggleDone(task: QualityTask) {
  return changeTask(task.task_id, async () =>
    (await qualityApi.setDone(task.task_id, !task.quality_done_at)).message)
}

function chooseReport(task: QualityTask) {
  uploadTaskId = task.task_id
  reportInput.value?.click()
}

function uploadReport(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  const taskId = uploadTaskId
  input.value = ''
  if (!file || taskId === null) return
  return changeTask(taskId, async () => {
    await qualityApi.uploadReport(taskId, file)
    return '质检验收单已上传'
  })
}

function removeReport(taskId: number, reportId: number) {
  return changeTask(taskId, async () => {
    await qualityApi.removeReport(reportId)
    return '质检验收单已移除'
  })
}

onMounted(load)
</script>

<template>
  <div>
    <div class="page-header">
      <h1>质检部</h1>
      <div class="spacer"></div>
      <PageRefresh :load="load" />
    </div>
    <el-card v-loading="loading">
      <input ref="reportInput" type="file" hidden @change="uploadReport" />
      <div class="quality-filters">
        <el-radio-group v-model="showDone">
          <el-radio-button :value="false">待质检（{{ pendingCount }}）</el-radio-button>
          <el-radio-button :value="true">已完成（{{ tasks.length - pendingCount }}）</el-radio-button>
        </el-radio-group>
        <el-input v-model="keyword" :prefix-icon="Search" placeholder="项目编号或名称" clearable style="width: 240px" />
      </div>
      <el-table :data="visibleTasks" row-key="task_id" stripe
                :empty-text="showDone ? '暂无已完成的质检任务' : '暂无待质检任务'">
        <el-table-column prop="code" label="项目编号" min-width="130" />
        <el-table-column prop="name" label="项目名称" min-width="210" show-overflow-tooltip />
        <el-table-column label="装配完成时间" min-width="158">
          <template #default="{ row }">{{ fmtDateTime(row.assembly_done_at, '—', 'Asia/Shanghai') }}</template>
        </el-table-column>
        <el-table-column v-if="showDone" label="质检完成时间" min-width="158">
          <template #default="{ row }">{{ fmtDateTime(row.quality_done_at, '—', 'Asia/Shanghai') }}</template>
        </el-table-column>
        <el-table-column v-if="showDone" prop="quality_done_by" label="质检人" min-width="100" />
        <el-table-column label="质检验收单" min-width="200">
          <template #default="{ row }">
            <div v-for="report in row.reports" :key="report.id" class="report-file">
              <el-button text type="primary" size="small" :title="report.name"
                         @click="downloadAttachment(report)">{{ report.name }}</el-button>
              <el-popconfirm v-if="!showDone && (auth.isAdmin || auth.user?.id === report.uploaded_by)"
                             title="移除这份验收单？" @confirm="removeReport(row.task_id, report.id)">
                <template #reference>
                  <el-button link size="small" type="danger" :disabled="savingId !== null">移除</el-button>
                </template>
              </el-popconfirm>
            </div>
            <el-button v-if="!showDone" link type="primary" :disabled="savingId !== null"
                       @click="chooseReport(row)">上传验收单</el-button>
            <span v-else-if="!row.reports?.length">未上传</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="132" align="center">
          <template #default="{ row }">
            <el-button :type="showDone ? 'default' : 'primary'" size="small"
                       :loading="savingId === row.task_id" :disabled="savingId !== null || (!showDone && !row.reports?.length)"
                       :title="!showDone && !row.reports?.length ? '请先上传本次质检验收单' : undefined"
                       @click="toggleDone(row)">{{ showDone ? '撤销完成' : '质检完成' }}</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<style scoped>
.report-file { display: flex; align-items: center; gap: 6px; }
.report-file .el-button:first-child { min-width: 0; padding-inline: 0; }
.report-file .el-button:first-child :deep(span) { overflow: hidden; text-overflow: ellipsis; }
.quality-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}
</style>
