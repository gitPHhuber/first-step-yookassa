"use strict";

const get = id => document.getElementById("plan-" + id);
const source = get("source");
const shop = get("shop");
const confirmPlan = get("confirm");
const mediaTypes = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus"];
const voiceType = navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== "undefined"
  ? mediaTypes.find(type => MediaRecorder.isTypeSupported(type)) : null;
const price = new Intl.NumberFormat("ru");
const day = new Intl.DateTimeFormat("ru", {day: "numeric", month: "long", timeZone: "UTC"});
const moscowDay = new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Moscow"});
const moscowTime = new Intl.DateTimeFormat("ru", {hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow"});
let settings, draft, editors = [], issued, issueCode, timer, recording, starting = false;
let revision = 0, contactChecking = false, confirming = false, displayedPlans;

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

function message(id, text = "") {
  const node = get(id);
  node.textContent = text;
  node.hidden = !text;
}

function endpoint() { return "/api/seller/treatment/" + encodeURIComponent(shop.value); }
function rub(value) { return price.format(value) + " ₽"; }
function dateLabel(value) { return day.format(new Date(value + "T00:00:00Z")); }
function capitalize(value) { return value.charAt(0).toLocaleUpperCase("ru") + value.slice(1); }
function sendLabel(patient) {
  const first = capitalize(patient.trim().split(/\s+/, 1)[0]);
  // shortcut: the common first-name endings below have unambiguous forms; use a neutral label for other names.
  const ending = /ия$/iu.test(first) ? "и"
    : /[ая]$/iu.test(first) ? "е"
    : /й$/iu.test(first) ? "ю" : null;
  return ending ? `Отправить ${first.slice(0, -1)}${ending} в Telegram` : `Отправить в Telegram · ${first}`;
}
function shiftDate(value, days) {
  return new Date(Date.parse(value + "T00:00:00Z") + days * 86_400_000).toISOString().slice(0, 10);
}

async function request(path, data) {
  const media = data instanceof Blob;
  const response = await fetch(path, data === undefined ? {cache: "no-store"} : {
    method: "POST",
    headers: {"Content-Type": media ? data.type : "application/json"},
    body: media ? data : JSON.stringify(data),
  }).catch(() => { throw new Error("Связь прервалась. Попробуйте ещё раз."); });
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) {
    throw new Error(typeof result?.detail === "string" ? result.detail : "Запрос не выполнен. Попробуйте ещё раз.");
  }
  return result;
}

function amountInput(value) {
  const digits = value.replace(/[\s₽]/g, "");
  return /^\d{1,10}$/.test(digits) && Number(digits) <= 1_000_000_000 ? Number(digits) : null;
}

function dateInput(value) {
  const parts = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(value);
  const iso = parts ? [parts[3], parts[2].padStart(2, "0"), parts[1].padStart(2, "0")].join("-") : value;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(iso)) return null;
  const date = new Date(iso + "T00:00:00Z");
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === iso ? iso : null;
}

function appointmentInput(value) {
  const parsed = /^(\S+)(?:\s+(?:в\s+)?((?:[01]?\d|2[0-3]):[0-5]\d))?$/u.exec(value);
  return parsed ? [dateInput(parsed[1]), parsed[2]?.padStart(5, "0") || null] : [null, null];
}

function resetDraft() {
  clearTimeout(timer);
  revision++;
  draft = issued = issueCode = null;
  contactChecking = false;
  get("result").hidden = get("draft").hidden = get("share").hidden = true;
  for (const id of ["error", "done", "progress"]) message(id);
}

function mark(node, invalid) {
  node.classList.toggle("miss", invalid);
  node.setAttribute("aria-invalid", String(invalid));
}

function updateDraft() {
  if (!draft) return;
  const payments = [draft.advance, ...draft.stages.map(stage => stage.amount)];
  const complete = payments.every((amount, index) => amount != null && amount >= (index === 1 ? 0 : 1));
  const balanced = complete && draft.total != null && payments.reduce((sum, amount) => sum + amount, 0) === draft.total;
  const ordered = draft.stages.every((stage, index) => stage.date && stage.date >= settings.today
    && (!index || !draft.stages[index - 1].date || stage.date >= draft.stages[index - 1].date));
  let valid = balanced && ordered;
  for (const {node, target, key} of editors) {
    const value = target[key];
    const optional = key === "doctor" && !settings.doctor_required;
    const invalid = (value == null || value === "") && !optional
      || (typeof value === "string" && value.length > 100)
      || key === "total" && (!value || complete && !balanced)
      || key === "advance" && !value
      || key === "date" && value && value < settings.today;
    mark(node, Boolean(invalid));
    valid &&= !invalid;
  }
  const error = !complete ? "Укажите суммы всех платежей"
    : !balanced ? "Суммы платежей должны сходиться с итогом"
    : !ordered ? "Проверьте даты и порядок этапов" : "";
  message("invalid", error);
  get("known").hidden = !draft.contact;
  if (draft.contact) get("known-text").textContent = "У пациента уже есть чат с клиникой в Telegram";
  get("confirm-label").textContent = draft.contact ? sendLabel(draft.patient) : "Выдать план пациенту";
  confirmPlan.disabled = !valid || confirming || contactChecking;
}

