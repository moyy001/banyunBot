<script setup lang="ts">
import { computed } from "vue";
import { useRouter } from "vue-router";
import { dateText } from "@/api/relay";
import { useOverview } from "@/views/relay/useOverview";
import TaskCreate from "@/views/relay/TaskCreate.vue";
defineOptions({ name: "Welcome" });
const router = useRouter();
const { data, loading, failed, refresh } = useOverview();
const progress = computed(() => {
  if (data.value?.summary.tasks)
    return {
      step: data.value.summary.active ? 4 : 3,
      label: "查看绑定与运行状态",
      path: "/tasks/index"
    };
  const setup = data.value?.onboarding;
  if (!setup)
    return { step: 0, label: "查看频道与绑定", path: "/tasks/sources" };
  if (!setup.account_ready)
    return { step: 0, label: "登录搬运账号", path: "/accounts/index" };
  if (!setup.source_channels)
    return { step: 1, label: "添加来源频道", path: "/tasks/sources" };
  if (!setup.receiver_channels)
    return { step: 1, label: "添加接收频道", path: "/tasks/receivers" };
  return { step: 2, label: "检查权限并建立绑定", path: "/tasks/receivers" };
});
const metrics = computed(() => [
  { title: "任务总数", value: data.value?.summary.tasks ?? 0 },
  { title: "活跃任务", value: data.value?.summary.active ?? 0 },
  { title: "成功批次", value: data.value?.summary.successful_batches ?? 0 },
  { title: "异常批次", value: data.value?.summary.failed_batches ?? 0 }
]);
const taskStatus = (task: any) =>
  task.status === "completed"
    ? "已完成"
    : task.status === "error"
      ? "异常"
      : task.paused
        ? "已暂停"
        : task.status_label;
