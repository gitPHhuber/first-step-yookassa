"use strict";

const $ = id => document.getElementById(id);
const numbers = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
const days = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", timeZone: "Europe/Moscow",
});
const times = new Intl.DateTimeFormat("ru-RU", {
  hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
});
const modeLabel = {auto: "Сохраню карту", link: "По ссылкам", invoice: "Первый платёж по счёту"};
const partLabel = {
  scheduled: "По плану", pending: "Ждёт оплаты", succeeded: "Оплачено",
  canceled: "Оплата закрыта", declined: "Банк отклонил", stopped: "Отменено",
};
const mandateLabel = {
  pending: "Ждёт согласия", active: "Действует", revoked: "Отозвано", used: "Исполнено",
  paused: "Приостановлено: банк отклонил списание",
};
const resultLabel = {
  error: "Ошибка связи", ok: "Выполнено", pending: "В обработке", succeeded: "Подтверждено",
  canceled: "Отменено", empty: "Совпадений нет", found: "Платёж найден",
};
const miniApp = location.pathname === "/tg";
const webApp = miniApp ? window.Telegram?.WebApp : null;
const telegram = webApp && (webApp.initData || webApp.platform !== "unknown") ? webApp : null;
const embedded = location.pathname === "/embed" || miniApp;
const framed = self !== top;
const presentation = !miniApp && embedded && new URLSearchParams(location.search).get("presentation") === "1";
const consentYes = /^(да|согласен|согласна|подтверждаю|да\s*,\s*(согласен|согласна|плачу|подтверждаю))[.!]*$/iu;
const networkError = "Связь прервалась. Проверьте интернет и повторите.";
const paymentNote = "Оплата откроется в новой вкладке. После оплаты вернитесь сюда";
const sheet = $("plan");
const chat = $("chat");
const message = $("message");
const email = $("email");
const consent = $("consent");
const renderKeys = new WeakMap();
const messageRows = [];
let view = null;
let shops = [];
let merchant = null;
let busy = false;
let reading = false;
let revision = 0;
let mode = "link";
let confirmationKey = "";
let viewedMandates = "";
let firstChatWasExplicit = false;
let retryWithNewChat = false;
let telegramLinked = false;
let paymentCheckUrl = "";
let paymentCheckUntil = 0;

document.body.classList.toggle("is-embed", embedded);
document.body.classList.toggle("is-presentation", presentation);
document.body.classList.toggle("patient-chat", !presentation);
$("site-nav").hidden = embedded;
if (presentation) {
  $("light-theme").disabled = true;
  message.placeholder = "Напишите сообщение";
} else {
  chat.insertBefore($("quick"), $("boot-error"));
}

function node(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== "") element.textContent = text;
  return element;
}

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  svg.setAttribute("class", "ico");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "/static/icons.svg#" + name);
  svg.append(use);
  return svg;
}

function numberText(value) {
  return numbers.format(value ?? 0).replace(/[\u00A0\u202F]/g, " ");
}

function money(value) {
  return numberText(value) + " ₽";
}

function largeAmount(value, className = "num", tag = "span") {
  const element = node(tag, className, numberText(value) + "\u00a0");
  element.append(node("span", "cur", "₽"));
  return element;
}

function dateLabel(value) {
  if (!value) return "";
  const day = new Date(value);
  return Number.isNaN(day.getTime()) ? value : days.format(day);
}

function termLabel(part) {
  const date = dateLabel(part.due_at || part.due);
  if (!part.due_at) return date || part.when || "";
  const stamp = new Date(part.due_at);
  if (Number.isNaN(stamp.getTime())) return date;
  const time = times.format(stamp);
  return time === "00:00" ? date : date + " в " + time + " МСК";
}

function chip(label, action, {pressed, unavailable = false, command = true} = {}) {
  const button = node("button", "chip", label);
  button.type = "button";
  if (pressed !== undefined) button.setAttribute("aria-pressed", String(pressed));
  if (command) button.dataset.command = "";
  if (unavailable) button.dataset.unavailable = "";
  button.disabled = unavailable || (command && busy);
  button.addEventListener("click", action);
  return button;
}

function replaceWhenChanged(element, key, build) {
  const signature = JSON.stringify(key);
  if (renderKeys.get(element) === signature) return;
  renderKeys.set(element, signature);
  element.replaceChildren(...build());
}

function showText(id, text) {
  $(id).textContent = text;
  $(id).hidden = !text;
}

async function request(path, body) {
  const options = {headers: {Accept: "application/json"}, signal: AbortSignal.timeout(15000)};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(networkError);
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(typeof data?.detail === "string" ? data.detail
      : "Не удалось выполнить запрос. Повторите ещё раз.");
    error.status = response.status;
    error.fields = data?.fields;
    throw error;
  }
  return data;
}

function chatPath(id) {
  return "/api/chats/" + encodeURIComponent(id);
}

function storage(shop, id) {
  try {
    const key = "first-step-chat-" + shop;
    if (id) localStorage.setItem(key, id);
    else return localStorage.getItem(key);
  } catch {
    // The URL also carries the chat ID when browser storage is blocked.
  }
  return null;
}

function urlFor(id, shop) {
  const url = new URL(location.href);
  url.searchParams.delete("start");
  url.searchParams.set("chat", id);
  if (shop) url.searchParams.set("shop", shop);
  return url;
}

function notifyParent(type, data) {
  if (presentation && framed) parent.postMessage({type, chat: view?.id, ...data}, location.origin);
}

