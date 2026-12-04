import { $, api, action, notify } from "./client.js";

const BASE = "/api/feature/case-conflict";

// 客服当前选中的两份依据：用稳定 result_key 绑定，换页/排名变化都不影响。
const picked = new Map(); // result_key -> 候选对象（含来源编号、主题、版本）
let currentQuery = "";
let currentSources = [];
let page = 1;
let pageSize = 5;
let total = 0;

function selectedSources() {
  return [...document.querySelectorAll('input[name="source"]:checked')].map((el) => el.value);
}

function renderCandidates(items) {
  const box = $("#candidates");
  box.replaceChildren();
  if (!items.length) {
    box.append(document.createTextNode("没有符合条件的已确认依据。"));
    return;
  }
  for (const item of items) {
    const article = document.createElement("article");
    article.dataset.resultKey = item.result_key;

    const head = document.createElement("p");
    const strong = document.createElement("strong");
    strong.textContent = `${item.来源类型} · ${item.来源编号}`;
    const rank = document.createElement("small");
    rank.textContent = `排名 ${item.排名} · 相似度 ${Math.round(Number(item.相似度分值) * 100)}%`;
    head.append(strong, document.createTextNode(" "), rank);

    const topic = document.createElement("p");
    topic.textContent = `主题：${item.主题 || "（无主题）"} · 版本：${item.生效版本 || "—"}`;

    const text = document.createElement("p");
    text.className = "muted";
    text.textContent = `原文：${item.证据文本}`;

    const choose = document.createElement("button");
    choose.type = "button";
    choose.className = picked.has(item.result_key) ? "" : "secondary";
    choose.textContent = picked.has(item.result_key) ? "✓ 已选为依据" : "选择该依据";
    choose.onclick = () => togglePick(item, choose);

    article.append(head, topic, text, choose);
    box.append(article);
  }
}

function togglePick(item, button) {
  if (picked.has(item.result_key)) {
    picked.delete(item.result_key);
    button.textContent = "选择该依据";
    button.classList.add("secondary");
  } else {
    if (picked.size >= 2) {
      notify("最多选择两份依据，请先取消一份", true);
      return;
    }
    picked.set(item.result_key, item);
    button.textContent = "✓ 已选为依据";
    button.classList.remove("secondary");
  }
  $("#pick-count").textContent = String(picked.size);
  $("#submit-btn").disabled = picked.size !== 2;
}

async function search() {
  const result = await api(`${BASE}/search`, {
    inquiry_text: currentQuery,
    source_types: currentSources,
    page,
    size: pageSize,
  });
  total = result.total;
  renderCandidates(result.items);
  const pages = Math.max(1, Math.ceil(total / pageSize));
  $("#page-info").textContent = `第 ${page} / ${pages} 页，共 ${total} 条`;
  $("#prev-page").disabled = page <= 1;
  $("#next-page").disabled = page >= pages;
  $("#search-meta").textContent = `已按「${currentSources.join("、") || "全部来源"}」检索，仅含已确认证据。`;
  $("#result-section").hidden = false;
}

action($("#search-form"), "submit", async () => {
  currentQuery = $("#inquiry-text").value.trim();
  currentSources = selectedSources();
  if (!currentSources.length) throw new Error("至少勾选一种来源");
  page = 1;
  await search();
  notify("检索完成");
});

$("#prev-page").addEventListener("click", async () => {
  if (page <= 1) return;
  page -= 1;
  await search();
});
$("#next-page").addEventListener("click", async () => {
  if (page >= Math.ceil(total / pageSize)) return;
  page += 1;
  await search();
});

action($("#submit-form"), "submit", async () => {
  if (picked.size !== 2) throw new Error("请选择两份依据");
  const selectedKeys = [...picked.keys()];
  const topics = [...picked.values()].map((v) => v.主题);
  if (topics.some((t) => !t)) throw new Error("存在缺少主题的依据，不能发起冲突复核");
  if (topics[0] === topics[1]) {
    notify("两份依据主题相同，不构成主题冲突", true);
    return;
  }
  const result = await api(`${BASE}/submit`, {
    inquiry_text: currentQuery,
    selected_keys: selectedKeys,
    owner: "客服",
  });
  notify(result.message);
  await loadTickets();
});

async function loadTickets() {
  // 复核单走通用资源接口读取，按 id 倒序展示
  const response = await fetch(`/api/case_conflict?size=50`);
  if (!response.ok) throw new Error("复核单读取失败");
  const payload = await response.json();
  const box = $("#tickets");
  box.replaceChildren();
  if (!payload.items.length) {
    box.append(document.createTextNode("暂无复核单。"));
    return;
  }
  for (const ticket of [...payload.items].sort((a, b) => b.id - a.id)) {
    const article = document.createElement("article");
    const title = document.createElement("p");
    const strong = document.createElement("strong");
    strong.textContent = `${ticket.受理编号 || ticket.登记编号} · ${ticket.status}`;
    title.append(strong);

    const topics = document.createElement("p");
    topics.textContent = `待判断主题：${ticket.依据甲主题} ／ ${ticket.依据乙主题}`;

    const text = document.createElement("p");
    text.className = "muted";
    text.textContent = `咨询原文：${ticket.咨询原文}`;

    if (ticket.复核结论) {
      const conclusion = document.createElement("p");
      conclusion.textContent = `复核结论：${ticket.复核结论}`;
      article.append(title, topics, text, conclusion);
    } else {
      article.append(title, topics, text);
    }
    box.append(article);
  }
}

loadTickets().catch((e) => notify(e.message, true));