</script>
<template>
  <div class="relay-page relay-overview">
    <header class="relay-page-header">
      <div>
        <div class="relay-eyebrow">工作台 / OVERVIEW</div>
        <h1>运行总览</h1>
        <p>查看频道搬运进度，处理需要关注的任务。</p>
      </div>
      <div class="relay-actions">
        <el-button
          :loading="loading"
          aria-label="刷新运行数据"
          @click="refresh()"
          >刷新数据</el-button
        >
        <TaskCreate @created="refresh()" />
      </div>
    </header>
    <el-alert
      v-if="failed"
      type="error"
      :closable="false"
      class="mb-5"
      title="数据更新失败，当前保留上次结果。请检查连接后重试。"
    />
    <dl
      class="relay-metrics"
      aria-label="运行统计"
      :aria-busy="loading && !data"
    >
      <div
        v-for="(metric, index) in metrics"
        :key="metric.title"
        class="relay-metric"
      >
        <dt>{{ metric.title }}</dt>
        <dd>{{ data ? metric.value.toLocaleString("zh-CN") : "—" }}</dd>
        <small>{{
          [
            "全部搬运绑定",
            "历史、追赶与实时任务",
            "已确认发送成功",
            "失败、待核对与不支持"
          ][index]
        }}</small>
      </div>
    </dl>
    <div v-if="data?.summary.failed_batches" class="relay-attention">
      <span
        ><strong>{{ data.summary.failed_batches }} 个异常批次待处理</strong
        ><span class="relay-text-muted">
          · 先核对目标频道，再决定是否补搬</span
        ></span
      >
      <el-button
        link
        type="primary"
        @click="
          router.push({ path: '/tasks/failures', query: { scope: 'blocked' } })
        "
        >查看异常 →</el-button
      >
    </div>
    <section v-if="data && !data.summary.tasks" class="relay-onboarding">
      <h2>完成配置，创建第一个任务</h2>
      <p>登录账号 → 登记频道 → 建立绑定 → 检查设置后开始搬运。</p>
      <el-button type="primary" @click="router.push(progress.path)">{{
        progress.label
      }}</el-button>
    </section>
    <div class="relay-overview-grid">
      <section
        class="relay-workspace-panel"
        aria-labelledby="recent-tasks-heading"
      >
        <div class="relay-section-title">
          <div>
            <h2 id="recent-tasks-heading">近期搬运任务</h2>
            <p>最近创建的 5 个绑定</p>
          </div>
          <el-button link type="primary" @click="router.push('/tasks/index')"
            >全部任务 →</el-button
          >
        </div>
        <el-table
          v-loading="loading && !data"
          :data="data?.tasks.slice(0, 5) || []"
          row-key="id"
        >
          <el-table-column label="搬运路径" min-width="250">
            <template #default="{ row }">
              <div class="relay-table-route">
                <span>{{ row.source }}</span
                ><span class="relay-route-arrow" aria-label="转发至">→</span
                ><span>{{ row.target }}</span>
              </div>
              <div class="relay-table-subtitle">
                #{{ row.id }} · {{ row.mode_label }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="115"
            ><template #default="{ row }"
              ><span
                class="relay-status"
                :data-state="
                  row.status === 'error'
                    ? 'error'
                    : row.paused
                      ? 'paused'
                      : row.status
                "
                >{{ taskStatus(row) }}</span
              ></template
            ></el-table-column
          >
          <el-table-column label="成功 / 待发送" width="135"
            ><template #default="{ row }"
              ><span class="relay-numeric"
                >{{ row.batches?.success ?? 0 }}
                <span class="relay-text-muted"
                  >/ {{ row.batches?.pending ?? 0 }}</span
                ></span
              ></template
            ></el-table-column
          >
          <el-table-column label="操作" width="100" align="right"
            ><template #default="{ row }"
              ><el-button
                link
                type="primary"
                @click="
                  router.push({
                    path: '/tasks/settings',
                    query: { task: String(row.id) }
                  })
                "
                >查看设置</el-button
              ></template
            ></el-table-column
          >
          <template #empty>
            <el-skeleton v-if="loading && !data" :rows="3" :animated="false" />
            <el-empty
              v-else
              :description="failed ? '暂时无法获取任务' : '还没有搬运任务'"
              :image-size="72"
              ><el-button
                :disabled="!data"
                @click="router.push(progress.path)"
                >{{ progress.label }}</el-button
              ></el-empty
            >
          </template>
        </el-table>
        <footer class="relay-overview-footer">
          <span>每 15 秒更新 · 隐藏页面时暂停自动刷新</span
          ><span>最近更新 {{ dateText(data?.generated_at) }}</span>
        </footer>
      </section>
      <aside class="relay-inspector" aria-label="运行上下文">
        <h2>运行信息</h2>
        <dl>
          <dt>已加载任务</dt>
          <dd>{{ data?.summary.runtime_loaded ?? "—" }}</dd>
          <dt>已暂停</dt>
          <dd>{{ data?.summary.paused ?? "—" }}</dd>
          <dt>来源频道</dt>
          <dd>{{ data?.onboarding?.source_channels ?? "—" }}</dd>
          <dt>接收频道</dt>
          <dd>{{ data?.onboarding?.receiver_channels ?? "—" }}</dd>
        </dl>
        <h3>常用操作</h3>
        <button
          class="relay-quick-link"
          @click="router.push('/accounts/index')"
        >
          <span>账号与权限</span><span aria-hidden="true">↗</span>
        </button>
        <button
          class="relay-quick-link"
          @click="router.push('/tasks/receivers')"
        >
          <span>频道与绑定</span><span aria-hidden="true">↗</span>
        </button>
        <button class="relay-quick-link" @click="router.push('/system/setup')">
          <span>配置检查</span><span aria-hidden="true">↗</span>
        </button>
        <h3>发送保护</h3>
        <p class="relay-text-muted" style="font-size: 12px; line-height: 1.9">
          发送结果不明时停止自动重发。处理异常前，请先核对目标频道。
        </p>
      </aside>
    </div>
  </div>
</template>