function setBusy(next) {
  busy = next;
  for (const element of document.querySelectorAll("[data-command]")) {
    element.disabled = busy || element.dataset.unavailable !== undefined;
  }
  $("send").disabled = busy || !message.value.trim() || Boolean(view?.closed && !view.patient_stopped);
  $("retry-chat").disabled = busy;
  $("open-plan").disabled = !view?.plan || busy;
  $("open-shops").disabled = busy;
  const status = $("shop-status");
  if (busy && view) {
    status.textContent = "Помощник печатает";
    const dots = node("span", "typing-dots");
    dots.setAttribute("aria-hidden", "true");
    dots.append(node("i"), node("i"), node("i"));
    status.append(dots);
  } else {
    status.textContent = !view ? "Открываем чат"
      : view.plan_status === "cancel_requested" ? "Возврат проверяет администратор"
      : view.confirmed_service ? "Дата подтверждена"
      : view.booking ? "Ваше время закреплено"
      : !presentation && isClinicChat() ? "бот клиники" : "Помощник по оплате";
  }
}

function clearErrors() {
  for (const id of ["message-error", "email-error", "plan-error", "mandate-note"]) showText(id, "");
  for (const field of [message, email]) field.removeAttribute("aria-invalid");
}

function showError(error) {
  if (error.fields?.email) {
    showText("email-error", error.fields.email);
    email.setAttribute("aria-invalid", "true");
    email.focus();
  } else if (error.fields?.message) {
    showText("message-error", error.fields.message);
    message.setAttribute("aria-invalid", "true");
    message.focus();
  } else {
    showText(sheet.open ? "plan-error" : "message-error", error.message);
  }
}

async function savedOrNew(shop) {
  const id = storage(shop);
  if (id) {
    try {
      const data = await request(chatPath(id));
      if (data.shop === shop) return data;
    } catch (error) {
      if (error.status !== 404) throw error;
    }
  }
  return request("/api/chats", {shop});
}

function setMerchant(shop) {
  merchant = shop;
  $("shop-name").textContent = shop.name;
  document.title = shop.name + ", Первый шаг";
  const selectShop = !embedded && !new URLSearchParams(location.search).has("shop") && shops.length > 1;
  $("open-shops").hidden = !selectShop;
  $("close-chat").hidden = selectShop || presentation || (embedded && !miniApp);
  $("shop-mark").hidden = selectShop || presentation || !$("close-chat").hidden;
}

function planTitle() {
  if (!presentation && isConsultation()) return "Оплата консультации";
  return isClinicChat() ? "План лечения" : "План оплаты";
}

function isClinicChat() {
  return merchant?.consultation_required || view?.issued_plan?.doctor;
}

function isConsultation() {
  return merchant?.consultation_required && !view?.issued_plan &&
    merchant.stages.some(stage => stage.id === view?.plan?.stage);
}

function install(data, shop, {newConversation = false, rememberHistory = false, explicitShop = null} = {}) {
  if (telegramLinked) {
    const url = new URL(location.href);
    url.searchParams.delete("chat");
    url.searchParams.delete("start");
    history.replaceState(null, "", url);
  } else if (rememberHistory && view && merchant) {
    history.replaceState(null, "", urlFor(view.id, merchant.id));
    history.pushState(null, "", urlFor(data.id, shop.id));
  } else {
    history.replaceState(null, "", urlFor(data.id, explicitShop));
  }
  if (newConversation || view?.id !== data.id) {
    confirmationKey = "";
    consent.checked = false;
    message.value = "";
    email.value = data.issued_plan?.demo ? "demo@example.test" : presentation ? "show@example.com" : "";
    viewedMandates = "";
    for (const row of messageRows.splice(0)) row.node.remove();
  }
  if (!telegramLinked && !data.issued_plan && shop.id !== "show-room") storage(shop.id, data.id);
  setMerchant(shop);
  apply(data, true);
}

async function boot({newChat = false} = {}) {
  const generation = ++revision;
  setBusy(true);
  showText("boot-error", "");
  $("retry-chat").hidden = true;
  const params = new URLSearchParams(location.search);
  const desired = params.get("shop") || (miniApp ? "quiet" : null);
  const start = params.get("start");
  const explicit = newChat || start ? null : params.get("chat");
  telegramLinked = false;
  firstChatWasExplicit = Boolean(explicit);
  retryWithNewChat = false;
  try {
    const catalog = await request("/api/shops" + (desired === "show-room" ? "?shop=show-room" : ""));
    if (revision !== generation) return;
    shops = catalog.shops;
    $("show-nav").hidden = !catalog.show;
    let data = null;
    if (miniApp && !start) {
      const session = await request("/api/tg/chat", {shop: desired, init_data: telegram?.initData || ""});
      telegramLinked = session.linked;
      data = session.chat || null;
    }
    if (explicit && !telegramLinked) {
      try {
        data = await request(chatPath(explicit));
      } catch (error) {
        if (error.status !== 404 || desired === "show-room") throw error;
      }
      if (data && desired && desired !== data.shop) {
        retryWithNewChat = true;
        throw new Error("Разговор не найден");
      }
    }
    const selected = data?.shop || desired || shops.find(shop => shop.id === "quiet")?.id || shops[0]?.id;
    const shop = shops.find(item => item.id === selected);
    if (!shop) throw new Error("Клиника не найдена");
    if (start) {
      data = await request("/api/chats", {shop: shop.id, start});
    } else if (!data) {
      const demo = params.get("demo") === "1" && !miniApp;
      const example = params.get("example") || "implant";
      data = await (demo || newChat ? request("/api/chats", {shop: shop.id, public_demo: demo, example}) : savedOrNew(shop.id));
    }
    if (revision !== generation) return;
    install(data, shop, {explicitShop: desired});
  } catch (error) {
    if (revision !== generation) return;
    showText("boot-error", error.message);
    $("retry-chat").hidden = false;
  } finally {
    if (revision === generation) {
      setBusy(false);
      if (!view && !$("boot-error").hidden) $("shop-status").textContent = "Чат недоступен";
    }
  }
}

