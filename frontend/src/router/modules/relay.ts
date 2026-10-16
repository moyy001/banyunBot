import Tasks from "~icons/ep/list";
import Accounts from "~icons/ep/user";
import Content from "~icons/ep/edit";
import Notifications from "~icons/ep/bell";
import Authorization from "~icons/ri/shield-keyhole-line";
import Bot from "~icons/ri/robot-2-line";
import Operations from "~icons/ep/monitor";
const Layout = () => import("@/layout/index.vue");
const Tools = () => import("@/views/relay/tools.vue");
const AccountPage = () => import("@/views/relay/accounts.vue");
const Records = () => import("@/views/relay/records.vue");
export default [
  {
    path: "/tasks",
    component: Layout,
    redirect: "/tasks/index",
    meta: { title: "任务管理", icon: Tasks, rank: 2 },
    children: [
      {
        path: "/tasks/index",
        name: "RelayTasks",
        component: () => import("@/views/relay/tasks.vue"),
        meta: { title: "搬运任务" }
      },
      {
        path: "/tasks/sources",
        name: "RelaySources",
        component: () => import("@/views/relay/channels.vue"),
        meta: { title: "来源频道" }
      },
      {
        path: "/tasks/receivers",
        name: "RelayReceivers",
        component: () => import("@/views/relay/channels.vue"),
        meta: { title: "接收频道" }
      },
      {
        path: "/tasks/settings",
        name: "RelayTaskSettings",
        component: () => import("@/views/relay/task-settings.vue"),
        meta: { title: "搬运策略与节奏" }
      },
      {
        path: "/tasks/failures",
        name: "RelayFailures",
        component: () => import("@/views/relay/failures.vue"),
        meta: { title: "失败与补搬" }
      },
      {
        path: "/tasks/audits",
        name: "RelayAudits",
        component: Records,
        meta: { title: "核对记录" }
      }
    ]
  },
  {
    path: "/accounts",
    component: Layout,
    redirect: "/accounts/index",
    meta: { title: "账号管理", icon: Accounts, rank: 1 },
    children: [
      {
        path: "/accounts/index",
        name: "RelayAccounts",
        component: AccountPage,
        meta: { title: "搬运账号" }
      },
      {
        path: "/accounts/assignments",
        name: "RelayAssignments",
        component: AccountPage,
        meta: { title: "账号轮询与分配" }
      }
    ]
  },
  {
    path: "/content",
    component: Layout,
    redirect: "/content/text",
    meta: { title: "内容处理", icon: Content, rank: 3 },
    children: [
      {
        path: "/content/text",
        name: "RelayTextRules",
        component: () => import("@/views/relay/text-rules.vue"),
        meta: { title: "文字替换规则" }
      },
      {
        path: "/content/images",
        name: "RelayImageRules",
        component: () => import("@/views/relay/image-rules.vue"),
        meta: { title: "图片检测与替换" }
      },
      {
        path: "/content/filter",
        name: "RelayWordFilter",
        component: () => import("@/views/relay/content-policy.vue"),
        meta: { title: "屏蔽词与触发词" }
      },
      {
        path: "/content/lines",
        name: "RelayLineRules",
        component: () => import("@/views/relay/content-policy.vue"),
        meta: { title: "删行替换" }
      },
      {
        path: "/content/links",
        name: "RelayLinkFilter",
        component: () => import("@/views/relay/content-policy.vue"),
        meta: { title: "屏蔽链接" }
      },
      {
        path: "/content/suffix",
        name: "RelaySuffix",
        component: () => import("@/views/relay/content-policy.vue"),
        meta: { title: "后缀文案" }
      },
      {
        path: "/content/mentions",
        name: "RelayMentionRemoval",
        component: () => import("@/views/relay/content-policy.vue"),
        meta: { title: "删除 @用户" }
      },
      {
        path: "/content/preview",
        name: "RelayPreview",
        component: Tools,
        meta: { title: "文字替换预览", showParent: true }
      }
    ]
  },
  {
    path: "/notifications",
    component: Layout,
    redirect: "/notifications/settings",
    meta: { title: "通知管理", icon: Notifications, rank: 4 },
    children: [
      {
        path: "/notifications/settings",
        name: "RelayNotifications",
        component: () => import("@/views/relay/notifications.vue"),
        meta: { title: "任务通知设置", showParent: true }
      }
    ]
  },
  {
    path: "/authorization",
    component: Layout,
    redirect: "/authorization/users",
    meta: { title: "授权管理", icon: Authorization, rank: 5 },
    children: [
      {
        path: "/authorization/users",
        name: "RelayAuthorization",
        component: () => import("@/views/relay/authorization.vue"),
        meta: { title: "商用授权", showParent: true }
      }
    ]
  },
  {
    path: "/bot",
    component: Layout,
    redirect: "/bot/menu",
    meta: { title: "Bot 管理", icon: Bot, rank: 6 },
    children: [
      {
        path: "/bot/menu",
        name: "RelayBotMenu",
        component: () => import("@/views/relay/bot-menu.vue"),
        meta: { title: "按钮与自动同步", showParent: true }
      }
    ]
  },
  {
    path: "/system",
    component: Layout,
    redirect: "/system/setup",
    meta: { title: "系统运维", icon: Operations, rank: 7 },
    children: [
      {
        path: "/system/setup",
        name: "RelaySetup",
        component: Tools,
        meta: { title: "配置检查" }
      },
      {
        path: "/system/health",
        name: "RelayHealth",
        component: Tools,
        meta: { title: "运行监控" }
      },
      {
        path: "/system/events",
        name: "RelayEvents",
        component: Records,
        meta: { title: "系统日志" }
      }
    ]
  },
  {
    path: "/tools/index",
    redirect: "/system/setup",
    meta: { title: "配置入口跳转", showLink: false }
  },
  {
    path: "/audits/index",
    redirect: "/tasks/audits",
    meta: { title: "核对入口跳转", showLink: false }
  },
  {
    path: "/events/index",
    redirect: "/system/events",
    meta: { title: "日志入口跳转", showLink: false }
  }
] satisfies Array<RouteConfigsTable>;