async function updateContact(value) {
  const current = draft;
  try {
    const result = await request(endpoint() + "/contact", {patient: value});
    if (draft === current && draft.patient === value) draft.contact = result.contact;
  } catch (error) {
    if (draft === current && draft.patient === value) message("error", error.message);
  } finally {
    if (draft === current && draft.patient === value) {
      contactChecking = false;
      updateDraft();
    }
  }
}

function edit(node, target, key, label, display = null) {
  const money = ["total", "advance", "amount"].includes(key);
  const appointment = key === "date";
  const needsCapital = key === "service" || key === "name";
  const format = () => {
    const value = target[key];
    if (value == null || value === "") {
      node.textContent = key === "total" ? "Укажите сумму" : label;
      return;
    }
    node.textContent = money ? rub(value) : appointment
      ? dateLabel(value) + (target.time ? ` в ${target.time}` : "") : display ? display(value) : value;
  };
  if (needsCapital) target[key] = capitalize(target[key]);
  node.classList.add("ed");
  node.contentEditable = "plaintext-only";
  node.setAttribute("role", "textbox");
  node.setAttribute("aria-label", label);
  if (money) node.inputMode = "numeric";
  node.spellcheck = false;
  format();
  let previous;
  node.addEventListener("focus", () => {
    previous = target[key];
    if (appointment) node.textContent = [previous, target.time].filter(Boolean).join(" ");
    else if (money || display || !previous) node.textContent = previous ?? "";
  });
  node.addEventListener("input", () => {
    const value = node.textContent.trim();
    if (appointment) [target.date, target.time] = appointmentInput(value);
    else target[key] = money ? amountInput(value) : needsCapital ? capitalize(value) : value;
    issueCode = null;
    if (key === "patient" && target[key] !== previous) {
      target.contact = null;
      contactChecking = target.patient.length > 0 && target.patient.length <= 100;
    }
    updateDraft();
  });
  node.addEventListener("blur", () => {
    if (key === "patient" && contactChecking) void updateContact(target.patient);
    format();
  });
  node.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      node.blur();
    }
  });
  editors.push({node, target, key});
  return node;
}

const stageCaptions = {
  операция: ["Перед операцией", "Операция"],
  коронки: ["Перед коронками", "Установка коронок"],
};

function renderDraft(value) {
  draft = value;
  editors = [];
  get("facts").replaceChildren(...[["patient", "Пациент"], ["doctor", "Врач"], ["service", "Лечение"],
    ["total", "Вся сумма"]].map(([key, label]) => {
    const item = el("div", "", key === "total" ? "plan-total" : "");
    item.append(el("dt", label, "cap"), edit(el("dd", "", key === "total" ? "money" : ""), value, key, label));
    return item;
  }));
  const first = el("li", "", "plan-stage");
  const advance = el("div", "", "plan-stage-amount");
  advance.append(edit(el("span", "", "money"), value, "advance", "Первый платёж"));
  first.append(el("div", "Первый платёж", "plan-stage-name"), advance,
    el("p", "Закрепляет дату первого этапа"), el("p", "Оплата сегодня"));
  get("line").replaceChildren(first, ...value.stages.map((stage, index) => {
    const item = el("li", "", "plan-stage");
    const name = el("div", "", "plan-stage-name");
    const stageName = edit(el("span"), stage, "name", `Этап ${index + 1}`,
      value => stageCaptions[value.toLocaleLowerCase("ru")]?.[0] || value);
    name.append(stageName);
    const amount = el("div", "", "plan-stage-amount");
    amount.append(edit(el("span", "", "money"), stage, "amount", `Оплата этапа ${index + 1}`));
    const date = edit(el("span"), stage, "date", `Дата и время этапа ${index + 1}`);
    const due = el("p");
    const visit = el("p");
    const visitLabel = el("span");
    visit.append(visitLabel, date);
    function showDate() {
      visitLabel.textContent = (stageCaptions[stage.name.toLocaleLowerCase("ru")]?.[1] || stage.name || "Дата") + " ";
      due.hidden = !stage.date || stage.date < settings.today;
      if (!due.hidden) due.textContent = `Оплата до ${dateLabel(shiftDate(stage.date, -settings.lead_days))}`;
    }
    date.addEventListener("input", showDate);
    stageName.addEventListener("blur", showDate);
    showDate();
    item.append(name, amount, due, visit);
    return item;
  }));
  get("review-title").textContent = "Проверьте план";
  get("result").hidden = get("draft").hidden = get("go").hidden = get("edit-hint").hidden = false;
  updateDraft();
}

