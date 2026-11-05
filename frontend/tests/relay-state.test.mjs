import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { compileScript, compileTemplate, parse } from "vue/compiler-sfc";
import { transformWithEsbuild } from "vite";
import { createRenderer, nextTick, reactive } from "vue";

let fixtureId = 0;
const asModule = code =>
  `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const renderer = createRenderer({
  createElement: () => ({ children: [] }),
  createText: text => ({ text }),
  createComment: text => ({ text }),
  insert(node, parent, anchor) {
    if (node.parent)
      node.parent.children = node.parent.children.filter(item => item !== node);
    node.parent = parent;
    const index = anchor ? parent.children.indexOf(anchor) : -1;
    if (index < 0) parent.children.push(node);
    else parent.children.splice(index, 0, node);
  },
  remove(node) {
    node.parent.children = node.parent.children.filter(item => item !== node);
  },
  parentNode: node => node.parent,
  nextSibling: node =>
    node.parent?.children[node.parent.children.indexOf(node) + 1] || null,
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
const snapshot = () => ({ tasks: [{ id: 12 }, { id: 13 }] });
function deferred() {
  let resolve, reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

async function fixture() {
  const context = {
    route: reactive({ path: "/content/filter", query: { task: "12" } }),
    guards: [],
    messages: [],
    confirmations: [],
    prompts: [],
    errors: [],
    calls: [],
    tags: [],
    confirm: () => Promise.resolve(),
    prompt: () => Promise.resolve({ value: "https://example.com" }),
    overviewCalls: 0,
    overview: () => Promise.resolve(snapshot()),
    request: path =>
      Promise.resolve({ task: { id: Number(path.split("/").at(-1)) } })
  };
  globalThis.__relayState = context;
  const stubs = asModule(`
    export const useRoute = () => globalThis.__relayState.route;
    export const useRouter = () => ({ replace: destination => {
      for (const check of globalThis.__relayState.guards) if (check() === false) return Promise.resolve(false);
      globalThis.__relayState.route.query = destination.query;
      return Promise.resolve();
    } });
    export const onBeforeRouteLeave = check => globalThis.__relayState.guards.push(check);
    export const onBeforeRouteUpdate = () => {};
    export const ElMessage = Object.fromEntries(
      ["info", "success", "warning"].map(type => [type, message => globalThis.__relayState.messages.push(message)])
    );
    export const ElMessageBox = { confirm: (...args) => {
      globalThis.__relayState.confirmations.push(args);
      return globalThis.__relayState.confirm(...args);
    }, prompt: (...args) => {
      globalThis.__relayState.prompts.push(args);
      return globalThis.__relayState.prompt(...args);
    } };
    export const request = (path, payload) => {
      if (path.startsWith("tasks?")) {
        if (globalThis.__relayState.taskPage) return globalThis.__relayState.taskPage(path);
        globalThis.__relayState.overviewCalls++;
        return globalThis.__relayState.overview().then(result => {
          const selected = Number(new URLSearchParams(path.split("?")[1]).get("selected_id"));
          return {items: result.tasks, total: result.tasks.length, offset: 0, limit: 20,
            has_more: false, selected: result.tasks.find(task => task.id === selected) || null};
        });
      }
      globalThis.__relayState.calls.push({path, payload: payload === undefined ? undefined : JSON.parse(JSON.stringify(payload))});
      return globalThis.__relayState.request(path, payload);
    };
    export const overview = () => {
      globalThis.__relayState.overviewCalls++;
      return globalThis.__relayState.overview();
    };
    export const notifyError = error => globalThis.__relayState.errors.push(error);
    export default { render: () => null };
  `);
  let contentSfc, contentScript;
  async function compile(name, extra = {}) {
    const filename = name.endsWith(".vue") ? name : `${name}.ts`;
    let source = await readFile(
      new URL(`../src/views/relay/${filename}`, import.meta.url),
      "utf8"
    );
    if (filename.endsWith(".vue")) {
      const sfc = parse(source, { filename });
      const script = compileScript(sfc.descriptor, {
        id: `relay-state-${fixtureId}`
      });
      source = script.content;
      contentSfc = sfc;
      contentScript = script;
    }
    let { code } = await transformWithEsbuild(source, filename, {
      loader: "ts"
    });
    for (const [from, to] of Object.entries({
      vue: import.meta.resolve("vue"),
      "vue-router": stubs,
      "element-plus": stubs,
      "@/api/relay": stubs,
      "./TaskPicker.vue": stubs,
      ...extra
    }))
      code = code.replaceAll(`from "${from}"`, `from ${JSON.stringify(to)}`);
    return asModule(code + `\n// fixture ${fixtureId}`);
  }
  fixtureId++;
  const overviewUrl = await compile("useOverview");
  const { useOverview, useTaskList } = await import(overviewUrl);
  const guardUrl = await compile("useDraftGuard");
  const selectionUrl = await compile("useTaskSelection", {
    "./useOverview": overviewUrl
  });
  const { useTaskDetails } = await import(
    await compile("useTaskDetails", {
      "./useDraftGuard": guardUrl,
      "./useTaskSelection": selectionUrl
    })
  );
  const apps = [];
  let closed = false;
  function mount(hook) {
    let state;
    const app = renderer.createApp({
      setup() {
        state = hook();
        return () => null;
      }
    });
    app.mount({ children: [] });
    apps.push(app);
    return state;
  }
  return {
    context,
    useOverview,
    useTaskList,
    useTaskDetails,
    async picker(props) {
      const { default: component } = await import(
        await compile("TaskPicker.vue", { "./useOverview": overviewUrl })
      );
      component.render = () => null;
      const app = renderer.createApp(component, props);
      app.mount({ children: [] });
      apps.push(app);
      return app._instance.setupState;
    },
    mount,
    async contentPage({ renderTags = false } = {}) {
      const { default: component } = await import(
        await compile("content-policy.vue", {
          "./useDraftGuard": guardUrl,
          "./useTaskSelection": selectionUrl
        })
      );
      component.render = () => null;
      if (renderTags) {
        const findTag = node =>
          node.tag === "el-tag"
            ? node
            : node.children?.map(findTag).find(Boolean);
        const tag = findTag(contentSfc.descriptor.template.ast);
        const template = compileTemplate({
          source: tag.loc.source,
          filename: "content-policy.vue",
          id: `relay-state-${fixtureId}`,
          compilerOptions: { bindingMetadata: contentScript.bindings }
        });
        assert.deepEqual(template.errors, []);
        const renderCode = template.code.replaceAll(
          'from "vue"',
          `from ${JSON.stringify(import.meta.resolve("vue"))}`
        );
        component.render = (await import(asModule(renderCode))).render;
      }
      const app = renderer.createApp(component);
      if (renderTags)
        app.component("el-tag", {
          props: ["closable"],
          setup(props, { emit }) {
            context.tags.push({ props, close: () => emit("close") });
            return () => null;
          }
        });
      app.mount({ children: [] });
      apps.push(app);
      return app._instance.setupState;
    },
    close() {
      if (closed) return;
      closed = true;
      apps.forEach(app => app.unmount());
    }
  };
}

