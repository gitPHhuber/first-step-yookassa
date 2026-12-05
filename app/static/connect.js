"use strict";

const byId = id => document.getElementById(id);
const form = byId("connect-form");
const fields = form.elements;
const empty = byId("connect-empty");
const review = byId("draft-review");
const ready = byId("connect-ready");
const rulesNode = byId("connect-rules");
const warningsNode = byId("connect-warnings");
const toolsNode = byId("connect-tools");
const errorNode = byId("connect-error");
const prepareButton = byId("prepare-rules");
const confirmButton = byId("confirm-rules");
const draftHeading = byId("draft-heading");
let verifiedToken = "";
let draft = null;
let revision = 0;

const toolLabels = {
  create_payment: "Создать платёж",
  get_payment: "Проверить платёж",
  get_payments_list: "Найти платёж",
  create_invoice: "Создать счёт",
  get_invoice: "Проверить счёт",
  create_refund: "Создать возврат",
  get_refund: "Проверить возврат",
  get_refunds_list: "Найти возврат",
  get_receipts: "Проверить чеки",
};
const currencies = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 0});
const dates = new Intl.DateTimeFormat("ru-RU", {day: "numeric", month: "long", timeZone: "UTC"});
const rub = amount => `${currencies.format(amount)} ₽`;
const dateLabel = iso => dates.format(new Date(iso));

function node(tag, className = "", text = "") {
  const result = document.createElement(tag);
  result.className = className;
  result.textContent = text;
  return result;
}

function plural(n, forms) {
  const mod = n % 10;
  if (n % 100 >= 11 && n % 100 <= 14) return forms[2];
  return forms[mod === 1 ? 0 : mod >= 2 && mod <= 4 ? 1 : 2];
}

const days = n => `${n} ${plural(n, ["день", "дня", "дней"])}`;
const months = n => `${n} ${plural(n, ["месяц", "месяца", "месяцев"])}`;

function step(current) {
  [...byId("connect-steps").children].forEach((item, index) => {
    const number = index + 1;
    item.classList.toggle("done", number < current);
    item.classList.toggle("now", number === current);
    if (number === current) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  });
}

function alert(text = "") {
  errorNode.textContent = text;
  errorNode.hidden = !text;
}

function clearFields() {
  form.querySelectorAll("[aria-invalid]").forEach(field => field.removeAttribute("aria-invalid"));
  form.querySelectorAll(".err").forEach(error => {
    error.hidden = true;
    error.textContent = "";
  });
  alert();
}

function showFields(errors) {
  let first = null;
  for (const [name, text] of Object.entries(errors)) {
    const field = fields.namedItem(name);
    const error = byId(`connect-${name}-error`);
    if (!field || !error) {
      alert(text);
      continue;
    }
    const group = field.closest("details");
    if (group) group.open = true;
    field.setAttribute("aria-invalid", "true");
    error.textContent = text;
    error.hidden = false;
    first ||= field;
  }
  if (first) first.focus();
}

function showCapabilities(result) {
  warningsNode.replaceChildren(...(result.warnings || []).map(text => node("li", "small", text)));
  warningsNode.hidden = !warningsNode.children.length;
  toolsNode.querySelector("ul").replaceChildren(...(result.tools || []).map(key => {
    const item = node("li");
    item.append(node("span", "", toolLabels[key] || key), node("span", "mono", key));
    return item;
  }));
  toolsNode.hidden = !result.tools?.length;
  toolsNode.open = false;
}

function section(title, children) {
  const group = node("section", "sect");
  group.append(node("h3", "h3", title), ...children);
  return group;
}

function moneyTitle(amount) {
  const number = node("span", "num m");
  number.append(currencies.format(amount), " ", node("span", "cur", "₽"));
  return number;
}

function planPreview(ruleSet) {
  const service = ruleSet?.stages.find(stage => stage.id === ruleSet.default_stage);
  const plan = byId("preview-plan");
  byId("preview-name").textContent = ruleSet?.name || "Оплата по этапам";
  byId("preview-summary").textContent = service?.name || "Покажем аванс и срок доплаты.";
  plan.replaceChildren();
  plan.hidden = !service;
  if (!service) return;
  const lines = [
    ["Первый платёж", service.minimum, "При подтверждении даты"],
    ["Доплата", service.price - service.minimum, service.remainder_due],
  ];
  for (const [name, amount, when] of lines) {
    if (!amount) continue;
    const li = node("li");
    li.append(node("span", "pl-what", name), node("span", "pl-sum", rub(amount)), node("span", "pl-when", when));
    plan.append(li);
  }
}

