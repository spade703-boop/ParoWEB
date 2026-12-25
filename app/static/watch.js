/* 烤森浇水看板：SSE 实时流，断线降级为 3 秒轮询。 */

const params = new URLSearchParams(location.search);
const QQ = params.get("qq") || "";
const TOKEN = params.get("t") || "";

const feedEl = document.getElementById("feed");
const connEl = document.getElementById("conn");
const statusEl = document.getElementById("status");
const rolesEl = document.getElementById("roles");

let lastId = 0;
let source = null;
let pollTimer = null;
let summaryTimer = null;
let closedShown = false;

function setConn(state, text) {
  connEl.className = "conn " + state;
  connEl.textContent = text;
}

/* 监听没开（旧链接，或后来被关掉了）：链接本身还有效，让页面直接重开。 */
function showClosed() {
  if (closedShown) return;
  closedShown = true;
  if (source) {
    source.close();
    source = null;
  }
  stopPolling();
  statusEl.textContent = "浇水监听未开启";
  setConn("down", "未连接");
  feedEl.replaceChildren();

  const box = document.createElement("div");
  box.className = "empty";
  const text = document.createElement("div");
  text.textContent =
    "这条链接还有效，只是浇水监听现在没开着（可能被关掉了，或这是更早之前的链接）。"
    + "点下面按钮就能重新开启并接上看板。";
  box.appendChild(text);

  const button = document.createElement("button");
  button.type = "button";
  button.className = "reopen";
  button.textContent = "重新开启监听";
  button.addEventListener("click", reopenWatch);
  box.appendChild(button);
  feedEl.appendChild(box);
}

async function reopenWatch() {
  try {
    const response = await fetch(
      `/api/v1/mysekai/watch/open?qq=${encodeURIComponent(QQ)}&t=${encodeURIComponent(TOKEN)}`
    );
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      statusEl.textContent =
        payload?.error?.message || "重新开启失败，请到群里发送「浇水看板」";
      return;
    }
    location.reload();
  } catch {
    statusEl.textContent = "网络异常，请稍后再试";
  }
}

function pad(value) {
  return String(value).padStart(2, "0");
}

function formatWhen(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function roleLabel(gameUserId) {
  for (const role of rolesEl.querySelectorAll("[data-role-id]")) {
    if (role.dataset.roleId === gameUserId) {
      return role.dataset.roleName || role.dataset.roleLabel;
    }
  }
  return "";
}

function renderEvent(event) {
  const card = document.createElement("div");
  card.className = "card" + (event.kind === "rare" ? " rare" : "");

  const when = document.createElement("div");
  when.className = "when";
  const label = roleLabel(event.game_user_id);
  when.textContent = [formatWhen(event.created_at), label].filter(Boolean).join(" · ");
  card.appendChild(when);

  const headline = document.createElement("div");
  headline.className = "headline";
  if (event.kind === "rare") {
    headline.textContent = `本轮生日浇水稀有掉落（已浇 ${event.rounds} 轮）`;
  } else {
    headline.textContent = `本轮生日浇水无稀有掉落（已浇 ${event.rounds} 轮）`;
  }
  card.appendChild(headline);

  if (event.kind === "rare" && Array.isArray(event.targets) && event.targets.length) {
    const list = document.createElement("ul");
    list.className = "targets";
    for (const target of event.targets) {
      const item = document.createElement("li");
      const name = target.name || "材料";
      const quantity = target.quantity ?? 0;
      const site = target.site_id ? `（地图 ${target.site_id}）` : "";
      item.textContent = `${name} ×${quantity}${site}`;
      list.appendChild(item);
    }
    card.appendChild(list);
  }

  if (event.kind === "rare" && event.image_url) {
    const image = document.createElement("img");
    image.className = "map";
    image.loading = "lazy";
    image.alt = "稀有掉落地图";
    image.src = `${event.image_url}?t=${encodeURIComponent(TOKEN)}`;
    card.appendChild(image);
  }

  // 最新的放最上面：来一条就能直接看到，不用往下滚。
  feedEl.prepend(card);
}

function renderRoles(roles) {
  rolesEl.replaceChildren();
  for (const role of roles || []) {
    const chip = document.createElement("span");
    chip.className = "role";
    chip.dataset.roleId = role.game_user_id;
    chip.dataset.roleLabel = role.label;
    chip.dataset.roleName = role.nickname || role.label;
    const name = role.nickname || role.label;
    const rare = Number(role.matched_rounds || 0);
    chip.innerHTML = `<b>${escapeHtml(name)}</b> ${Number(role.rounds || 0)} 轮${
      rare ? ` · ${rare} 稀有` : ""
    }`;
    rolesEl.appendChild(chip);
  }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (ch) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch])
  );
}