test("manual task selection survives refresh; explicit link changes still select a task", async () => {
  const f = await fixture();
  try {
    const state = f.mount(f.useTaskDetails);
    const overview = f.mount(f.useOverview);
    await tick();
    assert.equal(state.id.value, 12);
    state.id.value = 13;
    await tick();
    await overview.refresh();
    await tick();
    assert.equal(state.id.value, 13);
    assert.equal(state.data.value.task.id, 13);
    f.context.route.query.task = "13";
    await tick();
    f.context.route.query.task = "12";
    await tick();
    assert.equal(state.id.value, 12);
  } finally {
    f.close();
  }
});

test("the global blocked inbox ignores an old healthy selection and sends the blocked filter", async () => {
  const f = await fixture();
  const urls = [];
  f.context.taskPage = async path => {
    urls.push(path);
    const blocked =
      new URLSearchParams(path.split("?")[1]).get("blocked") === "true";
    return {
      items: blocked ? [{ id: 13 }] : [{ id: 12 }, { id: 13 }],
      total: blocked ? 1 : 2,
      offset: 0,
      limit: 20,
      has_more: false,
      selected: null
    };
  };
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(state.id.value, 12);
    f.context.route.path = "/tasks/failures";
    f.context.route.query = { scope: "blocked" };
    await tick();
    assert.equal(state.id.value, 13);
    assert.equal(state.data.value.task.id, 13);
    assert.equal(
      new URLSearchParams(urls.at(-1).split("?")[1]).get("blocked"),
      "true"
    );
  } finally {
    f.close();
  }
});

