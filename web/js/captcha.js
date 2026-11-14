import { api, isAuthRedirecting, postJSON } from "./api.js";
import { $ } from "./dom.js";
import { addLog } from "./log.js";

let captchaRequestVersion = 0;
let captchaRetryTimer = null;
const CAPTCHA_RETRY_DELAYS_MS = [500, 1000, 2000];

function cancelCaptchaRetry() {
  if (captchaRetryTimer !== null) clearTimeout(captchaRetryTimer);
  captchaRetryTimer = null;
}

function clearCaptcha() {
  $("captchaModal").classList.remove("show");
  for (const id of ["capGt", "capChallenge", "capValidate", "capSeccode"]) $(id).value = "";
}

export async function checkCaptcha(waiting = true) {
  const requestVersion = ++captchaRequestVersion;
  cancelCaptchaRetry();
  if (!waiting) {
    clearCaptcha();
    return;
  }
  await fetchCaptcha(requestVersion, 0);
}

async function fetchCaptcha(requestVersion, retryIndex) {
  if (requestVersion !== captchaRequestVersion || isAuthRedirecting()) return;
  let retryable = true;
  try {
    const r = await api("/api/captcha");
    if (requestVersion !== captchaRequestVersion || isAuthRedirecting()) return;
    if (r.ok === false) {
      const status = Number(r.status);
      retryable = status === 408 || status === 429 || (status >= 500 && status < 600);
      throw new Error(r.message || "检查验证码状态失败");
    }
    if (typeof r.pending !== "boolean") throw new Error("验证码状态响应无效");
    if (r.pending) {
      $("capGt").value = r.gt;
      $("capChallenge").value = r.challenge;
      $("captchaModal").classList.add("show");
    } else {
      clearCaptcha();
    }
  } catch (e) {
    if (requestVersion !== captchaRequestVersion || isAuthRedirecting()) return;
    const delay = CAPTCHA_RETRY_DELAYS_MS[retryIndex];
    const willRetry = retryable && delay !== undefined;
    if (willRetry) {
      captchaRetryTimer = setTimeout(() => {
        if (requestVersion !== captchaRequestVersion) return;
        captchaRetryTimer = null;
        return fetchCaptcha(requestVersion, retryIndex + 1);
      }, delay);
    }
    const hint = willRetry ? `，${delay}ms 后重试` : retryable ? "，已达重试上限，请刷新页面重试" : "";
    addLog({
      level: "warn",
      message: (e.message || "检查验证码状态失败") + hint,
      time: new Date().toLocaleTimeString(),
    });
  }
}

$("capSubmit").addEventListener("click", async () => {
  const submitVersion = captchaRequestVersion;
  try {
    const r = await postJSON("/api/captcha", {
      validate: $("capValidate").value.trim(),
      seccode: $("capSeccode").value.trim(),
    });
    if (submitVersion !== captchaRequestVersion) return;
    if (r.ok) {
      await checkCaptcha(false);
    } else {
      alert(r.message || "提交失败");
    }
  } catch (e) {
    if (submitVersion !== captchaRequestVersion) return;
    alert(e.message || "提交失败");
  }
});
