"use strict";

const byId = id => document.getElementById(id);
const form = byId("connect-form");
const fields = form.elements;
const fieldset = byId("connect-fields");
const review = byId("draft-review");
const ready = byId("connect-ready");
const rulesNode = byId("connect-rules");
const warningsNode = byId("connect-warnings");
const toolsNode = byId("connect-tools");
const errorNode = byId("connect-error");
const prepareButton = byId("prepare-rules");
const confirmButton = byId("confirm-rules");
let verifiedToken = "";
let draft = null;
let revision = 0;
let connectedShop;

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
const workloadKinds = ["followup", "links", "reconciliations", "receipts", "reminders", "money_questions"];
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
    for (let group = field.closest("details"); group; group = group.parentElement.closest("details")) {
      group.open = true;
    }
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

function clinicName(name) {
  byId("connect-shop-name").textContent = name;
  byId("preview-name").textContent = name;
  byId("preview-avatar").textContent = name[0].toLocaleUpperCase("ru");
}

function planPreview(result) {
  clinicName(result?.rules.name || "Клиника");
  byId("connect-clinic").hidden = !result;
  byId("connect-empty").hidden = Boolean(result);
  byId("preview-conversation").hidden = !result;
  if (!result) return;

  const {greeting, plan} = result.preview;
  byId("preview-greeting").textContent = greeting;
  byId("preview-summary").textContent = `${plan.name}, ${rub(plan.total)}.`;
  const lines = [["Первый платёж", plan.now]];
  plan.parts.forEach((part, index) => {
    if (part.remaining) lines.push([index ? `${part.name} · ${part.when}` : part.when, part.remaining]);
  });
  byId("preview-plan").replaceChildren(...lines.map(([label, amount]) => {
    const row = node("li");
    row.append(node("span", "", label), node("b", "money", rub(amount)));
    return row;
  }));
  byId("preview-button").textContent = `Начать с ${rub(plan.now)}`;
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
  const offer = value.followup_offer;
  const offerLabel = {
    none: "Ничего", lock: `Сохранить цену на ${days(offer.days)}`, gift: offer.text,
    discount: `Скидка ${offer.percent} % на ${days(offer.days)}`
  }[offer.kind];
  rulesNode.replaceChildren(
    section("Услуги", [list]),
    section("Даты и доплаты", lines([
      `Свободно ${value.slots.map(dateLabel).join(", ")}.`,
      `Доплата за ${days(value.lead_days)} до услуги. ${move}`,
      `После отказа банка пациент получит ссылку, если до услуги остаётся время. Срок оплаты ${days(value.retry_days)}. Первая ссылка действует ${value.link_minutes} мин.`,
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
      `Для доплаты от ${rub(value.large_payment_rub)} пациент отвечает «да» на напоминание.`,
    ])),
    section("После консультации", lines([
      value.consultation_required ? "Сумму называет специалист после консультации." : "Цены по прайсу.",
      `Напоминание о плане · на следующий день в ${value.followup_hour}:00 МСК`,
      `Предложение при отказе · ${offerLabel}`,
    ])),
  );
}

function draftControls(result) {
  const checked = Boolean(result);
  const prices = byId("connect-price-list");
  fieldset.disabled = checked;
  review.hidden = !checked;
  prepareButton.hidden = checked;
  confirmButton.hidden = !checked;
  byId("connect-token-status").hidden = !checked;
  byId("connect-price-status").hidden = !checked;
  fields.terms.hidden = checked;
  prices.hidden = !checked;
  byId("terms-help").hidden = checked;
  byId("connect-bot-entry").hidden = Boolean(result?.telegram_username);
  byId("connect-bot-verified").hidden = !result?.telegram_username;
  byId("connect-first-entry").hidden = checked;
  byId("connect-first-value").hidden = !checked;
  if (result) {
    const count = result.rules.stages.length;
    byId("connect-price-status").textContent = `✓ Прочитали ${count} ${plural(count, ["услугу", "услуги", "услуг"])}`;
    prices.replaceChildren(...result.rules.stages.map(stage => {
      const row = node("li");
      const total = stage.later.reduce((price, part) => price + part.price, stage.price);
      row.append(node("span", "", stage.name), node("span", "money", rub(total)));
      return row;
    }));
    byId("connect-bot-name").textContent = result.telegram_username ? `@${result.telegram_username}` : "";
    byId("connect-first-value").textContent = rub(result.preview.plan.now);
  }
  planPreview(result);
}

