<script setup lang="ts">
import { computed } from "vue";
import { useRouter } from "vue-router";
import { dateText } from "@/api/relay";
import { useOverview } from "@/views/relay/useOverview";
import TaskCreate from "@/views/relay/TaskCreate.vue";
defineOptions({ name: "Welcome" });
const router = useRouter();
const { data, loading, refresh } = useOverview();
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
    : task.paused
      ? "已暂停"
      : task.status_label;
</script>
<template>
  <div>
    <el-card shadow="never" class="mb-4"
      ><div class="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 class="text-xl font-semibold mb-2">搬运系统总览</h2>
          <p class="text-gray-400 text-sm">
            查看任务运行状态、发送进度与待处理问题。
          </p>
        </div>
        <div class="flex flex-wrap gap-2">
          <TaskCreate @created="refresh()" />
          <el-button :loading="loading" @click="refresh()">刷新数据</el-button>
        </div>
      </div></el-card
    >
    <el-row :gutter="16"
      ><el-col
        v-for="metric in metrics"
        :key="metric.title"
        :xs="12"
        :sm="12"
        :lg="6"
        class="mb-4"
        ><el-card shadow="never"
          ><el-skeleton :loading="loading && !data" :rows="1" :animated="false"
            ><el-statistic
              :title="metric.title"
              :value="metric.value" /></el-skeleton></el-card></el-col
    ></el-row>
    <el-row :gutter="16">
      <el-col :xs="24" :lg="16" class="mb-4"
        ><el-card shadow="never"
          ><template #header
            ><div class="flex items-center justify-between">
              <span>近期搬运任务</span
              ><el-button
                link
                type="primary"
                @click="router.push('/tasks/index')"
                >查看全部</el-button
              >
            </div></template
          ><el-table
            v-loading="loading && !data"
            :data="data?.tasks.slice(0, 5) || []"
            ><el-table-column prop="id" label="ID" width="65" /><el-table-column
              prop="source"
              label="来源频道"
              min-width="130"
            /><el-table-column
              prop="target"
              label="目标频道"
              min-width="130"
            /><el-table-column label="状态" width="115"
              ><template #default="{ row }"
                ><el-tag
                  :type="
                    row.paused
                      ? 'info'
                      : row.status === 'error'
                        ? 'danger'
                        : 'success'
                  "
                  >{{ taskStatus(row) }}</el-tag
                ></template
              ></el-table-column
            ><el-table-column label="操作" width="110"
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
            ><template #empty
              ><el-skeleton
                v-if="loading && !data"
                :rows="3"
                :animated="false"
              /><el-empty v-else description="还没有搬运任务" :image-size="80"
                ><el-button
                  type="primary"
                  @click="router.push(progress.path)"
                  >{{ progress.label }}</el-button
                ></el-empty
              ></template
            ></el-table
          ></el-card
        ></el-col
      >
      <el-col :xs="24" :lg="8" class="mb-4"
        ><el-card shadow="never"
          ><template #header>开始使用</template
          ><el-steps direction="vertical" :active="progress.step"
            ><el-step
              title="登录搬运账号"
              description="在账号中心填写 API 凭据并完成登录" /><el-step
              title="添加来源和接收频道"
              description="在频道目录分别登记一个来源和一个接收频道" /><el-step
              title="检查权限并建立绑定"
              description="检查来源读取与接收发帖权限，再选择独立来源 → 接收关系" /><el-step
              title="检查设置并开始转发"
              description="调整模式、频率和内容规则，点击对应绑定的开始按钮" /></el-steps
          ><el-divider />
          <div class="flex flex-wrap gap-2">
            <el-button
              type="primary"
              :disabled="!data"
              @click="router.push(progress.path)"
              >{{ progress.label }}</el-button
            >
            <el-button @click="router.push('/accounts/index')"
              >账号中心</el-button
            ><el-button @click="router.push('/system/setup')"
              >配置检查</el-button
            ><el-button @click="router.push('/tasks/index')"
              >任务管理</el-button
            >
          </div></el-card
        ></el-col
      >
    </el-row>
    <el-card shadow="never" v-loading="loading && !data"
      ><template #header>运行信息</template
      ><el-descriptions :column="2" border
        ><el-descriptions-item label="已加载任务实例">{{
          data?.summary.runtime_loaded ?? 0
        }}</el-descriptions-item
        ><el-descriptions-item label="暂停任务">{{
          data?.summary.paused ?? 0
        }}</el-descriptions-item
        ><el-descriptions-item label="自定义表情保护"
          ><el-tag type="success">已启用</el-tag></el-descriptions-item
        ><el-descriptions-item label="最近数据更新">{{
          dateText(data?.generated_at)
        }}</el-descriptions-item></el-descriptions
      ></el-card
    >
  </div>
</template>
