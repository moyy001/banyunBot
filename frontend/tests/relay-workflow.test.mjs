import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { compileScript, parse } from "vue/compiler-sfc";
import { transformWithEsbuild } from "vite";
import { renderToString } from "vue/server-renderer";
import { createRenderer, createSSRApp, h, nextTick, reactive } from "vue";

let fixtureId = 0;
const fixtures = new Map();
globalThis.__relayWorkflowFixtures = fixtures;
const asModule = code =>
  `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const renderer = createRenderer({
  createElement: () => ({ children: [] }),
  createText: text => ({ text }),
  createComment: text => ({ text }),
  insert(node, parent) {
    node.parent = parent;
    parent.children.push(node);
  },
  remove(node) {
    node.parent.children = node.parent.children.filter(item => item !== node);
  },
  parentNode: node => node.parent,
  nextSibling: () => null,
  setText(node, text) {
    node.text = text;
  },
  setElementText(node, text) {
    node.text = text;
  },
  patchProp() {}
});
const tick = async () => {
  await new Promise(setImmediate);
  await nextTick();
};
function deferred() {
  let resolve, reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}
function overview(onboarding = {}, summary = {}) {
  return {
    tasks: [],
    generated_at: "2026-10-03T00:00:00Z",
    summary: {
      tasks: 0,
      active: 0,
      paused: 0,
      successful_batches: 0,
      failed_batches: 0,
      runtime_loaded: 0,
      ...summary
    },
    onboarding: {
      account_ready: false,
      source_channels: 0,
      receiver_channels: 0,
      ...onboarding
    }
  };
}
const source = {
  id: 11,
  kind: "source",
  chat_id: -10011,
  title: "来源 A",
  username: "sourceA",
  binding_count: 0,
  binding_ids: []
};
const receiver = {
  id: 22,
  kind: "receiver",
  chat_id: -10022,
  title: "接收 B",
  username: "receiverB",
  binding_count: 0,
  binding_ids: []
};
function permission(entry, passed = true) {
  return {
    title: entry.title,
    kind: entry.kind,
    readable: true,
    can_send_messages: passed,
    can_send_media: passed,
    passed,
    message: passed ? "权限检查通过" : "缺少接收发帖和媒体权限"
  };
}

async function fixture(page = "channels", path = "/tasks/sources") {
  const id = ++fixtureId;
  const context = {
    route: reactive({ path, query: {} }),
    leave: [],
    update: [],
    routes: [],
    messages: [],
    errors: [],
    calls: [],
    overviewCalls: 0,
    snapshot: overview(),
    entries: [source, receiver],
    overviewRequest() {
      return Promise.resolve(this.snapshot);
    },
    async request(path, payload) {
      if (path === "accounts") return { accounts: [], rotation_enabled: true };
      if (path.startsWith("accounts/assignments?")) {
        const id =
          Number(new URLSearchParams(path.split("?")[1]).get("offset")) + 1;
        return {
          total: 11,
          assignments: [{ task_id: id, accounts: [] }],
          rotation_enabled: true
        };
      }
      if (path === "accounts/assignments/refresh") return { ok: true };
      if (path === "management/targets")
        return { ready: true, targets: [{ id: "-10022", title: "接收 B" }] };
      if (path === "management/tasks") return { task_id: 77, paused: true };
      if (path === "channels/catalog") {
        return {
          item: this.entries.find(item => item.kind === payload.kind)
        };
      }
      if (path.startsWith("channels/catalog?")) {
        const type = new URLSearchParams(path.split("?")[1]).get("kind");
        return {
          items: this.entries.filter(item => item.kind === type),
          has_more: false,
          account_ready: true
        };
      }
      if (path.endsWith("/check")) {
        const entry = this.entries.find(
          item => item.id === Number(path.split("/")[2])
        );
        return { permissions: permission(entry) };
      }
      if (path === "channels/bindings") return { task_id: 77 };
      throw new Error(`Unexpected test request: ${path}`);
    }
  };
  fixtures.set(id, context);
  context.navigate = (destination, guard = "leave") => {
    const target =
      typeof destination === "string" ? { path: destination } : destination;
    for (const check of context[guard])
      if (check(target, context.route) === false) return false;
    context.routes.push(target);
    if (target.path) context.route.path = target.path;
    if (target.query) context.route.query = target.query;
    return true;
  };
  const stubs = asModule(`
    const env = globalThis.__relayWorkflowFixtures.get(${id});
    export const useRoute = () => env.route;
    export const useRouter = () => ({ push: destination => env.navigate(destination) });
    export const onBeforeRouteLeave = callback => env.leave.push(callback);
    export const onBeforeRouteUpdate = callback => env.update.push(callback);
    export const request = (path, payload) => {
      env.calls.push({ path, payload:payload === undefined ? undefined : JSON.parse(JSON.stringify(payload)) });
      return env.request(path, payload);
    };
    export const overview = () => {
      env.overviewCalls++;
      return env.overviewRequest();
    };
    export class RelayRequestError extends Error {}
    export const notifyError = error => env.errors.push(error);
    export const dateText = value => value || "";
    export const ElMessage = Object.fromEntries(
      ["success", "warning", "info", "error"].map(type => [
        type, text => env.messages.push({ type, text })
      ])
    );
    export const ElMessageBox = { confirm: () => Promise.resolve() };
    export default { render: () => null };
  `);
  const imports = {
    vue: import.meta.resolve("vue"),
    "vue-router": stubs,
    "element-plus": stubs,
    "@/api/relay": stubs,
    "./TaskCreate.vue": stubs,
    "./PacingFields.vue": stubs,
    "@/views/relay/TaskCreate.vue": stubs,
    "@/views/relay/OverviewAttention.vue": stubs
  };
  function rewriteImports(code) {
    return code.replace(/from\s*(["'])(.*?)\1/g, (match, quote, name) =>
      imports[name] ? `from ${JSON.stringify(imports[name])}` : match
    );
  }
  const overviewSource = await readFile(
    new URL("../src/views/relay/useOverview.ts", import.meta.url),
    "utf8"
  );
  const overviewCode = await transformWithEsbuild(
    overviewSource,
    "useOverview.ts",
    { loader: "ts" }
  );
  const overviewUrl = asModule(
    rewriteImports(overviewCode.code) + `\n// fixture ${id}`
  );
  imports["./useOverview"] = overviewUrl;
  imports["@/views/relay/useOverview"] = overviewUrl;
  const guardSource = await readFile(
    new URL("../src/views/relay/useDraftGuard.ts", import.meta.url),
    "utf8"
  );
  const guardCode = await transformWithEsbuild(
    guardSource,
    "useDraftGuard.ts",
    { loader: "ts" }
  );
  imports["./useDraftGuard"] = asModule(
    rewriteImports(guardCode.code) + `\n// fixture ${id}`
  );
  const pacingSource = await readFile(
    new URL("../src/views/relay/pacingForm.ts", import.meta.url),
    "utf8"
  );
  const pacingCode = await transformWithEsbuild(pacingSource, "pacingForm.ts", {
    loader: "ts"
  });
  imports["./pacingForm"] = asModule(rewriteImports(pacingCode.code));
  const taskViewSource = await readFile(
    new URL("../src/views/relay/taskView.ts", import.meta.url),
    "utf8"
  );
  const taskViewCode = await transformWithEsbuild(
    taskViewSource,
    "taskView.ts",
    { loader: "ts" }
  );
  imports["./taskView"] = asModule(rewriteImports(taskViewCode.code));
  const relative =
    page === "welcome"
      ? "welcome/index.vue"
      : page === "create"
        ? "relay/TaskCreate.vue"
        : page === "accounts"
          ? "relay/accounts.vue"
          : "relay/channels.vue";
  const filename = new URL(`../src/views/${relative}`, import.meta.url);
  const sfc = parse(await readFile(filename, "utf8"), {
    filename: filename.pathname
  });
  const script = compileScript(sfc.descriptor, { id: `workflow-${id}` });
  const transformed = await transformWithEsbuild(script.content, relative, {
    loader: "ts"
  });
  const { default: component } = await import(
    asModule(rewriteImports(transformed.code) + `\n// fixture ${id}`)
  );
  component.render = () => null;
  const app = renderer.createApp(component);
  app.mount({ children: [] });
  let closed = false;
  return {
    context,
    state: app._instance.setupState,
    close() {
      if (closed) return;
      closed = true;
      app.unmount();
      fixtures.delete(id);
    }
  };
}