test("invalid task detail responses do not become usable task data", async () => {
  const f = await fixture();
  f.context.request = async () => ({ ok: true });
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(state.data.value, undefined);
    assert.equal(f.context.errors.length, 1);
    assert.match(f.context.errors[0].message, /任务详情响应无效/);
  } finally {
    f.close();
  }
});

test("late task responses cannot overwrite the new task or notify an unmounted page", async () => {
  const f = await fixture();
  const requests = [];
  f.context.request = () =>
    new Promise((resolve, reject) => requests.push({ resolve, reject }));
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    state.id.value = 13;
    await tick();
    requests[1].resolve({ task: { id: 13 } });
    await tick();
    requests[0].resolve({ task: { id: 12 } });
    await tick();
    assert.equal(state.data.value.task.id, 13);
    state.id.value = 12;
    await tick();
    f.close();
    requests[2].reject(new Error("old page request"));
    await tick();
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("pages share one in-flight overview and keep available data during navigation", async () => {
  const f = await fixture();
  let resolve;
  f.context.overview = () =>
    new Promise(done => {
      resolve = done;
    });
  try {
    const first = f.mount(f.useOverview);
    const second = f.mount(f.useOverview);
    assert.equal(f.context.overviewCalls, 1);
    assert.equal(first.loading.value, true);
    resolve(snapshot());
    await tick();
    assert.equal(first.data.value, second.data.value);
    const nextPage = f.mount(f.useOverview);
    assert.equal(nextPage.data.value.tasks.length, 2);
    resolve(snapshot());
    await tick();
  } finally {
    f.close();
  }
});

test("a failed overview stops loading and permits retry", async () => {
  const f = await fixture();
  f.context.overview = () => Promise.reject(new Error("offline"));
  try {
    const state = f.mount(f.useOverview);
    await tick();
    assert.equal(state.loading.value, false);
    f.context.overview = () => Promise.resolve(snapshot());
    await state.refresh();
    assert.equal(state.data.value.tasks.length, 2);
  } finally {
    f.close();
  }
});

test("task context survives navigating to another page without a query", async () => {
  const f = await fixture();
  try {
    const first = f.mount(f.useTaskDetails);
    await tick();
    first.id.value = 13;
    await tick();
    assert.equal(f.context.route.query.task, "13");
    f.context.route.query = {};
    const second = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(second.id.value, 13);
    assert.equal(second.data.value.task.id, 13);
  } finally {
    f.close();
  }
});

test("draft changes block navigation, task switching and refresh until explicitly discarded", async () => {
  const f = await fixture();
  let calls = 0;
  f.context.request = path => {
    calls++;
    return Promise.resolve({
      task: { id: Number(path.split("/").at(-1)), mode: "history_only" }
    });
  };
  try {
    const state = f.mount(() =>
      f.useTaskDetails({ editable: data => data.task })
    );
    await tick();
    state.data.value.task.mode = "live_only";
    assert.equal(state.dirty.value, true);
    assert.equal(f.context.guards[0](), false);
    state.id.value = 13;
    await state.load();
    assert.equal(state.id.value, 12);
    assert.equal(state.data.value.task.mode, "live_only");
    assert.equal(calls, 1);
    await state.discard();
    assert.equal(f.context.confirmations.length, 1);
    assert.equal(state.dirty.value, false);
    assert.equal(state.data.value.task.mode, "history_only");
    state.id.value = 13;
    await tick();
    assert.equal(state.id.value, 13);
  } finally {
    f.close();
  }
});

test("confirmed discard restores the saved task locally even if refresh fails", async () => {
  const f = await fixture();
  try {
    const state = f.mount(() =>
      f.useTaskDetails({ editable: data => data.task })
    );
    await tick();
    state.data.value.task.mode = "history_only";
    state.markSaved();
    state.data.value.task.mode = "live_only";
    f.context.request = () => Promise.reject(new Error("offline"));
    await state.discard();
    assert.equal(state.data.value.task.mode, "history_only");
    assert.equal(state.dirty.value, false);
    assert.equal(f.context.errors.length, 1);
    assert.equal(f.context.guards[0](), true);
    state.id.value = 13;
    assert.equal(state.id.value, 13);
  } finally {
    f.close();
  }
});

test("cancelling discard retains the draft; a failed ordinary refresh never clears it", async () => {
  const f = await fixture();
  try {
    const state = f.mount(() =>
      f.useTaskDetails({ editable: data => data.task })
    );
    await tick();
    state.data.value.task.mode = "live_only";
    f.context.confirm = () => Promise.reject("cancel");
    await state.discard();
    f.context.request = () => Promise.reject(new Error("offline"));
    await state.load();
    assert.equal(state.data.value.task.mode, "live_only");
    assert.equal(state.dirty.value, true);
    assert.equal(f.context.guards[0](), false);
    assert.equal(f.context.calls.length, 1);
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("discard confirmation freezes task context and ignores duplicate clicks", async () => {
  const f = await fixture();
  try {
    const state = f.mount(() =>
      f.useTaskDetails({ editable: data => data.task })
    );
    await tick();
    const confirmation = deferred();
    f.context.confirm = () => confirmation.promise;
    const pending = state.discard();
    await state.discard();
    await state.load();
    state.id.value = 13;
    assert.equal(state.id.value, 12);
    assert.equal(f.context.confirmations.length, 1);
    assert.equal(f.context.calls.length, 1);
    confirmation.resolve();
    await pending;
    assert.equal(f.context.calls.length, 2);
  } finally {
    f.close();
  }
});

test("a busy business operation blocks changing the affected task", async () => {
  const f = await fixture();
  let busy = false;
  try {
    const state = f.mount(() => f.useTaskDetails({ busy: () => busy }));
    await tick();
    busy = true;
    state.id.value = 13;
    assert.equal(state.id.value, 12);
    assert.equal(f.context.guards[0](), false);
    busy = false;
    state.id.value = 13;
    await tick();
    assert.equal(state.id.value, 13);
  } finally {
    f.close();
  }
});

test("an unavailable explicit task link cannot silently edit the first binding", async () => {
  const f = await fixture();
  let calls = 0;
  f.context.route.query.task = "999";
  f.context.request = () => {
    calls++;
    return Promise.resolve({ task: { id: 12 } });
  };
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(state.id.value, undefined);
    assert.equal(state.data.value, undefined);
    assert.equal(calls, 0);
    f.context.route.query.task = "13";
    await tick();
    assert.equal(state.id.value, 13);
    assert.equal(calls, 1);
    f.context.route.query.task = "999";
    await tick();
    assert.equal(state.data.value, undefined);
  } finally {
    f.close();
  }
});

function contentSettings() {
  return {
    filter_mode: "block",
    blocked_words: ["saved", "other"],
    trigger_words: [],
    ignore_case: true,
    block_links: false,
    remove_mentions: false,
    line_rules: [],
    suffix_text: "saved suffix",
    suffix_entities: [],
    suffix_enabled: true
  };
}

test("content discard restores loaded settings and input locally before an offline refresh", async () => {
  const f = await fixture();
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage();
    await tick();
    state.form.blocked_words.push("draft");
    state.words = "unadded word";
    f.context.request = () => Promise.reject(new Error("offline"));
    await state.discard();
    assert.deepEqual([...state.form.blocked_words], ["saved", "other"]);
    assert.equal(state.words, "");
    assert.equal(state.dirty, false);
    assert.equal(f.context.errors.length, 1);
    assert.equal(f.context.guards[0](), true);
    state.id = 13;
    assert.equal(state.id, 13);
  } finally {
    f.close();
  }
});

test("cancelling content discard and failed save both retain the editable draft", async () => {
  const f = await fixture();
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage();
    await tick();
    state.form.blocked_words.push("draft");
    f.context.confirm = () => Promise.reject("cancel");
    await state.discard();
    assert.equal(state.dirty, true);
    assert.deepEqual(
      [...state.form.blocked_words],
      ["saved", "other", "draft"]
    );
    assert.equal(f.context.calls.length, 1);
    f.context.request = () => Promise.reject(new Error("offline"));
    await state.save();
    assert.equal(state.dirty, true);
    assert.deepEqual(
      [...state.form.blocked_words],
      ["saved", "other", "draft"]
    );
    assert.equal(state.busy, false);
    assert.equal(f.context.guards[0](), false);
  } finally {
    f.close();
  }
});

test("word tags cannot be closed while saving and a late close event cannot change the submitted list", async () => {
  const f = await fixture();
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage({ renderTags: true });
    await tick();
    assert.equal(f.context.tags[0].props.closable, true);
    const response = deferred();
    f.context.request = () => response.promise;
    const pending = state.save();
    await tick();
    assert.equal(f.context.tags[0].props.closable, false);
    f.context.tags[0].close();
    state.removeWord(1);
    assert.deepEqual([...state.form.blocked_words], ["saved", "other"]);
    assert.deepEqual(f.context.calls.at(-1).payload.blocked_words, [
      "saved",
      "other"
    ]);
    response.resolve({ settings: contentSettings() });
    await pending;
    await tick();
    assert.equal(f.context.tags[0].props.closable, true);
    f.context.tags[0].close();
    assert.deepEqual([...state.form.blocked_words], ["other"]);
    assert.equal(state.dirty, true);
  } finally {
    f.close();
  }
});

test("suffix deletion confirmation blocks task changes, duplicate dialogs and overlapping saves", async () => {
  const f = await fixture();
  f.context.route.path = "/content/suffix";
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage();
    await tick();
    const confirmation = deferred();
    f.context.confirm = () => confirmation.promise;
    const pending = state.removeSuffix();
    await state.removeSuffix();
    await state.save();
    state.id = 13;
    assert.equal(state.id, 12);
    assert.equal(f.context.guards[0](), false);
    assert.equal(f.context.confirmations.length, 1);
    assert.equal(f.context.calls.length, 1);
    confirmation.resolve();
    await pending;
    const writes = f.context.calls.filter(call => call.payload !== undefined);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].path, "tasks/12/content");
    assert.deepEqual(writes[0].payload, {
      suffix_text: "",
      suffix_entities: [],
      suffix_enabled: false
    });
  } finally {
    f.close();
  }
});

