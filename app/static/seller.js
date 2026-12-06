"use strict";

const get = id => document.getElementById("seller-" + id);
const query = new URLSearchParams(location.search);
const embedded = query.get("embed") === "1";
const preview = query.get("demo") === "1";
const scenePreview = preview && query.get("scene") === "1";
const chat = query.get("chat");
const scope = chat ? "?" + new URLSearchParams({chat}) : "";
const shop = query.get("shop");
const viewScope = scenePreview ? "?scene=1" : scope || (shop ? "?" + new URLSearchParams({shop}) : "");
const endpoint = "/api/seller";
get("export").href = endpoint + "/export.xlsx" + (preview ? "?demo=1" : viewScope);
const isLogin = location.pathname === "/seller/login";
const price = new Intl.NumberFormat("ru", {maximumFractionDigits: 2});
const plurals = new Intl.PluralRules("ru");
const month = new Intl.DateTimeFormat("ru", {day: "numeric", month: "long", timeZone: "Europe/Moscow"});
const clock = new Intl.DateTimeFormat("ru", {hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Europe/Moscow"});
const instant = new Intl.DateTimeFormat("ru", {day: "numeric", month: "long", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow"});
const cached = new Map();
let loading;
let changing = false;

const labels = {
  stage: ["", "Подтвердить приём"],
  link: ["Ссылка на оплату", "Разрешить ссылку"],
  auto: ["Автосписание", "Разрешить списание"]
};
const refundStates = {
  proposed: "Ждёт подтверждения", creating: "Отправляется", pending: "В обработке",
  succeeded: "Возвращено", obsolete: "Пересчитан", no_refund: "Расходы подтверждены",
  canceled: "ЮKassa отменила возврат"
};
const results = {
  pending: "В обработке", succeeded: "Подтверждено", canceled: "Отклонено",
  error: "Ошибка", started: "Запрос отправлен", ok: "Выполнено", paid: "Оплачено",
  proposed: "Ждёт подтверждения", blocked: "Остановлено правилом", finished: "Ход завершён",
  fallback: "Запасной путь", empty: "Нет операции"
};
const workloadActions = {
  followup: ["Сообщения после визита", "Сообщение после визита"],
  links: ["Ссылки на оплату", "Ссылка на оплату"],
  reconciliations: ["Сверенные оплаты", "Сверка оплаты"],
  receipts: ["Выданные чеки", "Чек"],
  reminders: ["Напоминания", "Напоминание"],
  charges: ["Проведённые списания"],
  money_questions: ["Вопросы о деньгах, разобранные моделью", "Разбор вопроса о платеже"],
  handoffs: ["Передачи сотруднику"],
};

function el(tag, value = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = value;
  node.className = className;
  return node;
}

function amount(value, className = "num m") {
  const node = el("span", price.format(value) + "\u00a0", className);
  node.append(el("span", "₽", "cur"));
  return node;
}

function rub(value) { return price.format(value) + "\u00a0₽"; }
function capitalized(text) { return text.charAt(0).toLocaleUpperCase("ru") + text.slice(1); }
function counted(value, one, few, many) {
  return price.format(value) + " " + ({one, few}[plurals.select(value)] || many);
}
function day(value) { return value ? month.format(new Date(value + "T10:00:00+03:00")) : ""; }
function paidOn(value) { return month.format(value * 1000); }
function at(value) { return value == null ? "" : instant.format(value * 1000) + " МСК"; }
function shopName(data, id) { return data.shops[id] || id || "Магазин"; }
function patientName(plan) { return plan?.patient?.trim() || "Пациент без имени"; }

function details(title, description) {
  const node = el("span");
  node.append(el("b", title), el("span", description, "sub"));
  return node;
}

function message(id, text = "") {
  const node = get(id);
  node.textContent = text;
  node.hidden = !text;
}

async function request(path, data) {
  let response;
  if (preview) path += (path.includes("?") ? "&" : "?") + "demo=1";
  try {
    response = await fetch(endpoint + path, data === undefined ? {cache: "no-store"} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    });
  } catch {
    throw new Error("Связь прервалась. Обновите кабинет.");
  }
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) {
    const error = new Error(typeof body?.detail === "string" ? body.detail : "Запрос не выполнен. Попробуйте ещё раз.");
    error.status = response.status;
    throw error;
  }
  return body;
}

async function act(button, path, body, done = "") {
  if (changing) return;
  changing = true;
  button.disabled = true;
  message("error");
  try {
    const result = await request(path, body);
    message("status", typeof done === "function" ? done(result) : done);
    if (loading) await loading;
    await refresh();
  } catch (error) {
    message("error", error.message);
  } finally {
    button.disabled = false;
    changing = false;
  }
}

function button(label, path, body, done, secondary = false) {
  const node = el("button", label, secondary ? "btn ghost s" : "btn main s");
  node.type = "button";
  node.disabled = preview;
  node.addEventListener("click", () => act(node, path, typeof body === "function" ? body() : body, done));
  return node;
}

function list(nodes, empty = "Пока нет записей") {
  if (!nodes.length) return el("p", empty, "muted");
  const ul = el("ul", "", "rows plain");
  ul.append(...nodes.map(node => {
    const li = el("li");
    li.append(node);
    return li;
  }));
  return ul;
}

function update(id, state, draw) {
  const serialized = JSON.stringify(state);
  if (cached.get(id) === serialized) return;
  cached.set(id, serialized);
  get(id).replaceChildren(...draw());
}

function renderMoney(data) {
  const {economics: e, workload} = data;
  const reports = Object.values(workload);
  const waiting = reports.reduce((total, report) => total + report.waiting_patients, 0);
  const actions = reports.reduce((total, report) => total + report.automatic_actions, 0);
  const paymentNote = counted(e.payments, "оплата", "оплаты", "оплат")
    + " по " + counted(e.paid_plans, "плану", "планам", "планам");
  update("money", [e, waiting, actions], () => [
    [`Получено за ${e.days} дней`, rub(e.received), paymentNote],
    ["Ждём по планам", rub(e.waiting), counted(waiting, "пациент ждёт", "пациента ждут", "пациентов ждут") + " следующий этап"],
    ...(e.deferred ? [["Вернулись после «подумаю»", price.format(e.returned_after_deferral), "Оплатили первый платёж", "из " + price.format(e.deferred)]] : []),
    ["Помощник сделал сам", price.format(actions), "Сообщения, сверки, чеки, напоминания",
      {one: "действие", few: "действия", many: "действий"}[plurals.select(actions)]]
  ].map(([label, value, note, unit]) => {
    const fig = el("div", "", "seller-tile");
    const dd = el("dd", value, "seller-value");
    if (unit) dd.append(" ", el("small", unit));
    fig.append(el("dt", label), dd, el("dd", note, "cap"));
    return fig;
  }));
  message("economics", data.training_data && !preview ? "Учебные данные" : "");
}

function renderWorkload(data) {
  const shops = Object.keys(data.workload);
  get("workload").hidden = !shops.length;
  if (!shops.length) return;
  const select = get("workload-shop");
  const selected = select.value || (shops.includes("quiet") ? "quiet" : shops[0]);
  const form = get("workload-form");
  update("workload-shop", [shops, data.shops], () => shops.map(shop => {
    const option = el("option", shopName(data, shop));
    option.value = shop;
    option.selected = shop === selected;
    return option;
  }));
  get("workload-picker").hidden = shops.length < 2;
  get("workload-edit").hidden = embedded || preview || Boolean(chat);
  function draw() {
    const report = data.workload[select.value];
    update("workload-counts", report.counts, () => Object.entries(workloadActions).map(([key, [label]]) => {
      const item = el("div");
      item.append(el("dt", label), el("dd", price.format(report.counts[key])));
      return item;
    }));
    get("workload-value").textContent =
      (report.returned_patients ? `Вернулись после «подумаю»: ${price.format(report.returned_patients)} пациентов, оплачено ${rub(report.returned_paid)} · ` : "")
      + `Ждём по планам: ${rub(report.waiting)}`;
    get("workload-total").textContent = `Сделано без администратора: ${price.format(report.automatic_actions)} действий`;
    update("workload-fields", [select.value, report.minutes], () => Object.entries(report.minutes).map(([key, value]) => {
      const [wrapper, input] = field(workloadActions[key][1], "number", value);
      input.name = key;
      input.min = 0;
      input.max = 1440;
      return wrapper;
    }));
  }
  select.onchange = draw;
  form.onsubmit = event => {
    event.preventDefault();
    const minutes = Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, Number(value)]));
    act(event.submitter, "/workload/" + encodeURIComponent(select.value), minutes, "Минуты сохранены.");
  };
  draw();
}