function renderRules(value) {
  const list = node("ul", "rows plain bare");
  for (const stage of value.stages) {
    const row = node("li");
    const descriptions = node("span");
    descriptions.append(node("b", "", stage.name), node("span", "sub", `Аванс от ${rub(stage.minimum)}`));
    for (const later of stage.later) {
      descriptions.append(node("span", "sub", `Через ${months(later.months)} · ${later.name} · ${rub(later.price)}`));
    }
    row.append(descriptions, moneyTitle(stage.price));
    list.append(row);
  }
  const lines = values => values.map(text => node("p", "muted small", text));
  const move = value.move_days ? `Перенос до ${value.move_days} дн.` : "Перенос недоступен.";
  const tax = fields.tax_system_code.querySelector(`option[value="${value.tax_system_code}"]`).textContent;
  const vat = fields.vat_code.querySelector(`option[value="${value.vat_code}"]`).textContent;
  rulesNode.replaceChildren(
    section("Услуги", [list]),
    section("Даты и доплаты", lines([
      `Свободно ${value.slots.map(dateLabel).join(", ")}.`,
      `Доплата за ${days(value.lead_days)} до услуги. ${move}`,
      `После отказа банка покупатель получит ссылку, если до услуги остаётся время. Срок оплаты ${days(value.retry_days)}. Первая ссылка действует ${value.link_minutes} мин.`,
    ])),
    section("Возврат", lines([
      "Вернём оплату за неоказанные этапы за вычетом фактических расходов.",
      ...value.refund_expenses.map(expense => `${expense.name} · до ${rub(expense.max_rub)}`),
      `Срок решения · ${value.refund_days} раб. дн.`,
    ])),
    section("Чеки и подтверждения", lines([
      `Предмет расчёта «услуга». ${tax}, ${value.vat_code === 1 ? "без НДС" : `НДС ${vat}`}.`,
      value.require_link_approval ? "Менеджер подтверждает каждую ссылку." : "Помощник выдаёт ссылки по правилам магазина.",
      value.require_auto_approval ? "Менеджер подтверждает каждое списание." : "Помощник списывает по полномочию перед подтверждённым этапом.",
      `Для доплаты от ${rub(value.large_payment_rub)} покупатель отвечает «да» на напоминание.`,
    ])),
  );
  planPreview(value);
}

function showDraft(result, token) {
  verifiedToken = token;
  draft = result;
  fields.token.value = "";
  fields.token.placeholder = "Токен проверен";
  byId("token-help").textContent = "Чтобы заменить проверенный токен, вставьте новый.";
  byId("draft-identity").textContent = `${result.rules.name} · ${result.rules.kind}`;
  renderRules(result.rules);
  draftHeading.after(warningsNode, toolsNode);
  form.hidden = true;
  empty.hidden = true;
  review.hidden = false;
  step(3);
  draftHeading.focus();
}

function showEditor() {
  draft = null;
  review.hidden = true;
  form.hidden = false;
  empty.hidden = false;
  form.after(warningsNode, toolsNode);
  showCapabilities({});
  planPreview(null);
  fields.terms.focus();
}

async function post(path, body, headers = {}) {
  const response = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json", ...headers},
    body: JSON.stringify(body),
  });
  const result = await response.json().catch(() => ({}));
  return {ok: response.ok, result};
}

form.addEventListener("focusin", event => {
  step(event.target === fields.token ? 1 : 2);
});
form.addEventListener("input", () => {
  revision += 1;
  clearFields();
});
form.addEventListener("submit", async event => {
  event.preventDefault();
  clearFields();
  showCapabilities({});
  step(3);
  const startRevision = revision;
  const token = fields.token.value || verifiedToken;
  const body = {
    token,
    text: fields.terms.value,
    tax_system_code: fields.tax_system_code.value ? Number(fields.tax_system_code.value) : null,
    vat_code: fields.vat_code.value ? Number(fields.vat_code.value) : null,
    payment_subject: "service",
    require_link_approval: fields.require_link_approval.checked,
    require_auto_approval: fields.require_auto_approval.checked,
    large_payment_rub: Number(fields.large_payment_rub.value),
    telegram_chat_id: fields.telegram_chat_id.value || null,
    telegram_bot_token: fields.telegram_bot_token.value || null,
  };
  prepareButton.disabled = true;
  prepareButton.textContent = "Проверяем токен и составляем правила…";
  try {
    const {ok, result} = await post("/api/connect/draft", body);
    if (revision !== startRevision) {
      alert("Данные изменились во время проверки. Подготовьте черновик ещё раз.");
      return;
    }
    showCapabilities(result);
    if (ok && result.rules) showDraft(result, token);
    else if (result.question) showFields({[result.field || "terms"]: result.question});
    else if (Object.keys(result.fields || {}).length) showFields(result.fields);
    else alert(typeof result.detail === "string" ? result.detail : "Запрос не выполнен. Попробуйте ещё раз.");
  } catch {
    alert("Связь прервалась. Попробуйте ещё раз.");
  } finally {
    prepareButton.disabled = false;
    prepareButton.textContent = "Подготовить правила";
  }
});
byId("edit-draft").addEventListener("click", showEditor);