test("route leave and same-page route updates preserve add input until explicit cancel", async () => {
  const f = await fixture();
  try {
    await tick();
    f.state.openAdd();
    f.state.channelReference = "https://t.me/sourceA";
    for (const guard of ["leave", "update"]) {
      assert.equal(f.context.navigate("/tasks/receivers", guard), false);
      assert.equal(f.context.route.path, "/tasks/sources");
      assert.equal(f.state.addDialog, true);
      assert.equal(f.state.channelReference, "https://t.me/sourceA");
    }
    assert.equal(
      f.context.messages.filter(item => item.type === "info").length,
      2
    );
    f.state.cancelAdd();
    assert.equal(f.state.channelReference, "");
    assert.equal(f.state.addDialog, false);
    assert.equal(f.context.navigate("/tasks/receivers", "update"), true);
    await tick();
    assert.equal(f.state.kind, "receiver");
  } finally {
    f.close();
  }
});

test("binding route guards keep both channel selections and history link; cancel starts fresh", async () => {
  const f = await fixture();
  try {
    await tick();
    await f.state.openBinding(receiver);
    f.state.sourceId = source.id;
    f.state.bindingMode = "history_and_live";
    f.state.startLink = "https://t.me/sourceA/42";
    for (const guard of ["leave", "update"]) {
      assert.equal(f.context.navigate("/accounts/index", guard), false);
      assert.equal(f.state.sourceId, source.id);
      assert.equal(f.state.receiverId, receiver.id);
      assert.equal(f.state.bindingMode, "history_and_live");
      assert.equal(f.state.startLink, "https://t.me/sourceA/42");
      assert.equal(f.state.bindingDialog, true);
    }
    f.state.cancelBinding();
    assert.equal(f.state.sourceId, undefined);
    assert.equal(f.state.receiverId, undefined);
    assert.equal(f.state.startLink, "");
    assert.equal(f.state.bindingDialog, false);
    assert.equal(f.context.navigate("/tasks/receivers", "update"), true);
    await tick();
    await f.state.openBinding();
    assert.equal(f.state.bindingMode, "live_only");
    assert.equal(f.state.sourceId, undefined);
    assert.equal(f.state.receiverId, undefined);
  } finally {
    f.close();
  }
});

