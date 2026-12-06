"use strict";

const $ = id => document.getElementById(id);
const buyer = $("buyer");
const panel = $("panel");
const panelFrame = $("panel-frame");
const nextButton = $("next");
const more = $("more");
const query = new URLSearchParams(location.search);
const preview = query.get("demo") === "1";
const follow = !preview && query.get("follow") === "tg";
const PH = {vw: 390, vh: 859, m: "matrix3d(0.882051,0,0,0,0,0.882421,0,0,0,0,1,0,141,58,0,1)", out: [500, 418]};
const SVG = "http://www.w3.org/2000/svg";
const screen = $("screen");
screen.style.setProperty("--phone-width", PH.vw + "px");
screen.style.setProperty("--phone-height", PH.vh + "px");
screen.style.setProperty("--phone-transform", PH.m);

function fit() {
  const scale = Math.min(innerWidth / 1600, innerHeight / 900);
  $("stage").style.setProperty("--stage-scale", scale);
}
window.addEventListener("resize", fit);
fit();
const controls = [...document.querySelectorAll("[data-action]")];
const days = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "long", timeZone: "Europe/Moscow"});
const calendar = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Moscow",
});
const numbers = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
const paymentModes = {
  first: "Первый платёж", first_save: "Первый платёж", invoice: "Оплата по счёту",
  auto: "Списание с карты", retry: "Повторное списание", fallback: "Оплата по ссылке", link: "Оплата по ссылке",
};
const stepLabel = {
  quote: "Рассчитать план", stage: "Этап подтверждён клиникой",
  followup: "Продолжить разговор после визита",
  tomorrow: "Перейти на следующий день", due: "Перевести часы на день списания",
};
const buyerWait = {
  payment: "Ждём пациента: оплата в телефоне",
  consent: "Ждём пациента: согласие на списания в телефоне",
  reconfirm: "Ждём пациента: подтверждение списания в телефоне",
};
const NETWORK_ERROR = "Связь с сервисом прервалась. Попробуйте ещё раз";
let scene;
let view;
let reading;
let busy = false;
let panelType;
let moneyRoute = "";
let previousPaid = null;
let pointAnimation = 0;
let returnFocus;
let lastMirror = "";
let lastOperations = "";

function el(tag, className = "", text = "") {
  const item = document.createElement(tag);
  item.className = className;
  item.textContent = text;
  return item;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("class", "ico");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "/static/icons.svg#" + name);
  svg.append(use);
  return svg;
}

function formatDay(value, format = days) {
  if (!value) return "";
  const day = new Date(value.length === 10 ? value + "T12:00:00+03:00" : value);
  return Number.isNaN(day.valueOf()) ? "" : format.format(day);
}

function showAmount(amount) {
  return numbers.format(amount) + "\u00a0₽";
}

function setError(text = "") {
  $("action-error").textContent = text;
  $("action-error").hidden = !text;
}

async function request(action) {
  let response;
  try {
    response = await fetch("/api/show" + (preview ? "?demo=1" : follow ? "?follow=tg" : ""), {
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
      ...(action ? {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action, chat: scene?.chat_id || null}),
      } : {}),
    });
  } catch {
    throw new Error(NETWORK_ERROR);
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(typeof data?.detail === "string" ? data.detail : "Не удалось связаться с сервисом");
    error.status = response.status;
    throw error;
  }
  return data;
}

function frameMessage(frame, type) {
  frame.contentWindow?.postMessage({type}, location.origin);
}

function nextStep() {
  if (scene?.opening) return "followup";
  if (!view || view.closed) return null;
  if (view.offer_id || view.payment_url) return "payment";
  if (!view.order_id) {
    const issued = view.issued_plan;
    if (follow && issued && !issued.stopped && !view.handoffs?.length &&
        (!issued.follow_sent || issued.offer_at && !issued.offer_status)) return "followup";
    return follow ? null : "quote";
  }
  if (!view.received && view.payment_status !== "stopped") return "payment";
  const part = scene.next_part;
  // The jury walkthrough ends before the June installment.
  if (!part || !follow && !view.schedule?.some(item => item.id === part.id && item.stage_index === 0)) return null;
  if (scene.parts?.[part.id]?.declined && !scene.parts[part.id].verified_at) return "payment";
  const mandate = view.mandates?.find(item => item.part === part.id && ["pending", "active"].includes(item.status));
  if (mandate?.status === "pending") return "consent";
  if (!part.stage_confirmed) return "stage";
  if (!part.reminded) return "tomorrow";
  if (mandate?.requires_reply) return "reconfirm";
  return "due";
}

