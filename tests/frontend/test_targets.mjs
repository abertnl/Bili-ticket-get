import assert from "node:assert/strict";
import test from "node:test";
import { createBrowserHarness, deferred } from "./helpers.mjs";

function project(id, name = `演出 ${id}`) {
  return {
    project_id: id,
    name,
    screens: [{ screen_id: 20, name: "周六晚场", skus: [{ sku_id: 30, desc: "看台票", price: 48000 }] }],
  };
}

const savedTarget = { project_id: 100, screen_id: 20, sku_id: 30, project_name: "夏日演出", screen_name: "周六晚场", sku_name: "看台票" };

async function targetHarness(api = async (url) => project(Number(url.split("=")[1]))) {
  const h = createBrowserHarness({
    mocks: { "api.js": { api, postJSON: async () => ({ ok: true }) } },
    globals: { alert: (message) => assert.fail(message) },
  });
  return { ...h, targets: await h.loadModule("targets.js") };
}

async function loadAndSelect(h, id) {
  h.element("extraProjectInput").value = String(id);
  await h.element("extraProjectInput").dispatch("input");
  await h.element("loadExtraProjectBtn").dispatch("click");
  h.element("extraScreenSelect").value = "20";
  await h.element("extraScreenSelect").dispatch("change");
  h.element("extraSkuSelect").value = "30";
  await h.element("extraSkuSelect").dispatch("change");
}

test("cross-project targets deduplicate by all three IDs and can be removed independently", async () => {
  const h = await targetHarness();
  await loadAndSelect(h, 100);
  await h.element("addExtraTargetBtn").dispatch("click");
  await h.element("addExtraTargetBtn").dispatch("click");
  assert.equal(h.targets.currentMonitorTargets().length, 1);
  assert.match(h.element("extraTargetHint").textContent, /已在列表/);
  assert.equal(h.element("returnMonitorEnabled").checked, true);
  assert.equal(h.element("returnMonitorContinueAfterSuccess").checked, true);

  await loadAndSelect(h, 200);
  await h.element("addExtraTargetBtn").dispatch("click");
  assert.deepEqual(Array.from(h.targets.currentMonitorTargets(), (target) => target.project_id), [100, 200]);
  await h.element("extraTargetList").children[0].querySelectorAll("button")[0].dispatch("click");
  assert.deepEqual(Array.from(h.targets.currentMonitorTargets(), (target) => target.project_id), [200]);
  assert.equal(h.element("extraTargetCount").textContent, "1 个额外目标");
});

test("adding another target preserves an explicit stop-after-success preference", async () => {
  const h = await targetHarness();
  await loadAndSelect(h, 100);
  await h.element("addExtraTargetBtn").dispatch("click");
  h.element("returnMonitorContinueAfterSuccess").checked = false;
  await h.element("returnMonitorContinueAfterSuccess").dispatch("change");
  await loadAndSelect(h, 200);
  await h.element("addExtraTargetBtn").dispatch("click");
  assert.equal(h.element("returnMonitorContinueAfterSuccess").checked, false);
});

test("restored targets keep names and IDs without relying on another project lookup", async () => {
  const h = await targetHarness(() => assert.fail("restoring targets must not fetch"));
  h.targets.restoreMonitorTargets([savedTarget, savedTarget, { project_id: 200, screen_id: 21, sku_id: 31 }], false);
  assert.equal(h.targets.currentMonitorTargets().length, 2);
  assert.equal(h.element("returnMonitorContinueAfterSuccess").checked, false);
  assert.match(h.element("extraTargetList").textContent, /夏日演出/);
  assert.match(h.element("extraTargetList").textContent, /演出 200/);
  const copy = h.targets.currentMonitorTargets();
  copy[0].sku_id = 999;
  assert.equal(h.targets.currentMonitorTargets()[0].sku_id, 30);
});