function field(label, type, value) {
  const wrapper = el("label", label, "seller-stage");
  const input = el("input", "", "seller-input");
  input.type = type;
  input.value = value;
  input.required = true;
  wrapper.append(input);
  return [wrapper, input];
}

function renderAssistant(data) {
  const shops = Object.keys(data.shops);
  const select = get("assistant-shop");
  get("assistant").hidden = embedded || preview || Boolean(chat) || !shops.length;
  if (get("assistant").hidden) return;
  get("assistant-picker").hidden = shops.length < 2;
  update("assistant-shop", data.shops, () => shops.map(shop => {
    const option = el("option", shopName(data, shop));
    option.value = shop;
    option.selected = shop === select.value;
    return option;
  }));
}

function setupAssistant() {
  const select = get("assistant-shop");
  const answer = get("assistant-answer");
  const confirm = get("assistant-confirm");
  select.addEventListener("change", () => {
    answer.replaceChildren();
    confirm.replaceChildren();
  });
  get("assistant-form").addEventListener("submit", async event => {
    event.preventDefault();
    const submit = event.submitter;
    const text = get("assistant-text").value.trim();
    if (submit.disabled || !select.value || !text) return;
    const path = "/assistant/" + encodeURIComponent(select.value);
    select.disabled = submit.disabled = true;
    answer.textContent = "Проверяем…";
    confirm.replaceChildren();
    try {
      const result = await request(path, {text});
      answer.replaceChildren(...result.text.split("\n").map(line => el("p", line)));
      if (result.refund) {
        confirm.append(button("Подтвердить возврат", path + "/refund/" + result.refund, {}, response => {
          confirm.replaceChildren(el("p", refundStates[response.status] || "Возврат в обработке."));
          return "";
        }));
      }
    } catch (error) {
      answer.textContent = error.message;
    } finally {
      select.disabled = submit.disabled = false;
    }
  });
}

