export interface PacingForm {
  mode: string;
  speed_factor: number;
  min_delay_seconds: number;
  max_delay_seconds: number;
  fixed_delay_seconds: number;
}

// Validate only the fields used by the selected strategy. Hidden drafts stay intact.
export function pacingProblem(value: PacingForm, live = false): string {
  const stage = live ? "实时新帖" : "历史旧帖";
  const seconds = (n: number) =>
    typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 31536000;
  switch (value.mode) {
    case "immediate":
      return "";
    case "fixed_interval":
      return seconds(value.fixed_delay_seconds)
        ? ""
        : `${stage}：固定间隔需填写 0～31536000 秒。`;
    case "source_interval":
      if (live) return "";
      if (
        !Number.isFinite(value.speed_factor) ||
        value.speed_factor < 0.001 ||
        value.speed_factor > 1000000
      )
        return `${stage}：时间压缩倍率需填写 0.001～1000000。`;
      break;
    case "random_interval":
      break;
    default:
      return `${stage}：请选择发送节奏。`;
  }
  if (!seconds(value.min_delay_seconds) || !seconds(value.max_delay_seconds))
    return `${stage}：间隔需填写 0～31536000 秒。`;
  if (
    (value.mode === "random_interval" || value.max_delay_seconds !== 0) &&
    value.max_delay_seconds < value.min_delay_seconds
  )
    return `${stage}：最大间隔不能小于最小间隔。${value.mode === "random_interval" ? "随机间隔的 0 表示 0 秒，不表示不限。" : ""}`;
  return "";
}

export function pacingRequest(value: PacingForm, live = false): PacingForm {
  const problem = pacingProblem(value, live);
  if (problem) throw new Error(problem);
  const result: PacingForm = {
    mode: value.mode,
    speed_factor: 1,
    min_delay_seconds: 0,
    max_delay_seconds: 0,
    fixed_delay_seconds: 0
  };
  if (value.mode === "fixed_interval")
    result.fixed_delay_seconds = value.fixed_delay_seconds;
  if (
    value.mode === "random_interval" ||
    (value.mode === "source_interval" && !live)
  ) {
    result.min_delay_seconds = value.min_delay_seconds;
    result.max_delay_seconds = value.max_delay_seconds;
  }
  if (value.mode === "source_interval" && !live)
    result.speed_factor = value.speed_factor;
  return result;
}