for (const entry of [source, receiver]) {
  test(`${entry.kind} addition checks the added channel and creates exactly the selected A → B binding`, async () => {
    const f = await fixture(
      "channels",
      entry.kind === "receiver" ? "/tasks/receivers" : "/tasks/sources"
    );
    try {
      await tick();
      f.state.openAdd();
      f.state.channelReference = `  @${entry.username}  `;
      await f.state.addChannel();
      assert.equal(f.state.addDialog, false);
      assert.equal(f.state.permissionsDialog, true);
      assert.equal(f.state.permissionEntry.id, entry.id);
      assert.equal(f.state.permissions.passed, true);
      assert.deepEqual(
        f.context.calls.find(call => call.path === "channels/catalog").payload,
        { kind: entry.kind, ref: `@${entry.username}` }
      );
      assert.ok(
        f.context.calls.some(
          call => call.path === `channels/catalog/${entry.id}/check`
        )
      );
      f.state.continueBinding();
      await tick();
      assert.equal(f.state.permissionsDialog, false);
      assert.equal(f.state.bindingDialog, true);
      assert.equal(
        entry.kind === "source" ? f.state.sourceId : f.state.receiverId,
        entry.id
      );
      assert.equal(
        entry.kind === "source" ? f.state.receiverId : f.state.sourceId,
        undefined
      );
      f.state.sourceId = source.id;
      f.state.receiverId = receiver.id;
      f.state.bindingMode = "history_and_live";
      f.state.startLink = "  https://t.me/sourceA/42  ";
      await f.state.createBinding();
      const created = f.context.calls.filter(
        call => call.path === "channels/bindings"
      );
      assert.equal(created.length, 1);
      assert.deepEqual(created[0].payload, {
        source_id: source.id,
        receiver_id: receiver.id,
        start_link: "https://t.me/sourceA/42"
      });
      assert.equal(f.state.bindingDialog, false);
      assert.deepEqual(f.context.errors, []);
    } finally {
      f.close();
    }
  });
}

