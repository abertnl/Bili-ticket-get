import { $ } from "./dom.js";

let renderedResults = "";

export function safePaymentUrl(value) {
  if (typeof value !== "string" || !value) return "";
  try {
    const url = new URL(value);
    const official = url.hostname === "bilibili.com" || url.hostname.endsWith(".bilibili.com");
    return url.protocol === "https:" && official && !url.username && !url.password && !url.port ? url.href : "";
  } catch (_) {
    return "";
  }
}

export function successfulTargetCount(status) {
  if (status.orders?.length) return status.orders.length;
  const completed = (status.target_results || []).filter((target) => target.status === "success").length;
  return completed || (status.success ? 1 : 0);
}

function targetTitle(target) {
  return target.project_name || (target.project_id ? `演出 ${target.project_id}` : "会员购订单");
}

function targetDetail(target) {
  return [
    target.screen_name || (target.screen_id ? `场次 ${target.screen_id}` : ""),
    target.sku_name || (target.sku_id ? `票档 ${target.sku_id}` : ""),
  ].filter(Boolean).join(" · ");
}

function paymentLink(value, label, className = "btn compact") {
  const url = safePaymentUrl(value);
  if (!url) return null;
  const link = document.createElement("a");
  link.className = className;
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = label;
  return link;
}

function applyLegacyPayment(status, hasOrders) {
  const payment = safePaymentUrl(status.payment_url);
  const qr = safePaymentUrl(status.pay_qrcode_url);
  $("paymentBox").classList.toggle("hidden", hasOrders || !(status.order_id || payment));
  $("orderIdText").textContent = status.order_id ? `订单 ${status.order_id}` : "";
  for (const [id, url] of [["paymentUrl", payment], ["payQrUrl", qr]]) {
    const link = $(id);
    link.classList.toggle("hidden", !url);
    if (url) link.href = url;
    else link.removeAttribute("href");
  }
}

export function renderOrderResults(status) {
  const orders = Array.isArray(status.orders) ? status.orders : [];
  const results = Array.isArray(status.target_results) ? status.target_results : [];
  applyLegacyPayment(status, orders.length > 0);
  const snapshot = JSON.stringify({ orders, results });
  if (snapshot === renderedResults) return;
  renderedResults = snapshot;
  $("ordersPanel").classList.toggle("hidden", !orders.length);
  $("ordersCount").textContent = `${orders.length} 笔订单`;
  const list = $("ordersList");
  list.replaceChildren();
  for (const order of orders) {
    const item = document.createElement("li");
    item.className = "order-row";
    const copy = document.createElement("div");
    copy.className = "target-copy";
    const title = document.createElement("strong");
    title.textContent = targetTitle(order);
    const detail = document.createElement("p");
    detail.textContent = targetDetail(order);
    const identity = document.createElement("span");
    identity.className = "target-meta";
    identity.textContent = order.order_id ? `订单 ${order.order_id}` : "订单已生成，请到 B 站确认";
    copy.append(title, detail, identity);
    const actions = document.createElement("div");
    actions.className = "order-actions";
    const payment = paymentLink(order.payment_url, "打开付款页");
    const qr = paymentLink(order.pay_qrcode_url, "二维码", "btn ghost compact");
    if (payment) actions.appendChild(payment);
    if (qr) actions.appendChild(qr);
    if (!payment && !qr) {
      const hint = document.createElement("span");
      hint.className = "field-hint";
      hint.textContent = "请前往 B 站订单页确认并支付。";
      actions.appendChild(hint);
    }
    item.append(copy, actions);
    list.appendChild(item);
  }

  $("targetResultsPanel").classList.toggle("hidden", !results.length);
  const resultList = $("targetResultsList");
  resultList.replaceChildren();
  for (const result of results) {
    const item = document.createElement("li");
    item.className = "target-result";
    const badge = document.createElement("span");
    badge.className = `result-label ${result.status === "success" ? "success" : "failed"}`;
    badge.textContent = result.status === "success" ? "已下单" : "已停止";
    const copy = document.createElement("div");
    copy.className = "target-copy";
    const title = document.createElement("strong");
    title.textContent = [targetTitle(result), targetDetail(result)].filter(Boolean).join(" · ");
    const detail = document.createElement("p");
    detail.textContent = result.message || (result.status === "success" ? "此目标已完成，不再重复下单。" : "此目标已停止尝试。");
    copy.append(title, detail);
    item.append(badge, copy);
    resultList.appendChild(item);
  }
}
