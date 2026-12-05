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

function resetDraft() {
  clearTimeout(timer);
  revision++;
  draft = issued = issueCode = null;
  contactChecking = false;
  get("draft").hidden = get("share").hidden = true;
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
  message("known", draft.contact
    ? `Чат «${draft.patient}» уже связан с планом от ${day.format(new Date(draft.contact.created * 1000))}, новый план придёт туда`
    : "");
  confirmPlan.textContent = draft.contact ? "Отправить план в Telegram" : "Подготовить QR и ссылку";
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

function edit(node, target, key, label) {
  const money = ["total", "advance", "amount"].includes(key);
  const format = () => {
    const value = target[key];
    if (value == null || value === "") {
      node.textContent = key === "total" ? "Укажите сумму" : label;
      return;
    }
    if (key === "total") {
      node.textContent = price.format(value) + " ";
      node.append(el("span", "₽", "cur"));
    } else {
      node.textContent = money ? rub(value) : key === "date" ? dateLabel(value) : value;
    }
  };
  node.contentEditable = "plaintext-only";
  node.setAttribute("role", "textbox");
  node.setAttribute("aria-label", label);
  if (money) node.inputMode = "numeric";
  node.spellcheck = false;
  format();
  let previous;
  node.addEventListener("focus", () => {
    previous = target[key];
    if (money || key === "date" || !previous) node.textContent = previous ?? "";
  });
  node.addEventListener("input", () => {
    const value = node.textContent.trim();
    target[key] = money ? amountInput(value) : key === "date" ? dateInput(value) : value;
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

function renderDraft(value) {
  draft = value;
  editors = [];
  get("facts").replaceChildren(...[["patient", "Пациент"], ["doctor", "Врач"], ["service", "Лечение"],
    ["total", "Вся сумма"]].map(([key, label]) => {
    const item = el("div");
    item.append(el("dt", label), edit(el("dd", "", key === "total" ? "num" : ""), value, key, label));
    return item;
  }));
  const first = el("li", "", "next");
  first.append(edit(el("span", "", "pl-sum"), value, "advance", "Первый платёж"),
    el("span", "Первый платёж", "pl-what"), el("span", "Сегодня, закрепляет дату первого этапа", "pl-when"));
  get("line").replaceChildren(first, ...value.stages.map((stage, index) => {
    const item = el("li");
    const name = edit(el("span", "", "pl-what"), stage, "name", `Этап ${index + 1}`);
    const date = edit(el("span"), stage, "date", `Дата этапа ${index + 1}`);
    const caption = el("span", "", "pl-when");
    const due = document.createTextNode("");
    function showDate() {
      due.textContent = stage.date
        ? `Оплата до ${dateLabel(shiftDate(stage.date, -settings.lead_days))}, ${stage.name.toLocaleLowerCase("ru")} ` : "";
    }
    name.addEventListener("input", showDate);
    date.addEventListener("input", showDate);
    showDate();
    caption.append(due, date);
    item.append(edit(el("span", "", "pl-sum"), stage, "amount", `Оплата этапа ${index + 1}`), name, caption);
    return item;
  }));
  get("draft").hidden = get("go").hidden = false;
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
    ? `Оплачено ${rub(plan.received)} из ${rub(plan.total)}` : `Первый платёж ${rub(plan.first_paid)} оплачен`;
  if (plan.waiting) {
    const next = new Date((plan.follow_sent ? plan.offer_at : plan.follow_at) * 1000);
    return next.getTime() > settings.now * 1000 && moscowDay.format(next) === shiftDate(settings.today, 1)
      ? `Думает, напомним завтра в ${moscowTime.format(next)}` : "Думает";
  }
  if (plan.opened) return "План открыт";
  if (plan.telegram_queued) return "Ссылка в очереди Telegram";
  return plan.web_url ? "План ещё не открыли" : "Ссылка истекла";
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
    ? "Он наводит камеру телефона, открывается бот клиники с его планом. Печатать и вводить ему ничего не нужно"
    : "Пациент наводит камеру телефона и открывает свой план в браузере");
  message("share-state", planState(plan));
  get("share").hidden = false;
}

function renderToday() {
  const plans = settings.plans.filter(plan => moscowDay.format(plan.created * 1000) === settings.today)
    .sort((a, b) => Number(Boolean(a.first_paid)) - Number(Boolean(b.first_paid)));
  const serialized = JSON.stringify(plans);
  if (serialized === displayedPlans) return;
  displayedPlans = serialized;
  get("count").textContent = plans.length;
  get("today").replaceChildren(...plans.map(plan => {
    const item = el("li", "", "today");
    const who = el("span");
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
    who.append(name, el("span", [plan.service, plan.doctor].filter(Boolean).join(" · "), "sub muted small"));
    const sum = el("span", price.format(plan.total) + " ", "num m");
    sum.append(el("span", "₽", "cur"));
    const mini = el("span", "", "mini");
    mini.setAttribute("aria-hidden", "true");
    let remaining = plan.received;
    for (const due of [plan.advance, ...plan.stages.map(stage => stage.amount)]) {
      remaining -= due;
      mini.append(el("i", "", plan.received > 0 && remaining >= 0 ? "paid" : ""));
    }
    item.append(who, sum, mini, el("span", planState(plan), plan.first_paid ? "state ok" : "state"));
    return item;
  }));
  if (!plans.length) get("today").append(el("li", "Сегодня планов пока нет", "muted"));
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
  const intro = settings.media ? (voiceType ? "Напишите как привыкли, сфотографируйте план лечения или скажите голосом. "
    : "Напишите как привыкли или сфотографируйте план лечения. ") : "Напишите как привыкли. ";
  get("intro").textContent = intro + "Суммы по этапам посчитает программа, пациент получит план в Telegram";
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
    }
    draft = null;
    get("go").hidden = get("known").hidden = true;
    if (plan.telegram_queued) {
      message("done", "Ссылка поставлена в очередь Telegram");
    } else {
      showShare(plan);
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
  const text = source.value.trim();
  if (text) timer = setTimeout(() => extract("parse", {text}), 800);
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
  if (shop.length) return loadPlans();
}).catch(error => message("error", error.message));
setInterval(() => {
  if (!document.hidden && settings && !confirming && !recording) void loadPlans().catch(() => {});
}, 15_000);
