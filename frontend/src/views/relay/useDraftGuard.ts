import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { onBeforeRouteLeave, onBeforeRouteUpdate } from "vue-router";

// A navigation click must never silently discard an operation in progress.
export function useDraftGuard<T>(
  draft: () => T,
  busy: () => boolean = () => false
) {
  const baseline = ref("");
  const serialize = () => JSON.stringify(draft()) ?? "";
  const dirty = computed(() => serialize() !== baseline.value);
  function markSaved() {
    baseline.value = serialize();
  }
  function restoreSaved(restore: (saved: T) => void) {
    // Restore a detached snapshot before any optional network refresh.
    restore(baseline.value ? JSON.parse(baseline.value) : undefined);
    markSaved();
  }
  function canLeave() {
    if (busy()) {
      ElMessage.info("当前操作正在处理，请完成后再切换。");
      return false;
    }
    if (dirty.value) {
      ElMessage.info(
        "未保存的内容已保留。请先保存，或手动取消 / 放弃修改后再切换。"
      );
      return false;
    }
    return true;
  }
  function beforeUnload(event: BeforeUnloadEvent) {
    if (!dirty.value && !busy()) return;
    event.preventDefault();
    event.returnValue = "";
  }
  markSaved();
  onBeforeRouteLeave(canLeave);
  onBeforeRouteUpdate(canLeave);
  onMounted(() => {
    if (typeof window !== "undefined")
      window.addEventListener("beforeunload", beforeUnload);
  });
  onBeforeUnmount(() => {
    if (typeof window !== "undefined")
      window.removeEventListener("beforeunload", beforeUnload);
  });
  return { dirty, markSaved, restoreSaved, canLeave };
}
