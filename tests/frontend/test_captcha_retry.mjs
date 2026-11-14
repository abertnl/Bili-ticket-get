import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";

import { createBrowserHarness, deferred } from "./helpers.mjs";

const challenge = { pending: true, gt: "retry-gt", challenge: "retry-challenge" };

async function retryHarness(respond, auth = { redirecting: false }) {
  const timers = new Map();
  const scheduled = [];
  const requests = [];
  let timerId = 0;
  const h = createBrowserHarness({
    mocks: {
      "api.js": {
        api: async (url) => {
          assert.equal(url, "/api/captcha");
          requests.push(url);
          return respond(requests.length);
        },
        postJSON: async () => ({ ok: true }),
        isAuthRedirecting: () => auth.redirecting,
      },
      "log.js": { addLog() {} },
      "config.js": { collectConfig: () => ({}) },
    },
    globals: {
      setTimeout(callback, delay) {
        scheduled.push(delay);
        timers.set(++timerId, { callback, delay });
        return timerId;
      },
      clearTimeout(id) { timers.delete(id); },
      alert: (message) => assert.fail(message),
    },
  });
  const { applyStatus } = await h.loadModule("monitor.js");
  return {
    ...h,
    timers,
    scheduled,
    requests,
    async status(waiting) {
      applyStatus({ running: true, waiting_captcha: waiting });
      await setImmediate();
    },
    async retry(delay) {
      assert.equal(timers.size, 1, "exactly one bounded retry must be scheduled");
      const [id, timer] = [...timers.entries()][0];
      assert.equal(timer.delay, delay);
      timers.delete(id);
      timer.callback();
      await setImmediate();
    },
  };
}

test("a failed ready lookup retries and opens the modal without another status event", async () => {
  const h = await retryHarness((attempt) => {
    if (attempt === 1) throw new Error("temporary network failure");
    return challenge;
  });
  await h.status(true);
  assert.equal(h.requests.length, 1);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
  await h.retry(500);
  assert.equal(h.requests.length, 2);
  assert.equal(h.element("captchaModal").classList.contains("show"), true);
  assert.equal(h.element("capChallenge").value, challenge.challenge);
  assert.equal(h.timers.size, 0);
});

for (const status of [408, 429, 500, 503]) {
  test(`HTTP ${status} returned by the API wrapper is retried`, async () => {
    const h = await retryHarness((attempt) => attempt === 1
      ? { ok: false, status, message: "temporary server failure" }
      : challenge);
    await h.status(true);
    await h.retry(500);
    assert.equal(h.requests.length, 2);
    assert.equal(h.element("captchaModal").classList.contains("show"), true);
    assert.equal(h.timers.size, 0);
  });
}

test("persistent failure stops after three retries with bounded backoff", async () => {
  const h = await retryHarness(() => { throw new Error("offline"); });
  await h.status(true);
  for (const delay of [500, 1000, 2000]) await h.retry(delay);
  assert.equal(h.requests.length, 4);
  assert.deepEqual(h.scheduled, [500, 1000, 2000]);
  assert.equal(h.timers.size, 0);
});

test("an explicit no-pending result ends the retry chain", async () => {
  const h = await retryHarness((attempt) => {
    if (attempt === 1) throw new Error("temporary network failure");
    return { pending: false };
  });
  await h.status(true);
  await h.retry(500);
  assert.equal(h.requests.length, 2);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
  assert.equal(h.timers.size, 0);
});

test("cancelling the challenge removes a scheduled retry", async () => {
  const h = await retryHarness(() => { throw new Error("offline"); });
  await h.status(true);
  assert.equal(h.timers.size, 1);
  await h.status(false);
  assert.equal(h.timers.size, 0);
  assert.equal(h.requests.length, 1);
});

for (const result of ["success", "failure"]) {
  test(`a cancelled in-flight retry ignores its late ${result}`, async () => {
    const pending = deferred();
    const h = await retryHarness((attempt) => {
      if (attempt === 1) throw new Error("temporary network failure");
      return pending.promise;
    });
    await h.status(true);
    await h.retry(500);
    assert.equal(h.requests.length, 2);
    await h.status(false);
    if (result === "success") pending.resolve(challenge);
    else pending.reject(new Error("late network error"));
    await setImmediate();
    assert.equal(h.timers.size, 0);
    assert.equal(h.requests.length, 2);
    assert.equal(h.element("captchaModal").classList.contains("show"), false);
  });
}

test("a new waiting state replaces the previous retry timer and budget", async () => {
  const h = await retryHarness((attempt) => {
    if (attempt <= 2) throw new Error("temporary network failure");
    return challenge;
  });
  await h.status(true);
  const oldTimer = [...h.timers.keys()][0];
  await h.status(true);
  assert.equal(h.timers.has(oldTimer), false);
  await h.retry(500);
  assert.equal(h.requests.length, 3);
  assert.deepEqual(h.scheduled, [500, 500]);
  assert.equal(h.element("captchaModal").classList.contains("show"), true);
  assert.equal(h.timers.size, 0);
});

test("successful submission removes a queued lookup retry", async () => {
  const h = await retryHarness((attempt) => {
    if (attempt === 1) return challenge;
    throw new Error("temporary network failure");
  });
  await h.status(true);
  await h.status(true);
  assert.equal(h.timers.size, 1);
  h.element("capValidate").value = "solved";
  h.element("capSeccode").value = "solved|jordan";
  await h.element("capSubmit").dispatch("click");
  assert.equal(h.timers.size, 0);
  assert.equal(h.requests.length, 2);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
});

for (const status of [400, 401, 403]) {
  test(`HTTP ${status} is not retried`, async () => {
    const h = await retryHarness(() => ({ ok: false, status, message: "permanent failure" }));
    await h.status(true);
    assert.equal(h.requests.length, 1);
    assert.equal(h.timers.size, 0);
  });
}

test("an authentication redirect prevents retrying a rejected lookup", async () => {
  const auth = { redirecting: false };
  const h = await retryHarness(() => {
    auth.redirecting = true;
    throw new Error("未授权：请提供管理 token");
  }, auth);
  await h.status(true);
  assert.equal(h.requests.length, 1);
  assert.equal(h.timers.size, 0);
});

test("a scheduled retry stops when another request begins an authentication redirect", async () => {
  const auth = { redirecting: false };
  const h = await retryHarness(() => { throw new Error("offline"); }, auth);
  await h.status(true);
  auth.redirecting = true;
  await h.retry(500);
  assert.equal(h.requests.length, 1);
  assert.equal(h.timers.size, 0);
});
