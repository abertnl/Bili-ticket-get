import { postJSON } from "./api.js";
import { checkCaptcha } from "./captcha.js";
import { collectConfig } from "./config.js";
import { $ } from "./dom.js";
import { renderOrderResults, successfulTargetCount } from "./orders.js";

export function applyStatus(s) {
  $("statAttempts").textContent = s.attempts ?? 0;
  $("statMonitorChecks").textContent = s.monitor_checks ?? 0;
  $("statCode").textContent = s.last_code ?? "-";
  const successCount = successfulTargetCount(s);
  $("statState").textContent = s.running
    ? (successCount ? `已成功 ${successCount} 个 · 继续监控` : "抢票中")
    : (successCount ? (s.orders?.length ? `已结束 · 成功 ${successCount} 个` : "成功") : (s.finished_reason || "空闲"));
  $("statLastAttemptMs").textContent = `${s.last_attempt_ms ?? 0}ms`;
  $("statAvgAttemptMs").textContent = `${s.avg_attempt_ms ?? 0}ms`;
  $("statNetworkErrors").textContent = s.network_errors ?? 0;
  $("statRateLimit").textContent = s.rate_limit_count ?? 0;
  $("statCongestion").textContent = s.congestion_count ?? 0;
  $("statSoldOut").textContent = s.sold_out_count ?? 0;
  $("statDynamicInterval").textContent = `${s.dynamic_interval_ms ?? 0}ms`;
  $("statEffectiveOrders").textContent = s.effective_order_attempts ?? 0;
  $("statTargetSku").textContent = s.target_sku_desc
    ? `${s.target_sku_desc}(${s.target_sku_id || "-"})`
    : "-";
  $("statTargetProject").textContent = s.target_project_id
    ? `${s.target_project_id} / ${s.target_screen_id || "-"}`
    : "-";
  $("statMonitorTargets").textContent = s.monitor_target_count ?? 0;
  $("statPhase").textContent = s.phase || "idle";
  $("statTimeOffset").textContent = `${s.time_offset_ms ?? 0}ms`;
  $("statPrewarm").textContent = s.prewarm_ok ? "成功" : "-";
  $("statTransport").textContent = s.transport || "-";
  $("statTelemetryPath").textContent = s.telemetry_path || "-";
  $("statTelemetryPath").title = s.telemetry_path || "";
  $("retryInfo").textContent = s.running && s.retry_reason
    ? `下次重试：${s.retry_reason} · 等待 ${s.retry_delay_ms ?? 0}ms`
    : "";
  const detail = [!s.running && s.finished_reason, s.last_message, s.last_stock_status].filter(Boolean).join(" · ");
  $("lastMsg").textContent = detail;
  $("statState").classList.toggle("success", successCount > 0);
  $("lastMsg").classList.toggle("success", successCount > 0);
  renderOrderResults(s);
  checkCaptcha(!!s.waiting_captcha);
}

$("startBtn").addEventListener("click", async () => {
  try {
    const saved = await postJSON("/api/config", collectConfig());
    if (saved.ok === false) throw new Error(saved.message || "保存配置失败");
    const r = await postJSON("/api/grab/start", {});
    if (!r.ok) alert(r.message || "启动失败");
  } catch (e) {
    alert(e.message || "启动失败");
  }
});

$("stopBtn").addEventListener("click", async () => {
  try {
    await postJSON("/api/grab/stop", {});
  } catch (e) {
    alert(e.message || "停止失败");
  }
});
