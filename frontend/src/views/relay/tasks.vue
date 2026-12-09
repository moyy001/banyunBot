<script setup lang="ts">
import { computed, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError, dateText } from "@/api/relay";
import { useTaskList } from "./useOverview";
import { useRoute, useRouter } from "vue-router";
import TaskCreate from "./TaskCreate.vue";
import { taskStatusLabel, taskStatusType } from "./taskView";
import { useDraftGuard } from "./useDraftGuard";
const router = useRouter();
const route = useRoute();
const focusedId = computed(() => {
  const value = Number(route.query.task);
  return Number.isSafeInteger(value) && value > 0 ? value : undefined;
});
defineOptions({ name: "RelayTasks" });
const {
  data,
  loading,
  failed,
  refresh,
  query: search,
  status,
  page,
  size
} = useTaskList({ selectedId: () => focusedId.value });
const busy = ref<number>();
useDraftGuard(
  () => undefined,
  () => busy.value !== undefined
);
const tasks = computed(() => {
  const items = data.value?.items || [];
  const selected = data.value?.selected;
  return selected && !search.value && !status.value
    ? [selected, ...items.filter(task => task.id !== selected.id)]
    : items;
});
function openLatency(id: number) {
  window.open(`/admin/tasks/${id}/latency`, "_blank", "noopener,noreferrer");
}
function clearFocus() {
  const query = { ...route.query };
  delete query.task;
  void router.replace({ query });
}
async function action(id: number, name: string) {
  if (busy.value !== undefined) return;
  busy.value = id;
  try {
    if (name === "delete")
      await ElMessageBox.confirm(
        "删除任务及其规则、队列和核对记录？目标频道已经发布的帖子会保留。",
        "删除搬运任务",
        { type: "warning" }
      );
    if (name === "retry")
      await ElMessageBox.confirm(
        "请先核对目标频道，确认这些批次都没有收到。确认未收到后才会释放占用额度并补搬。是否继续？",
        "补搬失败批次",
        {
          type: "warning",
          confirmButtonText: "确认补搬",
          cancelButtonText: "取消"
        }
      );
    const result = await request(
      name === "delete"
        ? `management/tasks/${id}/delete`
        : `tasks/${id}/${name}`,
      name === "retry" ? { confirmed_not_delivered: true } : {}
    );
    if (name === "audit") {
      const text = `核对完成：${result.audit.status_label}，${result.audit.issues} 个问题`;
      if (result.audit.status === "failed") ElMessage.error(text);
      else if (result.audit.status === "warning") ElMessage.warning(text);
      else ElMessage.success(text);
    } else {
      ElMessage.success(
        name === "retry"
          ? `已请求补搬 ${result.retry_count} 条`
          : "任务状态已更新"
      );
    }
    if (result.bot_sync?.failed)
      ElMessage.warning("网页操作已生效，Bot 同步失败，可在 Bot 管理中重试");
    await refresh();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = undefined;
  }
}
</script>
<template>
  <div class="relay-page relay-tasks">
    <header class="relay-page-header">
      <div>
        <div class="relay-eyebrow">工作台 / TASKS</div>
        <h1>搬运任务</h1>
        <p>管理来源与接收频道的绑定，检查进度和运行状态。</p>
      </div>
      <TaskCreate @created="refresh()" />
    </header>
    <section class="relay-task-surface" aria-label="搬运任务列表">
      <el-alert
        v-if="focusedId && data && !search && !status"
        class="mb-4"
        :type="data.selected ? 'info' : 'warning'"
        :closable="false"
        :title="
          data.selected
            ? `已定位任务 #${focusedId}，固定显示在列表首位`
            : `任务 #${focusedId} 不存在或已删除`
        "
        ><el-button link @click="clearFocus">取消定位</el-button></el-alert
      >
      <div class="relay-task-toolbar">
        <el-form inline class="mb-2" @submit.prevent>
          <el-form-item label="搜索"
            ><el-input
              v-model="search"
              clearable
              placeholder="来源、目标或任务 ID"
          /></el-form-item>
          <el-form-item label="状态"
            ><el-select
              v-model="status"
              clearable
              placeholder="全部状态"
              style="width: 150px"
              ><el-option label="实时运行" value="running" /><el-option
                label="历史搬运"
                value="backfilling" /><el-option
                label="追赶中"
                value="catching_up" /><el-option
                label="已暂停"
                value="paused" /><el-option
                label="已完成"
                value="completed" /><el-option
                label="异常"
                value="error" /></el-select
          ></el-form-item>
          <el-form-item
            ><el-button :loading="loading" @click="refresh()"
              >刷新</el-button
            ></el-form-item
          > </el-form
        ><span class="relay-text-muted" style="font-size: 12px"
          >{{ data?.total || 0 }} 个任务</span
        >
      </div>
      <el-alert
        v-if="failed"
        class="mb-3"
        type="error"
        :closable="false"
        title="任务列表加载失败，当前显示的是上次结果，请重试。"
      />
      <div
        v-loading="loading"
        class="relay-task-mobile-list"
        aria-label="搬运任务"
      >
        <article v-for="row in tasks" :key="row.id" class="relay-mobile-task">
          <header>
            <span class="relay-text-muted"
              >#{{ row.id }} · {{ row.mode_label }}</span
            ><span
              class="relay-status"
              :data-state="
                row.status === 'error'
                  ? 'error'
                  : row.paused
                    ? 'paused'
                    : row.status
              "
              >{{ taskStatusLabel(row) }}</span
            >
          </header>
          <div class="relay-mobile-route">
            <strong>{{ row.source }}</strong
            ><span class="relay-route-arrow">↓</span
            ><span>{{ row.target }}</span>
          </div>
          <p class="relay-table-subtitle">
            成功 {{ row.batches.success }} 批 · 待发送
            {{ row.batches.pending }} 批<span v-if="row.batches.failed">
              · 异常 {{ row.batches.failed }} 批</span
            >
          </p>
          <div class="relay-actions">
            <el-button
              link
              type="primary"
              @click="
                router.push({
                  path: '/tasks/settings',
                  query: { task: row.id }
                })
              "
              >查看设置</el-button
            >
            <el-button
              link
              type="primary"
              :disabled="busy !== undefined || row.status === 'completed'"
              @click="action(row.id, row.paused ? 'resume' : 'pause')"
              >{{
                row.status === "completed"
                  ? "已完成"
                  : row.paused
                    ? row.batches.total
                      ? "继续"
                      : "开始"
                    : "暂停"
              }}</el-button
            >
            <el-dropdown trigger="click" :disabled="busy !== undefined"
              ><el-button link :disabled="busy !== undefined">更多</el-button
              ><template #dropdown
                ><el-dropdown-menu
                  ><el-dropdown-item @click="openLatency(row.id)"
                    >投递延迟</el-dropdown-item
                  ><el-dropdown-item @click="action(row.id, 'audit')"
                    >搬运核对</el-dropdown-item
                  ><el-dropdown-item
                    @click="
                      router.push({
                        path: '/tasks/failures',
                        query: { task: row.id }
                      })
                    "
                    >失败与补搬</el-dropdown-item
                  ><el-dropdown-item divided @click="action(row.id, 'delete')"
                    >删除任务</el-dropdown-item
                  ></el-dropdown-menu
                ></template
              ></el-dropdown
            >
          </div>
        </article>
        <el-empty
          v-if="!tasks.length"
          :description="
            search || status ? '没有符合条件的任务' : '暂无搬运任务'
          "
          :image-size="64"
        />
      </div>
      <el-table
        v-loading="loading"
        class="relay-task-desktop-table"
        :data="tasks"
        row-key="id"
      >
        <el-table-column prop="id" label="ID" width="60" />
        <el-table-column label="搬运路径" min-width="200"
          ><template #default="{ row }"
            ><div class="relay-table-route">{{ row.source }}</div>
            <div class="relay-table-subtitle">→ {{ row.target }}</div></template
          ></el-table-column
        >
        <el-table-column label="状态" width="110"
          ><template #default="{ row }"
            ><el-tag :type="taskStatusType(row)">{{
              taskStatusLabel(row)
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column prop="phase_label" label="阶段" width="70" />
        <el-table-column label="搬运进度" min-width="170"
          ><template #default="{ row }"
            ><el-progress
              v-if="row.phase !== 'live' && row.mode !== 'live_only'"
              :percentage="
                row.batches.total
                  ? Math.round(
                      ((row.batches.total -
                        row.batches.pending -
                        row.batches.failed) /
                        row.batches.total) *
                        100
                    )
                  : 0
              "
            /><span class="text-xs text-gray-400"
              >{{
                row.phase === "live" || row.mode === "live_only"
                  ? row.status === "error"
                    ? "监听异常 · "
                    : row.paused
                      ? "监听已暂停 · "
                      : "持续监听 · "
                  : "已发现队列 · "
              }}成功 {{ row.batches.success }} 批 / 待发送
              {{ row.batches.pending }} 批</span
            ></template
          ></el-table-column
        >
        <el-table-column label="异常批次" width="80"
          ><template #default="{ row }"
            ><el-tag :type="row.batches.failed ? 'danger' : 'info'">{{
              row.batches.failed
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column label="最近核对" width="90"
          ><template #default="{ row }">{{
            row.audit?.status_label || "未核对"
          }}</template></el-table-column
        >
        <el-table-column label="操作" width="175" fixed="right"
          ><template #default="{ row }"
            ><el-button
              link
              type="primary"
              @click="
                router.push({
                  path: '/tasks/settings',
                  query: { task: row.id }
                })
              "
              >设置</el-button
            ><el-button
              link
              type="primary"
              :disabled="busy !== undefined || row.status === 'completed'"
              @click="action(row.id, row.paused ? 'resume' : 'pause')"
              >{{
                row.status === "completed"
                  ? "已完成"
                  : row.paused
                    ? row.batches.total
                      ? "继续"
                      : "开始"
                    : "暂停"
              }}</el-button
            ><el-dropdown
              class="ml-3"
              trigger="click"
              :disabled="busy !== undefined"
            >
              <el-button link type="primary" :disabled="busy !== undefined"
                >更多</el-button
              >
              <template #dropdown
                ><el-dropdown-menu>
                  <el-dropdown-item @click="openLatency(row.id)"
                    >投递延迟</el-dropdown-item
                  ><el-dropdown-item @click="action(row.id, 'audit')"
                    >搬运核对</el-dropdown-item
                  >
                  <el-dropdown-item
                    @click="
                      router.push({
                        path: '/tasks/failures',
                        query: { task: row.id }
                      })
                    "
                    >失败与补搬</el-dropdown-item
                  >
                  <el-dropdown-item divided @click="action(row.id, 'delete')"
                    >删除任务</el-dropdown-item
                  >
                </el-dropdown-menu></template
              >
            </el-dropdown></template
          ></el-table-column
        >
        <template #empty
          ><el-empty
            :description="
              search || status
                ? '没有符合条件的任务'
                : '暂无任务，请先登录账号，再创建搬运任务'
            "
            ><div class="flex gap-2">
              <el-button @click="router.push('/accounts/index')"
                >账号管理</el-button
              ><el-button
                type="primary"
                @click="router.push('/tasks/receivers')"
                >频道与绑定</el-button
              >
            </div></el-empty
          ></template
        >
      </el-table>
      <footer class="relay-task-footer">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="size"
          :total="data?.total || 0"
          :page-sizes="[20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          :disabled="busy !== undefined"
        />
        <div>
          本页 {{ tasks.length }} 项 · 最近更新
          {{ dateText(data?.generated_at) }}
        </div>
      </footer>
    </section>
  </div>
</template>
