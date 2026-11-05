import { computed, onUnmounted, ref, watch } from "vue";
import { ElMessageBox } from "element-plus";
import { request, notifyError } from "@/api/relay";
import { useDraftGuard } from "./useDraftGuard";
import { useTaskSelection } from "./useTaskSelection";

export function useTaskDetails(
  options: {
    editable?: (data: any) => unknown;
    busy?: () => boolean;
    canLeave?: () => boolean;
  } = {}
) {
  const data = ref<any>();
  const fetching = ref(false);
  const confirming = ref(false);
  const draft = useDraftGuard(
    () => (data.value ? options.editable?.(data.value) : undefined),
    () => confirming.value || Boolean(options.busy?.())
  );
  let savedData: string | undefined;
  function markSaved() {
    savedData = JSON.stringify(data.value);
    draft.markSaved();
  }
  const canLeave = () => draft.canLeave() && options.canLeave?.() !== false;
  const {
    tasks,
    id,
    failed,
    refreshTasks,
    loading: overviewLoading
  } = useTaskSelection({ canLeave });
  const loading = computed(
    () => fetching.value || (overviewLoading.value && !id.value)
  );
  let generation = 0;
  async function read() {
    const current = ++generation;
    if (!id.value) {
      data.value = undefined;
      fetching.value = false;
      markSaved();
      return;
    }
    fetching.value = true;
    try {
      const result = await request(`management/tasks/${id.value}`);
      if (current === generation) {
        if (!result || typeof result.task !== "object" || !result.task)
          throw new Error("任务详情响应无效，未更新当前任务，请刷新后重试");
        data.value = result;
        markSaved();
      }
    } catch (error) {
      if (current === generation) notifyError(error);
    } finally {
      if (current === generation) fetching.value = false;
    }
  }
  async function load() {
    if (draft.dirty.value || fetching.value || confirming.value) {
      canLeave();
      return;
    }
    await read();
  }
  async function discard() {
    if (confirming.value || options.busy?.() || fetching.value) return;
    const taskId = id.value;
    const current = generation;
    confirming.value = true;
    try {
      await ElMessageBox.confirm(
        "放弃当前未保存的修改，重新读取已保存的设置？",
        "放弃修改",
        { type: "warning" }
      );
      if (
        current !== generation ||
        taskId !== id.value ||
        options.busy?.() ||
        fetching.value
      )
        return;
      data.value = savedData === undefined ? undefined : JSON.parse(savedData);
      draft.markSaved();
      confirming.value = false;
      await read();
    } catch (error) {
      if (current === generation && error !== "cancel" && error !== "close")
        notifyError(error);
    } finally {
      confirming.value = false;
    }
  }
  watch(
    id,
    () => {
      data.value = undefined;
      markSaved();
      void read();
    },
    { immediate: true }
  );
  onUnmounted(() => {
    generation++;
  });
  return {
    tasks,
    id,
    failed,
    refreshTasks,
    data,
    loading,
    load,
    discard,
    dirty: draft.dirty,
    markSaved
  };
}