test("failed permissions keep the result visible and cannot enter binding until a passing recheck", async () => {
  const f = await fixture("channels", "/tasks/receivers");
  try {
    await tick();
    const original = f.context.request.bind(f.context);
    let passed = false;
    f.context.request = (path, payload) =>
      path.endsWith("/check")
        ? Promise.resolve({ permissions: permission(receiver, passed) })
        : original(path, payload);
    await f.state.checkPermissions(receiver);
    assert.equal(f.state.permissions.passed, false);
    assert.equal(f.state.checkBusy, undefined);
    f.state.continueBinding();
    assert.equal(f.state.bindingDialog, false);
    assert.equal(f.state.permissionsDialog, true);
    assert.equal(f.state.receiverId, undefined);
    passed = true;
    await f.state.checkPermissions(receiver);
    f.state.continueBinding();
    await tick();
    assert.equal(f.state.bindingDialog, true);
    assert.equal(f.state.receiverId, receiver.id);
  } finally {
    f.close();
  }
});

test("an old permission response cannot clear the newer loading state or display the old channel", async () => {
  const f = await fixture();
  try {
    await tick();
    const first = deferred(),
      second = deferred();
    f.context.request = path =>
      path.includes(`/${source.id}/`) ? first.promise : second.promise;
    const pendingFirst = f.state.checkPermissions(source);
    const pendingSecond = f.state.checkPermissions(receiver);
    first.resolve({ permissions: permission(source) });
    await pendingFirst;
    assert.equal(f.state.checkBusy, receiver.id);
    assert.equal(f.state.permissionsDialog, false);
    second.resolve({ permissions: permission(receiver) });
    await pendingSecond;
    assert.equal(f.state.permissionEntry.id, receiver.id);
    assert.equal(f.state.permissions.title, receiver.title);
    assert.equal(f.state.checkBusy, undefined);
  } finally {
    f.close();
  }
});

for (const outcome of ["resolve", "reject"]) {
  test(`a late ${outcome} from an old permission request cannot replace the current result`, async () => {
    const f = await fixture();
    try {
      await tick();
      const first = deferred(),
        second = deferred();
      f.context.request = path =>
        path.includes(`/${source.id}/`) ? first.promise : second.promise;
      const pendingFirst = f.state.checkPermissions(source);
      const pendingSecond = f.state.checkPermissions(receiver);
      second.resolve({ permissions: permission(receiver, false) });
      await pendingSecond;
      first[outcome](
        outcome === "resolve"
          ? { permissions: permission(source) }
          : new Error("stale permission failure")
      );
      await pendingFirst;
      assert.equal(f.state.permissionEntry.id, receiver.id);
      assert.equal(f.state.permissions.passed, false);
      assert.equal(f.state.permissionsDialog, true);
      assert.equal(f.state.checkBusy, undefined);
      assert.deepEqual(f.context.errors, []);
    } finally {
      f.close();
    }
  });

  test(`permission ${outcome} after unmount cannot reopen a dialog or notify the old page`, async () => {
    const f = await fixture();
    try {
      await tick();
      const response = deferred();
      f.context.request = () => response.promise;
      const pending = f.state.checkPermissions(source);
      f.close();
      response[outcome](
        outcome === "resolve"
          ? { permissions: permission(source) }
          : new Error("old page permission failure")
      );
      await pending;
      assert.equal(f.state.permissionEntry, undefined);
      assert.equal(f.state.permissions, undefined);
      assert.equal(f.state.permissionsDialog, false);
      assert.deepEqual(f.context.errors, []);
    } finally {
      f.close();
    }
  });
}