function renderControls() {
  const active = Boolean(scene?.chat_id) && !busy;
  const step = nextStep();
  nextButton.disabled = preview || !active || !stepLabel[step];
  nextButton.textContent = step === "due" ? "К дню списания" : "Дальше";
  nextButton.title = stepLabel[step] || buyerWait[step] || "";
  for (const button of controls) {
    const action = button.dataset.action;
    if (action === "drop" || action === "decline") button.hidden = follow || Boolean(scene?.live);
    if (action === "reset") button.hidden = follow;
    button.disabled = preview || !active ||
      (action === "stage" && (!scene.next_part || scene.next_part.stage_confirmed));
    if (action === "drop" || action === "decline") button.setAttribute("aria-pressed", String(Boolean(scene?.[action])));
  }
  $("open-payments").disabled = !active || !scene.payments?.length;
  $("open-seller").disabled = !active && !preview;
  $("open-feed").disabled = !active && !preview;
  $("action-feed").disabled = !active && !preview;
}

function renderMirror(data) {
  const username = data.telegram_username;
  $("mirror-title").textContent = preview ? "История разговора" : username ? "Telegram · @" + username : "Telegram";
  const qr = $("telegram-qr");
  const url = data.telegram_url || (username ? "https://t.me/" + username : "");
  if (url && (!qr.firstChild || qr.href !== url)) {
    qr.href = url;
    qr.replaceChildren(shareQr(qr.href, "QR-код Telegram-бота"));
  }
  qr.hidden = !url;
  const messages = data.view?.messages || [];
  const receipts = [...new Set((data.view?.receipts || [])
    .filter(item => item.status === "succeeded" && item.number).map(item => String(item.number)))];
  const key = JSON.stringify([data.chat_id, messages, receipts]);
  if (key === lastMirror) return;
  lastMirror = key;
  $("mirror-context").hidden = !messages.some(message =>
    /(?:^|[^\p{L}])(?:вчера|завтра)(?=$|[^\p{L}])/iu.test(message.text));
  const list = $("mirror-messages");
  let previousUser = "";
  let previousStart = 0;
  const items = [];
  for (const message of messages) {
    const item = el("li", "msg" + (message.role === "user" ? " me" : ""));
    if (message.role === "user") {
      // A repeated send replaces the earlier copy and its answer, so the patient's words appear once.
      const normalized = message.text.toLocaleLowerCase("ru-RU").replace(/\s+/gu, " ").trim()
        .replace(/[.!?,;:…]+$/u, "").trim();
      if (normalized && normalized === previousUser) items.length = previousStart;
      previousUser = normalized;
      previousStart = items.length;
    }
    item.append(el("span", "message-text", message.text));
    items.push(item);
  }
  list.replaceChildren(...items);
  const extraReceipts = receipts.filter(number => {
    const escaped = number.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const mention = new RegExp("(?:^|[^\\p{L}])(?:чек(?:и)?|квитанци[яи])\\s*[№:]?\\s*" +
      "(?:[^\\s,]+,\\s*)*" + escaped + "(?=$|[^\\p{L}\\p{N}_])", "iu");
    return !messages.some(message => message.role === "assistant" && mention.test(message.text));
  });
  const summary = $("mirror-receipts");
  summary.hidden = !extraReceipts.length;
  summary.textContent = extraReceipts.length
    ? "Чеки по этому плану: " + extraReceipts.map(number => "№ " + number).join(", ") : "";
  list.parentElement.scrollTop = list.parentElement.scrollHeight;
}

