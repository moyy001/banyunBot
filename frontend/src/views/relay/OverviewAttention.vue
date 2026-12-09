<script setup lang="ts">
import type { AttentionReason, Overview } from "@/api/relay";

defineProps<{ snapshot: Overview }>();

const reasons: Record<AttentionReason, [string, string, string]> = {
  ambiguous: [
    "发送结果不明",
    "先核对目标频道是否收到，不要直接补搬。",
    "查看待核对批次"
  ],
  failed: ["投递失败", "查看失败原因，再决定是否补搬。", "查看失败记录"],
  unsupported: [
    "内容不支持",
    "检查来源内容和任务规则，再决定是否跳过。",
    "查看阻塞批次"
  ],
  task_error: ["任务异常", "查看任务状态和最近运行记录。", "查看任务"],
  telegram_wait: [
    "等待 Telegram 限流",
    "系统正在等待，可查看投递延迟，不需要手动重试。",
    "查看延迟"
  ]
};

function taskRoute(reason: AttentionReason, task: number) {
  if (reason === "task_error")
    return { path: "/tasks/index", query: { task: String(task) } };
  return {
    path: "/tasks/failures",
    query: { scope: "blocked", task: String(task) }
  };
}
</script>

<template>
  <section class="attention-panel" aria-labelledby="overview-attention-title">
    <header>
      <div>
        <h2 id="overview-attention-title">待处理任务</h2>
        <p v-if="snapshot.attention?.limited">仅显示优先处理的 5 条。</p>
      </div>
      <RouterLink
        v-if="snapshot.summary.failed_batches"
        :to="{ path: '/tasks/failures', query: { scope: 'blocked' } }"
        >全部阻塞任务</RouterLink
      >
    </header>

    <p
      v-if="
        snapshot.summary.tasks > 0 &&
        snapshot.onboarding?.account_ready === false
      "
      class="attention-account"
    >
      <strong>搬运账号未就绪</strong>
      <span>当前没有可用的读取账号，先到账号页检查连接。</span>
      <RouterLink to="/accounts/index">检查搬运账号</RouterLink>
    </p>

    <ul v-if="snapshot.attention?.items.length" class="attention-list">
      <li v-for="item in snapshot.attention.items" :key="item.task_id">
        <div>
          <span
            class="attention-label"
            :class="{ waiting: item.reason === 'telegram_wait' }"
          >
            {{ reasons[item.reason][0] }}
          </span>
          <strong class="attention-task"
            >{{ item.source }} → {{ item.target }}</strong
          >
          <p>{{ reasons[item.reason][1] }}</p>
        </div>
        <a
          v-if="item.reason === 'telegram_wait'"
          :href="`/admin/tasks/${item.task_id}/latency`"
          >{{ reasons[item.reason][2] }}</a
        >
        <RouterLink v-else :to="taskRoute(item.reason, item.task_id)">
          {{ reasons[item.reason][2] }}
        </RouterLink>
      </li>
    </ul>
    <p v-else-if="snapshot.summary.failed_batches" class="attention-empty">
      有阻塞批次，打开「全部阻塞任务」查看。
    </p>
    <p
      v-else-if="
        snapshot.summary.tasks === 0 ||
        snapshot.onboarding?.account_ready !== false
      "
      class="attention-empty"
    >
      {{
        snapshot.summary.tasks === 0
          ? "暂无任务。可按下方指引建立第一条搬运绑定。"
          : "当前未发现待处理任务。"
      }}
    </p>
    <RouterLink v-if="snapshot.attention?.limited" to="/tasks/index">
      查看任务列表
    </RouterLink>
  </section>
</template>

<style scoped>
.attention-panel {
  padding: 18px 22px;
  margin-bottom: 18px;
  background: var(--relay-surface);
  border: 1px solid var(--relay-line);
  border-radius: var(--relay-radius);
}

header,
li,
.attention-account {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  align-items: center;
  justify-content: space-between;
}

h2 {
  margin: 0;
  font-size: 17px;
}

p {
  margin: 4px 0 0;
  color: var(--relay-muted);
}

a {
  color: var(--relay-accent);
  font-weight: 500;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.attention-list {
  padding: 0;
  margin: 8px 0 6px;
  list-style: none;
}

li,
.attention-account {
  padding: 10px 0;
  border-top: 1px solid var(--relay-line);
}

.attention-account {
  margin-top: 10px;
}

.attention-label {
  display: inline-block;
  padding: 2px 7px;
  margin: 0 6px 2px 0;
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border-radius: 4px;
}

.attention-label.waiting {
  color: var(--relay-ink);
  background: var(--relay-soft);
}

.attention-task {
  overflow-wrap: anywhere;
}

@media (width <= 600px) {
  .attention-panel {
    padding: 14px;
  }

  li,
  .attention-account {
    align-items: flex-start;
  }
}
</style>