test("a cancelled suffix deletion preserves its text and formatted entities", async () => {
  const f = await fixture();
  f.context.route.path = "/content/suffix";
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage();
    await tick();
    state.form.suffix_entities.push({
      kind: "MessageEntityBold",
      offset: 0,
      length: 5,
      data: {}
    });
    f.context.confirm = () => Promise.reject("cancel");
    await state.removeSuffix();
    assert.equal(state.form.suffix_text, "saved suffix");
    assert.equal(state.form.suffix_entities.length, 1);
    assert.equal(state.dirty, true);
    assert.equal(f.context.calls.length, 1);
  } finally {
    f.close();
  }
});

test("suffix link prompt freezes task and rejects formatting after the selected text changed", async () => {
  const f = await fixture();
  f.context.route.path = "/content/suffix";
  f.context.request = () => Promise.resolve({ settings: contentSettings() });
  try {
    const state = await f.contentPage();
    await tick();
    state.suffixInput = { textarea: { selectionStart: 0, selectionEnd: 5 } };
    const prompt = deferred();
    f.context.prompt = () => prompt.promise;
    const pending = state.formatSuffix("MessageEntityTextUrl");
    await state.formatSuffix("MessageEntityTextUrl");
    await state.save();
    state.id = 13;
    assert.equal(state.id, 12);
    assert.equal(f.context.prompts.length, 1);
    assert.equal(f.context.calls.length, 1);
    state.form.suffix_text = "changed text";
    state.changedSuffix();
    prompt.resolve({ value: "https://example.com" });
    await pending;
    assert.deepEqual([...state.form.suffix_entities], []);
    assert.equal(state.confirming, false);
    f.context.prompt = () => Promise.resolve({ value: "https://example.com" });
    await state.formatSuffix("MessageEntityTextUrl");
    assert.deepEqual(JSON.parse(JSON.stringify(state.form.suffix_entities)), [
      {
        kind: "MessageEntityTextUrl",
        offset: 0,
        length: 5,
        data: { url: "https://example.com" }
      }
    ]);
  } finally {
    f.close();
  }
});