test("homepage onboarding follows actual account, channel and task progress across API refreshes", async () => {
  const f = await fixture("welcome", "/welcome");
  try {
    await tick();
    for (const [snapshot, expected] of [
      [overview(), [0, "登录搬运账号", "/accounts/index"]],
      [
        overview({ account_ready: true }),
        [1, "添加来源频道", "/tasks/sources"]
      ],
      [
        overview({ account_ready: true, source_channels: 1 }),
        [1, "添加接收频道", "/tasks/receivers"]
      ],
      [
        overview({ account_ready: true, receiver_channels: 1 }),
        [1, "添加来源频道", "/tasks/sources"]
      ],
      [
        overview({
          account_ready: true,
          source_channels: 1,
          receiver_channels: 1
        }),
        [2, "检查权限并建立绑定", "/tasks/receivers"]
      ],
      [
        overview({}, { tasks: 1, active: 0, paused: 1 }),
        [3, "查看绑定与运行状态", "/tasks/index"]
      ],
      [
        overview({}, { tasks: 2, active: 1, paused: 1 }),
        [4, "查看绑定与运行状态", "/tasks/index"]
      ]
    ]) {
      f.context.snapshot = snapshot;
      await f.state.refresh();
      assert.deepEqual(
        [f.state.progress.step, f.state.progress.label, f.state.progress.path],
        expected
      );
      assert.equal(f.state.metrics[0].value, snapshot.summary.tasks);
      assert.equal(f.state.metrics[1].value, snapshot.summary.active);
    }
  } finally {
    f.close();
  }
});

test("homepage without onboarding metadata does not incorrectly tell an existing user to log in again", async () => {
  const f = await fixture("welcome", "/welcome");
  try {
    await tick();
    const snapshot = overview();
    delete snapshot.onboarding;
    f.context.snapshot = snapshot;
    await f.state.refresh();
    assert.equal(f.state.progress.path, "/tasks/sources");
    assert.equal(f.state.progress.label, "查看频道与绑定");
  } finally {
    f.close();
  }
});

test("homepage keeps its current next step and metrics while a newer overview is pending", async () => {
  const f = await fixture("welcome", "/welcome");
  try {
    await tick();
    f.context.snapshot = overview({}, { tasks: 2, active: 1, paused: 1 });
    await f.state.refresh();
    const pending = deferred();
    f.context.overviewRequest = () => pending.promise;
    const refreshing = f.state.refresh();
    assert.equal(f.state.loading, true);
    assert.equal(f.state.progress.path, "/tasks/index");
    assert.equal(f.state.progress.step, 4);
    assert.equal(f.state.metrics[0].value, 2);
    pending.resolve(overview({}, { tasks: 2, active: 0, paused: 2 }));
    await refreshing;
    assert.equal(f.state.loading, false);
    assert.equal(f.state.progress.step, 3);
    assert.equal(f.state.progress.path, "/tasks/index");
  } finally {
    f.close();
  }
});