function renderOpening(plan) {
  const section = $("confirmed-plan");
  section.hidden = !plan;
  if (!plan) return;
  const stages = plan.stages.map(stage => stage.name + " " + formatDay(stage.date));
  const patient = plan.patient?.trim() || "Пациент без имени";
  $("plan-source").textContent = plan.source || [patient, plan.service + " " + showAmount(plan.total),
    ...stages, "врач " + plan.doctor].join(", ");
  const rows = [["Пациент", patient], ["Врач", plan.doctor], ["Услуга", plan.service],
    ["Сумма", showAmount(plan.total)], ["Этапы", stages.join(", ")]];
  $("plan-fields").replaceChildren(...rows.flatMap(([label, value]) => [el("dt", "", label), el("dd", "", value)]));
}

function render(data) {
  const switched = scene?.chat_id !== data.chat_id;
  scene = data;
  document.querySelector(".show-environment").textContent = preview ? "Гостевой просмотр"
    : data.live ? "Тестовый магазин ЮKassa" : "Учебный стенд";
  $("today").dateTime = data.date;
  $("today").setAttribute("aria-label", follow ? "Дата чата" : "Дата сценария");
  $("today").textContent = (follow ? "Дата чата: " : "Дата сценария: ") + formatDay(data.date, calendar);
  $("telegram-mirror").hidden = !follow && (!preview || Boolean(data.opening));
  buyer.hidden = follow || preview || Boolean(data.opening);
  renderOpening(data.opening);
  if (switched) {
    if (panel.open) closePanel();
    view = undefined;
    cancelAnimationFrame(pointAnimation);
    previousPaid = null;
    $("events").replaceChildren();
    if (data.chat_id && !follow && !preview) {
      buyer.src = "/embed?" + new URLSearchParams({chat: data.chat_id, shop: "show-room", presentation: "1"});
    }
  }
  if (follow || preview) {
    view = data.view;
    renderMirror(data);
  }
  renderPlan();
  renderEvents();
  renderWorkload(data.workload);
  renderControls();
  if (panelType === "payments") renderOperations();
  const status = $("show-sync");
  if (status.textContent) status.textContent = "";
}

async function command(action) {
  if (busy || preview) return false;
  busy = true;
  setError();
  renderControls();
  try {
    if (reading) await reading;
    const updated = await request(action);
    render(updated);
    frameMessage(buyer, "buyer:refresh");
    if (panelType === "seller") frameMessage(panelFrame, "seller:refresh");
    return true;
  } catch (error) {
    setError(error.message || "Повторите действие через несколько секунд");
    return false;
  } finally {
    busy = false;
    renderControls();
  }
}

let failedReads = 0;

function update() {
  if (document.hidden || busy || reading || !follow && !preview && !scene?.chat_id) return;
  reading = request().then(data => {
    failedReads = 0;
    render(data);
  }).catch(() => {
    // A single slow or dropped poll is retried silently 1,7 seconds later.
    if (++failedReads < 2) return;
    const status = $("show-sync");
    if (!status.textContent) status.textContent = "Данные не обновились. Показано последнее полученное состояние.";
  }).finally(() => { reading = null; });
}

function buyerQuote() {
  const message = view?.messages?.findLast(item => item.role === "user" &&
    (item.op ? item.op === "send" : !["Выбрать дату", "Посчитать аванс",
      "Согласен с этапом, датой и суммой", "Проверьте оплату"].includes(item.text)));
  if (!message) return "";
  const text = Array.from(message.text.replace(/\s+/gu, " ").trim());
  if (text.length <= 38) return "«" + text.join("").replace(/(?<!\.)\.$/u, "") + "»";
  const excerpt = text.slice(0, 37).join("").replace(/\s+\S*$/u, "");
  const sentence = excerpt.match(/^.*[.!?](?=\s|$)/u)?.[0];
  return "«" + (sentence || excerpt + "…").replace(/(?<!\.)\.$/u, "") + "»";
}

function partStatus(part, extra, index) {
  if (extra?.returned) return ["paid", "возвращено"];
  if (extra?.verified_at || part.status === "succeeded") {
    if (!index) return ["paid", "первый платёж внесён"];
    if (extra?.declined && extra.paid_with === "fallback") return ["paid", "оплачено другой картой"];
    if (["auto", "retry"].includes(extra?.paid_with)) return ["paid", "списано с карты"];
    return ["paid", "оплачено"];
  }
  if (extra?.declined) return ["fail", "банк отказал"];
  if (["canceled", "stopped"].includes(part.status)) return ["", "отменено"];
  const day = formatDay(part.due) || part.when;
  if (!index) return ["next", day ? "первый платёж, " + day : "первый платёж"];
  if (part.stage_index > 0 && day) return ["", day + ", по согласию"];
  return ["next", [part.stage_index === 0 ? "перед операцией" : "", day].filter(Boolean).join(", ") || "по плану"];
}