for (const operation of ["removeSuffix", "formatSuffix"]) {
  test(`an unmounted suffix page cannot apply a late ${operation} confirmation`, async () => {
    const f = await fixture();
    f.context.route.path = "/content/suffix";
    f.context.request = () => Promise.resolve({ settings: contentSettings() });
    try {
      const state = await f.contentPage();
      await tick();
      const confirmation = deferred();
      f.context.confirm = () => confirmation.promise;
      f.context.prompt = () => confirmation.promise;
      state.suffixInput = { textarea: { selectionStart: 0, selectionEnd: 5 } };
      const pending = state[operation]("MessageEntityTextUrl");
      f.close();
      confirmation.resolve({ value: "https://example.com" });
      await pending;
      assert.equal(state.form.suffix_text, "saved suffix");
      assert.deepEqual([...state.form.suffix_entities], []);
      assert.equal(f.context.calls.length, 1);
      assert.deepEqual(f.context.errors, []);
    } finally {
      f.close();
    }
  });
}

test("an initial task list failure exposes retry and recovers a valid selected task", async () => {
  const f = await fixture();
  f.context.overview = () => Promise.reject(new Error("overview offline"));
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(state.failed.value, true);
    assert.equal(state.loading.value, false);
    assert.equal(state.id.value, undefined);
    f.context.overview = () => Promise.resolve(snapshot());
    await state.refreshTasks();
    await tick();
    assert.equal(state.failed.value, false);
    assert.equal(state.id.value, 12);
    assert.equal(state.data.value.task.id, 12);
    assert.equal(f.context.overviewCalls, 2);
  } finally {
    f.close();
  }
});

