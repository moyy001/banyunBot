import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { compileScript, parse } from "vue/compiler-sfc";
import { transformWithEsbuild } from "vite";
import { createRenderer, nextTick, reactive } from "vue";

let fixtureId = 0;
const fixtures = new Map();
globalThis.__relaySettingsFixtures = fixtures;
const asModule = code =>
  `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const copy = value => JSON.parse(JSON.stringify(value));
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
  let resolve;
  const promise = new Promise(done => {
    resolve = done;
  });
  return { promise, resolve };
}
const task = mode => ({
  id: 12,
  mode,
  history: {
    mode: "source_interval",
    speed_factor: 1,
    min_delay_seconds: 0,
    max_delay_seconds: 0,
    fixed_delay_seconds: 5
  },
  live: {
    mode: "immediate",
    speed_factor: 1,
    min_delay_seconds: 0,
    max_delay_seconds: 0,
    fixed_delay_seconds: 5
  }
});

async function fixture(
  mode = "history_and_live",
  page = "task-settings",
  props = {}
) {
  const id = ++fixtureId;
  const context = {
    route: reactive({ path: "/tasks/settings", query: { task: "12" } }),
    leave: [],
    update: [],
    routes: [],
    calls: [],
    confirmations: [],
    messages: [],
    errors: [],
    savedImageConfig: {
      enabled: false,
      api_key_configured: true,
      region: "beijing",
      workspace: "",
      edit_model: "qwen-image-2.0",
      timeout_seconds: 180,
      daily_limit: 100
    },
    savedImages: [],
    savedTask: task(mode),
    savedButtons: [
      {
        key: "accounts",
        section: "reply",
        label: "登录账号",
        enabled: true,
        row: 0,
        order: 0
      }
    ],
    failNextDetail: false,
    confirm: () => Promise.resolve(),
    async request(path, payload) {
      if (path === "image-api/config") {
        if (payload)
          this.savedImageConfig = { ...payload, api_key_configured: true };
        const config = copy(this.savedImageConfig);
        delete config.api_key;
        return { ok: true, config };
      }
      if (path === "management/tasks/12/image-rules") {
        this.savedImages.push({ ...copy(payload), id: 10 });
        return { ok: true };
      }
      if (path === "bot/menu") {
        if (this.failNextDetail) {
          this.failNextDetail = false;
          throw new Error("menu refresh unavailable");
        }
        return { buttons: copy(this.savedButtons) };
      }
      if (path === "management/tasks/12/settings") {
        this.savedTask = copy(payload);
        return { ok: true };
      }
      if (path === "management/tasks/12") {
        if (this.failNextDetail) {
          this.failNextDetail = false;
          throw new Error("detail refresh unavailable");
        }
        return {
          task: copy(this.savedTask),
          images: copy(this.savedImages),
          detectors: { ocr: false, qr: true, logo: true }
        };
      }
      throw new Error(`Unexpected settings test request: ${path}`);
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
    const env = globalThis.__relaySettingsFixtures.get(${id});
    export const useRoute = () => env.route;
    export const useRouter = () => ({
      push: destination => Promise.resolve(env.navigate(destination)),
      replace: destination => Promise.resolve(env.navigate(destination, "update"))
    });
    export const onBeforeRouteLeave = check => env.leave.push(check);
    export const onBeforeRouteUpdate = check => env.update.push(check);
    export const request = (path, payload) => {
      if (path.startsWith("tasks?")) {
        const items = [{id: 12}, {id: 13}];
        const selected = Number(new URLSearchParams(path.split("?")[1]).get("selected_id"));
        return Promise.resolve({items, total: 2, offset: 0, limit: 20, has_more: false,
          selected: items.find(task => task.id === selected) || null});
      }
      env.calls.push({ path, payload: payload === undefined ? undefined : JSON.parse(JSON.stringify(payload)) });
      return env.request(path, payload);
    };
    export const overview = () => Promise.resolve({ tasks: [{ id: 12 }, { id: 13 }] });
    export const notifyError = error => env.errors.push(error);
    export const ElMessage = Object.fromEntries(
      ["success", "warning", "info", "error"].map(type => [
        type, text => env.messages.push({ type, text })
      ])
    );
    export const ElMessageBox = { confirm: (...args) => {
      env.confirmations.push(args);
      return env.confirm(...args);
    } };
    export default { render: () => null };
  `);
  const imports = {
    vue: import.meta.resolve("vue"),
    "vue-router": stubs,
    "element-plus": stubs,
    "@/api/relay": stubs,
    "./TaskPicker.vue": stubs,
    "./ImageApiSettings.vue": stubs,
    "./ImageRulePreview.vue": stubs,
    "./PacingFields.vue": stubs
  };
  const rewriteImports = code =>
    code.replace(/from\s*(["'])(.*?)\1/g, (match, quote, name) =>
      imports[name] ? `from ${JSON.stringify(imports[name])}` : match
    );
  async function compileHook(name) {
    const source = await readFile(
      new URL(`../src/views/relay/${name}.ts`, import.meta.url),
      "utf8"
    );
    const { code } = await transformWithEsbuild(source, `${name}.ts`, {
      loader: "ts"
    });
    return asModule(rewriteImports(code) + `\n// settings fixture ${id}`);
  }
  imports["./useOverview"] = await compileHook("useOverview");
  imports["./useDraftGuard"] = await compileHook("useDraftGuard");
  imports["./useTaskSelection"] = await compileHook("useTaskSelection");
  imports["./useTaskDetails"] = await compileHook("useTaskDetails");
  imports["./pacingForm"] = await compileHook("pacingForm");
  const filename = new URL(`../src/views/relay/${page}.vue`, import.meta.url);
  const { descriptor } = parse(await readFile(filename, "utf8"), {
    filename: filename.pathname
  });
  const script = compileScript(descriptor, { id: `settings-${id}` });
  const { code } = await transformWithEsbuild(script.content, `${page}.vue`, {
    loader: "ts"
  });
  const { default: component } = await import(
    asModule(rewriteImports(code) + `\n// settings fixture ${id}`)
  );
  component.render = () => null;
  const app = renderer.createApp(component, props);
  app.mount({ children: [] });
  let closed = false;
  return {
    context,
    state: app._instance.setupState,
    posts: () => context.calls.filter(call => call.payload !== undefined),
    close() {
      if (closed) return;
      closed = true;
      app.unmount();
      fixtures.delete(id);
    }
  };
}

test("configuration conflicts retain the draft and expose a reload warning", async () => {
  const f = await fixture();
  try {
    await tick();
    f.state.data.task.revision = 1;
    f.state.data.task.history.mode = "fixed_interval";
    f.state.data.task.history.fixed_delay_seconds = 37;
    const original = f.context.request.bind(f.context);
    f.context.request = (path, payload) => {
      if (path.endsWith("/settings"))
        return Promise.reject(
          Object.assign(new Error("配置已修改"), {
            code: "configuration_changed"
          })
        );
      return original(path, payload);
    };
    await f.state.save();
    assert.equal(f.state.configurationConflict, true);
    assert.equal(f.state.dirty, true);
    assert.equal(f.state.data.task.history.fixed_delay_seconds, 37);
    assert.equal(f.posts()[0].payload.revision, 1);
    assert.equal(f.state.saving, false);
    assert.equal(
      f.context.messages.some(message => message.type === "success"),
      false
    );
  } finally {
    f.close();
  }
});

test("saved but unloaded configuration reports a warning instead of false success", async () => {
  const f = await fixture();
  try {
    await tick();
    f.state.data.task.revision = 1;
    f.state.data.task.history.mode = "fixed_interval";
    f.state.data.task.history.fixed_delay_seconds = 37;
    const original = f.context.request.bind(f.context);
    f.context.request = (path, payload) => {
      if (path.endsWith("/settings")) {
        f.context.savedTask = { ...copy(payload), revision: 2, paused: true };
        return Promise.resolve({
          ok: true,
          revision: 2,
          reload_pending: true,
          paused: true
        });
      }
      return original(path, payload);
    };
    await f.state.save();
    assert.equal(f.state.data.task.revision, 2);
    assert.equal(f.state.dirty, false);
    assert.equal(
      f.context.messages.some(
        message =>
          message.type === "warning" && message.text.includes("配置已保存")
      ),
      true
    );
    assert.equal(
      f.context.messages.some(message => message.type === "success"),
      false
    );
  } finally {
    f.close();
  }
});

test("image API settings clear the entered key only after a successful save", async () => {
  const f = await fixture(undefined, "ImageApiSettings");
  try {
    await tick();
    assert.equal(f.state.configured, true);
    assert.equal(f.state.form.api_key, "");
    await f.state.show();
    f.state.form.api_key = "test-only-new-key";
    f.state.form.enabled = true;
    const hold = deferred();
    const request = f.context.request.bind(f.context);
    f.context.request = async (...args) => {
      if (args[1]) await hold.promise;
      return request(...args);
    };
    const saving = f.state.save();
    assert.equal(f.context.navigate("/tasks/index"), false);
    hold.resolve();
    await saving;
    assert.equal(f.state.form.api_key, "");
    assert.equal(f.state.open, false);
    assert.equal(f.state.enabled, true);
    assert.equal(f.posts()[0].payload.api_key, "test-only-new-key");
  } finally {
    f.close();
  }
});

test("failed image API save preserves the draft and cancel clears its entered key", async () => {
  const f = await fixture(undefined, "ImageApiSettings");
  try {
    await tick();
    await f.state.show();
    f.state.form.api_key = "test-only-new-key";
    f.context.request = async () => {
      throw new Error("API configuration unavailable");
    };
    await f.state.save();
    assert.equal(f.state.open, true);
    assert.equal(f.state.form.api_key, "test-only-new-key");
    assert.equal(f.context.navigate("/tasks/index"), false);
    f.state.cancel();
    assert.equal(f.state.form.api_key, "");
    assert.equal(f.context.navigate("/tasks/index"), true);
  } finally {
    f.close();
  }
});

test("new image edit rules default to disabled and enabling requires a configured API", async () => {
  const f = await fixture(undefined, "image-rules");
  try {
    await tick();
    f.state.add();
    f.state.form.detector = "ocr";
    f.state.form.image_action = "replace_text";
    await tick();
    assert.equal(f.state.form.enabled, false);
    f.state.form.pattern = "OLD BRAND";
    f.state.form.replacement = "NEW BRAND";
    f.state.form.enabled = true;
    await f.state.save();
    assert.equal(f.posts().length, 0);
    assert.equal(f.state.dialog, true);
    f.state.form.enabled = false;
    await f.state.save();
    assert.equal(f.posts()[0].payload.enabled, false);
    assert.equal(f.state.dialog, false);
    assert.equal(f.state.data.images.length, 1);
  } finally {
    f.close();
  }
});

test("changing a saved image edit rule disables it until the operator enables it again", async () => {
  const f = await fixture(undefined, "image-rules");
  try {
    await tick();
    f.state.edit({
      id: 10,
      detector: "ocr",
      pattern: "OLD",
      image_action: "replace_text",
      replacement: "NEW",
      enabled: true
    });
    await tick();
    assert.equal(f.state.form.enabled, false);
    f.state.form.enabled = true;
    await tick();
    assert.equal(f.state.form.enabled, true);
    f.state.form.replacement = "UPDATED";
    await tick();
    assert.equal(f.state.form.enabled, false);
  } finally {
    f.close();
  }
});

test("image preview requires a picture, posts only the draft, and prevents duplicate calls while waiting", async () => {
  const f = await fixture(undefined, "ImageRulePreview", {
    taskId: 12,
    pattern: "OLD",
    action: "replace_text",
    replacement: "NEW"
  });
  try {
    await f.state.preview();
    assert.equal(f.posts().length, 0);
    f.state.original = "data:image/png;base64,dGVzdA==";
    const hold = deferred();
    f.context.request = async () => {
      await hold.promise;
      return { edited: true, image: "dGVzdA==", mime_type: "image/png" };
    };
    const preview = f.state.preview();
    assert.equal(f.state.busy, true);
    await f.state.preview();
    assert.equal(f.posts().length, 1);
    assert.equal(f.posts()[0].path, "tasks/12/image-preview");
    assert.deepEqual(f.posts()[0].payload.rule, {
      pattern: "OLD",
      action: "replace_text",
      replacement: "NEW"
    });
    hold.resolve();
    await preview;
    assert.equal(f.state.busy, false);
    assert.equal(f.state.image, "data:image/png;base64,dGVzdA==");
  } finally {
    f.close();
  }
});

test("failed image preview keeps the selected picture for retry", async () => {
  const f = await fixture(undefined, "ImageRulePreview", {
    taskId: 12,
    pattern: "OLD",
    action: "erase_text",
    replacement: ""
  });
  try {
    f.state.original = "data:image/png;base64,dGVzdA==";
    f.context.request = async () => {
      throw new Error("API unavailable");
    };
    await f.state.preview();
    assert.equal(f.state.busy, false);
    assert.equal(f.state.original, "data:image/png;base64,dGVzdA==");
    assert.equal(f.context.errors.length, 1);
    assert.equal(f.state.result, undefined);
  } finally {
    f.close();
  }
});

test("switching back to live-only still requires confirmation after a successful save and failed detail refresh", async () => {
  const f = await fixture("live_only");
  try {
    await tick();
    assert.equal(f.state.data.task.mode, "live_only");
    f.state.data.task.mode = "history_and_live";
    f.context.failNextDetail = true;
    await f.state.save();
    assert.equal(f.posts().length, 1);
    assert.equal(f.posts()[0].path, "management/tasks/12/settings");
    assert.equal(f.context.savedTask.mode, "history_and_live");
    assert.equal(f.state.data.task.mode, "history_and_live");
    assert.equal(f.state.dirty, false);
    assert.equal(f.state.saving, false);
    assert.equal(f.context.errors.length, 1);
    assert.match(f.context.errors[0].message, /detail refresh unavailable/);

    const confirmation = deferred();
    f.context.confirm = () => confirmation.promise;
    f.state.data.task.mode = "live_only";
    const saving = f.state.save();
    await tick();
    const observed = {
      confirmations: f.context.confirmations.length,
      posts: f.posts().length,
      saving: f.state.saving,
      dirty: f.state.dirty,
      text: f.context.confirmations.at(-1)[0]
    };
    confirmation.resolve();
    await saving;
    assert.equal(observed.confirmations, 2);
    assert.match(observed.text, /仅实时.*跳过/);
    assert.equal(
      observed.posts,
      1,
      "no POST before the mode change is confirmed"
    );
    assert.equal(observed.saving, true);
    assert.equal(observed.dirty, true);
    assert.equal(f.posts().length, 2);
    assert.equal(f.posts()[1].payload.mode, "live_only");
    assert.equal(f.context.savedTask.mode, "live_only");
    assert.equal(f.state.dirty, false);
  } finally {
    f.close();
  }
});

test("canceling the mode-change confirmation sends no POST and keeps the unsaved mode", async () => {
  const f = await fixture();
  try {
    await tick();
    f.context.confirm = () => Promise.reject("cancel");
    f.state.data.task.mode = "live_only";
    await f.state.save();
    assert.equal(f.context.confirmations.length, 1);
    assert.match(f.context.confirmations[0][0], /仅实时.*跳过/);
    assert.equal(f.posts().length, 0);
    assert.equal(f.context.savedTask.mode, "history_and_live");
    assert.equal(f.state.data.task.mode, "live_only");
    assert.equal(f.state.dirty, true);
    assert.equal(f.state.saving, false);
    assert.deepEqual(f.context.errors, []);
    assert.equal(f.context.navigate("/tasks/index"), false);
    assert.equal(f.context.route.path, "/tasks/settings");
  } finally {
    f.close();
  }
});

test("unsaved mode changes block leaving, route task updates, and task selection until discarded", async () => {
  const f = await fixture();
  try {
    await tick();
    f.state.data.task.mode = "live_only";
    assert.equal(f.state.dirty, true);
    assert.equal(f.context.navigate("/content/text"), false);
    assert.equal(
      f.context.navigate({ query: { task: "13" } }, "update"),
      false
    );
    f.state.id = 13;
    await tick();
    assert.equal(f.context.route.path, "/tasks/settings");
    assert.equal(f.context.route.query.task, "12");
    assert.equal(f.state.id, 12);
    assert.equal(f.state.data.task.mode, "live_only");
    assert.equal(f.posts().length, 0);
    assert.equal(f.context.confirmations.length, 0);

    await f.state.discard();
    assert.equal(f.state.data.task.mode, "history_and_live");
    assert.equal(f.state.dirty, false);
    assert.equal(f.context.navigate("/tasks/index"), true);
    assert.equal(f.posts().length, 0);
  } finally {
    f.close();
  }
});

test("switching pacing ignores invalid hidden values and saves only the active strategy parameters", async () => {
  const f = await fixture();
  try {
    await tick();
    Object.assign(f.state.data.task.history, {
      mode: "fixed_interval",
      fixed_delay_seconds: 6,
      speed_factor: 0,
      min_delay_seconds: 10,
      max_delay_seconds: 2
    });
    Object.assign(f.state.data.task.live, {
      mode: "immediate",
      fixed_delay_seconds: null,
      min_delay_seconds: 10,
      max_delay_seconds: 0
    });
    await f.state.save();
    assert.equal(f.posts().length, 1);
    assert.deepEqual(f.posts()[0].payload.history, {
      mode: "fixed_interval",
      fixed_delay_seconds: 6,
      speed_factor: 1,
      min_delay_seconds: 0,
      max_delay_seconds: 0
    });
    assert.equal(f.posts()[0].payload.live.fixed_delay_seconds, 0);
    assert.equal(f.state.dirty, false);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

for (const stage of ["history", "live"]) {
  test(`${stage} random interval rejects zero maximum below positive minimum before saving`, async () => {
    const f = await fixture();
    try {
      await tick();
      Object.assign(f.state.data.task[stage], {
        mode: "random_interval",
        min_delay_seconds: 10,
        max_delay_seconds: 0
      });
      await f.state.save();
      assert.equal(f.posts().length, 0);
      assert.match(f.context.errors[0].message, /最大间隔不能小于最小间隔/);
      assert.equal(f.state.dirty, true);
      assert.equal(f.state.saving, false);
      assert.equal(f.state.data.task[stage].min_delay_seconds, 10);
    } finally {
      f.close();
    }
  });
}

test("changing to live-only preserves saved history rather than submitting an invalid hidden history draft", async () => {
  const f = await fixture();
  try {
    await tick();
    Object.assign(f.state.data.task.history, {
      mode: "random_interval",
      min_delay_seconds: 10,
      max_delay_seconds: 0
    });
    f.state.data.task.mode = "live_only";
    await f.state.save();
    assert.equal(f.posts().length, 1);
    assert.equal(f.posts()[0].payload.history.mode, "source_interval");
    assert.equal(f.context.confirmations.length, 1);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("confirmed menu discard restores locally during an offline refresh and locks duplicate confirmation", async () => {
  const f = await fixture("history_and_live", "bot-menu");
  try {
    await tick();
    f.state.data.buttons[0].label = "unsaved label";
    assert.equal(f.state.dirty, true);
    const confirmation = deferred();
    f.context.confirm = () => confirmation.promise;
    const pending = f.state.discard();
    await f.state.discard();
    assert.equal(f.state.busy, true);
    assert.equal(f.context.confirmations.length, 1);
    assert.equal(f.context.navigate("/accounts/index"), false);
    f.context.failNextDetail = true;
    confirmation.resolve();
    await pending;
    assert.equal(f.state.busy, false);
    assert.equal(f.state.dirty, false);
    assert.equal(f.state.data.buttons[0].label, "登录账号");
    assert.equal(f.context.errors.length, 1);
    assert.equal(f.context.navigate("/accounts/index"), true);
    assert.equal(f.posts().length, 0);
  } finally {
    f.close();
  }
});

test("cancelled menu discard keeps the draft and dirty menu cannot synchronize", async () => {
  const f = await fixture("history_and_live", "bot-menu");
  try {
    await tick();
    f.state.data.buttons[0].label = "unsaved label";
    f.context.confirm = () => Promise.reject("cancel");
    await f.state.discard();
    assert.equal(f.state.busy, false);
    assert.equal(f.state.dirty, true);
    assert.equal(f.state.data.buttons[0].label, "unsaved label");
    await f.state.save("sync");
    assert.equal(f.posts().length, 0);
    assert.equal(f.context.navigate("/accounts/index"), false);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("source deletion needs explicit confirmation to enable but not to turn off", async () => {
  const f = await fixture();
  try {
    await tick();
    f.state.data.task.sync_deletions = true;
    f.context.confirm = () => Promise.reject("cancel");
    await f.state.save();
    assert.equal(f.posts().length, 0);
    f.context.confirm = () => Promise.resolve();
    await f.state.save();
    assert.equal(f.posts()[0].payload.sync_deletions, true);
    const confirms = f.context.confirmations.length;
    f.state.data.task.sync_deletions = false;
    await f.state.save();
    assert.equal(f.posts()[1].payload.sync_deletions, false);
    assert.equal(f.context.confirmations.length, confirms);
  } finally {
    f.close();
  }
});