function refundTask(data, item, secondary) {
  const li = el("li", "", "seller-refund-row");
  const form = el("form", "", "seller-refund");
  form.dataset.keep = "true";
  const paid = item.paid_cents || item.amount;
  const used = item.used_cents || 0;
  let text = `Оплачено ${rub(paid / 100)}.`;
  if (used) text += ` Уже возвращено или в обработке ${rub(used / 100)}.`;
  const order = data.orders.find(order => order.id === item.order_id);
  const plan = data.issued_plans.find(plan => plan.chat_id === order?.chat_id);
  const description = details("Возврат · " + patientName(plan),
    [plan?.service || order?.name, item.explanation, text].filter(Boolean).join(" "));
  const inputs = el("div", "", "seller-refund-inputs");
  const fields = (item.expenses || []).map(expense => {
    const [label, input] = field(`${expense.name}. Фактические расходы, до ${rub(expense.limit_cents / 100)}`, "number", "0");
    input.min = "0";
    input.max = (expense.limit_cents / 100).toFixed(2);
    input.step = "0.01";
    input.disabled = preview;
    inputs.append(label);
    return [expense.name, input];
  });
  const sum = el("output", "", "seller-amount");
  const send = el("button", "", secondary ? "btn ghost" : "btn main");
  send.type = "submit";
  send.disabled = preview;
  const cents = () => Object.fromEntries(fields.map(([name, input]) => [name, Math.round(input.valueAsNumber * 100) || 0]));
  const refundCents = expenses => Math.max(0, paid - used - Object.values(expenses).reduce((a, b) => a + b, 0));
  const recompute = () => {
    const total = refundCents(cents());
    sum.textContent = rub(total / 100);
    send.textContent = total ? "Подтвердить возврат" : "Подтвердить расчёт";
  };
  form.addEventListener("input", recompute);
  form.addEventListener("submit", event => {
    event.preventDefault();
    const expenses = cents();
    act(send, "/refunds/" + item.id + "/approve" + scope, {
      cents: refundCents(expenses), expenses: fields.length ? expenses : null
    }, ({status}) => ({
      succeeded: "Возврат проведён.", no_refund: "Расходы подтверждены. К возврату 0 ₽."
    }[status] || "Расчёт подтверждён."));
  });
  recompute();
  form.append(description, sum, send);
  if (fields.length) form.append(inputs);
  li.append(form);
  return li;
}

function renderQueue(data) {
  const refunds = data.refunds.filter(item => item.status === "proposed");
  const handoffs = data.handoffs.filter(row => (row.reviewable || row.needs_response) && row.reviewed_at == null);
  const waiting = data.orders.filter(order => order.waiting_for_link && order.decline_summary);
  const count = refunds.length + data.approvals.length + handoffs.length + waiting.length;
  get("queue-count").textContent = price.format(count);
  update("queue", [refunds, data.approvals, handoffs, data.shops, data.issued_plans, data.orders], () => {
    const rows = refunds.map((item, index) => refundTask(data, item, index > 0));
    for (const item of data.approvals) {
      const row = el("li", "", "acts");
      const [category, label] = labels[item.kind];
      const order = data.orders.find(order => order.id === item.id);
      const plan = data.issued_plans.find(plan => plan.chat_id === order?.chat_id);
      const treatment = plan?.service || data.orders.find(order => order.id === item.plan_id)?.name || "Лечение";
      let description;
      if (item.kind === "stage") {
        const stage = item.name.replace(/^Остаток за этап «(.+)»$/u, "$1");
        const date = day(item.service_day);
        const time = item.service_time ? ` в ${item.service_time}` : "";
        description = details(`${patientName(plan)}, ${treatment}: ${stage} ${date}${time}.`,
          "Подтвердите, что приём состоится");
      } else {
        const text = [treatment, category, at(item.due)];
        description = details(patientName(plan), text.filter(Boolean).join(" · "));
      }
      row.append(description, amount(item.amount, "seller-amount"),
        button(label, "/approvals/" + item.id + scope, {kind: item.kind}, "Подтверждение сохранено.", rows.length > 0));
      rows.push(row);
    }
    for (const item of handoffs) {
      const row = el("li", "", "acts");
      const plan = data.issued_plans.find(plan => plan.chat_id === item.chat_id);
      const order = data.orders.find(order => order.id === item.order_id);
      const description = [plan?.service || order?.name, order ? rub(order.amount) : "", at(item.created),
        item.reason, item.detail].filter(Boolean).join(" · ");
      row.append(details(patientName(plan), description),
        el("span"), button(item.needs_response ? "Вопрос разобран" : "Отметить проверенным",
          "/handoffs/" + item.id + "/review" + scope, item.needs_response ? {version: item.review_version} : {},
          item.needs_response ? "Вопрос отмечен разобранным." : "Отмечено проверенным.", rows.length > 0));
      rows.push(row);
    }
    for (const order of waiting) rows.push(el("li", order.decline_summary));
    if (rows.length) return rows;
    return [el("li", "Сейчас действий нет", "muted")];
  });
}