async function extract(kind, payload) {
  resetDraft();
  const current = revision;
  message("progress", "Разбираем план…");
  try {
    const value = await request(endpoint() + "/" + kind, payload);
    if (current === revision) renderDraft(value);
  } catch (error) {
    if (current !== revision) return;
    message("error", error.message);
    if (kind === "parse") {
      renderDraft({patient: "", doctor: "", service: "", total: null, advance: null,
        stages: Array.from({length: settings.stages}, () => ({name: "", date: null, amount: null}))});
    }
  } finally {
    if (current === revision) message("progress");
  }
}

function planState(plan) {
  if (plan.stopped) return "Переписка остановлена";
  if (plan.received >= plan.total) return "План оплачен";
  if (plan.first_paid) return plan.received > plan.first_paid
    ? "Оплата по этапам" : "Первый платёж получен";
  if (plan.waiting) return "Ждём ответа";
  if (plan.opened) return "План открыт";
  if (plan.telegram_queued) return "Ссылка в очереди Telegram";
  return plan.web_url ? "План ещё не открыли" : "Ссылка истекла";
}

function planNote(plan) {
  if (plan.stopped || plan.received >= plan.total) return "";
  if (plan.first_paid) return `Получено ${rub(plan.received)}`;
  if (!plan.waiting) return "";
  const next = new Date((plan.follow_sent ? plan.offer_at : plan.follow_at) * 1000);
  return next.getTime() > settings.now * 1000 && moscowDay.format(next) === shiftDate(settings.today, 1)
    ? `Напишем завтра в ${moscowTime.format(next)}` : "";
}

function showShare(plan) {
  const url = plan.telegram_url || plan.web_url;
  if (!url) return message("error", "Личная ссылка больше не доступна");
  issued = plan;
  const link = get("share-url");
  link.href = url;
  link.hidden = true;
  get("qr").replaceChildren(shareQr(link.href, "QR-код личной ссылки на план"));
  message("share-note", plan.telegram_url
    ? "Пациент наведёт камеру телефона на код и откроет свой план в Telegram"
    : "Пациент наведёт камеру телефона на код и откроет свой план в браузере");
  message("share-state", planState(plan));
  get("result").hidden = get("share").hidden = false;
}

function renderToday() {
  const plans = settings.plans.filter(plan => moscowDay.format(plan.created * 1000) === settings.today)
    .sort((a, b) => Number(Boolean(a.first_paid)) - Number(Boolean(b.first_paid)));
  const serialized = JSON.stringify(plans);
  if (serialized === displayedPlans) return;
  displayedPlans = serialized;
  get("count").textContent = plans.length;
  get("today").replaceChildren(...plans.map(plan => {
    const item = el("li");
    const who = el("div", "", "who");
    const name = el(plan.web_url && !plan.opened && !plan.telegram_queued ? "button" : "b", plan.patient);
    if (name.tagName === "BUTTON") {
      name.type = "button";
      name.className = "plan-person";
      name.setAttribute("aria-label", `Показать QR плана · ${plan.patient}`);
      name.addEventListener("click", () => {
        resetDraft();
        source.value = "";
        showShare(plan);
        get("copy").focus();
      });
    }
    who.append(name, el("span", [capitalize(plan.service), plan.doctor && `врач ${plan.doctor}`].filter(Boolean).join(", ")));
    const bar = el("span", "", "bar");
    bar.setAttribute("aria-hidden", "true");
    let remaining = plan.received;
    let paid = 0;
    const payments = [plan.advance, ...plan.stages.map(stage => stage.amount)].filter(amount => amount > 0);
    for (const due of payments) {
      remaining -= due;
      if (remaining >= 0) paid++;
      bar.append(el("i", "", remaining >= 0 ? "ok" : ""));
    }
    const progress = el("span", "", "bar-cell");
    progress.setAttribute("role", "img");
    progress.setAttribute("aria-label", `Оплачено этапов ${paid} из ${payments.length}`);
    progress.append(bar, el("span", `${paid} из ${payments.length}`, "cap"));
    item.append(who, el("span", rub(plan.total), "money"), progress,
      el("span", planState(plan), plan.first_paid && !plan.stopped ? "tag ok" : "tag wait"));
    const note = planNote(plan);
    if (note) item.append(el("span", note));
    return item;
  }));
  if (!plans.length) get("today").append(el("li", "Сегодня планов пока нет", "plan-empty muted"));
  const current = issued && plans.find(plan => plan.code === issued.code);
  if (current) message("share-state", planState(current));
}

