<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useDraftGuard } from "./useDraftGuard";
const data = ref<any>(),
  reading = ref(true),
  busy = ref(false),
  section = ref("reply");
const { dirty, markSaved, restoreSaved, canLeave } = useDraftGuard(
  () => data.value?.buttons,
  () => busy.value
);
const sections = {
  reply: "常驻功能按钮",
  home: "Bot 首页",
  config: "设置中心",
  operations: "系统运维",
  task: "任务操作",
  settings: "任务设置",
  notifications: "通知按钮",
  mode: "模式按钮",
  pacing: "历史节奏",
  live_pacing: "实时节奏",
  text: "文字规则",
  image: "图片检测",
  retry: "失败补搬",
  other: "其他已使用按钮"
};
const buttons = computed(
  () =>
    data.value?.buttons.filter((b: any) => b.section === section.value) || []
);
function waitLabel(seconds: number) {
  const value = Math.max(1, Math.ceil(seconds));
  if (value >= 3600) {
    const totalMinutes = Math.ceil(value / 60);
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return `${hours} 小时${minutes ? ` ${minutes} 分钟` : ""}`;
  }
  if (value >= 60) return `${Math.ceil(value / 60)} 分钟`;
  return `${value} 秒`;
}
const keyboardRows = computed(() => {
  const rows = new Map<number, any[]>();
  for (const button of [...(data.value?.buttons || [])]
    .filter((b: any) => b.section === "reply" && b.enabled)
    .sort(
      (a: any, b: any) =>
        Number(a.row) - Number(b.row) || Number(a.order) - Number(b.order)
    )) {
    const row = Number(button.row);
    if (!rows.has(row)) rows.set(row, []);
    rows.get(row)!.push(button);
  }
  return [...rows.values()];
});
async function load() {
  if (busy.value || (reading.value && data.value)) return;
  if (dirty.value && !canLeave()) return;
  await read();
}
async function read() {
  reading.value = true;
  try {
    data.value = await request("bot/menu");
    markSaved();
  } catch (error) {
    notifyError(error);
  } finally {
    reading.value = false;
  }
}
async function discard() {
  if (busy.value || reading.value) return;
  busy.value = true;
  try {
    await ElMessageBox.confirm(
      "放弃未保存的按钮修改，读取已保存的布局？",
      "放弃修改",
      { type: "warning" }
    );
    restoreSaved(buttons => {
      if (data.value) data.value.buttons = buttons;
    });
    await read();
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
async function save(action = "save") {
  if (busy.value || reading.value || !data.value) return;
  if (action === "sync" && dirty.value)
    return ElMessage.info("请先保存按钮修改，再同步已保存的布局。");
  busy.value = true;
  try {
    if (action === "reset")
      await ElMessageBox.confirm(
        "将所有 Bot 按钮恢复为项目默认名称、顺序和显示状态？",
        "恢复默认按钮",
        { type: "warning" }
      );
    data.value = await request("bot/menu", {
      action,
      buttons: data.value.buttons
    });
    markSaved();
    if (data.value.sync?.retry_after)
      ElMessage.warning(
        `配置已保存，Telegram 暂时限流，${waitLabel(data.value.sync.retry_after)}后自动重试`
      );
    else if (data.value.sync?.failed)
      ElMessage.warning(
        `配置已保存，有 ${data.value.sync.failed} 项暂未同步成功，请检查网络后重试`
      );
    else
      ElMessage.success(action === "save" ? "按钮已保存并同步" : "同步已完成");
  } catch (error) {
    if (error !== "cancel" && error !== "close") notifyError(error);
  } finally {
    busy.value = false;
  }
}
onMounted(load);
</script>
<template>
  <el-card shadow="never"
    ><template #header>Bot 按钮与自动同步</template>
    <el-alert
      class="mb-5"
      type="info"
      :closable="false"
      title="默认自动生成管理菜单和任务按钮。可修改名称、行号、顺序与显示状态，操作绑定由项目代码确定；不会生成无对应功能的按钮。"
    />
    <div class="flex gap-3 flex-wrap mb-5">
      <el-button
        type="primary"
        :loading="busy"
        :disabled="reading || !data || !dirty"
        @click="save()"
        >保存并同步</el-button
      ><el-button
        :loading="busy"
        :disabled="reading || !data || dirty"
        @click="save('sync')"
        >立即同步</el-button
      ><el-button :disabled="busy || reading || !data" @click="save('reset')"
        >恢复默认</el-button
      ><el-button :disabled="busy || reading || dirty" @click="load"
        >刷新布局</el-button
      >
      <el-button
        v-if="dirty"
        :disabled="busy || reading"
        type="warning"
        plain
        @click="discard"
        >放弃修改</el-button
      >
      <el-tag v-if="dirty" type="warning">有未保存修改</el-tag>
    </div>
    <el-skeleton :loading="reading && !data" :rows="8" :animated="false">
      <div v-if="data" class="mb-4 text-gray-400 text-sm">
        已记录 {{ data.tracked_messages || 0 }} 条管理菜单 · 最近同步成功
        {{ data.sync?.updated || 0 }} 条 · 失败 {{ data.sync?.failed || 0 }} 项
        · 命令菜单 {{ data.sync?.commands ? "已设置" : "等待设置" }}
      </div>
      <el-alert
        v-if="data?.sync?.retry_after"
        class="mb-4"
        type="warning"
        :closable="false"
        :title="`配置已保存。Telegram 暂时限流，${waitLabel(data.sync.retry_after)}后自动重试；可重新读取查看结果。`"
      />
      <el-alert
        v-if="section === 'reply'"
        class="mb-4"
        type="info"
        :closable="false"
        title="这些按钮显示在 Bot 输入框上方。保存后更新已登记的键盘，也可发送 /start 读取最新布局；按钮名称修改后仍对应原功能。"
      />
      <div v-if="section === 'reply' && data" class="keyboard-preview mb-5">
        <p class="font-semibold mb-3">管理员常驻键盘预览</p>
        <div
          v-for="(row, index) in keyboardRows"
          :key="index"
          class="keyboard-preview-row"
        >
          <span
            v-for="button in row"
            :key="button.key"
            class="keyboard-preview-button"
            >{{ button.label || button.default_label }}</span
          >
        </div>
        <p v-if="!keyboardRows.length" class="text-sm text-gray-500">
          当前所有常驻按钮均已隐藏。
        </p>
        <p class="mt-3 text-sm text-gray-500">
          下方调整名称、显示或顺序后，预览立即变化；保存后同步到 Bot。
        </p>
      </div>
      <el-tabs v-model="section"
        ><el-tab-pane
          v-for="(label, key) in sections"
          :key="key"
          :name="key"
          :label="label"
      /></el-tabs>
      <el-table :data="buttons" stripe
        ><el-table-column
          prop="default_label"
          label="项目默认按钮"
          min-width="160" /><el-table-column label="自定义名称" min-width="190"
          ><template #default="{ row }"
            ><el-input
              v-model="row.label"
              :disabled="busy || reading"
              maxlength="40"
              placeholder="留空使用默认名称" /></template></el-table-column
        ><el-table-column label="显示" width="100"
          ><template #default="{ row }"
            ><el-switch
              v-model="row.enabled"
              :disabled="
                busy || reading || row.required
              " /></template></el-table-column
        ><el-table-column label="行号" width="130"
          ><template #default="{ row }"
            ><el-input-number
              v-model="row.row"
              :disabled="busy || reading"
              :min="0"
              :max="50"
              controls-position="right"
              style="width: 100px" /></template></el-table-column
        ><el-table-column label="同行顺序" width="130"
          ><template #default="{ row }"
            ><el-input-number
              v-model="row.order"
              :disabled="busy || reading"
              :min="0"
              :max="50"
              controls-position="right"
              style="width: 100px" /></template></el-table-column
        ><template #empty
          ><el-empty
            description="这些按钮将在 Bot 中使用对应页面后自动登记" /></template
      ></el-table>
      <p class="text-sm text-gray-400 mt-5">
        行号和同行顺序从 0
        开始。返回与任务列表入口保留。同步更新已记录的管理菜单；之后打开的菜单自动采用最新配置。
      </p>
    </el-skeleton>
  </el-card>
</template>
<style scoped>
.keyboard-preview {
  max-width: 600px;
  padding: 16px;
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
}
.keyboard-preview-row {
  display: flex;
  gap: 8px;
  margin-top: 8px;
  flex-wrap: wrap;
}
.keyboard-preview-button {
  flex: 1;
  min-width: 100px;
  padding: 10px 6px;
  text-align: center;
  color: var(--el-text-color-primary);
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
}
</style>
