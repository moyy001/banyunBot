// Relay adapter: all authentication remains in the server's HttpOnly session cookie.
import { ElMessage } from "element-plus";

export interface Task {
  id: number;
  source: string;
  target: string;
  status: string;
  status_label: string;
  paused: boolean;
  phase: string;
  mode: string;
  phase_label: string;
  mode_label: string;
  updated_at: string;
  batches: { total: number; success: number; pending: number; failed: number };
  audit: { status_label: string; issues: number } | null;
}
export interface TaskPage {
  generated_at: string;
  items: Task[];
  total: number;
  offset: number;
  limit: number;
  has_more: boolean;
  selected: Task | null;
}
export interface AuditIssue {
  code: string;
  code_label: string;
  detail: string;
  detail_label: string;
  severity: string;
  severity_label: string;
  batch_id: number | null;
}
export interface AuditRecord {
  id: number;
  task_id: number;
  scope: string;
  scope_label: string;
  status: string;
  status_label: string;
  checked_batches: number;
  checked_messages: number;
  issues: number;
  issue_details?: AuditIssue[];
  completed_at: string;
}
export type AttentionReason =
  | "ambiguous"
  | "failed"
  | "unsupported"
  | "task_error"
  | "telegram_wait";

export interface AttentionItem {
  task_id: number;
  source: string;
  target: string;
  reason: AttentionReason;
}

export interface Overview {
  generated_at: string;
  onboarding?: {
    account_ready: boolean;
    source_channels: number;
    receiver_channels: number;
  };
  summary: {
    tasks: number;
    active: number;
    paused: number;
    runtime_loaded: number;
    batches: number;
    successful_batches: number;
    failed_batches: number;
    telegram_premium: boolean | null;
  };
  attention?: { items: AttentionItem[]; limited: boolean };
  tasks: Task[];
  audits: AuditRecord[];
  logs: any[];
}
let csrf = "";
let bootstrap: Promise<boolean> | undefined;
const errors: Record<string, string> = {
  invalid_admin_token: "后台访问令牌不正确，请检查后重试",
  invalid_csrf: "登录状态已更新，请刷新页面后重试",
  unauthorized: "登录已过期，请重新登录",
  invalid_api_id: "API ID 必须为正整数",
  invalid_api_hash: "API Hash 必须为 32 位字符",
  invalid_phone: "请输入包含国家区号的手机号，例如 +8613800000000",
  invalid_label: "请填写账号名称（最多 80 字）",
  invalid_premium_expiry: "Premium 到期日期格式不正确",
  invalid_code: "验证码不正确，请重新输入",
  invalid_password: "两步验证密码不正确，请重新输入",
  code_expired: "验证码已过期，请重新发送",
  "login session expired": "本次登录已结束，请重新发送验证码",
  login_service_closed: "登录服务正在停止，请稍后重试",
  invalid_account_input: "账号信息格式不正确，请检查后重试",
  invalid_login_input: "登录信息格式不正确，请检查后重试",
  too_many_pending_logins: "待完成的登录过多，请稍后重试",
  account_already_exists: "这个账号已经添加，无需重复登录，请在账号管理中使用",
  phone_login_pending:
    "该手机号正在登录，请继续原来的验证步骤，不会重复发送验证码",
  account_verification_unavailable: "暂时无法核实已有账号，请稍后重试",
  assignment_refresh_busy: "已有任务正在检测权限，请稍后重试",
  assignment_timeout: "权限检测超时，原有缓存未更新",
  setup_busy: "配置检查正在进行，请稍后重试",
  preview_busy: "另一个预览正在进行，请稍后重试",
  invalid_preview_input: "请检查任务 ID、消息 ID 和测试文字",
  invalid_rule_or_entity: "替换规则或表情实体不符合要求",
  task_not_found: "任务不存在，请核对任务 ID",
  source_message_not_found: "来源消息不存在或无法读取",
  source_read_timeout: "读取来源消息超时，请检查账号与网络",
  request_failed: "操作未完成，请查看系统事件",
  account_manager_disabled: "账号管理未启用"
};
export function errorMessage(value: string): string {
  if (value?.includes("PhoneCodeInvalid")) return "验证码不正确，请重新输入";
  if (value?.includes("PhoneCodeExpired")) return "验证码已过期，请重新发送";
  if (value?.includes("PasswordHashInvalid")) return "两步验证密码不正确";
  return errors[value] || value || "请求失败，请稍后重试";
}
export class RelayRequestError extends Error {
  constructor(
    readonly code: string,
    message?: string
  ) {
    super(errorMessage(message || code));
    this.name = "RelayRequestError";
  }
}
export async function getSession(): Promise<boolean> {
  const response = await fetch("/admin/api/session", {
    credentials: "same-origin",
    cache: "no-store"
  });
  if (response.status === 401) {
    csrf = "";
    return false;
  }
  if (!response.ok) throw new Error("后台连接失败，请检查本地服务");
  const data = await response.json();
  csrf = data.csrf;
  return true;
}
export function ensureSession(): Promise<boolean> {
  return (bootstrap ??= getSession());
}
export async function request<T = any>(
  path: string,
  body?: object,
  method = "POST"
): Promise<T> {
  if (body !== undefined && !csrf) await getSession();
  const response = await fetch(`/admin/api/${path}`, {
    credentials: "same-origin",
    cache: "no-store",
    ...(body === undefined
      ? {}
      : {
          method,
          headers: { "Content-Type": "application/json", "X-Relay-CSRF": csrf },
          body: JSON.stringify(body)
        })
  });
  if (response.status === 401) {
    bootstrap = undefined;
    location.hash = "/login";
  }
  const data = await response.json();
  if (!response.ok || data.ok === false)
    throw new RelayRequestError(
      data.code || data.error || "request_failed",
      data.error
    );
  return data;
}
export async function login(token: string) {
  const response = await fetch("/admin/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    body: new URLSearchParams({ token })
  });
  if (response.status === 429) throw new Error("登录尝试过多，请五分钟后再试");
  const data = await response.json();
  if (!response.ok || !data.ok) throw new Error(errorMessage(data.error));
  csrf = data.csrf;
  bootstrap = Promise.resolve(true);
  return profile();
}
export function profile() {
  // UI markers for the upstream layout; these values grant no server access.
  return {
    avatar: "",
    username: "管理员",
    nickname: "管理员",
    roles: ["admin"],
    permissions: ["*:*:*"],
    accessToken: "cookie-session",
    refreshToken: "",
    expires: new Date(Date.now() + 12 * 3600_000)
  };
}
export async function logout() {
  try {
    await fetch("/admin/logout", {
      method: "POST",
      credentials: "same-origin",
      body: new URLSearchParams({ csrf })
    });
  } finally {
    csrf = "";
    bootstrap = undefined;
  }
}
export const overview = () => request<Overview>("overview");
export const dateText = (value: string | undefined) =>
  value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—";
export const notifyError = (error: unknown) =>
  ElMessage.error(error instanceof Error ? error.message : "操作失败");