function paymentCheckActive(seconds) {
  const url = paymentLink()?.url.href || "";
  const now = Date.now();
  if (url !== paymentCheckUrl) {
    paymentCheckUrl = url;
    paymentCheckUntil = now + 600_000;
  }
  if (Number.isFinite(seconds)) paymentCheckUntil = Math.min(paymentCheckUntil, now + seconds * 1000);
  return Boolean(url) && now < paymentCheckUntil;
}

async function refresh() {
  if (!view || busy || reading) return;
  const check = paymentCheckActive();
  if (document.hidden && !check) return;
  reading = true;
  const id = view.id;
  const active = revision;
  try {
    const data = await (check ? request(chatPath(id) + "/check", {}) : request(chatPath(id)));
    if (view?.id === id && data.id === id && active === revision && !busy) apply(data);
  } catch {
    // The latest confirmed chat remains visible while a background request fails.
  } finally {
    reading = false;
  }
}

async function run(payload) {
  if (!view || busy) return false;
  const id = view.id;
  const active = ++revision;
  setBusy(true);
  clearErrors();
  try {
    const next = await request(chatPath(id) + "/messages", payload);
    if (active !== revision || view.id !== id || next.id !== id) return false;
    if (payload.op === "confirm" && (next.payment_url || !next.offer_id) && sheet.open) sheet.close();
    apply(next, true);
    return true;
  } catch (error) {
    if (active === revision) showError(error);
    return false;
  } finally {
    if (active === revision) setBusy(false);
  }
}

function quote(stage, slot) {
  return run({op: "quote", stage: stage || view.plan?.stage || merchant.stages[0]?.id || null, slot: slot || null});
}

async function restart(shop = merchant, switchShop = false) {
  if (busy || !shop) return;
  if (shop.id === "show-room") {
    if (presentation && framed) notifyParent("buyer:restart");
    else location.assign("/show");
    return;
  }
  const active = ++revision;
  setBusy(true);
  clearErrors();
  try {
    const historyNeeded = !switchShop && (firstChatWasExplicit ||
      view.mandates?.some(item => ["pending", "active"].includes(item.status)));
    const next = await (switchShop ? savedOrNew(shop.id) : request("/api/chats", {shop: shop.id}));
    if (active !== revision) return;
    if (sheet.open) sheet.close();
    install(next, shop, {
      newConversation: !switchShop, rememberHistory: historyNeeded,
      explicitShop: new URLSearchParams(location.search).get("shop") ? shop.id : null,
    });
  } catch (error) {
    if (active === revision) showError(error);
  } finally {
    if (active === revision) setBusy(false);
  }
}

function apply(data, scroll = false) {
  const {payment_check_seconds, ...state} = data;
  const changed = view === null || view.id !== state.id || JSON.stringify(view) !== JSON.stringify(state);
  view = state;
  paymentCheckActive(payment_check_seconds);
  if (changed) {
    renderHistory();
    renderQuick();
    renderSheet();
    renderPaymentProgress();
    if (!view.plan && sheet.open && $("shop-options").hidden) sheet.close();
    $("composer").hidden = Boolean(view.closed && !view.patient_stopped);
    $("chat-closed").hidden = !view.closed || Boolean(view.patient_stopped);
    setBusy(busy);
    chat.scrollTop = chat.scrollHeight;
  } else if (scroll) {
    chat.scrollTop = chat.scrollHeight;
  }
  notifyParent("buyer:update", {state: data});
}

function firstPaid() {
  return view.payment_status === "succeeded";
}

function planRemaining() {
  return Math.max(0, view.plan.remaining ?? (view.plan.total - (view.received || 0)));
}

function renderPaymentProgress() {
  const visible = Boolean(!presentation && view.plan && view.received > 0);
  $("open-plan-label").textContent = planTitle();
  $("open-plan").hidden = !view.plan || visible;
  $("payment-progress").hidden = !visible;
  if (!visible) return;

  const balance = view.plan_status === "cancel_requested" ? "Оплата приостановлена"
    : view.plan_status === "canceled" ? "План отменён" : "Осталось " + money(planRemaining());
  const amounts = ["Оплачено " + money(view.received), balance];
  if (view.refunded > 0) amounts.push("Возвращено " + money(view.refunded));
  const text = amounts.join(" · ");
  const summary = $("payment-progress-text");
  if (summary.textContent !== text) summary.textContent = text;
  $("open-current-plan").textContent = isConsultation() ? "Оплата консультации" : "Открыть план";
}

function showConsentCard() {
  return Boolean(!presentation && !view.closed && view.issued_plan && firstPaid() &&
    view.mandates?.some(item => item.status === "pending"));
}

function currentAmount() {
  if (["cancel_requested", "canceled"].includes(view.plan_status)) return 0;
  if (view.payment_url && view.payment_part) return view.payment_part.amount;
  return firstPaid() ? 0 : (view.plan?.now || 0);
}

function partStatus(part) {
  if (part.refunded) return "Возвращено";
  if (part.status === "succeeded" && (part.automatic || part.mode === "auto" || part.mode === "retry")) {
    return "Списано с карты";
  }
  if (part.status === "scheduled" && part.approved === false) return "Уточняет клиника";
  return partLabel[part.status] || "";
}

function paymentMoment(part, service) {
  const generic = "До начала этапа «" + service + "»";
  const labels = {
    операция: "Перед операцией", коронки: "Перед коронками",
  };
  return labels[service.toLowerCase()] || (part.when && !part.due ? part.when : generic);
}

