import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useTaskList } from "./useOverview";

const selectedTask = ref<number>();

export function useTaskSelection(options: { canLeave?: () => boolean } = {}) {
  const route = useRoute();
  const router = useRouter();
  const blockedOnly = () => route.query.scope === "blocked";
  const { data, loading, failed, refresh } = useTaskList({
    selectedId: () =>
      route.query.task !== undefined
        ? Number(route.query.task)
        : blockedOnly()
          ? undefined
          : selectedTask.value,
    blockedOnly
  });
  const tasks = computed(() => {
    const values = data.value?.items || [];
    const pinned = data.value?.selected;
    return pinned && !values.some(task => task.id === pinned.id)
      ? [pinned, ...values]
      : values;
  });
  const current = ref<number>();
  function select(value: number | undefined, fromLink = false) {
    if (value === current.value) return;
    if (current.value && options.canLeave?.() === false) return;
    current.value = value;
    selectedTask.value = value;
    if (value && !fromLink && Number(route.query.task) !== value)
      void router.replace({ query: { ...route.query, task: String(value) } });
  }
  const id = computed({
    get: () => current.value,
    set: value => select(value)
  });
  watch(
    data,
    value => {
      if (!value) return;
      const explicit = route.query.task !== undefined;
      const wanted = explicit
        ? Number(route.query.task)
        : blockedOnly()
          ? undefined
          : current.value || selectedTask.value;
      select(
        tasks.value.find(task => task.id === wanted)?.id ||
          (explicit ? undefined : value.items[0]?.id),
        true
      );
    },
    { immediate: true }
  );
  async function refreshTasks() {
    if (options.canLeave?.() === false) return;
    await refresh();
  }
  return { tasks, id, loading, failed, refreshTasks };
}