test("creating a task stays paused and continues to that task's settings", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    await f.state.open();
    assert.equal(f.state.form.source_link, "https://t.me/sourceA/42");
    assert.equal(f.context.navigate("/accounts/index"), false);
    await f.state.create();
    const calls = f.context.calls.filter(
      call => call.path === "management/tasks"
    );
    assert.equal(calls.length, 1);
    assert.equal(calls[0].payload.start_paused, true);
    assert.equal(calls[0].payload.source_link, "https://t.me/sourceA/42");
    assert.equal(calls[0].payload.history.mode, "source_interval");
    assert.equal(f.state.dialog, false);
    assert.equal(f.context.routes.at(-1).path, "/tasks/settings");
    assert.equal(f.context.routes.at(-1).query.task, "77");
    assert.ok(!f.context.calls.some(call => /resume|pause/.test(call.path)));
  } finally {
    f.close();
  }
});

test("creation without a real task ID is not treated as success and preserves the draft", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    f.context.request = async () => ({ ok: true });
    await f.state.create();
    assert.equal(f.state.dialog, true);
    assert.equal(f.state.form.source_link, "https://t.me/sourceA/42");
    assert.equal(f.context.routes.length, 0);
    assert.equal(f.context.errors.length, 1);
    assert.match(f.context.errors[0].message, /任务编号/);
    assert.ok(!f.context.messages.some(message => message.type === "success"));
  } finally {
    f.close();
  }
});

test("repeated creation clicks issue one request; failure leaves the draft editable", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    const pending = deferred();
    f.context.request = () => pending.promise;
    const first = f.state.create();
    await f.state.create();
    assert.equal(
      f.context.calls.filter(call => call.path === "management/tasks").length,
      1
    );
    pending.reject(new Error("offline"));
    await first;
    assert.equal(f.state.dialog, true);
    assert.equal(f.state.busy, false);
    assert.equal(f.state.form.source_link, "https://t.me/sourceA/42");
    assert.equal(f.context.routes.length, 0);
  } finally {
    f.close();
  }
});

test("live-only creation ignores a hidden historical endpoint and preserves it when switching back", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    f.state.form.end_link = "https://t.me/anotherChannel/1";
    f.state.form.mode = "live_only";
    const response = deferred();
    f.context.request = () => response.promise;
    const pending = f.state.create();
    const call = f.context.calls.find(call => call.path === "management/tasks");
    assert.equal(call.payload.end_link, "");
    response.reject(new Error("offline"));
    await pending;
    f.state.form.mode = "history_only";
    assert.equal(f.state.form.end_link, "https://t.me/anotherChannel/1");
    assert.equal(f.context.navigate("/accounts/index"), false);
    f.state.cancel();
    assert.equal(f.context.navigate("/accounts/index"), true);
  } finally {
    f.close();
  }
});

