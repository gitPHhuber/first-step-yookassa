const params = new URLSearchParams(location.search);
const clinic = params.get("clinic") ?? "";
const api = "/api/clinics/" + encodeURIComponent(clinic);
const storageKey = "first-step.demo-session." + clinic;
const intents = new Set(["chat", "book", "visits", "pay", "prices", "reminder"]);
function acceptsIntent(value) {
    if (typeof value !== "string") return false;
    if (embedded && parentOrigin === location.origin && /^pay:[a-f0-9]{32}:[1-9][0-9]{0,5}$/.test(value)) return true;
    if (embedded && parentOrigin === location.origin && /^plan_stage:[a-f0-9]{32}:[1-9][0-9]{0,8}:[1-9][0-9]{0,2}$/.test(value)) return true;
    return intents.has(value) || /^service:[a-z0-9][a-z0-9_-]{0,47}$/.test(value);
}
const labels = { book: "Записаться", visits: "Мои записи", pay: "Оплата", prices: "Услуги и цены", reminder: "Напоминание о приёме" };
const channel = params.get("channel") ?? "";
const parentOrigin = getParentOrigin();
const embedded = window.parent !== window && parentOrigin !== null && /^[a-f0-9]{32}$/.test(channel);
const chat = document.querySelector("#chat");
const accessNote = document.querySelector("#access-note");
const conversation = document.querySelector("#conversation");
const feedback = document.querySelector("#feedback");
const form = document.querySelector("#message-form");
const input = document.querySelector("#message");
const sendButton = document.querySelector("#send-button");
const closeButton = document.querySelector("#close-chat");
const retryButton = document.querySelector("#retry-button");
const reminderPanel = document.querySelector("#reminder");
const reminderText = document.querySelector("#reminder-text");
const reminderActions = document.querySelector("#reminder-actions");
const pendingDeliveries = new Map();

let token = null;
let registered = false;
let ready = false;
let busy = false;
let opened = !embedded;
let opening = false;
let queuedOpen = null;
let openingIntent = "chat";
let currentActions = [];
let visibleReplyId = null;
let sessionVersion = 0;
let conversationVersion = 0;
let authVersion = 0;
let authPromise = null;
let authCandidate = null;
let reminderId = null;
let reminderLoading = false;
let visitVersion = 0;

function getParentOrigin() {
    try {
        const value = params.get("parent_origin");
        const url = new URL(value);
        return ["http:", "https:"].includes(url.protocol) && url.origin === value ? value : null;
    } catch { return null; }
}

function storedToken() {
    try {
        if (embedded && parentOrigin === location.origin && typeof window.parent.AtlasPatient?.getToken === "function") {
            const value = window.parent.AtlasPatient.getToken(clinic);
            return typeof value === "string" && value ? value : null;
        }
        return localStorage.getItem(storageKey);
    } catch {
        return null;
    }
}

function notifyParent(type, extra = {}) {
    if (embedded) window.parent.postMessage({ source: "atlas-widget", type, clinic, channel, ...extra }, parentOrigin);
}

function patientChanged() {
    if (!embedded || parentOrigin !== location.origin) return;
    // This carries no patient records or bearer, and cannot reach an external clinic page.
    window.parent.dispatchEvent(new window.parent.CustomEvent("atlas:patient-changed", { detail: { clinic } }));
}

function showFeedback(text, isError = false) {
    feedback.textContent = text;
    feedback.toggleAttribute("data-error", isError);
}

function clearReminder() {
    reminderId = null;
    reminderPanel.hidden = true;
    reminderText.textContent = "";
    reminderActions.replaceChildren();
    pendingDeliveries.delete("reminder");
}

function resetConversation() {
    sessionVersion++;
    conversationVersion++;
    ready = false;
    busy = false;
    queuedOpen = null;
    pendingDeliveries.clear();
    clearReminder();
    currentActions = [];
    visibleReplyId = null;
    conversation.querySelectorAll(".message").forEach((bubble) => bubble.remove());
    input.value = "";
    showFeedback("");
    retryButton.hidden = true;
    updateControls();
}

