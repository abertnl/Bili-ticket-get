import assert from "node:assert/strict";
import test from "node:test";
import { createBrowserHarness, deferred } from "./helpers.mjs";

const pending = { pending: true, gt: "gt-test", challenge: "challenge-test" };

async function captchaHarness(api, postJSON = async () => ({ ok: true }), globals = {}) {
  const harness = createBrowserHarness({
    mocks: {
      "api.js": { api, postJSON, isAuthRedirecting: () => false },
      "log.js": { addLog() {} },
    },
    globals,
  });
  return { ...harness, captcha: await harness.loadModule("captcha.js") };
}

test("a ready challenge opens the modal with its current parameters", async () => {
  const h = await captchaHarness(async () => pending);
  await h.captcha.checkCaptcha(true);
  assert.equal(h.element("captchaModal").classList.contains("show"), true);
  assert.equal(h.element("capGt").value, pending.gt);
  assert.equal(h.element("capChallenge").value, pending.challenge);
});

test("timeout or cancellation status clears the modal without another request", async () => {
  let requests = 0;
  const h = await captchaHarness(async () => {
    requests += 1;
    return pending;
  });
  await h.captcha.checkCaptcha(true);
  h.element("capValidate").value = "old-validation";
  h.element("capSeccode").value = "old-seccode";
  await h.captcha.checkCaptcha(false);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
  assert.equal(h.element("capValidate").value, "");
  assert.equal(h.element("capSeccode").value, "");
  assert.equal(requests, 1);
});

test("a delayed captcha response cannot reopen a cancelled challenge", async () => {
  const request = deferred();
  const h = await captchaHarness(() => request.promise);
  const checking = h.captcha.checkCaptcha(true);
  const cancelling = h.captcha.checkCaptcha(false);
  request.resolve(pending);
  await Promise.all([checking, cancelling]);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
});

test("an expired challenge response closes a previously displayed modal", async () => {
  let current = pending;
  const h = await captchaHarness(async () => current);
  await h.captcha.checkCaptcha(true);
  current = { pending: false };
  await h.captcha.checkCaptcha(true);
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
});

test("a delayed status read cannot reopen a challenge after successful submission", async () => {
  const request = deferred();
  let requests = 0;
  const h = await captchaHarness(() => ++requests === 1 ? Promise.resolve(pending) : request.promise);
  await h.captcha.checkCaptcha(true);
  const checking = h.captcha.checkCaptcha(true);
  await h.element("capSubmit").dispatch("click");
  request.resolve(pending);
  await checking;
  assert.equal(h.element("captchaModal").classList.contains("show"), false);
});

test("a delayed submission response cannot close the next challenge", async () => {
  const submission = deferred();
  let current = pending;
  const h = await captchaHarness(async () => current, () => submission.promise);
  await h.captcha.checkCaptcha(true);
  const submitting = h.element("capSubmit").dispatch("click");
  await h.captcha.checkCaptcha(false);
  current = { ...pending, challenge: "next-challenge" };
  await h.captcha.checkCaptcha(true);
  submission.resolve({ ok: true });
  await submitting;
  assert.equal(h.element("captchaModal").classList.contains("show"), true);
  assert.equal(h.element("capChallenge").value, "next-challenge");
});

for (const result of ["failure", "network-error"]) {
  test(`a stale submission ${result} does not interrupt the next challenge`, async () => {
    const submission = deferred();
    const alerts = [];
    let current = pending;
    const h = await captchaHarness(async () => current, () => submission.promise, {
      alert: (message) => alerts.push(message),
    });
    await h.captcha.checkCaptcha(true);
    const submitting = h.element("capSubmit").dispatch("click");
    await h.captcha.checkCaptcha(false);
    current = { ...pending, challenge: "next-challenge" };
    await h.captcha.checkCaptcha(true);
    if (result === "failure") submission.resolve({ ok: false, message: "old challenge expired" });
    else submission.reject(new Error("old request failed"));
    await submitting;
    assert.deepEqual(alerts, []);
    assert.equal(h.element("captchaModal").classList.contains("show"), true);
    assert.equal(h.element("capChallenge").value, "next-challenge");
  });
}