async function loadPlans() {
  const selected = shop.value;
  const loaded = await request(endpoint());
  if (shop.value !== selected) return;
  settings = loaded;
  source.disabled = false;
  get("photo").hidden = !settings.media;
  get("voice").hidden = !settings.media || !voiceType;
  renderToday();
  updateDraft();
}

async function issue() {
  if (!draft || confirmPlan.disabled) return;
  confirming = true;
  source.disabled = shop.disabled = get("photo").disabled = get("voice").disabled = true;
  editors.forEach(({node}) => { node.contentEditable = "false"; });
  updateDraft();
  message("error");
  const {contact, ...values} = draft;
  issueCode ||= Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  try {
    const plan = await request(endpoint(), {...values, contact: contact?.code ?? null, code: issueCode});
    for (const {node} of editors) {
      node.contentEditable = "false";
      node.setAttribute("aria-readonly", "true");
      node.classList.remove("ed");
    }
    draft = null;
    get("go").hidden = get("known").hidden = true;
    get("edit-hint").hidden = true;
    get("review-title").textContent = "План выдан";
    if (plan.telegram_queued) {
      message("done", "Ссылка поставлена в очередь Telegram");
    } else {
      showShare(plan);
      if (!get("share").hidden) get("share-title").focus();
    }
    await loadPlans();
  } catch (error) {
    message("error", error.message);
  } finally {
    confirming = false;
    source.disabled = shop.disabled = get("photo").disabled = get("voice").disabled = false;
    if (draft) editors.forEach(({node}) => { node.contentEditable = "plaintext-only"; });
    updateDraft();
  }
}

source.addEventListener("input", () => {
  resetDraft();
  const text = source.value;
  if (text.trim()) timer = setTimeout(() => extract("parse", {text}), 800);
});
source.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.isComposing) {
    event.preventDefault();
    void issue();
  }
});
confirmPlan.addEventListener("click", issue);
get("copy").addEventListener("click", async () => {
  const link = get("share-url");
  try {
    await navigator.clipboard.writeText(link.href);
    message("share-state", "Ссылка скопирована");
  } catch {
    link.hidden = false;
    link.focus();
  }
});
get("photo").addEventListener("click", () => get("file").click());
get("file").addEventListener("change", () => {
  const input = get("file");
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  if (file.size > 4 * 1024 * 1024) return message("error", "Прикрепите файл размером до 4 МБ");
  source.value = `Фото плана · ${file.name}`;
  void extract("media", file);
});

get("voice").addEventListener("click", async () => {
  if (recording) {
    if (recording.state === "recording") recording.stop();
    return;
  }
  if (starting) return;
  starting = true;
  const selected = shop.value;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({audio: true});
    if (shop.value !== selected || confirming) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    resetDraft();
    source.disabled = shop.disabled = get("photo").disabled = true;
    const button = get("voice");
    const label = button.querySelector("span");
    const chunks = [];
    recording = new MediaRecorder(stream, {mimeType: voiceType});
    button.setAttribute("aria-pressed", "true");
    label.textContent = "Остановить";
    const stop = setTimeout(() => recording?.state === "recording" && recording.stop(), 60_000);
    const release = () => stream.getTracks().forEach(track => track.stop());
    window.addEventListener("pagehide", release, {once: true});
    recording.addEventListener("dataavailable", event => { if (event.data.size) chunks.push(event.data); });
    recording.addEventListener("stop", () => {
      clearTimeout(stop);
      window.removeEventListener("pagehide", release);
      release();
      recording = null;
      source.disabled = shop.disabled = get("photo").disabled = false;
      button.setAttribute("aria-pressed", "false");
      label.textContent = "Голосом";
      if (!chunks.length) {
        message("error", "Голосовое сообщение не записалось");
        return;
      }
      source.value = "Голосовой план";
      void extract("media", new Blob(chunks, {type: voiceType}));
    });
    recording.start();
  } catch {
    stream?.getTracks().forEach(track => track.stop());
    recording = null;
    source.disabled = shop.disabled = get("photo").disabled = false;
    message("error", "Не удалось включить микрофон. Проверьте доступ в браузере");
  } finally {
    starting = false;
  }
});

shop.addEventListener("change", () => {
  resetDraft();
  source.value = "";
  source.disabled = true;
  loadPlans().catch(error => message("error", error.message));
});
request("/api/seller/treatment").then(({shops}) => {
  for (const [id, name] of Object.entries(shops)) shop.add(new Option(name, id));
  shop.hidden = shop.length < 2;
  if (shops.quiet) shop.value = "quiet";
  if (shop.length === 1) message("clinic", shop.options[0].text);
  if (shop.length) return loadPlans();
}).catch(error => message("error", error.message));
setInterval(() => {
  if (!document.hidden && settings && !confirming && !recording) void loadPlans().catch(() => {});
}, 15_000);