function planNode(order, isNext, waiting) {
  const paid = order.verified_at != null;
  const declined = order.declined_at != null;
  const state = paid ? "paid" : declined || order.status === "canceled" ? "fail" : isNext ? "next" : "";
  let when;
  if (paid) {
    const method = {fallback: " по запасной ссылке", auto: " с сохранённой карты",
      retry: " с сохранённой карты"}[order.paid_mode] || "";
    when = "Оплачен " + paidOn(order.verified_at) + method;
  } else if (declined) {
    const until = order.retry_due != null && waiting ? ", место держим до " + paidOn(order.retry_due) : "";
    when = "Банк отказал " + paidOn(order.declined_at) + until;
  } else if (order.status === "canceled") {
    when = "Платёж отменён";
  } else if (order.due != null) {
    when = paidOn(order.due);
    if (order.service_day) when += " · Услуга " + day(order.service_day);
    if (order.automatic) when += " · С сохранённой карты по согласию";
  } else {
    when = "Ждём первую оплату";
  }
  const node = el("li", "", state);
  node.append(amount(order.amount, "pl-sum"),
    el("span", order.plan_id ? capitalized(order.name || "Доплата") : "Первый платёж", "pl-what"),
    el("span", when, "pl-when"));
  return node;
}

function planBadge(text, tone) {
  const badge = el("span", "", "tag " + tone);
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  icon.setAttribute("class", "i");
  icon.setAttribute("aria-hidden", "true");
  use.setAttribute("href", {ok: "#seller-check", bad: "/static/icons.svg#close", wait: "#seller-clock"}[tone]);
  icon.append(use);
  badge.append(icon, text);
  return badge;
}

function planRow({patient, doctor, service, total, stages, failedAt, label, tone, next, actions}) {
  const row = el("tr");
  row.setAttribute("role", "row");
  const who = details(patient, doctor);
  const bar = el("div", "", "bar");
  bar.setAttribute("aria-hidden", "true");
  stages.forEach((paid, index) => bar.append(el("i", "", paid ? "ok" : index === failedAt ? "bad" : "")));
  const progress = el("div", "", "bar-cell");
  if (stages.length) progress.append(bar);
  progress.append(el("span", `${stages.filter(Boolean).length} из ${stages.length}`, "cap"));
  const cells = [
    ["Пациент", who, "seller-who"], ["Лечение", capitalized(service)],
    ["Сумма", amount(total, "seller-amount"), "r"], ["Этапы", progress],
    ["Состояние", planBadge(label, tone)], ["Что дальше", next]
  ];
  for (const [heading, content, className] of cells) {
    const cell = el("td", "", className);
    cell.setAttribute("role", "cell");
    cell.dataset.label = heading;
    cell.append(content);
    row.append(cell);
  }
  if (actions) row.lastElementChild.append(actions);
  return row;
}