function setRegistration(available) {
    if (!available) {
        if (registered || ready) resetConversation();
        if (embedded) opened = false;
    }
    registered = available;
    chat.hidden = !available;
    accessNote.hidden = available || embedded;
    updateControls();
    notifyParent("state", { registered: available });
}

async function authorize() {
    const candidate = storedToken();
    if (authPromise && candidate === authCandidate) return authPromise;
    const version = ++authVersion;
    if (candidate !== token) {
        const wasRegistered = registered;
        resetConversation();
        token = candidate;
        registered = false;
        chat.hidden = true;
        if (wasRegistered) notifyParent("state", { registered: false });
    }
    if (!candidate) {
        setRegistration(false);
        return false;
    }
    authCandidate = candidate;
    const check = (async () => {
        let available = null;
        try {
            const response = await fetch(api + "/cabinet", {
                headers: { Accept: "application/json", Authorization: "Bearer " + candidate },
                credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
            });
            if (response.ok) {
                const profile = await response.json();
                available = profile.phone_connected === true || profile.telegram_connected === true;
            } else if ([401, 403, 404].includes(response.status)) available = false;
        } catch {
            // A temporary outage does not identify a different patient.
        }
        if (version !== authVersion || storedToken() !== candidate) return false;
        if (available === null) {
            if (registered) showFeedback("Не удалось проверить соединение с кабинетом. Попробуйте ещё раз.", true);
            return false;
        }
        setRegistration(available);
        return available;
    })();
    authPromise = check;
    try { return await check; }
    finally { if (authPromise === check) authPromise = null; }
}

function updateControls() {
    form.setAttribute("aria-busy", String(busy));
    input.disabled = !ready || !registered;
    sendButton.disabled = busy || !ready || !registered || !input.value.trim();
    currentActions.forEach((button) => { button.disabled = busy || !ready || !registered; });
    for (const button of reminderActions.children) button.disabled = busy || !ready || !registered;
}

function ensureSession(version) {
    if (version !== sessionVersion || !registered || token !== storedToken()) {
        throw new Error("Сессия изменилась. Откройте ассистента снова.");
    }
}

async function request(path, { method = "GET", data, authenticated = false } = {}) {
    const version = sessionVersion;
    const headers = { Accept: "application/json" };
    if (authenticated) {
        ensureSession(version);
        headers.Authorization = "Bearer " + token;
    }
    if (data) headers["Content-Type"] = "application/json";
    const response = await fetch(api + path, {
        method, headers, body: data ? JSON.stringify(data) : undefined,
        credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
    });
    if (authenticated) ensureSession(version);
    if (authenticated && response.status === 401) {
        setRegistration(false);
        throw new Error("Сессия истекла. Войдите в личный кабинет.");
    }
    if (!response.ok) throw new Error("Не удалось выполнить запрос. Попробуйте снова.");
    const result = await response.json();
    if (authenticated) ensureSession(version);
    return result;
}

async function deliver(text, deliveryChannel, replyTo = null) {
    let delivery = pendingDeliveries.get(deliveryChannel);
    if (delivery?.text !== text) {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        const requestId = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
        delivery = { text, requestId, replyTo };
        pendingDeliveries.set(deliveryChannel, delivery);
    }
    // Keep the receipt after a lost response so a manual retry cannot duplicate a booking/payment.
    const message = await request("/chat", {
        method: "POST", data: { text, request_id: delivery.requestId, ...(delivery.replyTo ? { reply_to: delivery.replyTo } : {}) }, authenticated: true,
    });
    pendingDeliveries.delete(deliveryChannel);
    patientChanged();
    return { ...message, receiptId: delivery.requestId };
}

function addMessage(text, user = false) {
    const bubble = document.createElement("article");
    bubble.className = user ? "message message-user" : "message";
    bubble.setAttribute("aria-label", user ? "Вы" : "Ассистент");
    const paragraph = document.createElement("p");
    paragraph.textContent = text;
    bubble.append(paragraph);
    conversation.append(bubble);
    return bubble;
}

function scrollToMessage(bubble) {
    const offset = bubble.getBoundingClientRect().top - conversation.getBoundingClientRect().top;
    conversation.scrollTop += offset - 14;
}

