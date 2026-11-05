import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import {
  overview,
  notifyError,
  request,
  type Overview,
  type TaskPage
} from "@/api/relay";

const data = shallowRef<Overview>();
const fetching = ref(false);
const attempted = ref(false);
const failed = ref(false);
let pending: Promise<void> | undefined;

export function useOverview() {
  const loading = computed(() => fetching.value || !attempted.value);
  let active = true;
  let timer: ReturnType<typeof setInterval>;
  async function refresh(silent = false) {
    if (!pending) {
      fetching.value = true;
      pending = overview()
        .then(result => {
          data.value = result;
          failed.value = false;
        })
        .catch(error => {
          failed.value = true;
          throw error;
        })
        .finally(() => {
          fetching.value = false;
          attempted.value = true;
          pending = undefined;
        });
    }
    try {
      await pending;
    } catch (error) {
      if (!silent && active) notifyError(error);
    }
  }
  onMounted(() => {
    refresh();
    timer = setInterval(() => {
      if (!document.hidden) refresh(true);
    }, 15000);
  });
  onUnmounted(() => {
    active = false;
    clearInterval(timer);
  });
  return { data, loading, failed, refresh };
}

/** Bounded server pages; a request generation prevents late responses replacing new filters. */
export function useTaskList(
  options: {
    selectedId?: () => number | undefined;
    poll?: boolean;
    blockedOnly?: () => boolean;
  } = {}
) {
  const data = shallowRef<TaskPage>();
  const loading = ref(false);
  const failed = ref(false);
  const query = ref("");
  const status = ref("");
  const page = ref(1);
  const size = ref(20);
  let generation = 0;
  let active = true;
  let debounce: ReturnType<typeof setTimeout> | undefined;
  let timer: ReturnType<typeof setInterval> | undefined;
  async function refresh(silent = false) {
    clearTimeout(debounce);
    const token = ++generation;
    loading.value = true;
    const params = new URLSearchParams({
      offset: String((page.value - 1) * size.value),
      limit: String(size.value),
      q: query.value.trim(),
      status: status.value
    });
    const selected = options.selectedId?.();
    if (options.blockedOnly?.()) params.set("blocked", "true");
    if (selected && Number.isSafeInteger(selected) && selected > 0)
      params.set("selected_id", String(selected));
    try {
      const result = await request<TaskPage>(`tasks?${params}`);
      if (!active || token !== generation) return;
      // Deletion can empty the last page. Move to a valid server page, not a blank dead end.
      if (page.value > 1 && result.offset >= result.total) {
        page.value = Math.max(1, Math.ceil(result.total / size.value));
        return;
      }
      data.value = result;
      failed.value = false;
    } catch (error) {
      if (!active || token !== generation) return;
      failed.value = true;
      if (!silent) notifyError(error);
    } finally {
      if (active && token === generation) loading.value = false;
    }
  }
  watch([query, status, size], () => {
    page.value = 1;
  });
  watch(
    [
      query,
      status,
      page,
      size,
      () => options.selectedId?.(),
      () => options.blockedOnly?.()
    ],
    (values, previous) => {
      ++generation;
      clearTimeout(debounce);
      if (values[0] !== previous[0])
        debounce = setTimeout(() => {
          void refresh();
        }, 250);
      else void refresh();
    }
  );
  onMounted(() => {
    void refresh();
    if (options.poll !== false)
      timer = setInterval(() => {
        if (!document.hidden && !loading.value) void refresh(true);
      }, 15000);
  });
  onUnmounted(() => {
    active = false;
    ++generation;
    clearTimeout(debounce);
    clearInterval(timer);
  });
  return { data, loading, failed, query, status, page, size, refresh };
}