function showDraft(result, token) {
  verifiedToken = token;
  draft = result;
  fields.token.value = "";
  fields.token.placeholder = "••••••••••••••••••••";
  byId("draft-identity").textContent = `${result.rules.name} · ${result.rules.kind}`;
  renderRules(result.rules);
  byId("connect-other").open = false;
  byId("draft-rules").open = true;
  draftControls(result);
  byId("draft-heading").focus();
}

function showEditor() {
  draft = null;
  fields.token.placeholder = "Токен проверен. Вставьте новый для замены";
  showCapabilities({});
  draftControls(null);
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

form.addEventListener("input", () => {
  revision += 1;
  clearFields();
});
const priceFile = byId("connect-file");
byId("connect-attach").addEventListener("click", () => priceFile.click());
priceFile.addEventListener("change", async () => {
  const file = priceFile.files[0];
  priceFile.value = "";
  if (!file) return;
  const startRevision = revision;
  try {
    if (!/\.(txt|csv)$/i.test(file.name) || file.size > 32_000) throw new Error();
    const text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    if (!text.trim() || text.length > 8000 || text.includes("\0")) throw new Error();
    if (revision !== startRevision || fieldset.disabled) return;
    fields.terms.value = text;
    fields.terms.dispatchEvent(new Event("input", {bubbles: true}));
    fields.terms.focus();
  } catch {
    if (revision === startRevision && !fieldset.disabled) {
      showFields({terms: "Выберите файл TXT или CSV в UTF-8, до 8 000 знаков."});
    }
  }
});
function offerFields() {
  const kind = fields.offer_kind.value;
  byId("connect-offer-gift").hidden = kind !== "gift";
  byId("connect-offer-discount").hidden = kind !== "discount";
  byId("connect-offer-duration").hidden = kind !== "discount" && kind !== "lock";
}
fields.offer_kind.addEventListener("change", offerFields);
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (draft || prepareButton.disabled) return;
  clearFields();
  showCapabilities({});
  const startRevision = revision;
  const token = fields.token.value || verifiedToken;
  const kind = fields.offer_kind.value;
  const followupOffer = {kind};
  if (kind === "gift") followupOffer.text = fields.offer_text.value;
  if (kind === "discount") followupOffer.percent = Number(fields.offer_percent.value);
  if (kind === "discount" || kind === "lock") followupOffer.days = Number(fields.offer_days.value);
  const workloadMinutes = Object.fromEntries(workloadKinds.map(kind => {
    const value = fields.namedItem(`workload_${kind}`).value;
    return [kind, value === "" ? null : Number(value)];
  }));
  const body = {
    token,
    text: fields.terms.value,
    tax_system_code: Number(fields.tax_system_code.value),
    vat_code: Number(fields.vat_code.value),
    payment_subject: "service",
    require_link_approval: fields.require_link_approval.checked,
    require_auto_approval: fields.require_auto_approval.checked,
    first_payment_rub: fields.first_payment_rub.value === "" && !fields.first_payment_rub.validity.badInput
      ? null : fields.first_payment_rub.valueAsNumber || 0,
    large_payment_rub: Number(fields.large_payment_rub.value),
    telegram_chat_id: fields.telegram_chat_id.value || null,
    telegram_bot_token: fields.telegram_bot_token.value || null,
    telegram_bot_mode: fields.telegram_bot_mode.value,
    consultation_required: fields.consultation_required.checked,
    followup_hour: fields.followup_hour.value === "" ? null : Number(fields.followup_hour.value),
    followup_offer: followupOffer,
    workload_minutes: workloadMinutes,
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
    box.append(shareQr(text, "QR-код ссылки на чат"));
  } catch {
    error.hidden = false;
  }
}

function readyPreview(result) {
  byId("ready-first-value").textContent = rub(result.first_payment);
  const amount = byId("ready-first-amount");
  amount.value = result.first_payment;
  amount.max = result.max_first_payment;
  byId("preview-opening").textContent = result.preview_text;
  byId("preview-button").textContent = `Начать с ${rub(result.first_payment)}`;
}

