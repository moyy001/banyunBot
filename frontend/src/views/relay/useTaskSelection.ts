import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useOverview } from "./useOverview";

const selectedTask = ref<number>();

export function useTaskSelection(options: { canLeave?: () => boolean } = {}) {
  const route = useRoute();
  const router = useRouter();
  const { data: overview, loading, failed, refresh } = useOverview();
  const tasks = computed(() => overview.value?.tasks || []);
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
    tasks,
    values => {
      if (!overview.value) return;
      if (values.some(task => task.id === current.value)) return;
      const explicit = route.query.task !== undefined;
      const wanted = explicit ? Number(route.query.task) : selectedTask.value;
      select(
        values.find(task => task.id === wanted)?.id ||
          (explicit ? undefined : values[0]?.id),
        true
      );
    },
    { immediate: true }
  );
  watch(
    () => route.query.task,
    value => {
      const wanted = Number(value);
      if (value !== undefined && overview.value)
        select(tasks.value.find(task => task.id === wanted)?.id, true);
    }
  );
  async function refreshTasks() {
    if (options.canLeave?.() === false) return;
    await refresh();
  }
  return { tasks, id, loading, failed, refreshTasks };
}
