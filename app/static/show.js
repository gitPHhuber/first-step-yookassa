"use strict";

const $ = id => document.getElementById(id);
const buyer = $("buyer");
const panel = $("panel");
const panelFrame = $("panel-frame");
const paymentFrame = $("checkout-frame");
const PH = {vw: 390, vh: 859, m: "matrix3d(0.882051,0,0,0,0,0.882421,0,0,0,0,1,0,141,58,0,1)", out: [500, 418]};
const SVG = "http://www.w3.org/2000/svg";
const screen = $("screen");
screen.style.width = PH.vw + "px";
screen.style.height = PH.vh + "px";
screen.style.transform = PH.m;

function fit() {
  const scale = Math.min(innerWidth / 1600, innerHeight / 900);
  $("stage").style.transform = "translate(-50%, -50%) scale(" + scale + ")";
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
const NETWORK_ERROR = "Связь с сервисом прервалась. Попробуйте ещё раз";
const CHECKOUT_PATH = /^\/demo\/checkout\/[a-f0-9]{32}$/;
let scene;
let view;
let reading;
let busy = false;
let panelType;
let checkoutURL;
let checkoutFocus;
let moneyRoute = "";
let previousPaid = null;
let pointAnimation = 0;
let returnFocus;
let popping = false;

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
    response = await fetch("/api/show", {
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

function renderControls() {
  const active = Boolean(scene?.chat_id) && !busy;
  for (const button of controls) {
    const action = button.dataset.action;
    if (action === "drop" || action === "decline") button.hidden = Boolean(scene?.live);
    button.disabled = !active ||
      (action === "stage" && (!scene.next_part || scene.next_part.stage_confirmed));
    if (action === "drop" || action === "decline") button.setAttribute("aria-pressed", String(Boolean(scene?.[action])));
  }
  $("open-payments").disabled = !active || !scene.payments?.length;
  $("open-seller").disabled = !active;
  $("open-feed").disabled = !active;
}

function render(data) {
  const switched = scene?.chat_id !== data.chat_id;
  scene = data;
  document.querySelector(".show-environment").textContent = data.live ? "Тестовый магазин ЮKassa" : "Учебный стенд";
  $("today").dateTime = data.date;
  $("today").textContent = formatDay(data.date, calendar);
  if (switched) {
    if (panel.open) closePanel();
    if (checkoutURL) closeCheckout();
    view = undefined;
    cancelAnimationFrame(pointAnimation);
    previousPaid = null;
    $("events").replaceChildren();
    if (data.chat_id) {
      buyer.src = "/embed?" + new URLSearchParams({chat: data.chat_id, shop: "show-room", presentation: "1"});
    }
  }
  renderPlan();
  renderEvents();
  renderControls();
  if (panelType === "payments") renderOperations();
}

async function command(action) {
  if (busy) return false;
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

function update() {
  if (document.hidden || busy || reading || !scene?.chat_id) return;
  reading = request().then(render).catch(() => {}).finally(() => { reading = null; });
}

function stageStatus() {
  if (view?.plan_status === "cancel_requested") return "Возврат на проверке";
  if (view?.plan_status === "canceled") return "План отменён";
  if (view?.confirmed_service) return "Этап подтверждён";
  if (view?.booking) return "Бронь на " + formatDay(view.booking);
  return "Бронь после аванса";
}

function partStatus(part, extra) {
  if (extra?.returned) return ["paid", "Возвращено"];
  if (extra?.verified_at && ["auto", "retry"].includes(extra.paid_with)) return ["paid", "Списано с карты"];
  if (extra?.verified_at || part.status === "succeeded") return ["paid", "Оплачено"];
  if (extra?.declined || part.status === "canceled") return ["fail", "Отказ"];
  if (part.status === "stopped") return ["", "Отменено"];
  if (part.status === "pending") return ["next", "Ждёт оплаты"];
  return ["", "По плану"];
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
    const y = Math.round(780 - ratio * 160);
    const [oldX, oldY] = previous;
    const midpoint = Math.round((oldX + x) / 2);
    const endY = index ? y : y + 4;
    const curve = "C " + midpoint + " " + oldY + ", " + midpoint + " " + endY + ", " + x + " " + y;
    const segment = "M " + previous.join(" ") + " " + curve;
    const [style, status] = partStatus(part, data[part.id]);
    base += " " + segment;
    if (style === "paid") {
      paid += " " + segment;
      lastPaid = {x, y, segment};
    }
    if (style === "fail") failed += " " + segment;
    previous = [x, y];
    nodes.push(routePoint(x, y, style));
    const label = el("li", style);
    const left = index === 0 ? x - 76 : index === parts.length - 1 ? x + 24 : x - 84;
    const top = index ? y - 93 : y - 98;
    label.style.left = left + "px";
    label.style.top = top + "px";
    const name = part.name.replace(/^Остаток за этап «(.+)»$/, "Доплата · $1");
    const day = formatDay(part.due) || part.when;
    label.append(el("b", "", showAmount(part.amount)), el("span", "", [name, day].filter(Boolean).join(" · ")),
      el("span", "part-state", status));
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
  const recovered = scene.payments?.some(payment => payment.mode === "fallback" && payment.status === "succeeded");
  const returned = Object.values(scene.parts || {}).reduce((sum, part) => sum + (part.returned || 0), 0);
  $("stage").classList.toggle("is-declined", Boolean(failed));
  $("headline").textContent = view?.plan_status === "cancel_requested" ? "Продавец проверяет возврат"
    : view?.plan_status === "canceled" ? (returned ? "Возврат проведён" : "План отменён")
    : failed ? "Банк отказал в списании" : recovered ? "Доплата пришла с другой карты"
    : view?.received ? "Аванс оплачен" : ready ? "Оплата по этапам" : "Покупатель взял паузу";
  $("received").textContent = numbers.format(view?.received || 0);
  $("plan-empty").hidden = ready;
  $("plan-details").hidden = !ready;
  $("plan-status").textContent = ready
    ? "Получено из " + showAmount(view.plan.total) + " · " + (returned ? "Возвращено " + showAmount(returned) : stageStatus())
    : "Помощник предложит сумму первого платежа и даты остальных частей";
  if (ready) {
    const data = scene.parts || {};
    const root = data[view.order_id];
    const parts = [{
      name: "Аванс", amount: view.plan.now, id: view.order_id, status: view.payment_status,
      due: root?.verified_at || root?.created || scene.start,
    }];
    if (view.schedule?.length) parts.push(...view.schedule);
    else for (const [index, item] of (view.plan.parts || []).entries()) {
      if (item.remaining) parts.push({name: index ? item.name : "Доплата", amount: item.remaining, when: item.when});
    }
    renderPath(parts, data);
  }
  const mandates = view?.mandates || [];
  const nextMandates = mandates.filter(item => item.part === scene.next_part?.id);
  const current = item => ["pending", "active"].includes(item.status);
  const paused = item => item.status === "paused";
  const mandate = nextMandates.find(current) || nextMandates.find(paused) ||
    mandates.find(current) || mandates.find(paused) || mandates[0];
  const element = $("mandate");
  element.hidden = !mandate;
  element.title = mandate?.text || "";
  if (mandate) {
    const status = {
      active: "Действует", pending: "Ожидает согласия", revoked: "Отозвано", used: "Исполнено",
      paused: "Приостановлено: банк отклонил списание",
    }[mandate.status] || "Полномочие";
    element.textContent = "Полномочие покупателя · " + status + " · " + showAmount(mandate.amount) +
      " · " + formatDay(mandate.due);
  }
}

function eventLabel(event) {
  if (event.result === "error") return event.tool === "create_payment"
    ? "Связь прервалась при оплате" : "Не удалось проверить операцию";
  if (event.tool === "create_payment" && event.result === "canceled") return "Банк отклонил списание";
  if (event.tool === "get_payment" && event.result === "succeeded") return "Проверил поступление денег";
  if (event.tool === "get_receipts" && !/: 0$/.test(event.result)) return "Получил данные чека";
  return event.label;
}

function renderEvents() {
  const events = (scene.events || []).filter(event =>
    !(["get_refunds_list", "get_refunds"].includes(event.tool) && /: 0$/.test(event.result)));
  const headlineEvent = events[0];
  $("latest-action").textContent = headlineEvent ? eventLabel(headlineEvent) : "Ожидает расчёта";
  const recent = [...new Set(events.filter(event => event.tool).slice(0, 3).map(event => event.tool))].slice(0, 2);
  $("latest-tools").replaceChildren(...recent.map(name => el("code", "", name)));
  $("feed-empty").hidden = Boolean(events.length);
  $("feed-table").hidden = !events.length;
  const target = $("events");
  const ids = new Set(events.map(event => String(event.id)));
  for (const element of [...target.children]) if (!ids.has(element.dataset.event)) element.remove();
  for (const [index, event] of events.entries()) {
    let item = [...target.children].find(node => node.dataset.event === String(event.id));
    if (!item) {
      item = el("tr", ["error", "canceled"].includes(event.result) ? "is-error" : "");
      item.dataset.event = event.id;
      const body = el("td", "", eventLabel(event));
      const reason = el("span", "event-reason", event.reason || event.why || event.rule);
      reason.title = reason.textContent;
      body.append(reason);
      const result = el("td", "", event.tool ? (event.result || "") : "Решение");
      if (event.tool) result.prepend(el("code", "", event.tool));
      item.append(body, result);
    }
    if (target.children[index] !== item) target.insertBefore(item, target.children[index] || null);
  }
}

function renderOperations() {
  $("operation-list").replaceChildren(...(scene.payments || []).map(payment => {
    const row = el("li");
    const text = el("span", "", paymentModes[payment.mode] || "Оплата");
    text.append(el("span", "sub", "№ " + payment.id.slice(0, 8)));
    const amount = el("span", "amount", showAmount(payment.amount));
    const ok = payment.status === "succeeded";
    amount.append(el("span", "sub", ok ? "Оплачено" : "Отказ банка"));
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

function closeCheckout(fromBack = false) {
  if (!checkoutURL) return;
  checkoutURL = null;
  paymentFrame.contentWindow.location.replace("about:blank");
  paymentFrame.hidden = true;
  $("checkout-close").hidden = true;
  screen.classList.remove("is-paying");
  checkoutFocus?.focus();
  if (!fromBack && history.state?.showCheckout) {
    popping = true;
    history.back();
  }
}

function safeCheckout(value) {
  try {
    const url = new URL(value, location.origin);
    if (url.origin === location.origin && CHECKOUT_PATH.test(url.pathname)) return url.pathname;
  } catch {
    // Invalid path.
  }
  return null;
}

function openCheckout(value) {
  const checked = safeCheckout(value);
  if (!checked || checked !== safeCheckout(view?.payment_url) || checkoutURL || popping) return;
  checkoutFocus = document.activeElement;
  checkoutURL = checked + "?surface=embed&presentation=1";
  history.pushState({showCheckout: true}, "");
  screen.classList.add("is-paying");
  paymentFrame.hidden = false;
  $("checkout-close").hidden = false;
  paymentFrame.contentWindow.location.replace(checkoutURL);
  paymentFrame.focus();
}

window.addEventListener("message", async event => {
  if (event.origin !== location.origin) return;
  if (event.source === buyer.contentWindow && event.data?.chat === scene?.chat_id) {
    if (event.data.type === "buyer:update" && event.data.state?.id === scene.chat_id) {
      view = event.data.state;
      renderPlan();
    } else if (event.data.type === "buyer:checkout") openCheckout(event.data.url);
    else if (event.data.type === "buyer:restart") await command("reset");
  } else if (checkoutURL && event.source === paymentFrame.contentWindow && event.data?.url === checkoutURL) {
    if (event.data.type === "checkout:return") closeCheckout();
    else if (event.data.type === "checkout:paid") {
      const paidURL = checkoutURL;
      if (await command("verify") && checkoutURL === paidURL) closeCheckout();
    }
  }
});

window.addEventListener("popstate", () => {
  popping = false;
  if (checkoutURL && !history.state?.showCheckout) closeCheckout(true);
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
$("checkout-close").addEventListener("click", () => closeCheckout());

function openSeller() {
  if ($("open-seller").disabled) return;
  const query = new URLSearchParams({embed: "1", shop: "show-room", chat: scene.chat_id});
  openPanel("seller", "Кабинет продавца", "/seller?" + query);
}
function openFeed() {
  if (!$("open-feed").disabled) openPanel("feed", "Что сделал помощник");
}
$("open-seller").addEventListener("click", openSeller);
$("open-feed").addEventListener("click", openFeed);
$("open-payments").addEventListener("click", () => openPanel("payments", "Платежи"));

window.addEventListener("keydown", event => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.repeat
      || event.target.matches("input,textarea,select,[contenteditable]")) return;
  const key = event.key.toLowerCase();
  if (key === "escape" && checkoutURL) closeCheckout();
  if (!scene?.chat_id || panel.open || checkoutURL) return;
  if (key === "l" || key === "д") openFeed();
  if (key === "k" || key === "л") openSeller();
  if (key === "r" || key === "к") command("reset");
  if ((key === "arrowright" || key === " ") && !event.target.matches("button,a")) {
    event.preventDefault();
    if (!view?.offer_id && !view?.order_id) command("quote");
    else if (scene.next_part) command(scene.next_part.reminded ? "due" : "tomorrow");
  }
});
for (const button of controls) button.addEventListener("click", () => command(button.dataset.action));

async function initialize() {
  let starting = false;
  try {
    scene = await request();
    if (!scene.chat_id) {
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