function renderPlans(data) {
  update("plans", [data.plans, data.issued_plans, data.orders, data.fulfillable, data.approvals, data.shops,
    data.issued_plans.map(plan => plan.expires <= data.now)], () => {
    const byChat = new Map(data.issued_plans.filter(plan => plan.chat_id).map(plan => [plan.chat_id, plan]));
    const linked = new Set(data.plans.map(plan => plan.chat_id));
    const orders = new Map();
    for (const order of data.orders) {
      const id = order.plan_id || order.id;
      if (!orders.has(id)) orders.set(id, []);
      orders.get(id).push(order);
    }
    const rows = data.plans.map(plan => {
      const related = orders.get(plan.id).sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
      const first = related[0];
      const next = related.find(order => order.verified_at == null);
      const declined = plan.status === "active" && next?.declined_at != null;
      const stages = plan.stage_payments;
      const completed = stages.filter(Boolean).length;
      const info = byChat.get(plan.chat_id);
      let label = "Ждём первую оплату";
      let tone = "wait";
      let nextText = "Ждём оплату";
      if (plan.status !== "active") {
        label = {cancel_requested: "Отмена на рассмотрении", canceled: "Отменён"}[plan.status] || "На проверке";
        nextText = plan.status === "canceled" ? "Платежи остановлены" : "Проверка сотрудником";
      } else if (declined) {
        label = "Банк отказал";
        tone = "bad";
        nextText = next.waiting_for_link ? "Ждём оплату по ссылке" : "Проверка сотрудником";
      } else if (next?.status === "canceled" || next?.status === "stopped") {
        label = next.status === "canceled" ? "Платёж отменён" : "Оплата приостановлена";
        tone = next.status === "canceled" ? "bad" : "wait";
        nextText = "Проверка сотрудником";
      } else if (!next) {
        label = "Оплачено всё";
        tone = "ok";
        nextText = "Платежи завершены";
      } else if (first.verified_at != null) {
        label = related.filter(order => order.verified_at != null).length === 1
          ? "Первый платёж получен" : `Оплачено ${completed} из ${stages.length}`;
        tone = "ok";
        nextText = data.approvals.some(item => item.id === next.id) ? "Ждём подтверждения" :
          `${next.automatic ? "Списание" : "Платёж"} ${rub(next.amount)} · ${paidOn(next.due)}`;
      }

      const timeline = el("details", "", "seller-plan-details");
      timeline.append(el("summary", "График оплат", "link"));
      const line = el("ol", "", "pline");
      line.setAttribute("aria-label", "Платежи по плану");
      line.append(...related.map(order => planNode(order, order === next, plan.status === "active")));
      timeline.append(line);
      const actions = document.createDocumentFragment();
      actions.append(timeline);
      for (const item of data.fulfillable.filter(x => x.plan_id === plan.id)) {
        const done = button("Отметить оказанным: " + item.name, "/approvals/" + item.id + scope,
                            {kind: "fulfilled"}, "Этап отмечен оказанным.", true);
        done.classList.add("seller-stage");
        actions.append(done);
      }
      return [first.created, planRow({
        patient: patientName(info),
        doctor: info?.doctor ? "врач " + info.doctor : shopName(data, plan.shop),
        service: info?.service || first.name || "План оплаты",
        total: related.reduce((sum, order) => sum + order.amount, 0), stages, label, tone,
        failedAt: tone === "bad" ? next?.stage_index ?? stages.indexOf(false) : -1,
        next: nextText, actions
      })];
    });
    for (const plan of data.issued_plans) {
      if (linked.has(plan.chat_id)) continue;
      const expired = plan.expires <= data.now;
      const closed = expired || plan.stopped;
      rows.push([plan.created, planRow({
        patient: patientName(plan),
        doctor: plan.doctor ? "врач " + plan.doctor : shopName(data, plan.shop),
        service: plan.service || "План лечения", total: plan.total ?? 0,
        stages: Array(plan.stages ?? 0).fill(false), label: closed ? "Закрыт" : "Ждём ответа", tone: "wait",
        next: plan.stopped ? "Сообщения остановлены" : expired ? "Срок ссылки истёк" :
          plan.chat_id ? "Ждём первую оплату" : "Ссылка ещё не открыта"
      })]);
    }
    get("plans-count").textContent = price.format(rows.length);
    if (rows.length) return rows.sort(([a], [b]) => b - a).map(([, row]) => row);
    const row = el("tr", "", "seller-empty");
    row.setAttribute("role", "row");
    const cell = el("td", "Пока нет планов", "muted");
    cell.setAttribute("role", "cell");
    cell.colSpan = 6;
    row.append(cell);
    return [row];
  });
}

function renderLog(data) {
  const counts = data.journal;
  get("log-caption").textContent = [
    counted(counts.payments, "оплата", "оплаты", "оплат"), counted(counts.refunds, "возврат", "возврата", "возвратов"),
    counted(counts.receipts, "чек", "чека", "чеков")
  ].join(", ");
  update("log", [data.mcp_log, data.usage, data.money.returned], () => {
    const u = data.usage;
    const count = u.usd == null ? "Тариф не задан" : (u.estimated ? "≈ " : "") + u.usd + " USD";
    const note = el("p", `Возвращено ${rub(data.money.returned)} · ${u.calls} вызовов · ${u.input} входных и ${u.output} выходных токенов · ${count}` +
      (u.unavailable ? ` · Без статистики: ${u.unavailable}` : ""), "muted small");
    if (!data.mcp_log.length) return [note, el("p", "Пока нет записей", "muted")];
    const wrapper = el("div", "", "seller-table");
    const table = el("table", "", "t");
    const head = table.createTHead().insertRow();
    for (const title of ["Время", "Инструмент", "Причина и правило", "Итог"]) {
      const heading = el("th", title);
      heading.scope = "col";
      head.append(heading);
    }
    const body = table.createTBody();
    for (const item of data.mcp_log) {
      const row = body.insertRow();
      const last = item.repeats > 1 ? `×${item.repeats}, последний вызов в ${clock.format(item.last_at * 1000)}` : "";
      const story = item.chain || [item.label, item.why, item.rule,
        item.mandate_id ? "По полномочию №" + item.mandate_id : ""]
        .filter(Boolean).join(" · ");
      const reason = [item.source, item.method, story].filter(Boolean).join(" · ");
      const context = el("td", item.payment_summary || reason);
      if (item.payment_id) {
        const extra = el("details");
        extra.append(el("summary", "Подробности"), el("span", "Номер платежа " + item.payment_id, "sub"));
        if (item.payment_summary && reason) extra.append(el("span", reason, "sub"));
        context.append(extra);
      }
      row.append(el("td", clock.format(item.created * 1000), "muted"), el("td", item.tool || "решение", "mono"),
        context, el("td", [results[item.result] || item.result, last].filter(Boolean).join(" · "), "r"));
    }
    wrapper.append(table);
    return [note, wrapper];
  });
}