function routePoint(x, y, state) {
  const point = document.createElementNS(SVG, "circle");
  point.setAttribute("class", "route-node " + state);
  point.setAttribute("cx", x);
  point.setAttribute("cy", y);
  point.setAttribute("r", 7);
  return point;
}

function renderPath(parts, data) {
  const key = JSON.stringify([parts, data]);
  if (key === moneyRoute) return;
  moneyRoute = key;
  let previous = PH.out;
  let base = "";
  let paid = "";
  let failed = "";
  let lastPaid = null;
  const nodes = [];
  const labels = [];
  for (const [index, part] of parts.entries()) {
    const ratio = parts.length === 1 ? 0 : index / (parts.length - 1);
    const x = Math.round(800 + ratio * 700);
    const y = Math.round(752 - ratio * 144);
    const [oldX, oldY] = previous;
    const midpoint = Math.round((oldX + x) / 2);
    const endY = index ? y : y + 4;
    const curve = "C " + midpoint + " " + oldY + ", " + midpoint + " " + endY + ", " + x + " " + y;
    const segment = "M " + previous.join(" ") + " " + curve;
    const [style, status] = partStatus(part, data[part.id], index);
    base += " " + segment;
    if (style === "paid") {
      paid += " " + segment;
      lastPaid = {x, y, segment};
    }
    if (style === "fail") failed += " " + segment;
    previous = [x, y];
    nodes.push(routePoint(x, y, style));
    const label = el("li", "stop " + style + (index ? " up" : ""));
    label.style.left = (index ? x - 18 : x - 8) + "px";
    label.style.top = (index ? y - 16 : y + 22) + "px";
    label.append(el("b", "", showAmount(part.amount)), el("span", "part-state", status));
    labels.push(label);
  }
  $("route-base").setAttribute("d", base.trim());
  $("route-paid").setAttribute("d", paid.trim());
  const gap = $("route-failed");
  gap.setAttribute("d", failed.trim());
  gap.setAttribute("stroke-dasharray", "6 9");
  const point = $("route-point");
  point.toggleAttribute("hidden", !lastPaid);
  if (lastPaid) {
    point.setAttribute("cx", lastPaid.x);
    point.setAttribute("cy", lastPaid.y);
    if (previousPaid?.x !== lastPaid.x && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      cancelAnimationFrame(pointAnimation);
      const path = $("route-measure");
      path.setAttribute("d", lastPaid.segment);
      const length = path.getTotalLength();
      const started = performance.now();
      const advance = time => {
        const progress = Math.min(1, (time - started) / 380);
        const pointAt = path.getPointAtLength(length * (1 - (1 - progress) ** 3));
        point.setAttribute("cx", pointAt.x);
        point.setAttribute("cy", pointAt.y);
        if (progress < 1) pointAnimation = requestAnimationFrame(advance);
      };
      pointAnimation = requestAnimationFrame(advance);
    }
  }
  previousPaid = lastPaid;
  $("route-nodes").replaceChildren(...nodes);
  $("parts").replaceChildren(...labels);
}

