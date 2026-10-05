import type { Task } from "@/api/relay";

export const taskStatus = (task: Task) =>
  ["completed", "error"].includes(task.status)
    ? task.status
    : task.paused
      ? "paused"
      : task.status;
export const taskStatusLabel = (task: Task) =>
  taskStatus(task) === "paused" ? "已暂停" : task.status_label;
export const taskStatusType = (task: Task) =>
  taskStatus(task) === "error"
    ? "danger"
    : taskStatus(task) === "paused"
      ? "info"
      : "success";