const pageResult = (ids, extra = {}) => ({
  items: ids.map(id => ({
    id,
    source: `Source ${id}`,
    target: `Target ${id}`
  })),
  total: 205,
  offset: 0,
  limit: 20,
  has_more: true,
  selected: null,
  ...extra
});

test("task pages are bounded server requests and a late old page cannot replace the new page", async () => {
  const f = await fixture();
  const requests = [];
  f.context.taskPage = path => {
    const pending = deferred();
    requests.push({ path, ...pending });
    return pending.promise;
  };
  try {
    const state = f.mount(() => f.useTaskList({ poll: false }));
    assert.equal(
      new URLSearchParams(requests[0].path.split("?")[1]).get("limit"),
      "20"
    );
    state.page.value = 2;
    await tick();
    assert.equal(
      new URLSearchParams(requests[1].path.split("?")[1]).get("offset"),
      "20"
    );
    requests[1].resolve(pageResult([185, 184], { offset: 20 }));
    await tick();
    requests[0].resolve(pageResult([205, 204]));
    await tick();
    assert.deepEqual(
      state.data.value.items.map(task => task.id),
      [185, 184]
    );
    assert.equal(state.loading.value, false);
  } finally {
    f.close();
  }
});

test("server search resets the page, preserves prior data on failure and ignores unmounted errors", async () => {
  const f = await fixture();
  const paths = [];
  f.context.taskPage = path => {
    paths.push(path);
    return Promise.resolve(pageResult([205]));
  };
  try {
    const state = f.mount(() => f.useTaskList({ poll: false }));
    await tick();
    state.page.value = 3;
    await tick();
    const pending = deferred();
    f.context.taskPage = path => {
      paths.push(path);
      return pending.promise;
    };
    state.query.value = "Source 1";
    await tick();
    assert.equal(state.page.value, 1);
    const refresh = state.refresh(true);
    const params = new URLSearchParams(paths.at(-1).split("?")[1]);
    assert.equal(params.get("q"), "Source 1");
    assert.equal(params.get("offset"), "0");
    pending.reject(new Error("offline page"));
    await refresh;
    assert.equal(state.failed.value, true);
    assert.equal(state.data.value.items[0].id, 205);
    assert.deepEqual(f.context.errors, []);
    const late = deferred();
    f.context.taskPage = () => late.promise;
    const lateRefresh = state.refresh();
    f.close();
    late.reject(new Error("unmounted page"));
    await lateRefresh;
    assert.deepEqual(f.context.errors, []);
  } finally {
    f.close();
  }
});