function actionButton(label, onClick) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "action";
    button.textContent = label;
    button.addEventListener("click", () => { void onClick(button); });
    return button;
}

function showReply(message) {
    currentActions.forEach((button) => { button.disabled = true; });
    currentActions = [];
    const bubble = addMessage(message.text);
    if (message.actions?.length) {
        const actions = document.createElement("div");
        actions.className = "actions";
        for (const action of message.actions) {
            const button = actionButton(action.label, (element) => send(action.value, action.label, element));
            if (!actions.childElementCount && /^(pay|agree|demo):/.test(action.value)) button.classList.add("action-payment");
            actions.append(button);
            currentActions.push(button);
        }
        bubble.append(actions);
    }
    scrollToMessage(bubble);
    // Per-window memory: another tab must not silently replace the numbered
    // options that this patient is looking at. Update only after rendering.
    visibleReplyId = message.receiptId ?? null;
}

function errorText(error) {
    return error instanceof TypeError || error.name === "TimeoutError"
        ? "Не удалось связаться с ассистентом. Проверьте соединение и повторите действие."
        : error.message;
}

async function perform(task, pendingMessage) {
    if (!ready || !registered || busy) return;
    busy = true;
    const version = sessionVersion;
    conversationVersion++;
    updateControls();
    showFeedback(pendingMessage);
    try {
        if (!await authorize()) return;
        ensureSession(version);
        await task();
        ensureSession(version);
        showFeedback("");
    } catch (error) {
        if (version === sessionVersion && registered) showFeedback(errorText(error), true);
    } finally {
        if (version === sessionVersion) {
            busy = false;
            updateControls();
            void flushQueuedOpen();
            void refreshReminder();
        }
    }
}

async function send(value, label, action = null, typed = false) {
    await perform(async () => {
        const outgoing = typed ? addMessage(label, true) : null;
        if (outgoing) scrollToMessage(outgoing);
        let message;
        try {
            message = await deliver(value, "chat", typed ? visibleReplyId : null);
        } catch (error) {
            outgoing?.remove();
            throw error;
        }
        if (!outgoing) addMessage(label, true);
        if (typed && input.value.trim() === value) input.value = "";
        showReply(message);
    }, "Ассистент отвечает…");
    if (opened && action && ready) (currentActions[0] ?? input).focus({ preventScroll: true });
}

function showReminder({ text, actions }) {
    reminderText.textContent = text;
    reminderActions.replaceChildren(...actions.map((action) => (
        actionButton(action.label, () => answerReminder(action.value))
    )));
    reminderPanel.hidden = false;
    updateControls();
}

async function answerReminder(value) {
    await perform(async () => {
        const message = await deliver(value, "reminder");
        const command = value.split(":", 1)[0];
        if (command === "decline" || command === "move") showReminder(message);
        else {
            if (command === "visits") clearReminder();
            showReply(message);
        }
    }, "Обновляем запись…");
    if (opened && ready) input.focus({ preventScroll: true });
}

async function refreshReminder() {
    const externalEmbed = embedded && parentOrigin !== location.origin;
    if (!registered || (!externalEmbed && (!ready || !opened)) || busy || reminderLoading || document.hidden) return;
    reminderLoading = true;
    const version = conversationVersion;
    const visits = visitVersion;
    try {
        const { reminder } = await request("/reminder", { authenticated: true });
        if (version !== conversationVersion || visits !== visitVersion || !registered) return;
        if (externalEmbed) notifyParent("reminder", { due: Boolean(reminder) });
        if (!reminder) { if (reminderId) clearReminder(); }
        else if (reminderId !== reminder.id) { reminderId = reminder.id; showReminder(reminder); }
    } catch {
        // Background connection failures do not replace the patient's current reply.
    } finally {
        reminderLoading = false;
        if (visits !== visitVersion) void refreshReminder();
    }
}