test("a successful channel binding retains a concrete continuation to the created task", async () => {
  const f = await fixture();
  try {
    await tick();
    await f.state.openBinding(source);
    f.state.receiverId = receiver.id;
    await f.state.createBinding();
    assert.deepEqual(f.state.createdBinding, {
      id: 77,
      source: source.title,
      receiver: receiver.title
    });
    assert.equal(f.state.bindingDialog, false);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("invalid random range blocks creation and keeps source and pacing inputs for correction", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    Object.assign(f.state.form.history, {
      mode: "random_interval",
      min_delay_seconds: 10,
      max_delay_seconds: 0
    });
    await f.state.create();
    assert.equal(
      f.context.calls.filter(call => call.path === "management/tasks").length,
      0
    );
    assert.match(f.context.errors[0].message, /最大间隔不能小于最小间隔/);
    assert.equal(f.state.dialog, true);
    assert.equal(f.state.busy, false);
    assert.equal(f.state.form.source_link, "https://t.me/sourceA/42");
    assert.equal(f.state.form.history.min_delay_seconds, 10);
  } finally {
    f.close();
  }
});

test("live-only creation excludes invalid hidden history pacing and failure retains that draft", async () => {
  const f = await fixture("create", "/tasks/index");
  try {
    await f.state.open();
    f.state.form.source_link = "https://t.me/sourceA/42";
    f.state.form.target_id = "-10022";
    Object.assign(f.state.form.history, {
      mode: "random_interval",
      min_delay_seconds: 10,
      max_delay_seconds: 0
    });
    f.state.form.mode = "live_only";
    const response = deferred();
    f.context.request = () => response.promise;
    const pending = f.state.create();
    const call = f.context.calls.find(call => call.path === "management/tasks");
    assert.equal(call.payload.history.mode, "source_interval");
    assert.equal(call.payload.history.min_delay_seconds, 0);
    response.reject(new Error("offline"));
    await pending;
    assert.equal(f.state.form.history.mode, "random_interval");
    assert.equal(f.state.form.history.min_delay_seconds, 10);
    assert.equal(f.state.dialog, true);
  } finally {
    f.close();
  }
});

test("account list, assignment browsing and explicit per-task permission checks stay separate", async () => {
  const f = await fixture("accounts", "/accounts/index");
  try {
    await tick();
    assert.deepEqual(
      f.context.calls.map(c => c.path),
      ["accounts"]
    );
    f.context.navigate("/accounts/assignments", "update");
    await tick();
    assert.equal(f.state.assignments[0].task_id, 1);
    f.state.page = 2;
    await tick();
    assert.equal(f.state.assignments[0].task_id, 11);
    assert.deepEqual(
      f.context.calls.map(c => c.path),
      [
        "accounts",
        "accounts/assignments?offset=0&limit=10",
        "accounts/assignments?offset=10&limit=10"
      ]
    );
    assert.ok(f.context.calls.every(c => c.payload === undefined));
    await f.state.checkPermissions(11);
    assert.deepEqual(f.context.calls.slice(-2), [
      { path: "accounts/assignments/refresh", payload: { task_id: 11 } },
      { path: "accounts/assignments?offset=10&limit=10", payload: undefined }
    ]);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("overview offers only safe, task-specific actions for unconfirmed delivery and rate limits", async () => {
  const filename = "OverviewAttention.vue";
  const source = await readFile(
    new URL("../src/views/relay/OverviewAttention.vue", import.meta.url),
    "utf8"
  );
  const sfc = parse(source, { filename });
  const script = compileScript(sfc.descriptor, {
    id: "overview-attention-test",
    inlineTemplate: true
  });
  const result = await transformWithEsbuild(script.content, filename, {
    loader: "ts"
  });
  const { default: component } = await import(
    asModule(
      result.code.replace(/from "vue"/g, `from "${import.meta.resolve("vue")}"`)
    )
  );
  const snapshot = overview(
    { account_ready: false },
    { tasks: 2, failed_batches: 1 }
  );
  snapshot.attention = {
    limited: false,
    items: [
      {
        task_id: 123,
        source: "<source>",
        target: "target",
        reason: "ambiguous"
      },
      {
        task_id: 456,
        source: "source2",
        target: "target2",
        reason: "telegram_wait"
      }
    ]
  };
  const app = createSSRApp(component, { snapshot });
  app.component("RouterLink", {
    props: ["to"],
    setup(props, { slots }) {
      return () =>
        h(
          "a",
          {
            href:
              typeof props.to === "string"
                ? props.to
                : props.to.path + "?" + new URLSearchParams(props.to.query)
          },
          slots.default?.()
        );
    }
  });
  const html = await renderToString(app);
  assert.match(html, /待处理任务/);
  assert.match(html, /先核对目标频道是否收到/);
  assert.ok(html.includes("/tasks/failures?scope=blocked&amp;task=123"));
  assert.ok(html.includes("/admin/tasks/456/latency"));
  assert.match(html, /&lt;source&gt;/);
  assert.match(html, /搬运账号未就绪/);
  assert.doesNotMatch(html, /<button/);
});