function readyBot(result) {
  const bot = byId("ready-bot");
  const username = result.telegram_url ? new URL(result.telegram_url).pathname.slice(1) : "";
  const mode = result.telegram_mode === "external" ? "через API" : "подключён";
  bot.textContent = username ? `✓ @${username} · ${mode}` : "Не подключён";
  bot.classList.toggle("ok", Boolean(result.telegram_url));
  bot.classList.toggle("wait", !result.telegram_url);
}

function showReady(result, owner) {
  connectedShop = result.shop;
  const chat = new URL(result.chat_url || result.chat_path, location.origin);
  const embed = new URL(result.embed_url || result.embed_path, location.origin);
  const link = byId("ready-chat");
  link.href = chat.href;
  link.textContent = chat.host + chat.pathname + chat.search;
  byId("ready-iframe").value = `<iframe src="${embed.href}" title="Чат оплаты" width="100%" height="740"></iframe>`;
  byId("ready-owner").value = owner || "";
  byId("ready-owner-access").hidden = !owner;
  byId("ready-seller").href = result.seller_path;
  showTelegramIntegration(byId("connect-telegram-integration"), {...result, managed_configurable: true}, null, readyBot);
  fields.telegram_bot_token.value = "";
  renderQr(chat.href);
  verifiedToken = "";
  draft = null;
  form.reset();
  offerFields();
  form.hidden = true;
  review.hidden = true;
  showCapabilities({});
  clinicName(result.clinic);
  byId("connect-clinic").hidden = false;
  const count = result.price_count;
  byId("ready-price").textContent = `✓ ${count} ${plural(count, ["услуга", "услуги", "услуг"])}`;
  byId("connect-empty").hidden = byId("preview-greeting").hidden = byId("preview-summary").parentElement.hidden = true;
  byId("preview-conversation").hidden = byId("preview-opening").hidden = false;
  readyPreview(result);
  const heading = byId("connect-heading");
  heading.textContent = "Клиника подключена";
  document.title = "Клиника подключена · Первый шаг";
  document.querySelector(".connect-page").classList.add("is-connected");
  ready.hidden = false;
  byId("ready-developer").hidden = false;
  if (owner) heading.focus();
}

if (!new URLSearchParams(location.search).has("new")) {
  fetch("/api/connect/current", {cache: "no-store"}).then(async response => {
    if (response.status === 204) return;
    if (!response.ok) throw new Error();
    const result = await response.json();
    if (!connectedShop) showReady(result);
  }).catch(() => alert("Не удалось проверить подключение. Обновите страницу."));
}

byId("ready-first-form").addEventListener("submit", async event => {
  event.preventDefault();
  const submit = event.submitter;
  const error = byId("ready-first-error");
  error.hidden = true;
  submit.disabled = true;
  try {
    const amount = byId("ready-first-amount").valueAsNumber;
    const {ok, result} = await post(`/api/connect/${encodeURIComponent(connectedShop)}/first-payment`, {amount});
    if (!ok) throw new Error(typeof result.detail === "string" ? result.detail : "Проверьте сумму первого платежа.");
    readyPreview(result);
    byId("ready-first").open = false;
    byId("ready-first").querySelector("summary").focus();
  } catch (failure) {
    error.textContent = failure.message;
    error.hidden = false;
  } finally {
    submit.disabled = false;
  }
});

confirmButton.addEventListener("click", async () => {
  if (!draft) return;
  const {id, owner} = draft;
  const edit = byId("edit-draft");
  alert();
  confirmButton.disabled = edit.disabled = true;
  confirmButton.textContent = "Подключаем клинику…";
  try {
    const {ok, result} = await post(`/api/connect/${encodeURIComponent(id)}/confirm`, {}, {"X-Seller-Key": owner});
    if (ok) showReady(result, owner);
    else alert(typeof result.detail === "string" ? result.detail : "Запрос не выполнен. Попробуйте ещё раз.");
  } catch {
    alert("Связь прервалась. Попробуйте ещё раз.");
  } finally {
    confirmButton.disabled = edit.disabled = false;
    confirmButton.textContent = "Утвердить правила и включить помощника";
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
