import { api } from "./api.js";
import { $ } from "./dom.js";
import { parseProjectId, skuOptionText } from "./project.js";

let targets = [];
let loadedProject = null;
let projectRequestVersion = 0;
let continuePreferenceChanged = false;

const targetKey = (target) => `${target.project_id}:${target.screen_id}:${target.sku_id}`;

export function currentMonitorTargets() {
  return targets.map((target) => ({ ...target }));
}

export function restoreMonitorTargets(savedTargets = [], continueAfterSuccess = false) {
  const unique = new Map();
  for (const target of savedTargets) {
    const restored = {
      project_id: Number(target.project_id),
      screen_id: Number(target.screen_id),
      sku_id: Number(target.sku_id),
      project_name: target.project_name || "",
      screen_name: target.screen_name || "",
      sku_name: target.sku_name || "",
    };
    unique.set(targetKey(restored), restored);
  }
  targets = [...unique.values()];
  $("returnMonitorContinueAfterSuccess").checked = !!continueAfterSuccess;
  continuePreferenceChanged = false;
  renderTargets();
}

function renderTargets() {
  const list = $("extraTargetList");
  list.replaceChildren();
  $("extraTargetCount").textContent = `${targets.length} 个额外目标`;
  if (!targets.length) {
    const empty = document.createElement("li");
    empty.className = "target-empty";
    empty.textContent = "尚未添加。可添加其他演出、场次或票档，与首发目标一起监控。";
    list.appendChild(empty);
    return;
  }
  for (const target of targets) {
    const item = document.createElement("li");
    item.className = "target-row";
    const text = document.createElement("div");
    text.className = "target-copy";
    const title = document.createElement("strong");
    title.textContent = target.project_name || `演出 ${target.project_id}`;
    const detail = document.createElement("p");
    detail.textContent = `${target.screen_name || `场次 ${target.screen_id}`} · ${target.sku_name || `票档 ${target.sku_id}`}`;
    const identity = document.createElement("span");
    identity.className = "target-meta";
    identity.textContent = `演出 ${target.project_id} / 场次 ${target.screen_id} / 票档 ${target.sku_id}`;
    text.append(title, detail, identity);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn ghost compact";
    remove.textContent = "移除";
    remove.setAttribute("aria-label", `移除 ${title.textContent} ${detail.textContent}`);
    remove.addEventListener("click", () => {
      targets = targets.filter((candidate) => targetKey(candidate) !== targetKey(target));
      renderTargets();
      $("extraTargetHint").textContent = "已移除，保存配置后生效。";
    });
    item.append(text, remove);
    list.appendChild(item);
  }
}

function resetSelect(id, placeholder) {
  const select = $(id);
  select.replaceChildren();
  const option = document.createElement("option");
  option.value = "";
  option.textContent = placeholder;
  select.appendChild(option);
  select.value = "";
  select.disabled = true;
}

function clearDraft() {
  loadedProject = null;
  resetSelect("extraScreenSelect", "请先加载演出");
  resetSelect("extraSkuSelect", "请先选择场次");
  $("addExtraTargetBtn").disabled = true;
}

export async function loadMonitorProject(projectId) {
  const requestVersion = ++projectRequestVersion;
  clearDraft();
  $("extraProjectInfo").textContent = "正在加载演出…";
  try {
    const project = await api(`/api/project?project_id=${projectId}`);
    if (requestVersion !== projectRequestVersion) return;
    if (project.ok === false) throw new Error(project.message || "加载演出失败");
    if (Number(project.project_id) !== projectId || !Array.isArray(project.screens)) {
      throw new Error("演出信息不完整，请重新加载");
    }
    loadedProject = project;
    $("extraProjectInfo").textContent = project.name || `演出 ${project.project_id}`;
    resetSelect("extraScreenSelect", project.screens.length ? "选择场次" : "暂无可选场次");
    for (const screen of project.screens) {
      const option = document.createElement("option");
      option.value = String(screen.screen_id);
      option.textContent = screen.name || `场次 ${screen.screen_id}`;
      $("extraScreenSelect").appendChild(option);
    }
    $("extraScreenSelect").disabled = !project.screens.length;
  } catch (error) {
    if (requestVersion !== projectRequestVersion) return;
    $("extraProjectInfo").textContent = `加载失败：${error.message}。已添加目标保持不变。`;
  }
}

function selectedScreen() {
  return loadedProject?.screens.find((screen) => String(screen.screen_id) === $("extraScreenSelect").value);
}

function selectedSku() {
  return selectedScreen()?.skus?.find((sku) => String(sku.sku_id) === $("extraSkuSelect").value);
}

$("loadExtraProjectBtn").addEventListener("click", async () => {
  const projectId = parseProjectId($("extraProjectInput").value);
  if (!projectId) {
    ++projectRequestVersion;
    clearDraft();
    $("extraProjectInfo").textContent = "请输入有效的演出链接或 ID。";
    return;
  }
  await loadMonitorProject(projectId);
});

$("extraProjectInput").addEventListener("input", () => {
  ++projectRequestVersion;
  clearDraft();
  $("extraProjectInfo").textContent = "输入已改变，请加载演出后选择场次。";
});

$("extraScreenSelect").addEventListener("change", () => {
  const screen = selectedScreen();
  resetSelect("extraSkuSelect", screen ? "选择票档" : "请先选择场次");
  $("addExtraTargetBtn").disabled = true;
  if (!screen) return;
  for (const sku of screen.skus || []) {
    const option = document.createElement("option");
    option.value = String(sku.sku_id);
    option.textContent = skuOptionText(sku);
    $("extraSkuSelect").appendChild(option);
  }
  $("extraSkuSelect").disabled = !screen.skus?.length;
});

$("extraSkuSelect").addEventListener("change", () => {
  $("addExtraTargetBtn").disabled = !selectedSku();
});

$("addExtraTargetBtn").addEventListener("click", () => {
  const screen = selectedScreen();
  const sku = selectedSku();
  if (!loadedProject || !screen || !sku) return;
  const target = {
    project_id: Number(loadedProject.project_id),
    screen_id: Number(screen.screen_id),
    sku_id: Number(sku.sku_id),
    project_name: loadedProject.name || "",
    screen_name: screen.name || "",
    sku_name: sku.desc || "",
  };
  if (targets.some((candidate) => targetKey(candidate) === targetKey(target))) {
    $("extraTargetHint").textContent = "此目标已在列表中，无需重复添加。";
    return;
  }
  if (!targets.length && !continuePreferenceChanged) $("returnMonitorContinueAfterSuccess").checked = true;
  targets.push(target);
  $("returnMonitorEnabled").checked = true;
  renderTargets();
  $("extraTargetHint").textContent = "已添加并启用回流监控；请设置监控截止时间后保存。";
});

$("returnMonitorContinueAfterSuccess").addEventListener("change", () => {
  continuePreferenceChanged = true;
});