test("deleted last pages move to a valid server page rather than showing an empty dead end", async () => {
  const f = await fixture();
  const paths = [];
  f.context.taskPage = path => {
    paths.push(path);
    const offset = Number(
      new URLSearchParams(path.split("?")[1]).get("offset")
    );
    return Promise.resolve(
      pageResult(offset ? [] : [10, 9], { offset, total: 10, has_more: false })
    );
  };
  try {
    const state = f.mount(() => f.useTaskList({ poll: false }));
    await tick();
    state.page.value = 8;
    await tick();
    await tick();
    assert.equal(state.page.value, 1);
    assert.equal(state.data.value.items[0].id, 10);
    assert.equal(paths.length, 3);
  } finally {
    f.close();
  }
});

test("a deep-linked old task stays selected outside the first page and remote picker results", async () => {
  const f = await fixture();
  f.context.route.query.task = "1";
  const paths = [];
  f.context.taskPage = path => {
    paths.push(path);
    const params = new URLSearchParams(path.split("?")[1]);
    const selected = Number(params.get("selected_id"));
    return Promise.resolve(
      pageResult(params.get("q") ? [150] : [205, 204], {
        selected:
          selected === 1
            ? { id: 1, source: "Old source", target: "Old target" }
            : null
      })
    );
  };
  try {
    const state = f.mount(f.useTaskDetails);
    await tick();
    assert.equal(state.id.value, 1);
    assert.equal(state.data.value.task.id, 1);
    assert.equal(
      state.tasks.value.some(task => task.id === 1),
      true
    );
    const picker = await f.picker({ modelValue: 1, tasks: state.tasks.value });
    await tick();
    picker.searchTasks("Source 150");
    await tick();
    await picker.refreshChoices();
    await tick();
    assert.deepEqual(
      picker.options.map(task => task.id),
      [1, 150]
    );
    assert.equal(
      new URLSearchParams(paths.at(-1).split("?")[1]).get("selected_id"),
      "1"
    );
    assert.equal(state.id.value, 1);
  } finally {
    f.close();
  }
});