function renderQr(text) {
  const box = byId("ready-qr");
  const error = byId("qr-error");
  box.replaceChildren();
  error.hidden = true;
  try {
    const {QrCode, QrSegment} = qrcodegen;
    const qr = QrCode.encodeSegments(QrSegment.makeSegments(text), QrCode.Ecc.MEDIUM, 1, 40, -1, false);
    const border = 4;
    const size = qr.size + 2 * border;
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", `0 0 ${size} ${size}`);
    svg.setAttribute("shape-rendering", "crispEdges");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "QR-код ссылки на чат");
    const background = document.createElementNS(ns, "rect");
    background.setAttribute("width", "100%");
    background.setAttribute("height", "100%");
    background.setAttribute("fill", "#fff");
    const modules = document.createElementNS(ns, "path");
    let path = "";
    for (let y = 0; y < qr.size; y += 1) {
      for (let x = 0; x < qr.size; x += 1) {
        if (qr.getModule(x, y)) path += `M${x + border},${y + border}h1v1h-1z`;
      }
    }
    modules.setAttribute("fill", "#101214");
    modules.setAttribute("d", path);
    svg.append(background, modules);
    box.append(svg);
  } catch {
    error.hidden = false;
  }
}

function showReady(result, owner) {
  const chat = new URL(result.chat_url || result.chat_path, location.origin);
  const embed = new URL(result.embed_url || result.embed_path, location.origin);
  const link = byId("ready-chat");
  link.href = chat.href;
  link.textContent = chat.host + chat.pathname + chat.search;
  byId("ready-iframe").value = `<iframe src="${embed.href}" title="Чат оплаты" width="100%" height="740"></iframe>`;
  byId("ready-owner").value = owner;
  byId("ready-seller").href = result.seller_path;
  const botLink = byId("ready-telegram");
  if (result.telegram_url) botLink.href = result.telegram_url;
  else botLink.removeAttribute("href");
  botLink.hidden = !result.telegram_url;
  showTelegramIntegration(byId("connect-telegram-integration"), {...result, managed_configurable: true});
  fields.telegram_bot_token.value = "";
  renderQr(chat.href);
  verifiedToken = "";
  draft = null;
  form.reset();
  review.hidden = true;
  const preview = byId("connect-preview");
  const frame = node("iframe");
  frame.src = result.embed_path;
  frame.title = "Чат покупателя";
  frame.loading = "lazy";
  preview.setAttribute("aria-label", "Чат подключённого магазина");
  preview.replaceChildren(frame);
  ready.hidden = false;
  step(4);
  byId("ready-heading").focus();
}

confirmButton.addEventListener("click", async () => {
  if (!draft) return;
  const {id, owner} = draft;
  const edit = byId("edit-draft");
  alert();
  confirmButton.disabled = edit.disabled = true;
  confirmButton.textContent = "Подключаем магазин…";
  try {
    const {ok, result} = await post(`/api/connect/${encodeURIComponent(id)}/confirm`, {}, {"X-Seller-Key": owner});
    if (ok) showReady(result, owner);
    else alert(typeof result.detail === "string" ? result.detail : "Запрос не выполнен. Попробуйте ещё раз.");
  } catch {
    alert("Связь прервалась. Попробуйте ещё раз.");
  } finally {
    confirmButton.disabled = edit.disabled = false;
    confirmButton.textContent = "Подтвердить правила";
  }
});
byId("copy-iframe").addEventListener("click", async () => {
  const input = byId("ready-iframe");
  const status = byId("copy-status");
  let copied = false;
  try {
    await navigator.clipboard.writeText(input.value);
    copied = true;
  } catch {
    input.focus();
    input.select();
    try {
      copied = document.execCommand("copy");
    } catch {
      copied = false;
    }
  }
  status.textContent = copied ? "Код скопирован." : "Код выделен. Скопируйте его с клавиатуры.";
});