async function connect(intent = "chat") {
    if (!registered || busy) return;
    openingIntent = intent;
    busy = true;
    const version = sessionVersion;
    showFeedback("Подключаем ассистента…");
    retryButton.hidden = true;
    updateControls();
    try {
        const profile = await request("");
        ensureSession(version);
        document.querySelector("#clinic-name").textContent = profile.name + " · запись и оплата";
        const greeting = await deliver(intent === "chat" ? "resume" : intent, "opening");
        ready = true;
        showReply(greeting);
        showFeedback("");
    } catch (error) {
        if (version === sessionVersion && registered) {
            showFeedback(errorText(error), true);
            retryButton.hidden = false;
        }
    } finally {
        if (version === sessionVersion) {
            busy = false;
            updateControls();
            void flushQueuedOpen();
            void refreshReminder();
        }
    }
}

function openChat(intent) {
    if (!acceptsIntent(intent)) return;
    opened = true;
    queuedOpen = { intent, owner: storedToken() };
    return flushQueuedOpen();
}

async function flushQueuedOpen() {
    if (!queuedOpen || opening || busy || !opened) return;
    const request = queuedOpen;
    queuedOpen = null;
    if (!request.owner || request.owner !== storedToken()) return;
    opening = true;
    try {
        if (!await authorize() || !opened || request.owner !== storedToken() || queuedOpen) return;
        if (busy) {
            queuedOpen = request;
            return;
        }
        const { intent } = request;
        if (embedded) closeButton.focus({ preventScroll: true });
        if (!ready) await connect(intent);
        else if (intent !== "chat") {
            let label = labels[intent] ?? "Записаться к выбранному врачу";
            if (intent.startsWith("pay:")) label = "Оплата выбранного визита";
            if (intent.startsWith("plan_stage:")) label = "Обсудить этап плана лечения";
            await send(intent, label);
        }
        else void refreshReminder();
    } finally {
        opening = false;
        void flushQueuedOpen();
    }
}

function clearOpen() {
    opened = false;
    queuedOpen = null;
}

function closeChat() {
    clearOpen();
    notifyParent("close");
}

form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (text && !sendButton.disabled) void send(text, text, null, true);
});
input.addEventListener("input", updateControls);
input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!sendButton.disabled) form.requestSubmit();
});
closeButton.addEventListener("click", closeChat);
retryButton.addEventListener("click", async () => {
    if (await authorize()) await connect(openingIntent);
});
document.addEventListener("keydown", (event) => {
    if (!embedded || !opened) return;
    if (event.key === "Escape") { event.preventDefault(); closeChat(); }
    if (event.key === "Tab") {
        const controls = Array.from(chat.querySelectorAll('button:not(:disabled), textarea:not(:disabled), [tabindex="0"]')).filter((el) => el.getClientRects().length);
        const first = controls[0];
        const last = controls.at(-1);
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
});
window.addEventListener("message", (event) => {
    if (!embedded || event.source !== window.parent || event.origin !== parentOrigin) return;
    const data = event.data;
    if (!data || data.source !== "atlas-widget" || data.clinic !== clinic || data.channel !== channel) return;
    if (data.type === "open" && acceptsIntent(data.intent)) void openChat(data.intent);
    else if (data.type === "close") clearOpen();
    else if (data.type === "session") void authorize();
    else if (data.type === "visit-changed" && parentOrigin === location.origin) {
        visitVersion++;
        void refreshReminder();
    }
});
window.addEventListener("storage", (event) => {
    if (event.key === storageKey || event.key === null) void authorize();
});
document.addEventListener("visibilitychange", async () => {
    if (!document.hidden && await authorize()) void refreshReminder();
});

if (/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) {
    document.querySelector("#cabinet-link").href = "/cabinet?clinic=" + encodeURIComponent(clinic);
    closeButton.hidden = !embedded;
    accessNote.hidden = embedded;
    if (embedded) void authorize().then((available) => { if (available) void refreshReminder(); });
    else void openChat(acceptsIntent(params.get("intent")) ? params.get("intent") : "chat");
    window.setInterval(async () => { if (!document.hidden && await authorize()) void refreshReminder(); }, 60000);
} else {
    document.querySelector("#access-message").textContent = "Проверьте код клиники в настройках виджета.";
}