function renderModelConversations(report) {
  update("model-conversations", report, () => {
    const stats = el("dl", "", "figs");
    const kopeks = value => value == null ? "Нет данных" : price.format(value) + " коп.";
    for (const [label, value] of [
      ["Разговоров", price.format(report.conversations)],
      ["Токенов в среднем", price.format(report.average_tokens)],
      ["Цена разговора в среднем", kopeks(report.average_kopeks)]
    ]) {
      const item = el("div", "", "fig");
      item.append(el("dt", label, "muted small"), el("dd", value, "num m"));
      stats.append(item);
    }
    if (!report.latest.length) return [stats, el("p", "Пока нет разговоров", "muted")];
    const wrap = el("div", "", "seller-table");
    const table = el("table", "", "t");
    const head = table.createTHead().insertRow();
    for (const label of ["Когда", "Итог", "Вызовы", "Токены на вход", "Токены на выход", "Цена"]) {
      const heading = el("th", label);
      heading.scope = "col";
      head.append(heading);
    }
    const labels = {paid: "Оплатил", handoff: "Передан человеку", left: "Ушёл", active: "В работе"};
    const body = table.createTBody();
    for (const item of report.latest) {
      const row = body.insertRow();
      const when = item.created ? instant.format(new Date(item.created)) + " МСК" : "Нет данных";
      for (const value of [when, labels[item.outcome], item.calls, item.input, item.output, kopeks(item.kopeks)]) {
        row.append(el("td", typeof value === "number" ? price.format(value) : value));
      }
    }
    wrap.append(table);
    return report.unpriced ? [
      stats, wrap, el("p", "Без данных о цене · " + report.unpriced, "muted small")
    ] : [stats, wrap];
  });
}

function partEditor(part) {
  const fold = el("details", "", "seller-stage");
  fold.append(el("summary", "Изменить сумму или дату", "link"));
  const form = el("form", "", "seller-edit");
  form.dataset.keep = "true";
  const [amountLabel, amountInput] = field("Сумма в рублях", "number", part.amount);
  amountInput.min = "1";
  amountInput.step = "1";
  const localDate = new Date(part.due * 1000 + 10800000).toISOString().slice(0, 16);
  const [dueLabel, due] = field("Дата и время оплаты по Москве", "datetime-local", localDate);
  const [dayLabel, date] = field("День оказания услуги", "date", part.service_day);
  const send = el("button", "Сохранить новые условия", "btn s");
  send.type = "submit";
  for (const control of [amountInput, due, date, send]) control.disabled = preview;
  form.addEventListener("submit", event => {
    event.preventDefault();
    act(send, "/installments/" + part.id + "/amend" + scope, {
      amount: amountInput.valueAsNumber, due: Date.parse(due.value + ":00+03:00") / 1000, service_day: date.value
    }, "Условия изменены. Для списания понадобится новое согласие пациента.");
  });
  form.append(amountLabel, dueLabel, dayLabel, send);
  fold.append(form);
  return fold;
}