test("a failed lookup preserves saved targets and never changes the primary selection", async () => {
  const h = await targetHarness(async () => { throw new Error("offline"); });
  const primary = await h.loadModule("project.js");
  h.element("projectInput").value = "999";
  primary.setSavedSelect("screenSelect", 888, "场次");
  primary.setSavedSelect("skuSelect", 777, "票档");
  h.targets.restoreMonitorTargets([savedTarget], true);
  h.element("extraProjectInput").value = "200";
  await h.element("loadExtraProjectBtn").dispatch("click");
  assert.equal(h.targets.currentMonitorTargets()[0].project_id, 100);
  assert.match(h.element("extraProjectInfo").textContent, /已添加目标保持不变/);
  assert.equal(h.element("addExtraTargetBtn").disabled, true);
  assert.equal(h.element("screenSelect").value, "888");
  assert.equal(h.element("skuSelect").value, "777");
  assert.equal(h.element("projectInput").value, "999");
});

for (const lateResult of ["success", "error"]) {
  test(`a late old project ${lateResult} cannot replace the current selection`, async () => {
    const old = deferred();
    const h = await targetHarness((url) => url.endsWith("100") ? old.promise : project(200));
    h.element("extraProjectInput").value = "100";
    const loading = h.element("loadExtraProjectBtn").dispatch("click");
    await loadAndSelect(h, 200);
    if (lateResult === "success") old.resolve(project(100));
    else old.reject(new Error("old request failed"));
    await loading;
    await h.element("addExtraTargetBtn").dispatch("click");
    assert.equal(h.element("extraProjectInfo").textContent, "演出 200");
    assert.equal(h.targets.currentMonitorTargets()[0].project_id, 200);
  });
}

test("editing the project input invalidates a pending lookup and requires a fresh selection", async () => {
  const old = deferred();
  const h = await targetHarness(() => old.promise);
  h.element("extraProjectInput").value = "100";
  const loading = h.element("loadExtraProjectBtn").dispatch("click");
  h.element("extraProjectInput").value = "200";
  await h.element("extraProjectInput").dispatch("input");
  old.resolve(project(100));
  await loading;
  assert.equal(h.element("extraScreenSelect").disabled, true);
  assert.equal(h.element("addExtraTargetBtn").disabled, true);
  assert.equal(h.targets.currentMonitorTargets().length, 0);
});

test("project names are rendered as text and a loaded project does not silently select a tier", async () => {
  const name = '<img src=x onerror="alert(1)">';
  const h = await targetHarness(async () => project(100, name));
  h.element("extraProjectInput").value = "100";
  await h.element("loadExtraProjectBtn").dispatch("click");
  assert.equal(h.element("extraProjectInfo").textContent, name);
  assert.equal(h.element("extraProjectInfo").children.length, 0);
  assert.equal(h.element("extraScreenSelect").value, "");
  assert.equal(h.element("addExtraTargetBtn").disabled, true);
});

test("config save and restore preserve extra targets, continuation preference, and legacy candidates", async () => {
  const posted = [];
  const saved = {
    project_id: 900, screen_id: 901, sku_id: 902, buyer_ids: [1], count: 1,
    return_monitor_targets: [savedTarget], return_monitor_continue_after_success: true,
    return_monitor_sku_ids: [902, 903], return_monitor_enabled: true, monitor_end_time: "2027-01-01T20:00:00",
  };
  const h = createBrowserHarness({
    mocks: { "api.js": {
      api: async (url) => {
        if (url === "/api/config") return saved;
        throw new Error("project lookup unavailable");
      },
      postJSON: async (url, body) => { posted.push({ url, body }); return { ok: true }; },
    } },
    globals: { setTimeout: () => 1 },
  });
  const config = await h.loadModule("config.js");
  await config.loadConfig();
  await h.element("saveConfigBtn").dispatch("click");
  assert.equal(posted.length, 1);
  assert.equal(posted[0].url, "/api/config");
  assert.deepEqual(JSON.parse(JSON.stringify(posted[0].body.return_monitor_targets)), [savedTarget]);
  assert.equal(posted[0].body.return_monitor_continue_after_success, true);
  assert.deepEqual(Array.from(posted[0].body.return_monitor_sku_ids), [902, 903]);
  assert.equal(posted[0].body.sku_id, 902);
});

test("legacy config keeps stop-after-success as the default", async () => {
  const h = createBrowserHarness({ mocks: { "api.js": { api: async () => ({}), postJSON: async () => ({ ok: true }) } } });
  const config = await h.loadModule("config.js");
  await config.loadConfig();
  const collected = config.collectConfig();
  assert.equal(collected.return_monitor_targets.length, 0);
  assert.equal(collected.return_monitor_continue_after_success, false);
});
