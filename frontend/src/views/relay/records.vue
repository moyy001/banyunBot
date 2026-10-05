<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { dateText } from "@/api/relay";
import { useOverview } from "./useOverview";
import { useTaskSelection } from "./useTaskSelection";
import TaskPicker from "./TaskPicker.vue";
const route = useRoute();
const router = useRouter();
const audits = computed(() => route.name === "RelayAudits");
const { data, loading, failed, refresh } = useOverview();
const { tasks, id } = useTaskSelection();
const allAudits = ref(!route.query.task);
watch(id, () => {
  if (route.query.task) allAudits.value = false;
});
watch(
  () => route.query.task,
  value => {
    if (value) allAudits.value = false;
  }
);
const auditRecords = computed(() =>
  (data.value?.audits || []).filter(
    item => allAudits.value || item.task_id === id.value
  )
);
function openTask(taskId: number, path = "/tasks/settings") {
  router.push({ path, query: { task: String(taskId) } });
}
</script>
<template>
  <el-card shadow="never">
    <template #header
      ><div class="flex items-center justify-between">
        <div>
          <span class="font-semibold">{{
            audits ? "核对记录" : "系统日志"
          }}</span
          ><span class="text-gray-400 text-sm ml-3">{{
            audits ? "最近 20 条记录，可按当前任务筛选" : "最近 12 条运行事件"
          }}</span>
        </div>
        <el-button :loading="loading" @click="refresh()">刷新</el-button>
      </div></template
    >
    <template v-if="audits">
      <TaskPicker
        v-model="id"
        :tasks="tasks"
        :failed="failed"
        @retry="refresh()"
        :loading="loading"
        @refresh="refresh()"
      />
      <el-switch
        v-model="allAudits"
        active-text="全部任务的近期记录"
        inactive-text="只看当前任务"
        class="mb-4"
      />
    </template>
    <el-table
      v-if="audits"
      v-loading="loading && !data"
      :data="auditRecords"
      stripe
    >
      <el-table-column type="expand">
        <template #default="{ row }">
          <div class="px-6 py-3">
            <div v-if="!row.issues" class="text-gray-500">
              本次核对未发现问题。
            </div>
            <div v-else-if="!row.issue_details?.length" class="text-gray-500">
              请重新核对以查看问题详情。
            </div>
            <div
              v-for="(issue, index) in row.issue_details || []"
              :key="index"
              class="audit-issue"
            >
              <div class="font-medium">
                <el-tag
                  size="small"
                  :type="issue.severity === 'failed' ? 'danger' : 'warning'"
                  class="mr-2"
                  >{{ issue.severity_label }}</el-tag
                >{{ issue.code_label }}
                <span v-if="issue.batch_id != null" class="text-gray-500 ml-2"
                  >批次 #{{ issue.batch_id }}</span
                >
              </div>
              <div class="text-gray-500 mt-2">{{ issue.detail_label }}</div>
            </div>
            <div class="flex gap-2 mt-3">
              <el-button size="small" @click="openTask(row.task_id)"
                >查看任务设置</el-button
              ><el-button
                v-if="row.issues"
                size="small"
                type="warning"
                @click="openTask(row.task_id, '/tasks/failures')"
                >查看失败与补搬</el-button
              >
            </div>
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="id" label="记录 ID" width="100" /><el-table-column
        prop="task_id"
        label="任务 ID"
        width="100"
      /><el-table-column prop="scope_label" label="核对范围" min-width="120" />
      <el-table-column label="状态" width="120"
        ><template #default="{ row }"
          ><el-tag
            :type="
              row.status === 'passed'
                ? 'success'
                : row.status === 'failed'
                  ? 'danger'
                  : 'info'
            "
            >{{ row.status_label }}</el-tag
          ></template
        ></el-table-column
      >
      <el-table-column
        prop="checked_batches"
        label="核对批次"
        width="110"
      /><el-table-column
        prop="checked_messages"
        label="核对消息"
        width="110"
      /><el-table-column
        prop="issues"
        label="问题数"
        width="100"
      /><el-table-column label="完成时间" min-width="180"
        ><template #default="{ row }">{{
          dateText(row.completed_at)
        }}</template></el-table-column
      >
      <template #empty
        ><el-empty description="暂无核对记录，可在搬运任务中发起核对"
      /></template>
    </el-table>
    <el-table
      v-else
      v-loading="loading && !data"
      :data="data?.logs || []"
      stripe
    >
      <el-table-column prop="id" label="ID" width="80" /><el-table-column
        label="任务"
        width="100"
        ><template #default="{ row }">{{
          row.task_id ? `#${row.task_id}` : "系统"
        }}</template></el-table-column
      >
      <el-table-column label="级别" width="110"
        ><template #default="{ row }"
          ><el-tag
            :type="
              row.level === 'ERROR'
                ? 'danger'
                : row.level === 'WARNING'
                  ? 'warning'
                  : 'info'
            "
            >{{ row.level }}</el-tag
          ></template
        ></el-table-column
      ><el-table-column
        prop="event"
        label="事件"
        min-width="250"
      /><el-table-column label="记录时间" min-width="180"
        ><template #default="{ row }">{{
          dateText(row.created_at)
        }}</template></el-table-column
      >
      <template #empty
        ><el-empty description="暂无运行事件，任务运行后会显示相关记录"
      /></template>
    </el-table>
  </el-card>
</template>
<style scoped>
.audit-issue {
  padding: 12px 0;
  overflow-wrap: anywhere;
}
.audit-issue + .audit-issue {
  border-top: 1px solid var(--el-border-color-lighter);
}
</style>
