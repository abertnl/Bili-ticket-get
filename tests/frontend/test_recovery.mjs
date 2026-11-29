import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";

import { createBrowserHarness } from "./helpers.mjs";

async function connectPage() {
  const sockets = [];
  const timers = new Map();
  let timerId = 0;
  const harness = createBrowserHarness({
    mocks: {
      "api.js": {
        api: async () => ({ pending: true, gt: "test-gt", challenge: "test-challenge" }),
        postJSON: async () => ({ ok: true }),
        isAuthRedirecting: () => false,
        redirectToAuth: () => assert.fail("A reconnect must not redirect to authentication"),
      },
      "log.js": { addLog: () => {} },
      "config.js": { collectConfig: () => ({}) },
    },
    globals: {
      location: { protocol: "http:", host: "localhost:8000" },
      WebSocket: class {
        constructor(url) {
          this.url = url;
          sockets.push(this);
        }
      },
      setTimeout(callback) {
        timers.set(++timerId, callback);
        return timerId;
      },
      clearTimeout(id) { timers.delete(id); },
    },
  });
  const { connectWS } = await harness.loadModule("ws.js");
  connectWS();
  sockets.at(-1).onopen();
  return {
    ...harness,
    receive(status) {
      sockets.at(-1).onmessage({ data: JSON.stringify({ type: "status", ...status }) });
    },
    reconnect() {
      sockets.at(-1).onclose({ code: 1006 });
      assert.equal(timers.size, 1);
      const reconnect = [...timers.values()][0];
      timers.clear();
      reconnect();
      assert.equal(sockets.length, 2);
      sockets.at(-1).onopen();
    },
  };
}

for (const reconnect of [false, true]) {
  test(`payment snapshot restores the page after ${reconnect ? "reconnect" : "refresh"}`, async () => {
    const page = await connectPage();
    if (reconnect) {
      page.receive({ running: true, attempts: 2 });
      page.reconnect();
    }
    page.receive({
      running: false,
      success: true,
      attempts: 3,
      order_id: "saved-order",
      payment_url: "https://show.bilibili.com/pay",
      pay_qrcode_url: "https://pay.bilibili.com/qr",
      waiting_captcha: false,
    });

    assert.equal(page.element("statState").textContent, "成功");
    assert.equal(page.element("orderIdText").textContent, "订单 saved-order");
    assert.equal(page.element("paymentBox").classList.contains("hidden"), false);
    assert.equal(page.element("paymentUrl").href, "https://show.bilibili.com/pay");
    assert.equal(page.element("payQrUrl").classList.contains("hidden"), false);
    assert.equal(page.element("payQrUrl").href, "https://pay.bilibili.com/qr");
  });
}

test("reconnected captcha snapshot restores the pending challenge", async () => {
  const page = await connectPage();
  page.reconnect();
  page.receive({ running: true, waiting_captcha: true });
  await setImmediate();

  assert.equal(page.element("captchaModal").classList.contains("show"), true);
  assert.equal(page.element("capGt").value, "test-gt");
  assert.equal(page.element("capChallenge").value, "test-challenge");
});