function renderSecondary(data) {
  const {model_rub: cost, days} = data.economics;
  get("model-caption").textContent = (cost === null ? "Цена неизвестна" : rub(cost)) + ` за ${days} дней`;
  renderModelConversations(data.model_conversations);
  renderLog(data);
  update("parts", [data.installments, data.shops], () => [list(data.installments.map(part => {
    const node = el("span");
    const confirmed = part.stage_confirmed ? "Готовность подтверждена" : "Готовность ждёт подтверждения";
    node.append(details(part.name, [shopName(data, part.shop), rub(part.amount), at(part.due), confirmed].join(" · ")),
      partEditor(part));
    return node;
  }), "Предстоящих доплат пока нет")]);
  update("history", [data.refunds, data.handoffs, data.shops], () => {
    const refunds = data.refunds.filter(item => item.status !== "proposed").map(item => details(
      `${shopName(data, item.shop)} · ${rub(item.amount / 100)} · ${refundStates[item.status] || "На проверке"}`,
      item.explanation || "Расчёт возврата"));
    const handoffs = data.handoffs.filter(item => !(item.reviewable || item.needs_response) || item.reviewed_at != null).map(item =>
      details(item.payment_summary || item.reason,
        [item.detail, at(item.created), item.reviewed_at != null ?
          (item.needs_response ? "Вопрос разобран" : "Проверено") : ""].filter(Boolean).join(" · ")));
    return [list([...refunds, ...handoffs])];
  });
  update("objections", data.objections, () => {
    const counts = new Map();
    for (const name of data.objections) counts.set(name, (counts.get(name) || 0) + 1);
    return [list([...counts].sort((a, b) => b[1] - a[1]).map(([name, n]) => el("span", name + " · " + n)))];
  });
  update("summary", [data.summary, data.notifications, data.shops], () => {
    const s = data.summary;
    const text = s ? `Вчера получили ${rub(s.received)}, вернули ${rub(s.returned)}. Отказов банка ${s.refusals}. Сегодня ждём ${rub(s.waiting)}. На подтверждении ${s.approvals}.`
      : "Сводка появится после расчёта.";
    const items = data.notifications.filter(item => item.kind !== "summary")
      .map(item => el("span", [at(item.created), shopName(data, item.shop), item.text].join(" · ")));
    return [el("h3", "Утренняя сводка", "h3"), el("p", text), el("h3", "Последние уведомления", "h3"), list(items)];
  });
  get("demo").hidden = !data.demo;
  if (!data.demo) return;
  const available = new Set(data.installments.map(part => part.plan_id));
  const plans = data.plans.filter(plan => available.has(plan.id));
  const chosen = get("demo-controls").querySelector("input:checked")?.value;
  update("demo-controls", [Math.floor(data.now / 60), plans, data.issued_plans, data.orders], () => {
    const now = el("p", at(data.now), "muted small");
    const options = el("fieldset");
    options.append(el("legend", "План для перемотки"));
    for (const plan of [null, ...plans]) {
      const id = plan?.id || "";
      const issued = data.issued_plans.find(item => item.chat_id === plan?.chat_id);
      const treatment = issued?.service || data.orders.find(item => item.id === id)?.name || "Лечение";
      const label = plan ? `${patientName(issued)} · ${treatment} · ${day(plan.slot)}` : "Ближайшая доплата";
      const row = el("label", "", "seller-stage");
      const input = el("input");
      input.type = "radio";
      input.name = "seller-demo-plan";
      input.value = id;
      input.checked = (chosen || "") === id;
      row.append(input, " " + label);
      options.append(row);
    }
    const selected = () => options.querySelector("input:checked")?.value || null;
    const actions = el("p", "", "seller-actions");
    for (const [label, to] of [["На завтра", "tomorrow"], ["К напоминанию", "reminder"], ["К списанию", "due"]]) {
      actions.append(button(label, "/time", () => ({to, plan: selected()}), "Учебные часы обновлены.", true));
    }
    actions.append(
      button("Обрыв связи", "/demo/drop", () => ({plan: selected()}), "Ответ на следующее автосписание потеряется после записи платежа.", true),
      button("Карта откажет", "/demo/decline", {}, "Следующее автосписание будет отклонено.", true),
      button("Сбросить показ", "/demo/reset", {}, "Учебные планы обновлены.", true)
    );
    return plans.length ? [now, options, actions] : [now, actions];
  });
}

function renderScene(data) {
  if (!data.scene) throw new Error("Не удалось получить учебный план. Обновите страницу.");
  const stopped = ["cancel_requested", "canceled"].includes(data.plan_status);
  message("clinic", data.clinic);
  get("scene-patient").textContent = data.patient;
  get("scene-description").textContent = [capitalized(data.service), data.doctor && "Врач " + data.doctor,
    "Дата учебной сцены: " + day(data.date)].filter(Boolean).join(" · ");
  message("scene-state", {canceled: "План отменён. Дальнейшие платежи остановлены.",
    cancel_requested: "Клиника рассматривает отмену плана. Платежи приостановлены."}[data.plan_status] || "");
  update("scene-money", [data.received, data.total, data.remaining, data.refunded, data.plan_status], () => {
    const values = [[stopped ? "Ранее получено" : "Получено по плану", data.received],
      [data.plan_status === "canceled" ? "План до отмены" : "План целиком", data.total]];
    if (!stopped && data.remaining != null) values.push(["Осталось по плану", data.remaining]);
    if (data.refunded) values.push(["Возвращено", data.refunded]);
    return values.map(([label, value]) => {
      const tile = el("div", "", "seller-tile");
      tile.append(el("dt", label), el("dd", rub(value), "seller-value"));
      return tile;
    });
  });
  update("scene-stages", data.stages, () => data.stages.map(stage =>
    el("li", stage.name + " · " + day(stage.date))));
  update("scene-payments", [data.payments, data.plan_status], () => data.payments.map(payment => {
    const row = el("li", "", payment.paid_at ? "paid" : "");
    const state = payment.paid_at ? "Оплачено " + month.format(new Date(payment.paid_at))
      : {canceled: "Платёж отменён", cancel_requested: "Оплата приостановлена"}[data.plan_status]
        || {canceled: "Платёж отменён", stopped: "Оплата остановлена", succeeded: "Проверяем оплату"}[payment.status]
        || (payment.due ? "К оплате до " + day(payment.due) : "По плану врача");
    row.append(el("span", payment.name, "pl-what"), amount(payment.amount, "pl-sum"),
      el("span", state + (payment.refunded ? " · Возвращено " + rub(payment.refunded) : ""), "pl-when"));
    return row;
  }));
  get("scene-empty").hidden = Boolean(data.payments.length);
  get("scene").hidden = false;
}