function planLine({compact = false} = {}) {
  const plan = view.plan;
  const parts = view.schedule?.length ? view.schedule
    : (plan.parts || []).map((part, stage_index) => ({
      name: part.name, amount: part.remaining, when: part.when, service_day: part.date, stage_index,
    })).filter(part => part.amount);
  const first = {
    name: parts.length ? "Первый платёж" : plan.name, amount: plan.now, status: view.payment_status,
    when: firstPaid() ? "Оплата при оформлении"
      : !presentation && view.issued_plan && view.payment_status === "none" ? "Закрепляет дату" : "При подтверждении",
  };
  const list = node("ol", "pline");
  let nextSet = false;
  for (const [index, part] of [first, ...parts].entries()) {
    const stage = plan.parts?.[part.stage_index];
    const service = stage?.name || part.name?.replace(/^Остаток за этап «(.+)»$/, "$1") || "";
    const appointment = part.service_day || (part.stage_index === 0 ? view.slot : null);
    const good = part.refunded || part.status === "succeeded";
    const bad = ["canceled", "declined"].includes(part.status);
    const next = !good && !bad && !nextSet && part.status !== "stopped";
    const row = node("li", good ? "paid" : bad ? "fail" : next ? "next" : "");
    nextSet ||= next;
    const title = index === 0 ? part.name : paymentMoment(part, service);
    row.append(node("span", "pl-what", title), node("span", "pl-sum", money(part.amount)));
    const date = compact && part.due ? dateLabel(part.due) : termLabel(part);
    const due = !presentation && part.due ? "до " + date : date;
    const dateAndService = appointment && index > 0 && !(compact && part.due && firstPaid())
      ? [due, (presentation ? service.toLowerCase() : service) + " " + dateLabel(appointment)].filter(Boolean).join(", ")
      : due;
    const status = compact && part.status === "scheduled" ? "" : partStatus(part);
    const badge = !presentation && status && (good || bad);
    const info = [badge && index === 0 ? "" : dateAndService, badge ? "" : status].filter(Boolean).join(" · ");
    if (info) row.append(node("span", "pl-when", info));
    if (badge) row.append(node("span", "tag pl-state " + (bad ? "bad" : "ok"), status));
    list.append(row);
  }
  return list;
}

function planCard({compact = false} = {}) {
  const section = node("section", "patient-plan");
  section.setAttribute("aria-label", planTitle());
  const hasBalance = view.received > 0 && !["cancel_requested", "canceled"].includes(view.plan_status);
  const total = node("div", "plan-total");
  total.append(node("span", "", hasBalance ? "Осталось" : "Всего"),
    node("strong", "money", money(hasBalance ? planRemaining() : view.plan.total)));
  section.append(planLine({compact}), total);
  return section;
}

function rowWithIcon(element, name, title, detail, next = false) {
  const text = node("span");
  text.append(node("b", "", title));
  if (detail) text.append(node("span", "sub", detail));
  element.append(icon(name), text);
  if (next) element.append(icon("chevron"));
  return text;
}