function renderPlan() {
  const ready = Boolean(view?.plan?.allowed && (view.offer_id || view.order_id || view.slot));
  const failed = view?.schedule?.find(part => {
    const extra = scene.parts?.[part.id];
    return extra?.declined && !extra.verified_at;
  });
  const recovered = scene.payments?.findLast(payment => payment.status === "succeeded")?.mode === "fallback";
  const returned = Object.values(scene.parts || {}).reduce((sum, part) => sum + (part.returned || 0), 0);
  const received = view?.received;
  const total = view?.plan?.total ?? scene.plan_total ?? scene.opening?.total;
  const canceled = view?.plan_status === "canceled";
  const canceling = view?.plan_status === "cancel_requested";
  const paymentAction = view?.actions?.find(action => action.op === "pay");
  const pendingOffer = view?.issued_plan?.offer_status === "made"
    && paymentAction?.amount != null && !view?.order_id;
  const payable = view?.offer_id || paymentAction;
  const due = !scene.opening && !canceled && !canceling && !view?.closed
    ? view?.payment_part?.amount ?? (payable ? paymentAction?.amount ?? view.plan?.now : null)
    : null;
  const amount = due || (canceled && returned ? returned : received);
  $("stage").classList.toggle("is-declined", Boolean(failed));
  $("headline").textContent = scene.opening ? "Врач выдал план лечения"
    : canceling ? "Клиника проверяет возврат"
    : canceled ? (returned ? "Возврат проведён" : "План отменён")
    : received && total != null && received >= total ? "План оплачен"
    : failed ? "Банк отказал в списании"
    : due && received ? "Следующий платёж"
    : recovered ? "Доплата пришла с другой карты"
    : received > view?.plan?.now ? "Доплата внесена"
    : received ? "Первый платёж внесён" : buyerQuote();
  $("show-sum").hidden = !amount;
  $("show-amount").textContent = amount ? numbers.format(amount) : "";
  $("payment-status").hidden = !amount;
  $("payment-status").textContent = due ? "К оплате сейчас"
    : canceled && returned ? "Возвращено" : "Получено по плану";
  $("plan-total").hidden = total == null;
  $("plan-total").textContent = total == null ? ""
    : (pendingOffer ? "График до принятия предложения" : "План целиком") + " · " + showAmount(total);
  $("plan-details").hidden = !ready;
  if (ready) {
    const data = scene.parts || {};
    const root = data[view.order_id];
    const parts = [{
      name: "Первый платёж", amount: view.plan.now, id: view.order_id, status: view.payment_status,
      due: root?.verified_at || root?.created || scene.start,
    }];
    if (view.schedule?.length) parts.push(...view.schedule);
    else for (const [index, item] of (view.plan.parts || []).entries()) {
      if (item.remaining) parts.push({amount: item.remaining, when: item.when, stage_index: index});
    }
    renderPath(parts, data);
  }
}

function renderWorkload(report) {
  const line = $("plan-workload");
  line.hidden = !report;
  if (!report) return;
  const upcoming = $("plan-workload-value");
  upcoming.hidden = !(report.waiting > 0);
  upcoming.textContent = upcoming.hidden ? ""
    : `По этому плану к оплате в ближайшие 30 дней: ${numbers.format(report.waiting)} ₽`;
  $("plan-workload-total").textContent = `Сделано без администратора: ${numbers.format(report.automatic_actions)} действий`;
}

function eventLabel(event) {
  if (event.result === "error") return event.tool === "create_payment"
    ? "Связь прервалась при оплате" : "Не удалось проверить операцию";
  if (event.tool === "create_payment" && event.result === "canceled") return "Банк отклонил списание";
  if (event.tool === "get_payment" && event.result === "succeeded") return "Проверил поступление денег";
  if (event.tool === "get_receipts" && !/: 0$/.test(event.result)) return "Получил данные чека";
  const words = event.label === "Проверка" && toolWords[event.tool];
  return words ? words[0].toUpperCase() + words.slice(1) : event.label;
}

const toolWords = {
  get_payment: "проверил платёж", get_payments: "проверил оплаты", get_payments_list: "проверил оплаты",
  get_receipts: "нашёл чек", "tools/list": "получил список инструментов", create_payment: "создал платёж",
  create_invoice: "выставил счёт", get_invoice: "проверил счёт", create_refund: "оформил возврат",
  get_refund: "проверил возврат", get_refunds: "проверил возвраты", get_refunds_list: "проверил возвраты",
  finish: "ответил",
};
const resultWords = {
  canceled: "отменён", error: "ошибка", pending: "ждёт оплаты", succeeded: "проведён",
  waiting_for_capture: "ждёт подтверждения", expired: "истёк", paid: "оплачен", ok: "готово", finished: "готово",
};

function humanTools(text) {
  return text.replace(/\b(?:tools\/list|finish|[a-z]+(?:_[a-z]+)+)\b/g, name => toolWords[name] || name);
}

