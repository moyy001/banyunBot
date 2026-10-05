import { computed, onMounted, onUnmounted, ref, shallowRef } from "vue";
import { overview, notifyError, type Overview } from "@/api/relay";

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