function paymentLink() {
  if (!view.payment_url || /[\s\\]/u.test(view.payment_url)) return null;
  try {
    const url = new URL(view.payment_url, location.origin);
    if (url.username || url.password) return null;
    const local = url.origin === location.origin && /^\/demo\/checkout\/[a-f0-9]{32}$/.test(url.pathname);
    if (!local && (url.protocol !== "https:" || !/^https:\/\//i.test(view.payment_url))) return null;
    if (local && framed) url.searchParams.set("surface", "embed");
    if (local && (presentation || view.issued_plan?.demo)) url.searchParams.set("presentation", "1");
    return {url};
  } catch {
    return null;
  }
}

function receiptDocumentLink(receipt) {
  if (!receipt || !/^\/receipts\/[A-Za-z0-9_-]{32,256}$/.test(receipt.url || "")) return null;
  const link = node("a", "chip receipt-document-link", receipt.label || "Открыть чек");
  link.href = receipt.url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function paymentRow(link) {
  const fallback = firstPaid() && view.schedule?.find(part => part.status === "pending");
  const part = view.payment_part || fallback || {name: view.plan?.name || "Оплата", amount: view.plan?.now};
  const item = node("a", "rowi");
  item.href = link.url.href;
  item.target = "_blank";
  item.rel = "noopener";
  item.setAttribute("aria-describedby", "payment-note");
  if (telegram) {
    item.addEventListener("click", event => {
      event.preventDefault();
      telegram.openLink(link.url.href);
    });
  }
  const text = rowWithIcon(item, "card", part.name, "", true);
  text.append(largeAmount(part.amount), node("span", "sub", "Перейти к оплате"));
  return item;
}

function historyBlock(id) {
  let block = $(id);
  if (!block) {
    block = node("li", "buyer-row");
    block.id = id;
    $("messages").append(block);
  }
  return block;
}

function renderHistory() {
  const list = $("messages");
  const messages = view.messages || [];
  const reset = messageRows.length > messages.length ||
    messageRows.some(({role, text, receipt_document}, i) => role !== messages[i]?.role || text !== messages[i]?.text
      || JSON.stringify(receipt_document) !== JSON.stringify(messages[i]?.receipt_document));
  if (reset) for (const old of messageRows.splice(0)) old.node.remove();
  for (const item of messages.slice(messageRows.length)) {
    const buyer = ["user", "buyer"].includes(item.role);
    const row = node("li", buyer ? "msg me" : "msg");
    if (presentation || buyer) {
      row.append(node("span", "sr-only", buyer ? "Вы. " : "Помощник. "));
    } else {
      row.append(node("span", "message-author",
        isClinicChat() ? "Помощник клиники" : "Помощник по оплате"));
    }
    row.append(document.createTextNode(item.text));
    if (!buyer) {
      const receipt = receiptDocumentLink(item.receipt_document);
      if (receipt) row.append(receipt);
    }
    list.append(row);
    messageRows.push({...item, node: row});
  }

  const showPlan = Boolean(view.plan && !view.issued_plan && (view.has_selection ?? (messages.length > 1)));
  const calc = historyBlock("history-plan");
  calc.hidden = !showPlan;
  if (showPlan) {
    replaceWhenChanged(calc, [view.plan, view.slot, view.schedule, view.payment_status, view.plan_status,
      view.received, currentAmount()], () => {
      if (!presentation) return [planCard({compact: true})];
      const section = node("section", "calc");
      section.setAttribute("aria-label", planTitle());
      const received = Boolean(view.received);
      section.append(node("span", "cap", received ? "Получено" : "Сейчас"),
        largeAmount(received ? view.received : currentAmount()),
        node("span", "of", "из " + money(view.plan.total) + " за весь план"), planLine());
      return [section];
    });
  }

  const receipts = view.receipts || [];
  const checks = historyBlock("history-receipts");
  checks.hidden = !receipts.length || Boolean(view.issued_plan);
  replaceWhenChanged(checks, receipts, () => receipts.map(receipt => {
    const state = receipt.status === "succeeded" ? "ok" : receipt.status === "canceled" ? "bad" : "";
    const row = node("div", "rowi " + state);
    const title = receipt.refund_id ? "Чек возврата" : "Чек об оплате";
    const detail = receipt.number ? "№ " + receipt.number
      : receipt.status === "canceled" ? "Чек не зарегистрирован" : "Чек готовится";
    if (!presentation && receipt.number) rowWithIcon(row, "receipt", title + " " + detail, "");
    else rowWithIcon(row, "receipt", title, detail);
    const documentLink = receiptDocumentLink(receipt.document);
    if (documentLink) row.append(documentLink);
    return row;
  }));

  const mandates = view.mandates || [];
  const permissions = historyBlock("history-mandates");
  permissions.hidden = !mandates.length || showConsentCard() || Boolean(view.issued_plan);
  const nextPart = (view.schedule || []).find(part => !["succeeded", "stopped"].includes(part.status))?.id;
  replaceWhenChanged(permissions, [mandates, nextPart], () => {
    if (!mandates.length) return [];
    const key = mandates.find(item => item.status === "pending") ||
      mandates.find(item => item.status === "active") ||
      mandates.find(item => item.part === nextPart && item.status === "paused") || mandates[0];
    const button = chip("", () => openSheet("mandates-title"), {command: false});
    button.className = "rowi";
    const title = presentation ? (mandates.length > 1 ? "Полномочия" : "Полномочие №" + key.id)
      : "Разрешения на списание";
    rowWithIcon(button, "mandate", title,
      [mandateLabel[key.status], key.amount ? money(key.amount) : ""].filter(Boolean).join(" · "), true);
    return [button];
  });

  const payment = historyBlock("history-payment");
  const link = paymentLink();
  payment.hidden = !link || Boolean(view.issued_plan);
  replaceWhenChanged(payment, [link?.url.href, view.payment_part, view.schedule?.find(part => part.status === "pending"), view.plan?.name, view.plan?.now],
    () => {
      if (!link) return [];
      const note = node("p", "muted small payment-note", view.payment_note || paymentNote);
      note.id = "payment-note";
      return [paymentRow(link), note];
    });

  const restoreOrder = firstPaid() && (link || mandates.some(item => item.reminded));
  const tail = messageRows.at(-1)?.node || null;
  if (payment.nextSibling) list.append(payment);
  let before = restoreOrder && tail ? tail : payment;
  for (const row of [permissions, checks, calc]) {
    if (row.nextSibling !== before) list.insertBefore(row, before);
    before = row;
  }
}

function pendingMandates() {
  const mandates = view?.mandates || [];
  const pending = mandates.filter(item => item.status === "pending");
  return pending.length ? pending : mandates.filter(item =>
    item.status === "active" && item.requires_reply && item.reminded);
}

function permissionKey(items = pendingMandates()) {
  return JSON.stringify(items.map(item => [item.id, item.text, item.status]));
}

function openSheet(target = null) {
  if (!view || (target !== "shops" && !view.plan)) return;
  $("plan-title").textContent = target === "shops" ? "Другая клиника" : planTitle();
  $("shop-options").hidden = target !== "shops";
  $("plan-content").hidden = target === "shops";
  clearErrors();
  if (target === "shops") {
    const choices = node("div", "chips");
    choices.append(...shops.map(shop => chip(shop.name, () => restart(shop, true), {
      pressed: shop.id === merchant.id,
    })));
    $("shop-options").replaceChildren(choices);
  } else {
    viewedMandates = permissionKey();
  }
  if (!sheet.open) sheet.showModal();
  sheet.scrollTop = 0;
  if (target && target !== "shops") {
    $(target).scrollIntoView({block: "start"});
    $(target).focus({preventScroll: true});
  }
}

function openConfirmation(nextMode) {
  mode = nextMode;
  renderConfirmation();
  openSheet("confirmation-title");
}

function canMove() {
  return !view.closed && view.booking && view.plan_status === "active" &&
    view.schedule?.some(part => part.status === "scheduled" && !part.moved);
}

function dateChips(slots) {
  return slots.map(slot => chip(slot.label || dateLabel(slot.id), () => quote(null, slot.id), {
    pressed: view.slot === slot.id, unavailable: !slot.free && slot.id !== view.slot,
  }));
}

function stageChips() {
  return merchant.stages.map(stage => chip(stage.name, () => quote(stage.id, view.slot), {
    pressed: view.plan?.stage === stage.id && view.has_selection !== false,
  }));
}

function patientControls() {
  const pending = pendingMandates().filter(item => item.status === "pending");
  if (view.card_consent && pending.length) {
    return [
      node("p", "msg", view.card_consent),
      chip("Да, списывайте по плану", () => run({op: "action", text: "да", mandate_ids: pending.map(item => item.id)})),
      chip("Буду платить по ссылке", () => sendAction("Буду платить по ссылке")),
    ];
  }
  if (view.card_reminder) {
    const item = view.card_reminder;
    const ok = chip("Хорошо", () => item.requires_reply
      ? run({op: "reconfirm", mandate_ids: [item.id], text: item.reconfirm_text})
      : sendAction("Хорошо"));
    return canMove() ? [ok, chip("Перенести", () => sendAction("Перенесите списание"))] : [ok];
  }
  if (view.patient_checkout) {
    const form = node("form");
    const field = node("input", "field");
    field.name = "phone";
    field.type = "tel";
    field.autocomplete = "tel";
    field.placeholder = "+7 900 000 00 00";
    field.required = true;
    field.setAttribute("aria-label", "Номер телефона для чека");
    const submit = node("button", "chip", "Отправить мой номер");
    submit.dataset.command = "";
    const emailOption = chip("Хочу чек на почту", () => {
      field.name = "email";
      field.type = "email";
      field.autocomplete = "email";
      field.placeholder = "name@example.ru";
      field.setAttribute("aria-label", "Почта для чека");
      field.value = "";
      field.setCustomValidity("");
      submit.textContent = "Отправить почту";
      emailOption.hidden = true;
      field.focus();
    });
    form.append(field, submit, emailOption);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const value = field.name === "phone" ? field.value.replace(/[ ()-]/g, "") : field.value.trim();
      if (field.name === "phone" && !/^\+[1-9][0-9]{6,14}$/.test(value)) {
        field.setCustomValidity("Введите номер с кодом страны, например +7.");
        field.reportValidity();
        return;
      }
      run({op: "confirm", [field.name]: value, offer_id: view.offer_id, mode: view.patient_checkout});
    });
    field.addEventListener("input", () => field.setCustomValidity(""));
    return [form];
  }
  const link = paymentLink();
  if (link) {
    const pay = node("a", "chip", view.payment_button);
    pay.href = link.url.href;
    pay.target = "_blank";
    pay.rel = "noopener";
    if (telegram) pay.addEventListener("click", event => {
      event.preventDefault();
      telegram.openLink(link.url.href);
    });
    return [pay];
  }
  const buttons = (view.actions || []).map(({text, value, op}) => chip(text, () =>
    op === "pay" ? run({op, text: value}) : sendAction(value)));
  if (view.demo_preview) {
    const text = {
      tomorrow: "Показать, что придёт завтра", silence: "Показать, что придёт, если промолчать",
      visit_2d: "Показать напоминание за 2 дня до приёма", visit_day: "Показать напоминание в день приёма",
    }[view.demo_preview];
    buttons.push(chip(text, () => run({op: "preview", text: view.demo_preview})));
  }
  return buttons;
}

function renderQuick() {
  const items = pendingMandates();
  const free = (view.available || []).filter(slot => slot.free);
  const control = $("quick");
  const reminder = items.find(item => item.status === "active");
  const movable = canMove();
  const card = showConsentCard();
  control.classList.toggle("consent-card", card);
  replaceWhenChanged(control, [view.id, view.closed, items, view.offer_id, view.consent,
    view.invoice_requested, view.suggest_stages, view.suggest_dates, view.slot, free, view.order_id,
    view.messages?.length === 1, view.payment_status, Boolean(view.payment_url), view.handoffs,
    view.actions, view.issued_plan, view.demo_preview, merchant?.consultation_required, movable, view.card_consent,
    view.card_reminder, view.patient_checkout, view.payment_button, view.payment_url, card], () => {
    if (view.closed) return telegramLinked ? [] : [chip("Начать заново", () => restart())];
    if (view.issued_plan && !view.invoice_requested) return patientControls();
    const buttons = [];
    if (card) {
      buttons.push(
        node("p", "", "Списывать следующие платежи с этой карты по плану? Напомним за день до списания."),
        chip("Проверить и согласиться", () => openSheet("mandates-title"), {command: false}),
        chip("Буду платить по ссылке", () => sendAction("Буду платить по ссылке")),
      );
    } else if (items.length) {
      if (reminder) {
        const text = reminder.reconfirm_text ||
          "Да, списать " + money(reminder.amount) + " " + dateLabel(reminder.due);
        buttons.push(chip(text, () => run({op: "reconfirm", mandate_ids: [reminder.id], text})));
        if (movable) buttons.push(chip("Перенести списание", () => sendAction("Перенесите списание")));
      }
      buttons.push(chip("Посмотреть списания", () => openSheet("mandates-title"), {command: false}));
    } else if (view.offer_id) {
      for (const [value, label] of Object.entries(modeLabel)) {
        if (view.consent?.[value] && (value !== "invoice" || view.invoice_requested)) {
          buttons.push(chip(label, () => openConfirmation(value), {command: false}));
        }
      }
      if ((presentation || view.issued_plan?.demo) && view.consent?.auto) {
        buttons.unshift(chip("Согласен с условиями, получить ссылку", () => run({
          op: "confirm", email: email.value.trim(), mode: "auto", offer_id: view.offer_id,
        })));
      }
    } else if (view.actions?.length) {
      for (const {text, value} of view.actions) {
        const button = chip(text, () => sendAction(value));
        if (!presentation && value.startsWith("Начать с ")) button.classList.add("pay-start");
        buttons.push(button);
      }
    } else if (!view.issued_plan && (!merchant.consultation_required || view.plan)) {
      if (view.suggest_stages && !view.order_id) {
        buttons.push(...stageChips());
      } else if (view.suggest_dates && !view.slot && !view.order_id && !view.handoffs?.length) {
        buttons.push(...dateChips(free.slice(0, 2)));
        if (free.length > 2) buttons.push(chip("Все даты", () => openSheet("selection-title"), {command: false}));
      } else if (view.messages?.length === 1) {
        buttons.push(chip("Посчитать оплату", () => sendAction("Посчитайте оплату")));
        buttons.push(chip("Нужен счёт", () => requestInvoice()));
      }
    }
    if (view.payment_url || view.payment_status === "pending") {
      buttons.push(chip("Проверить оплату", () => run({op: "check"})));
    }
    return buttons;
  });
  control.hidden = control.childElementCount === 0;
}

function bookingText() {
  const date = dateLabel(view.booking || view.slot);
  const booking = view.plan_status === "cancel_requested" ? "Запрос на отмену принят. Возврат проверяет администратор"
    : view.plan_status === "canceled" ? "План отменён"
    : view.confirmed_service ? "Дата подтверждена на " + date
    : view.booking ? "Время закреплено на " + date : "Время закрепится после первого платежа";
  return booking + (view.refunded > 0 ? ". Возвращено " + money(view.refunded) : "");
}

function renderTotal() {
  const details = bookingText();
  replaceWhenChanged($("plan-total"), [view.plan, view.slot, currentAmount(), view.schedule, view.payment_status,
    view.plan_status, view.received, details], () => {
    const booking = node("p", "muted small", details);
    if (!view.plan) return [booking];
    if (!presentation) return [planCard(), booking];
    const totals = node("dl", "pair");
    for (const [label, amount] of [["Сейчас", currentAmount()], ["Весь план", view.plan.total]]) {
      const pair = node("div");
      pair.append(node("dt", "", label), largeAmount(amount, "num", "dd"));
      totals.append(pair);
    }
    return [totals, node("h3", "h3", "Части оплаты"), planLine(), booking];
  });
}

function renderSelection() {
  const selection = $("selection");
  selection.hidden = Boolean(view.issued_plan) || view.closed || view.plan_status === "cancel_requested" ||
    (view.plan_status === "active" && view.payment_status !== "canceled") || Boolean(view.handoffs?.length);
  replaceWhenChanged($("service-options"), [merchant.id, view.plan?.stage, view.has_selection], () => {
    if (merchant.stages.length < 2) return [];
    const chips = node("div", "chips");
    chips.setAttribute("role", "group");
    chips.setAttribute("aria-label", "Услуга");
    chips.append(...stageChips());
    return [node("label", "label", "Услуга"), chips];
  });
  const slots = view.available || [];
  replaceWhenChanged($("date-options"), [slots, view.slot, view.plan?.stage, merchant.id], () => {
    const chips = node("div", "chips");
    chips.setAttribute("role", "group");
    chips.setAttribute("aria-label", "Дата");
    chips.append(...dateChips(slots));
    return [node("label", "label", "Дата"), chips,
      ...(!slots.some(slot => slot.free) ? [node("p", "muted small", "Свободных дат пока нет")] : [])];
  });
}

function renderConfirmation() {
  const available = view.offer_id && (!view.issued_plan || view.invoice_requested);
  $("confirmation").hidden = $("plan-footer").hidden = !available;
  if (!available) {
    confirmationKey = "";
    consent.checked = false;
    return;
  }
  const options = Object.keys(modeLabel).filter(value => view.consent?.[value]);
  if (!confirmationKey.startsWith(view.offer_id + "|") || !options.includes(mode)) {
    const preferred = presentation || view.issued_plan?.demo ? "auto" : view.invoice_requested ? "invoice" : "link";
    mode = options.includes(preferred) ? preferred : options[0];
  }
  const next = view.offer_id + "|" + mode + "|" + (view.consent?.[mode] || "");
  if (next !== confirmationKey) consent.checked = false;
  confirmationKey = next;
  replaceWhenChanged($("payment-options"), [options, mode], () => options.map(value =>
    chip(modeLabel[value], () => {
      mode = value;
      renderConfirmation();
      $("payment-options").querySelector('[aria-pressed="true"]')?.focus();
    }, {pressed: mode === value, command: false})));
  $("consent-text").textContent = view.consent?.[mode] || "";
  $("confirm").textContent = mode === "invoice" ? "Запросить счёт" : "Получить ссылку";
  $("confirm").toggleAttribute("data-unavailable", !mode);
  $("confirm").disabled = busy || !mode;
}

function mandateDocument(item) {
  const section = node("article", "mandate-doc");
  const label = node("span", item.status === "active" || item.status === "used" ? "state ok"
    : item.status === "paused" ? "state bad" : "state", mandateLabel[item.status]);
  section.append(node("h4", "h3", view.issued_plan && !presentation ? "Списание по плану" :
    (presentation ? "Полномочие №" : "Разрешение № ") + item.id), label);
  if (item.name && item.due) {
    const fields = node("dl", "small");
    for (const [title, value] of [
      ["За что", item.name?.replace(/^Остаток за этап «(.+)»$/, "$1")], ["Сумма", money(item.amount)], ["Когда", termLabel({due_at: item.due})],
      ["Карта", "Сохранённая карта"],
    ]) fields.append(node("dt", "muted", title), node("dd", "", value));
    section.append(fields);
  }
  section.append(node("p", "muted small", item.text));
  if (["pending", "active"].includes(item.status) && item.requires_reply) {
    section.append(node("p", "muted small", "После напоминания подтвердите списание словом «да»."));
  }
  return section;
}

async function stopPayments() {
  if (await sendAction("стоп") && sheet.open) sheet.close();
}

function renderMandates() {
  const mandates = view.mandates || [];
  $("mandates").hidden = !mandates.length;
  replaceWhenChanged($("mandate-documents"), mandates, () => mandates.map(mandateDocument));
  const pending = pendingMandates();
  const canStop = mandates.some(item => ["pending", "active"].includes(item.status));
  replaceWhenChanged($("mandate-actions"), [view.closed, pending, canStop], () => {
    const buttons = [];
    if (view.closed) return buttons;
    if (pending.length) {
      const first = pending[0];
      const hadDecline = mandates.some(item => item.status === "paused");
      const label = first.status === "active" ? "Подтвердить списание"
        : hadDecline ? "Разрешить списания с сохранённой карты на " +
          money(first.amount) + " " + dateLabel(first.due) : presentation ? "Согласен на списания" : "Да, списывайте по плану";
      buttons.push(chip(label, async () => {
        if (await sendAction("да", pending) && sheet.open) sheet.close();
      }));
    }
    if (canStop) buttons.push(chip("Отключить списания", stopPayments));
    return buttons;
  });
}

function renderControls() {
  replaceWhenChanged($("plan-actions"), [view.order_id, view.closed, view.plan_status, canMove(), merchant.id], () => {
    const buttons = [chip("Проверить оплату", () => {
      sheet.close();
      return run({op: "check"});
    })];
    if (!view.order_id && !view.closed) buttons.push(chip("Нужен счёт", () => requestInvoice()));
    if (canMove()) buttons.push(chip("Перенести списание", () => {
      sheet.close();
      return sendAction("Перенесите списание");
    }));
    if (!view.closed && view.order_id && view.plan_status === "active") {
      buttons.push(chip("Отменить план", () => {
        sheet.close();
        return sendAction("Хочу отменить план");
      }));
    }
    if (!telegramLinked && !view.closed && merchant.id !== "show-room") buttons.push(chip("Новый чат", () => restart()));
    return buttons;
  });
  $("decision-details").hidden = Boolean(view.issued_plan && !presentation);
  const log = $("decision-details").hidden ? [] : view.log || [];
  replaceWhenChanged($("decisions"), log, () => {
    if (!log.length) return [node("p", "muted small", "Здесь появятся решения по плану")];
    const list = node("ol");
    for (const event of log) {
      const suffix = event.mandate_id ? " по полномочию №" + event.mandate_id : "";
      const row = node("li");
      row.append(node("strong", "h3", (event.decision || event.label || "Проверка") + suffix));
      if (event.why) row.append(node("span", "small", event.why));
      if (event.rule) row.append(node("span", "muted small", event.rule));
      if (event.tool) {
        row.append(node("span", "muted small mono",
          event.tool + (event.result ? " · " + (resultLabel[event.result] || event.result) : "")));
      }
      list.append(row);
    }
    return [list];
  });
}

function renderSheet() {
  renderTotal();
  renderSelection();
  renderConfirmation();
  renderMandates();
  renderControls();
}

async function requestInvoice() {
  if (await sendAction("Пришлите счёт") && view.offer_id && view.consent?.invoice) openConfirmation("invoice");
}

function sendAction(text, visibleItems = pendingMandates()) {
  return sendText(text, visibleItems, "action");
}

async function sendText(text, visibleItems = pendingMandates(), op = "send") {
  const payload = {op, text};
  if (consentYes.test(text) && visibleItems.length) {
    const current = permissionKey();
    if (viewedMandates !== current || permissionKey(visibleItems) !== current) {
      openSheet("mandates-title");
      showText("mandate-note", "Проверьте сумму, дату и карту перед согласием.");
      message.value = "";
      setBusy(busy);
      return false;
    }
    payload.mandate_ids = visibleItems.map(item => item.id);
  }
  return run(payload);
}

$("open-plan").addEventListener("click", () => openSheet());
$("open-current-plan").addEventListener("click", () => openSheet());
$("open-shops").addEventListener("click", () => openSheet("shops"));
$("close-plan").addEventListener("click", () => sheet.close());
$("retry-chat").addEventListener("click", () => boot({newChat: retryWithNewChat}));

let backdropPressed = false;
sheet.addEventListener("pointerdown", event => { backdropPressed = event.target === sheet; });
sheet.addEventListener("click", event => {
  if (backdropPressed && event.target === sheet) {
    const bounds = sheet.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top) sheet.close();
  }
});

