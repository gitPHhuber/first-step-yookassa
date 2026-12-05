"use strict";

const get = id => document.getElementById("seller-" + id);
const query = new URLSearchParams(location.search);
const embedded = query.get("embed") === "1";
const chat = query.get("chat");
const scope = chat ? "?" + new URLSearchParams({chat}) : "";
const endpoint = "/api/seller";
const isLogin = location.pathname === "/seller/login";
const price = new Intl.NumberFormat("ru", {maximumFractionDigits: 2});
const month = new Intl.DateTimeFormat("ru", {day: "numeric", month: "long", timeZone: "Europe/Moscow"});
const clock = new Intl.DateTimeFormat("ru", {hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Europe/Moscow"});
const instant = new Intl.DateTimeFormat("ru", {day: "numeric", month: "long", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow"});
const cached = new Map();
let loading;
let changing = false;

const labels = {
  stage: ["Готовность этапа", "Подтвердить готовность"],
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
  error: "Ошибка", started: "Запрос отправлен", ok: "Выполнено", paid: "Оплачено"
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
function short(id) { return (id || "").slice(0, 8); }
function day(value) { return value ? month.format(new Date(value + "T10:00:00+03:00")) : ""; }
function paidOn(value) { return month.format(value * 1000); }
function at(value) { return value == null ? "" : instant.format(value * 1000) + " МСК"; }
function shopName(data, id) { return data.shops[id] || id || "Магазин"; }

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
  const node = el("button", label, secondary ? "btn ghost s" : "btn s");
  node.type = "button";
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
  update("money", data.money, () => [
    ["Получено", data.money.received], ["Ждём за 30 дней", data.money.waiting], ["Возвращено", data.money.returned]
  ].map(([label, total]) => {
    const fig = el("div", "", "fig");
    const dd = el("dd");
    dd.append(amount(total, "num"));
    fig.append(el("dt", label), dd);
    return fig;
  }));
  update("economics", [data.economics, data.training_data], () => {
    const e = data.economics;
    const cost = e.model_rub === null ? "нет данных" : rub(e.model_rub);
    const line = el("span", `За ${e.days} дней · Планов с оплатой ${e.paid_plans} · Получено ${rub(e.received)} · Модель ${cost}`);
    return data.training_data ? [el("span", "Учебные данные", "tag"), line] : [line];
  });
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

function refundTask(data, item) {
  const li = el("li");
  const form = el("form", "", "seller-edit");
  form.dataset.keep = "true";
  const paid = item.paid_cents || item.amount;
  const used = item.used_cents || 0;
  let text = `Платёж № ${short(item.order_id)} · Оплачено ${rub(paid / 100)}.`;
  if (used) text += ` Уже возвращено или в обработке ${rub(used / 100)}.`;
  form.append(
    el("span", "Возврат · " + shopName(data, item.shop), "muted small"),
    details(item.explanation || "Расчёт возврата", text)
  );
  const fields = (item.expenses || []).map(expense => {
    const [label, input] = field(`${expense.name}. Фактические расходы, до ${rub(expense.limit_cents / 100)}`, "number", "0");
    input.min = "0";
    input.max = (expense.limit_cents / 100).toFixed(2);
    input.step = "0.01";
    form.append(label);
    return [expense.name, input];
  });
  const sum = el("output");
  const send = el("button", "", "btn s");
  send.type = "submit";
  const cents = () => Object.fromEntries(fields.map(([name, input]) => [name, Math.round(input.valueAsNumber * 100) || 0]));
  const refundCents = expenses => Math.max(0, paid - used - Object.values(expenses).reduce((a, b) => a + b, 0));
  const recompute = () => {
    const total = refundCents(cents());
    sum.textContent = "К возврату " + rub(total / 100);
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
  form.append(sum, send);
  li.append(form);
  return li;
}

function renderQueue(data) {
  const refunds = data.refunds.filter(item => item.status === "proposed");
  const handoffs = data.handoffs.filter(row => row.reviewable && row.reviewed_at == null);
  const count = refunds.length + data.approvals.length + handoffs.length;
  get("queue-count").textContent = count || "";
  update("queue", [refunds, data.approvals, handoffs, data.shops], () => {
    const rows = refunds.map(item => refundTask(data, item));
    for (const item of data.approvals) {
      const row = el("li", "", "acts");
      const [category, label] = labels[item.kind];
      const text = [shopName(data, item.shop), category, at(item.due)];
      if (item.kind === "stage") text.push("Этап можно начать после оплаты.");
      row.append(details(item.name, text.filter(Boolean).join(" · ")), amount(item.amount),
        button(label, "/approvals/" + item.id + scope, {kind: item.kind}, "Подтверждение сохранено."));
      rows.push(row);
    }
    for (const item of handoffs) {
      const row = el("li", "", "acts");
      const reference = item.order_id ? "Платёж " + short(item.order_id) : "Чат " + short(item.chat_id);
      row.append(details(item.reason, `Нужна проверка · ${reference} · ${at(item.created)}`),
        el("span"), button("Отметить проверенным", "/handoffs/" + item.id + "/review" + scope, {}, "Отмечено проверенным.", true));
      rows.push(row);
    }
    if (rows.length) return rows;
    return [el("li", "✓ Сейчас действий нет", "muted")];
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
    el("span", order.plan_id ? order.name || "Доплата" : "Первый платёж", "pl-what"),
    el("span", when, "pl-when"));
  return node;
}

function renderPlans(data) {
  get("plans-count").textContent = data.plans.length || "";
  update("plans", [data.plans, data.orders, data.bookings, data.fulfillable, data.shops], () => {
    if (!data.plans.length) return [el("li", "Планы появятся после выбора способа оплаты.", "muted")];
    const booked = new Set(data.bookings.map(item => item.order_id));
    return data.plans.map(plan => {
      const related = data.orders.filter(order => order.id === plan.id || order.plan_id === plan.id)
        .sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
      const first = related[0];
      const verified = related.filter(order => order.verified_at != null);
      const received = verified.reduce((total, order) => total + order.amount, 0);
      const next = related.find(order => order.verified_at == null);
      const declined = next?.declined_at != null;
      const fallbackPaid = verified.some(order => order.paid_mode === "fallback");
      const title = el("div", "", "who");
      title.append(el("b", shopName(data, plan.shop)),
        el("span", [first?.name, day(plan.slot), "№ " + short(plan.id)].filter(Boolean).join(" · "), "muted small"));
      const active = declined ? "Банк отказал, ждём оплату по ссылке" : fallbackPaid ? "Доплата пришла по запасной ссылке"
        : plan.confirmed_service ? "Этап подтверждён" : booked.has(plan.id) ? "Время закреплено" : "Ждём первую оплату";
      const label = {active, cancel_requested: "Отмена на рассмотрении", canceled: "Отменён"}[plan.status] || "На проверке";
      const tone = plan.status === "active" && declined ? " bad" : plan.confirmed_service || fallbackPaid ? " ok" : "";
      title.append(el("span", label, "state" + tone));
      for (const item of data.fulfillable.filter(x => x.plan_id === plan.id)) {
        const done = button("Отметить оказанным: " + item.name, "/approvals/" + item.id + scope,
                            {kind: "fulfilled"}, "Этап отмечен оказанным.", true);
        done.classList.add("seller-stage");
        title.append(done);
      }
      const line = el("ol", "", "pline wide");
      line.setAttribute("aria-label", `Оплачено частей ${verified.length} из ${related.length}`);
      line.append(...related.map(order => planNode(order, order === next, plan.status === "active")));
      const total = amount(received, "num m sum");
      total.prepend(el("small", "Получено"));
      const row = el("li");
      row.append(title, line, total);
      return row;
    });
  });
}

function startTreatmentEditor(shops) {
  const section = get("treatment");
  const form = get("treatment-form");
  const select = get("treatment-shop");
  const draft = get("treatment-draft");
  const planPath = () => "/treatment/" + encodeURIComponent(select.value);
  let settings;
  let newlyIssued;

  function planRow(plan) {
    const row = el("li");
    const fold = el("details", "", "fold");
    const headline = [plan.patient, plan.service, rub(plan.total)].filter(Boolean).join(" · ");
    const share = el("div", "", "seller-plan-share");
    const offerLabel = {made: "Предложение сделано", accepted: "Предложение принято"}[plan.offer_status];
    fold.append(el("summary", headline));
    if (offerLabel) fold.append(el("p", offerLabel, "small muted"));
    fold.append(el("p", [plan.doctor, `Первый платёж ${rub(plan.advance)}`].filter(Boolean).join(" · "), "muted"));
    const stages = el("ul", "", "rows plain");
    for (const stage of plan.stages) {
      const item = el("li");
      item.append(details(stage.name, day(stage.date)), amount(stage.amount));
      stages.append(item);
    }
    fold.append(stages, share);
    fold.open = plan.code === newlyIssued;
    row.append(fold);

    function showLinks() {
      if (!plan.web_url) {
        share.append(el("p", "Ссылка истекла", "muted"));
        return;
      }
      for (const [label, url] of [["Личная ссылка в Telegram", plan.telegram_url], ["Ссылка на сайт", plan.web_url]]) {
        if (!url) continue;
        const [wrapper, input] = field(label, "url", url);
        input.readOnly = true;
        const copy = el("button", "Копировать", "btn ghost s");
        copy.type = "button";
        copy.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(input.value);
            message("treatment-status", "Ссылка скопирована.");
          } catch {
            input.focus();
            input.select();
          }
        });
        share.append(wrapper, copy);
      }
      share.append(shareQr(plan.telegram_url || plan.web_url, "QR-код личной ссылки на план"));
      if (!plan.telegram_url) return;
      const send = el("form", "", "seller-edit");
      send.dataset.keep = "";
      const sendButton = el("button", "Отправить пациенту в Telegram", "btn ghost s");
      let recipient;
      if (!plan.can_send) {
        const known = el("details", "", "fold");
        const [label, input] = field("Номер известного личного чата пациента", "text", "");
        input.inputMode = "numeric";
        input.pattern = "[1-9][0-9]{0,15}";
        input.maxLength = 16;
        recipient = input;
        known.append(el("summary", "Если чат пациента известен"), label, sendButton);
        send.append(known);
      } else {
        send.append(sendButton);
      }
      send.addEventListener("submit", async event => {
        event.preventDefault();
        sendButton.disabled = true;
        try {
          await request(`/treatment/${encodeURIComponent(plan.shop)}/${plan.code}/send`,
            recipient ? {telegram_chat: recipient.value} : {});
          message("treatment-status", "Ссылка поставлена в очередь Telegram.");
        } catch (error) {
          message("treatment-status", error.message);
        } finally {
          sendButton.disabled = false;
        }
      });
      share.append(send);
    }

    if (fold.open) showLinks();
    else fold.addEventListener("toggle", () => {
      if (fold.open && !share.hasChildNodes()) showLinks();
    });
    return row;
  }

  async function load() {
    const shop = select.value;
    const loaded = await request(planPath());
    if (shop !== select.value) return;
    settings = loaded;
    update("treatment-list", loaded.plans, () => loaded.plans.map(planRow));
  }

  function onError(error) {
    message("treatment-status", error.message);
  }

  function edit(value = {}) {
    if (!settings) return;
    const shop = select.value;
    const [patientLabel, patient] = field("Имя пациента", "text", value.patient || "");
    const [doctorLabel, doctor] = field("Врач", "text", value.doctor || "");
    doctor.required = settings.doctor_required;
    const [serviceLabel, service] = field("Услуга", "text", value.service || "");
    const [totalLabel, total] = field("Полная сумма, ₽", "number", value.total ?? "");
    for (const input of [patient, doctor, service]) input.maxLength = 100;
    total.min = 1;
    total.max = 1000000000;
    const stages = [];
    const stageFields = Array.from({length: settings.stages}, (_, index) => {
      const number = index + 1;
      const stage = value.stages?.[index] || {};
      const [nameLabel, name] = field(`Этап ${number}`, "text", stage.name || "");
      const [dateLabel, date] = field(`Дата этапа ${number}`, "date", stage.date || "");
      name.maxLength = 100;
      const group = el("div", "", "seller-plan-fields");
      group.append(nameLabel, dateLabel);
      stages.push({name, date});
      return group;
    });
    const submit = el("button", "Подтвердить план", "btn s");
    draft.replaceChildren(patientLabel, doctorLabel, serviceLabel, totalLabel, ...stageFields, submit);
    draft.hidden = false;
    draft.onsubmit = async event => {
      event.preventDefault();
      if (shop !== select.value) return;
      submit.disabled = true;
      try {
        const plan = await request(planPath(), {
          patient: patient.value, doctor: doctor.value, service: service.value, total: total.valueAsNumber,
          stages: stages.map(({name, date}) => ({name: name.value, date: date.value})),
          source: value.source || "", usage_ref: value.usage_ref ?? null,
        });
        if (shop !== select.value) return;
        newlyIssued = plan.code;
        draft.hidden = true;
        form.reset();
        select.value = shop;
        message("treatment-status", "План выдан. Личная ссылка действует 14 дней.");
        await load();
      } catch (error) {
        onError(error);
      } finally {
        submit.disabled = false;
      }
    };
    patient.focus();
  }

  for (const [id, name] of Object.entries(shops)) {
    const option = el("option", name);
    option.value = id;
    select.append(option);
  }
  if ([...select.options].some(option => option.value === "quiet")) select.value = "quiet";
  select.addEventListener("change", () => {
    draft.hidden = true;
    settings = null;
    newlyIssued = null;
    message("treatment-status");
    load().catch(onError);
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const submit = event.submitter;
    const shop = select.value;
    submit.disabled = true;
    draft.hidden = true;
    try {
      if (!settings) await load();
      const value = await request(planPath() + "/parse", {text: get("treatment-text").value});
      if (shop === select.value) {
        message("treatment-status", "Проверьте поля и заполните пропуски.");
        edit(value);
      }
    } catch (error) {
      onError(error);
    } finally {
      submit.disabled = false;
    }
  });
  get("treatment-manual").addEventListener("click", async () => {
    try {
      if (!settings) await load();
      edit();
    } catch (error) {
      onError(error);
    }
  });
  section.addEventListener("toggle", () => {
    if (section.open) load().catch(onError);
  });
  section.hidden = false;
  return () => {
    if (section.open) load().catch(onError);
  };
}

function renderLog(data) {
  update("log", [data.mcp_log, data.usage], () => {
    const u = data.usage;
    const count = u.usd == null ? "Тариф не задан" : (u.estimated ? "≈ " : "") + u.usd + " USD";
    const note = el("p", `${u.calls} вызовов · ${u.input} входных и ${u.output} выходных токенов · ${count}` +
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
      const reason = [item.label, item.why, item.rule, item.mandate_id ? "По полномочию №" + item.mandate_id : "",
        short(item.order_id || item.chat_id)].filter(Boolean).join(" · ");
      row.append(el("td", clock.format(item.created * 1000), "muted"), el("td", item.tool || "решение", "mono"),
        el("td", reason), el("td", [results[item.result] || item.result, last].filter(Boolean).join(" · "), "r"));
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
  form.addEventListener("submit", event => {
    event.preventDefault();
    act(send, "/installments/" + part.id + "/amend" + scope, {
      amount: amountInput.valueAsNumber, due: Date.parse(due.value + ":00+03:00") / 1000, service_day: date.value
    }, "Условия изменены. Для списания понадобится новое согласие покупателя.");
  });
  form.append(amountLabel, dueLabel, dayLabel, send);
  fold.append(form);
  return fold;
}

function renderSecondary(data) {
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
    const handoffs = data.handoffs.filter(item => !item.reviewable || item.reviewed_at != null).map(item =>
      details(item.reason, [item.detail, at(item.created), item.reviewed_at != null ? "Проверено" : ""].filter(Boolean).join(" · ")));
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
  update("demo-controls", [Math.floor(data.now / 60), plans, data.shops], () => {
    const now = el("p", at(data.now), "muted small");
    const options = el("fieldset");
    options.append(el("legend", "План для перемотки"));
    for (const plan of [null, ...plans]) {
      const id = plan?.id || "";
      const label = plan ? `${shopName(data, plan.shop)} · ${day(plan.slot)} · № ${plan.id.slice(0, 6)}` : "Ближайшая доплата";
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
      button("Карта откажет", "/demo/decline", {}, "Следующее автосписание будет отклонено.", true)
    );
    return plans.length ? [now, options, actions] : [now, actions];
  });
}

let refreshTreatments;
function render(data) {
  renderMoney(data);
  renderQueue(data);
  renderPlans(data);
  if (!embedded) {
    renderSecondary(data);
    if (!chat && Object.keys(data.shops).length) {
      refreshTreatments ||= startTreatmentEditor(data.shops);
      refreshTreatments();
    }
    const telegramSection = get("telegram");
    if (!chat && telegramSection.hidden && Object.keys(data.shops).length) {
      showTelegramIntegration(telegramSection, null, data.shops);
    }
  }
  get("dashboard").hidden = false;
}

function refresh() {
  if (loading) return loading;
  loading = request(scope).then(data => {
    render(data);
    get("login-link").hidden = true;
  }).catch(error => {
    message("error", error.message);
    if (!embedded && get("dashboard").hidden) get("login-link").hidden = false;
  }).finally(() => { loading = null; });
  return loading;
}

if (isLogin) {
  get("login").hidden = false;
  get("login").querySelector("form").addEventListener("submit", async event => {
    event.preventDefault();
    const submit = event.submitter;
    if (submit.disabled) return;
    submit.disabled = true;
    message("error");
    message("status", "Проверяем код…");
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
  get("heading").hidden = embedded;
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
  refresh().then(() => message("status"));
  setInterval(() => {
    if (!document.hidden && !changing && !loading && !document.activeElement?.closest("form[data-keep]")) {
      refresh();
    }
  }, 7000);
}
