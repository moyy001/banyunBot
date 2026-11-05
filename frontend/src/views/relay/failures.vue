<script setup lang="ts">
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useTaskDetails } from "./useTaskDetails";
import TaskPicker from "./TaskPicker.vue";
const busy = ref(false);
const route = useRoute();
const router = useRouter();
function showAllTasks() {
  const query = { ...route.query };
  delete query.scope;
  void router.replace({ query });
}
const { tasks, id, data, loading, failed, refreshTasks, load } = useTaskDetails(
  {
    busy: () => busy.value
  }
);
async function action(batch?: any, receipt = "unknown") {
  const taskId = id.value;
  if (!taskId || busy.value) return;
  if (!batch && !data.value?.failures?.length) return;
  busy.value = true;
  try {
    await ElMessageBox.confirm(
      batch
        ? `跳过后不会再发送该批次。${receipt === "received" ? "你已核对目标收到该帖，将结算一次成功额度。" : receipt === "absent" ? "你已核对目标未收到该帖，将释放占用额度。" : "目标是否收到尚未确认，将保留不确定发送的占用额度。"}确认跳过？`
        : "请先核对目标频道，确认这些批次都未收到。确认未收到后才会释放占用额度并补搬。是否继续？",
      batch ? "跳过阻塞批次" : "补搬失败",
      { type: "warning" }
    );
    await request(
      batch ? `management/tasks/${taskId}/skip` : `tasks/${taskId}/retry`,
      batch
        ? {
            batch_id: batch.id,
            confirmed_received: receipt === "received",
            confirmed_not_delivered: receipt === "absent"
          }
        : { confirmed_not_delivered: true }
    );
    ElMessage.success(
      batch
        ? "该批次已跳过。可返回任务列表查看剩余队列；暂停中的任务仍需手动开始。"
        : "失败批次已加入重试队列。暂停中的任务请返回任务列表手动开始。"
    );
    await load();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <el-card shadow="never"
    ><template #header>失败与补搬</template
    ><el-alert
      v-if="route.query.scope === 'blocked'"
      class="mb-4"
      type="info"
      :closable="false"
      title="当前优先显示有阻塞批次的任务；补搬只重新入队，不会恢复暂停任务。"
      ><el-button link @click="showAllTasks">查看全部任务</el-button></el-alert
    ><TaskPicker
      v-model="id"
      :tasks="tasks"
      :empty-message="
        route.query.scope === 'blocked' ? '暂无需要处理的阻塞任务' : undefined
      "
      :failed="failed"
      :loading="loading"
      :busy="busy"
      @retry="refreshTasks"
      @refresh="load"
    />
    <template v-if="data"
      ><el-alert
        class="mb-4"
        type="warning"
        :closable="false"
        title="最终失败、发送结果不明和不支持的内容会阻塞当前任务。结果不明时先核对目标，再决定重试或跳过。"
      />
      <el-button
        class="mb-4"
        type="warning"
        :loading="busy"
        :disabled="loading || !data.failures.length"
        @click="action()"
        >补搬全部失败记录</el-button
      >
      <el-table :data="data.failures" stripe
        ><el-table-column
          prop="id"
          label="批次 ID"
          width="100" /><el-table-column label="来源消息" width="160"
          ><template #default="{ row }"
            >{{ row.first }}–{{ row.last }}</template
          ></el-table-column
        ><el-table-column label="状态" width="130"
          ><template #default="{ row }">{{
            {
              failed: "发送失败",
              ambiguous: "结果不明",
              unsupported: "不支持类型"
            }[row.status] || row.status
          }}</template></el-table-column
        ><el-table-column
          prop="error"
          label="原因"
          min-width="240" /><el-table-column label="操作" width="100"
          ><template #default="{ row }"
            ><el-dropdown
              trigger="click"
              @command="receipt => action(row, receipt)"
              ><el-button link type="danger" :disabled="busy"
                >明确跳过</el-button
              ><template #dropdown
                ><el-dropdown-menu
                  ><el-dropdown-item command="received"
                    >已核对收到：计入成功额度</el-dropdown-item
                  ><el-dropdown-item command="absent"
                    >已核对未收到：释放占用额度</el-dropdown-item
                  ><el-dropdown-item command="unknown"
                    >尚未确认：保留占用额度</el-dropdown-item
                  ></el-dropdown-menu
                ></template
              ></el-dropdown
            ></template
          ></el-table-column
        ><template #empty><el-empty description="暂无阻塞批次" /></template
      ></el-table>
      <p class="text-gray-400 mt-4 text-sm">
        最多显示最早 200 个阻塞批次。补搬操作也处理项目旧版失败记录。
      </p></template
    ></el-card
  >
</template>