let touchStart = null;
sheet.querySelector(".sheet-head").addEventListener("touchstart", event => {
  touchStart = event.touches.length === 1 ? event.touches[0].clientY : null;
}, {passive: true});
sheet.querySelector(".sheet-head").addEventListener("touchend", event => {
  if (touchStart !== null && event.changedTouches.length === 1 &&
      event.changedTouches[0].clientY - touchStart >= 64) sheet.close();
  touchStart = null;
}, {passive: true});
sheet.querySelector(".sheet-head").addEventListener("touchcancel", () => { touchStart = null; });

message.addEventListener("input", () => {
  message.removeAttribute("aria-invalid");
  showText("message-error", "");
  $("send").disabled = busy || !message.value.trim();
});
email.addEventListener("input", () => {
  email.removeAttribute("aria-invalid");
  showText("email-error", "");
});
email.addEventListener("invalid", () => showError({
  fields: {email: "Укажите адрес почты для чека, например name@example.ru."},
}));
$("composer").addEventListener("submit", async event => {
  event.preventDefault();
  const original = message.value;
  const text = original.trim();
  if (!text || busy) return;
  if (Array.from(text).length > 1200) {
    showError({fields: {message: "Сообщение длиннее 1200 знаков. Сократите его."}});
    return;
  }
  if (await sendText(text) && message.value === original) message.value = "";
  $("send").disabled = busy || !message.value.trim();
});
$("confirmation").addEventListener("submit", event => {
  event.preventDefault();
  if (!view?.offer_id || !mode || !consent.checked || busy) return;
  run({op: "confirm", mode, email: email.value.trim(), offer_id: view.offer_id});
});

window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
window.addEventListener("popstate", () => {
  if (sheet.open) sheet.close();
  boot();
});
window.addEventListener("message", event => {
  if (presentation && event.source === parent && event.origin === location.origin && event.data?.type === "buyer:refresh") refresh();
});
if (telegram) {
  $("close-chat").addEventListener("click", event => {
    event.preventDefault();
    telegram.close();
  });
  const paper = getComputedStyle(document.documentElement).getPropertyValue("--paper").trim();
  if (telegram.isVersionAtLeast?.("6.9") !== false) telegram.setHeaderColor(paper);
  telegram.setBackgroundColor(paper);
  telegram.ready();
  telegram.expand();
  telegram.onEvent("activated", refresh);
}

window.addEventListener("focus", refresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(refresh, 4000);
boot();
