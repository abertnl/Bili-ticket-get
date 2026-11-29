import assert from "node:assert/strict";
import test from "node:test";
import { createBrowserHarness } from "./helpers.mjs";

async function orderHarness() {
  const h = createBrowserHarness({ mocks: {
    "api.js": { postJSON: async () => ({ ok: true }) },
    "captcha.js": { checkCaptcha() {} },
    "config.js": { collectConfig: () => ({}) },
  } });
  return { ...h, monitor: await h.loadModule("monitor.js") };
}

const orders = [
  { project_id: 100, screen_id: 200, sku_id: 300, project_name: "夏日演出", screen_name: "周六晚场", sku_name: "看台票", order_id: "100000000000000001", payment_url: "https://show.bilibili.com/order/1" },
  { project_id: 101, screen_id: 201, sku_id: 301, project_name: "秋日演出", screen_name: "周日午场", sku_name: "内场票", order_id: "100000000000000002", payment_url: "https://show.bilibili.com/order/2", pay_qrcode_url: "https://pay.bilibili.com/qr/2" },
];

test("multiple order snapshots keep every payment link while monitoring other targets", async () => {
  const h = await orderHarness();
  h.monitor.applyStatus({ running: true, success: true, orders, target_project_id: 102, target_screen_id: 202 });
  assert.equal(h.element("statState").textContent, "已成功 2 个 · 继续监控");
  assert.equal(h.element("statTargetProject").textContent, "102 / 202");
  assert.equal(h.element("ordersPanel").classList.contains("hidden"), false);
  assert.equal(h.element("ordersList").children.length, 2);
  assert.deepEqual(h.element("ordersList").querySelectorAll("a").map((link) => link.href), [
    orders[0].payment_url, orders[1].payment_url, orders[1].pay_qrcode_url,
  ]);
  assert.match(h.element("ordersList").textContent, /100000000000000001/);
  assert.match(h.element("ordersList").textContent, /100000000000000002/);
  assert.equal(h.element("paymentBox").classList.contains("hidden"), true);
});

test("finishing with partial success shows the finish reason and target-specific failures", async () => {
  const h = await orderHarness();
  h.monitor.applyStatus({
    running: false, success: true, orders: [orders[0]], finished_reason: "监控截止时间已到",
    target_results: [
      { ...orders[0], status: "success", message: "已生成订单" },
      { project_id: 101, screen_id: 201, sku_id: 301, status: "failed", message: "该场次已结束" },
    ],
  });
  assert.equal(h.element("statState").textContent, "已结束 · 成功 1 个");
  assert.match(h.element("lastMsg").textContent, /监控截止时间已到/);
  assert.equal(h.element("targetResultsList").children.length, 2);
  assert.match(h.element("targetResultsList").textContent, /已下单/);
  assert.match(h.element("targetResultsList").textContent, /该场次已结束/);
  assert.equal(h.element("ordersList").querySelectorAll("a")[0].href, orders[0].payment_url);
});

test("a fresh run clears prior orders and results instead of retaining stale payment buttons", async () => {
  const h = await orderHarness();
  h.monitor.applyStatus({ success: true, orders, target_results: [{ ...orders[0], status: "success" }] });
  h.monitor.applyStatus({ running: true, success: false, orders: [], target_results: [] });
  assert.equal(h.element("ordersPanel").classList.contains("hidden"), true);
  assert.equal(h.element("ordersList").children.length, 0);
  assert.equal(h.element("targetResultsPanel").classList.contains("hidden"), true);
  assert.equal(h.element("targetResultsList").children.length, 0);
  assert.equal(h.element("paymentBox").classList.contains("hidden"), true);
});

test("ongoing status updates preserve payment buttons so clicks and keyboard focus are not interrupted", async () => {
  const h = await orderHarness();
  h.monitor.applyStatus({ running: true, success: true, orders, attempts: 2 });
  const original = h.element("ordersList").querySelectorAll("a")[0];
  h.monitor.applyStatus({ running: true, success: true, orders: structuredClone(orders), attempts: 3 });
  assert.equal(h.element("ordersList").querySelectorAll("a")[0], original);
});

test("unsafe payment links are omitted and untrusted labels remain plain text", async () => {
  const h = await orderHarness();
  const label = "<img src=x onerror=alert(1)>";
  h.monitor.applyStatus({ success: true, orders: [{
    ...orders[0], project_name: label, payment_url: "javascript:alert(1)", pay_qrcode_url: "https://bilibili.com.evil.invalid/pay",
  }] });
  assert.equal(h.element("ordersList").querySelectorAll("a").length, 0);
  assert.match(h.element("ordersList").textContent, /请前往 B 站订单页/);
  const title = h.element("ordersList").querySelectorAll("strong")[0];
  assert.equal(title.textContent, label);
  assert.equal(title.children.length, 0);
  const { safePaymentUrl } = await h.loadModule("orders.js");
  assert.equal(safePaymentUrl("http://show.bilibili.com/pay"), "");
  assert.equal(safePaymentUrl("https://user:secret@show.bilibili.com/pay"), "");
  assert.equal(safePaymentUrl("https://show.bilibili.com/pay"), "https://show.bilibili.com/pay");
});