function renderEvents() {
  const events = (scene.events || []).filter(event =>
    !(["get_refunds_list", "get_refunds"].includes(event.tool) && /: 0$/.test(event.result)));
  const headlineEvent = events[0];
  const recent = [...new Set(events.filter(event => event.tool).slice(0, 3).map(event => event.tool))].slice(0, 2);
  const paidAndReceipt = recent.includes("get_payment") && recent.includes("get_receipts") &&
    events.find(event => event.tool === "get_payment")?.result === "succeeded" &&
    /: [1-9]\d*$/.test(events.find(event => event.tool === "get_receipts")?.result || "");
  const action = paidAndReceipt ? "Проверил оплату и получил чек"
    : buyerWait[nextStep()] || (headlineEvent ? eventLabel(headlineEvent) : "Ожидает расчёта");
  if ($("latest-action").textContent !== action) $("latest-action").textContent = action;
  if ($("latest-tools").textContent !== recent.join("")) {
    $("latest-tools").replaceChildren(...recent.map(name => el("code", "", name)));
  }
  $("feed-empty").hidden = Boolean(events.length);
  $("feed-table").hidden = !events.length;
  const target = $("events");
  const ids = new Set(events.map(event => String(event.id)));
  for (const element of [...target.children]) if (!ids.has(element.dataset.event)) element.remove();
  for (const [index, event] of events.entries()) {
    let item = [...target.children].find(node => node.dataset.event === String(event.id));
    const summary = event.payment_summary || "";
    if (item && item.dataset.summary !== summary) {
      item.remove();
      item = null;
    }
    if (!item) {
      item = el("tr", ["error", "canceled"].includes(event.result) ? "is-error" : "");
      item.dataset.event = event.id;
      item.dataset.summary = summary;
      const body = el("td", "", summary || eventLabel(event));
      const reason = el("span", "event-reason", [event.source, event.method,
        event.chain ? humanTools(event.chain) : event.reason || event.why || event.rule].filter(Boolean).join(" · "));
      reason.title = reason.textContent;
      body.append(reason);
      const result = el("td", "", event.tool ? (resultWords[event.result] || event.result || "") : "Решение");
      // The MCP tool name stays visible as a small grey second line under the Russian status.
      if (event.tool) result.append(el("code", "", event.tool));
      if (event.tokens != null) {
        const cost = [numbers.format(event.tokens) + " ток."];
        if (event.cost_kopeks != null) cost.push(numbers.format(event.cost_kopeks) + " коп.");
        result.append(el("span", "event-cost", cost.join(" · ")));
      }
      item.append(body, result);
    }
    if (target.children[index] !== item) target.insertBefore(item, target.children[index] || null);
  }
}

function renderOperations() {
  const patient = scene.patient?.trim() || `Пациент без имени, ${scene.treatment || "лечение"}`;
  const key = JSON.stringify([scene.chat_id, patient, scene.payments]);
  if (key === lastOperations) return;
  lastOperations = key;
  // Card and link attempts for one refused part share a summary; list that refusal once.
  const seen = new Set();
  const payments = (scene.payments || []).filter(payment =>
    !payment.summary || !seen.has(payment.summary) && seen.add(payment.summary));
  $("operation-list").replaceChildren(...payments.map(payment => {
    const row = el("li");
    const text = el("span", "", payment.summary || paymentModes[payment.mode] || "Оплата");
    const amount = el("span", "amount");
    if (!payment.summary) {
      text.append(el("span", "sub", `${patient} · ${formatDay(payment.created)}`));
      amount.textContent = showAmount(payment.amount);
      amount.append(el("span", "sub", "Оплачено"));
    }
    if (payment.id) {
      const extra = el("details");
      extra.append(el("summary", "", "Подробности"), el("span", "sub", "Номер платежа " + payment.id));
      text.append(extra);
    }
    row.append(icon("card"), text, amount);
    return row;
  }));
}

function replaceFrame(url) {
  panelFrame.contentWindow.location.replace(url);
}

function openPanel(type, title, url = "") {
  panelType = type;
  returnFocus = document.activeElement;
  $("panel-title").textContent = title;
  $("operations").hidden = type !== "payments";
  $("feed").hidden = type !== "feed";
  panelFrame.hidden = type !== "seller";
  if (!panel.open) panel.showModal();
  if (type === "payments") renderOperations();
  else if (type === "seller") {
    panelFrame.title = title;
    replaceFrame(url);
  }
  $("panel-close").focus();
}