async function loadInitial() {
  // history=0：打开看板时不回放以前的记录，只从当前最新一条之后开始接收。
  const response = await fetch(
    `/api/v1/mysekai/watch/feed?qq=${encodeURIComponent(QQ)}&t=${encodeURIComponent(TOKEN)}&after=0&history=0`
  );
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (payload?.error?.code === "watch_closed") {
      showClosed();
    } else {
      statusEl.textContent = payload?.error?.message || "链接无效，请重新获取";
      setConn("down", "未连接");
    }
    return false;
  }
  statusEl.textContent = payload.enabled
    ? "浇水监听开启中"
    : "浇水监听当前已关闭（开启后才会记录轮次）";
  renderRoles(payload.roles);
  lastId = Number(payload.latest_id || 0);
  const empty = document.createElement("div");
  empty.className = "empty";
  empty.textContent =
    "看板已连接，这里只显示打开之后的新浇水记录。进游戏浇一次水，新记录会实时出现；"
    + "如果浇过水仍没有，检查抓包 App 是否被系统冻结（保持小窗前台、关闭电池优化）";
  feedEl.appendChild(empty);
  return true;
}

async function refreshSummary() {
  try {
    const response = await fetch(
      `/api/v1/mysekai/watch/feed?qq=${encodeURIComponent(QQ)}&t=${encodeURIComponent(TOKEN)}&after=${lastId}&history=0`
    );
    if (!response.ok) return;
    const payload = await response.json();
    renderRoles(payload.roles);
    statusEl.textContent = payload.enabled
      ? "浇水监听开启中"
      : "浇水监听当前已关闭（开启后才会记录轮次）";
  } catch {
    /* 概览刷新失败不影响列表 */
  }
}

function scheduleSummaryRefresh() {
  if (summaryTimer) clearTimeout(summaryTimer);
  summaryTimer = setTimeout(refreshSummary, 800);
}

function clearEmptyHint() {
  const hint = feedEl.querySelector(".empty");
  if (hint) hint.remove();
}

function openStream() {
  if (source) source.close();
  source = new EventSource(
    `/api/v1/mysekai/watch/stream?qq=${encodeURIComponent(QQ)}&t=${encodeURIComponent(TOKEN)}&after=${lastId}`
  );
  source.onopen = () => {
    setConn("live", "实时连接中");
    stopPolling();
  };
  source.onmessage = (message) => {
    let event;
    try {
      event = JSON.parse(message.data);
    } catch {
      return;
    }
    if (!event || !event.id || event.id <= lastId) return;
    lastId = event.id;
    clearEmptyHint();
    renderEvent(event);
    scheduleSummaryRefresh();
  };
  source.onerror = () => {
    setConn("down", "实时连接断开，改为每 3 秒刷新");
    startPolling();
  };
}

function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    try {
      const response = await fetch(
        `/api/v1/mysekai/watch/feed?qq=${encodeURIComponent(QQ)}&t=${encodeURIComponent(TOKEN)}&after=${lastId}`
      );
      if (response.status === 410) {
        showClosed();
        return;
      }
      if (!response.ok) return;
      const payload = await response.json();
      for (const event of payload.events || []) {
        lastId = Math.max(lastId, event.id);
        clearEmptyHint();
        renderEvent(event);
        scheduleSummaryRefresh();
      }
      setConn("live", "轮询中（每 3 秒）");
    } catch {
      setConn("down", "网络异常，稍后重试");
    }
  }, 3000);
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

async function main() {
  if (!QQ || !TOKEN) {
    statusEl.textContent = "链接缺少参数，请在群里发送「浇水看板」获取专属链接。";
    setConn("down", "未连接");
    return;
  }
  const ok = await loadInitial();
  if (!ok) return;
  openStream();
}

main();