function render(data) {
  if (scenePreview) return renderScene(data);
  const exhausted = data.model_daily_exhausted || [];
  message("model-limit", exhausted.map(id => shopName(data, id) + " · потолок на сегодня исчерпан").join(". "));
  renderWorkload(data);
  renderAssistant(data);
  renderMoney(data);
  get("followup-box").hidden = !data.followup;
  if (data.followup) {
    const {reasons, returned, contacted} = data.followup;
    update("followup", reasons, () => Object.entries({
      expensive: "Дорого", scared: "Страшно", no_time: "Нет времени", other: "Другое",
    }).map(([reason, label]) => {
      const item = el("div");
      item.append(el("dt", label), el("dd", price.format(reasons[reason] || 0)));
      return item;
    }));
    message("followup-returned", `Вернулись после сообщения помощника: ${price.format(returned)} из ${price.format(contacted)}`);
  }
  renderQueue(data);
  renderPlans(data);
  if (!embedded) {
    renderSecondary(data);
    const shops = Object.values(data.shops);
    const canIssue = !preview && !chat && shops.length > 0;
    get("treatment-link").hidden = get("treatment-nav").hidden = !canIssue;
    message("clinic", shops.length === 1 ? shops[0] : "Все клиники");
    get("clinic").title = get("clinic").textContent;
    const telegramSection = get("telegram");
    if (!preview && !chat && telegramSection.hidden && Object.keys(data.shops).length) {
      showTelegramIntegration(telegramSection, null, data.shops);
    }
  }
  get("dashboard").hidden = false;
}

function refresh() {
  if (loading) return loading;
  loading = request(viewScope).then(data => {
    render(data);
    if (scenePreview) message("error");
    get("login-link").hidden = true;
  }).catch(error => {
    message("error", error.message);
    if (!embedded && !scenePreview && get("dashboard").hidden) get("login-link").hidden = false;
  }).finally(() => { loading = null; });
  return loading;
}

if (isLogin) {
  document.body.classList.add("seller-signin");
  get("login").hidden = false;
  get("login").querySelector("form").addEventListener("submit", async event => {
    event.preventDefault();
    const submit = event.submitter;
    if (submit.disabled) return;
    submit.disabled = true;
    message("error");
    message("status", "Проверяем пароль…");
    try {
      await request("/session", {key: get("key").value});
      location.assign("/seller");
    } catch (error) {
      message("error", error.message);
      submit.disabled = false;
      message("status");
    }
  });
} else {
  document.body.classList.toggle("seller-embed", embedded);
  setupAssistant();
  get("heading").hidden = get("nav").hidden = embedded;
  if (scenePreview) get("heading").querySelector("h1").textContent = "Кабинет учебной сцены";
  get("connect-nav").hidden = preview;
  get("nav").querySelector('[aria-current="page"]').href = "/seller" + location.search;
  if (shop && !chat) {
    const issueLink = "/seller/plan?" + new URLSearchParams({shop});
    get("treatment-link").href = get("treatment-nav").href = issueLink;
  }
  get("switch").hidden = preview;
  get("switch").addEventListener("click", async event => {
    try {
      event.currentTarget.disabled = true;
      await request("/session/clear", {});
      location.assign("/seller/login");
    } catch (error) {
      get("switch").disabled = false;
      message("error", error.message);
    }
  });
  get("refresh").addEventListener("click", () => {
    message("error");
    refresh();
  });
  message("status", "Загружаем оплаты и планы…");
  refresh().then(() => message("status", scenePreview
    ? "Тот же учебный пациент и оплаты, что на странице показа. Только просмотр."
    : preview ? "Учебный кабинет для просмотра" : ""));
  setInterval(() => {
    if (!document.hidden && !changing && !loading && !document.activeElement?.closest("form[data-keep]")) {
      refresh();
    }
  }, 7000);
}