function closePanel() {
  if (!panel.open) return;
  panelType = null;
  replaceFrame("about:blank");
  panel.close();
  returnFocus?.focus();
}

window.addEventListener("message", async event => {
  if (follow || preview || event.origin !== location.origin) return;
  if (event.source === buyer.contentWindow && event.data?.chat === scene?.chat_id) {
    if (event.data.type === "buyer:update" && event.data.state?.id === scene.chat_id) {
      view = event.data.state;
      renderPlan();
      renderEvents();
      renderControls();
    } else if (event.data.type === "buyer:restart") await command("reset");
  }
});

panel.addEventListener("cancel", event => {
  event.preventDefault();
  closePanel();
});
panel.addEventListener("click", event => {
  if (event.target !== panel) return;
  const rect = panel.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) {
    closePanel();
  }
});
$("panel-close").addEventListener("click", closePanel);

function openSeller() {
  if ($("open-seller").disabled) return;
  if (preview) {
    window.open("/seller?demo=1&scene=1", "_blank", "noopener");
    return;
  }
  if (follow) {
    window.open("/seller?shop=quiet", "_blank", "noopener");
    return;
  }
  const query = new URLSearchParams({embed: "1", shop: "show-room", chat: scene.chat_id});
  openPanel("seller", "Кабинет клиники", "/seller?" + query);
}
function openFeed() {
  if (!$("open-feed").disabled) openPanel("feed", "Что сделал помощник");
}
$("open-seller").addEventListener("click", openSeller);
$("open-feed").addEventListener("click", openFeed);
$("action-feed").addEventListener("click", openFeed);
$("open-payments").addEventListener("click", () => openPanel("payments", "Платежи"));

function advance() {
  const step = nextStep();
  if (!nextButton.disabled && stepLabel[step]) command(step);
}

function showKeys(event) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.repeat
      || event.target.closest?.("input,textarea,select,[contenteditable],dialog[open]")) return;
  const key = event.key.toLowerCase();
  if (panel.open) return;
  if (key === "m" || key === "ь" || (key === "escape" && more.open)) {
    event.preventDefault();
    more.open = !more.open;
    more.querySelector("summary").focus();
    return;
  }
  if (!scene?.chat_id) return;
  if (!follow && (key === "r" || key === "к")) {
    more.open = false;
    command("reset");
    return;
  }
  if (more.open) return;
  if (key === "l" || key === "д") openFeed();
  if (key === "k" || key === "л") openSeller();
  if (key === "arrowright" || (key === " " && !event.target.closest?.("button,a,summary"))) {
    event.preventDefault();
    advance();
  }
}

window.addEventListener("keydown", showKeys);
buyer.addEventListener("load", () => buyer.contentWindow.addEventListener("keydown", showKeys));
document.addEventListener("pointerdown", event => {
  if (!more.contains(event.target)) more.open = false;
});
nextButton.addEventListener("click", advance);
$("follow-telegram").setAttribute("aria-pressed", String(follow));
$("follow-telegram").hidden = preview;
$("follow-telegram").addEventListener("click", () => {
  const url = new URL(location.href);
  if (follow) url.searchParams.delete("follow");
  else url.searchParams.set("follow", "tg");
  location.assign(url);
});
for (const button of controls) button.addEventListener("click", () => {
  more.open = false;
  more.querySelector("summary").focus();
  command(button.dataset.action);
});

async function initialize() {
  let starting = false;
  try {
    scene = await request();
    if (!scene.chat_id && !follow && !preview) {
      starting = true;
      render(await request("reset"));
    } else {
      const current = scene;
      scene = undefined;
      render(current);
    }
    $("stage").hidden = false;
    setInterval(update, 1700);
    document.addEventListener("visibilitychange", update);
  } catch (error) {
    $("unavailable").hidden = false;
    $("error-title").textContent = starting ? "Не удалось начать сцену" : error.message;
    $("error-help").textContent = error.status === 404
      ? "Откройте показ на стенде с настроенным MCP" : "Обновите страницу для повторной попытки";
  } finally {
    $("loading").hidden = true;
  }
}

initialize();
