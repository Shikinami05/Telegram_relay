(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const app = window.Telegram?.WebApp;
  function syncTheme() {
    document.documentElement.dataset.theme = app?.colorScheme ||
      (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }
  syncTheme();
  app?.onEvent?.("themeChanged", syncTheme);
  app?.expand?.();
  const initData = app?.initData || "";
  const tabs = [...document.querySelectorAll("[data-tab]")];
  const list = byId("contacts");
  const search = byId("search");
  const refresh = byId("refresh");
  const empty = byId("empty");
  const dialog = byId("confirm");
  let tab = "conversations";
  let page = 1;
  let requestId = 0;
  let activeRequest;
  let searchTimer;
  let selected;
  let locked = !initData;
  let mutating = false;

  function element(tag, className, value) {
    const node = document.createElement(tag);
    node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function actionIcon(blocking) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.75");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    const path = document.createElementNS(svg.namespaceURI, "path");
    if (blocking) {
      const circle = document.createElementNS(svg.namespaceURI, "circle");
      circle.setAttribute("cx", "12");
      circle.setAttribute("cy", "12");
      circle.setAttribute("r", "10");
      svg.append(circle);
    }
    path.setAttribute("d", blocking ? "M4.929 4.929 19.07 19.071" : "M20 6 9 17l-5-5");
    svg.append(path);
    return svg;
  }

  function setNotice(message, error = false) {
    const notice = byId("notice");
    notice.textContent = message;
    notice.classList.toggle("error", error);
  }

  function enableControls(enabled) {
    for (const control of [...tabs, search, refresh]) control.disabled = !enabled;
  }

  function deny(message) {
    locked = true;
    enableControls(false);
    list.replaceChildren();
    list.setAttribute("aria-busy", "false");
    byId("pagination").hidden = true;
    byId("access").classList.remove("verified");
    byId("access").textContent = "未授權";
    empty.textContent = message;
    empty.hidden = false;
    setNotice("");
  }

  async function api(path, method, controller) {
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch("/tg/admin/api/" + path, {
        method,
        headers: { Authorization: "tma " + initData },
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: controller.signal,
      });
      if (response.status === 401) {
        deny("登入已失效，請關閉後從 Telegram 重新開啟。");
        return null;
      }
      if (response.status === 403) {
        deny("這個 Telegram 帳號沒有管理員權限。");
        return null;
      }
      if (method !== "GET" && (response.status === 409 || response.status === 404)) {
        setNotice(response.status === 409 ? "無法封鎖管理員帳號。" : "找不到該聯絡人。", true);
        return null;
      }
      if (!response.ok) throw new Error("Request failed");
      return await response.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function renderContact(contact) {
    const name = contact.name || (contact.username ? "@" + contact.username : "未命名聯絡人");
    const row = element("li", "contact");
    const identity = element("div", "identity");
    const avatar = element("span", "avatar", Array.from(name)[0]);
    avatar.setAttribute("aria-hidden", "true");
    const who = element("div", "who");
    const metadata = [contact.username ? "@" + contact.username : "", "ID " + contact.id].filter(Boolean);
    who.append(element("span", "name", name), element("span", "meta", metadata.join(" · ")));
    identity.append(avatar, who);
    const status = contact.blocked ? "已封鎖" : (contact.unread ? "未讀 " + contact.unread : "正常");
    const tone = contact.blocked ? " blocked" : (contact.unread ? " unread" : "");
    const action = element("button", "row-action" + (contact.blocked ? "" : " danger"));
    const label = contact.blocked ? "解除封鎖" : "封鎖";
    action.type = "button";
    action.setAttribute("aria-label", label + " " + name);
    action.append(actionIcon(!contact.blocked), document.createTextNode(label));
    action.addEventListener("click", () => {
      if (locked || mutating) return;
      selected = contact;
      byId("confirm-title").textContent = contact.blocked ? "解除封鎖？" : "封鎖聯絡人？";
      byId("target").textContent = name + " · ID " + contact.id;
      byId("confirm-description").textContent = contact.blocked
        ? "之後的留言可正常接收，之前攔截的留言不會補送。"
        : "停止接收這位聯絡人的新留言，既有聊天記錄會保留。";
      byId("confirm-action").textContent = contact.blocked ? "確認解除" : "確認封鎖";
      byId("confirm-action").classList.toggle("danger", !contact.blocked);
      dialog.returnValue = "cancel";
      dialog.showModal();
    });
    row.append(identity, element("span", "state" + tone, status), action);
    return row;
  }

  async function load() {
    if (locked) return;
    const current = ++requestId;
    activeRequest?.abort();
    const controller = new AbortController();
    activeRequest = controller;
    list.replaceChildren();
    list.setAttribute("aria-busy", "true");
    byId("pagination").hidden = true;
    empty.hidden = false;
    empty.textContent = "正在載入…";
    const parameters = new URLSearchParams({ tab, page: String(page), q: search.value.trim() });
    try {
      const data = await api("contacts?" + parameters, "GET", controller);
      if (!data || locked || current !== requestId) return;
      if (!data.contacts.length && page > 1) {
        page -= 1;
        return load();
      }
      enableControls(!mutating);
      byId("access").textContent = "管理員";
      byId("access").classList.add("verified");
      list.replaceChildren(...data.contacts.map(renderContact));
      empty.hidden = data.contacts.length > 0;
      empty.textContent = search.value.trim() ? "沒有符合搜尋的聯絡人。"
        : (tab === "blocked" ? "目前沒有封鎖任何人。" : "目前沒有會話。");
      byId("pagination").hidden = page === 1 && !data.has_next;
      byId("page").textContent = "第 " + page + " 頁";
      byId("previous").disabled = page === 1 || mutating;
      byId("next").disabled = !data.has_next || mutating;
    } catch (_) {
      if (current !== requestId || locked) return;
      refresh.disabled = false;
      empty.textContent = "無法載入列表，請重新整理。";
    } finally {
      if (current === requestId) list.setAttribute("aria-busy", "false");
    }
  }

  dialog.addEventListener("close", async () => {
    if (dialog.returnValue !== "confirm" || !selected || mutating || locked) return;
    const contact = selected;
    mutating = true;
    clearTimeout(searchTimer);
    enableControls(false);
    byId("previous").disabled = true;
    byId("next").disabled = true;
    for (const action of list.querySelectorAll("button")) action.disabled = true;
    setNotice(contact.blocked ? "正在解除封鎖…" : "正在封鎖…");
    try {
      const result = await api("blacklist/" + encodeURIComponent(contact.id),
        contact.blocked ? "DELETE" : "PUT", new AbortController());
      if (result) setNotice(result.blocked ? "已加入黑名單。" : "已解除封鎖。");
    } catch (_) {
      setNotice("無法確認操作結果，請以重新整理後的狀態為準。", true);
    } finally {
      mutating = false;
      if (!locked) {
        enableControls(true);
        await load();
      }
    }
  });

  for (const button of tabs) button.addEventListener("click", () => {
    clearTimeout(searchTimer);
    tab = button.dataset.tab;
    page = 1;
    search.value = "";
    setNotice("");
    for (const item of tabs) item.setAttribute("aria-pressed", String(item === button));
    load();
  });
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    ++requestId;
    activeRequest?.abort();
    list.replaceChildren();
    byId("pagination").hidden = true;
    empty.hidden = false;
    empty.textContent = "正在搜尋…";
    page = 1;
    searchTimer = setTimeout(load, 220);
  });
  refresh.addEventListener("click", () => {
    clearTimeout(searchTimer);
    setNotice("");
    load();
  });
  byId("previous").addEventListener("click", () => { if (page > 1) { page -= 1; load(); } });
  byId("next").addEventListener("click", () => { page += 1; load(); });

  app?.ready();
  if (locked) deny("請從 Telegram 私聊的「管理後台」按鈕開啟。");
  else load();
})();
