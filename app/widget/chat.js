const params = new URLSearchParams(location.search);
const clinic = params.get("clinic") ?? "";
const openingMessage = params.get("intent") === "book" ? "book" : "start";
const api = "/api/clinics/" + encodeURIComponent(clinic);
const storageKey = "first-step.demo-session." + clinic;
const conversation = document.querySelector("#conversation");
const feedback = document.querySelector("#feedback");
const form = document.querySelector("#message-form");
const input = document.querySelector("#message");
const sendButton = document.querySelector("#send-button");
const linkButton = document.querySelector("#link-button");
const retryButton = document.querySelector("#retry-button");
const demoNote = document.querySelector("#demo-note");
const reminderPanel = document.querySelector("#reminder");
const reminderText = document.querySelector("#reminder-text");
const reminderActions = document.querySelector("#reminder-actions");
const phoneButton = document.querySelector("#phone-button");
const phoneStatus = document.querySelector("#phone-connected");
const phoneDialog = document.querySelector("#phone-dialog");
const phoneForm = document.querySelector("#phone-form");
const codeForm = document.querySelector("#code-form");
const phoneNumber = document.querySelector("#phone-number");
const phoneCode = document.querySelector("#phone-code");
const phoneChallengeInput = document.querySelector("#phone-challenge");
const codeExpiry = document.querySelector("#code-expiry");
const phoneFeedback = document.querySelector("#phone-feedback");

let token = storedToken();
let busy = false;
let ready = false;
let currentActions = [];
const pendingDeliveries = new Map();
let reminderId = null;
let reminderLoading = false;
let reminderRefreshPending = false;
let conversationVersion = 0;
let phoneChallenge = null;
let replacementPending = false;

function storedToken() {
    try {
        return localStorage.getItem(storageKey);
    } catch {
        showTemporaryProfile();
        return null;
    }
}

function saveToken(value) {
    token = value;
    try {
        if (value) localStorage.setItem(storageKey, value);
        else localStorage.removeItem(storageKey);
    } catch {
        showTemporaryProfile();
    }
}

function showTemporaryProfile() {
    demoNote.textContent = "Учебные записи и платежи. Демо-профиль действует до закрытия или обновления страницы.";
}

function showFeedback(text, isError = false) {
    feedback.textContent = text;
    feedback.toggleAttribute("data-error", isError);
}

function showPhoneFeedback(text, isError = false) {
    phoneFeedback.textContent = text;
    phoneFeedback.toggleAttribute("data-error", isError);
}

function showPhoneStatus(connected) {
    phoneButton.hidden = connected;
    phoneStatus.hidden = !connected;
}

function resetConversation() {
    pendingDeliveries.clear();
    clearReminder();
    currentActions = [];
    conversation.querySelectorAll(".message").forEach((bubble) => bubble.remove());
    input.value = "";
}

function recoverReplacedSession() {
    if (!replacementPending) return;
    replacementPending = false;
    if (phoneDialog.open) phoneDialog.close();
    void connect();
}

function updateControls() {
    form.setAttribute("aria-busy", String(busy));
    input.disabled = !ready;
    sendButton.disabled = busy || !ready;
    linkButton.disabled = busy || !ready;
    phoneButton.disabled = busy || !ready;
    phoneDialog.setAttribute("aria-busy", String(busy));
    phoneDialog.querySelectorAll("input, button").forEach((control) => { control.disabled = busy; });
    currentActions.forEach((button) => { button.disabled = busy || !ready; });
    for (const button of reminderActions.children) button.disabled = busy || !ready;
}

async function request(path, { method = "GET", data, authenticated = false } = {}) {
    const headers = { Accept: "application/json" };
    const requestToken = authenticated ? token : null;
    if (authenticated) headers.Authorization = "Bearer " + requestToken;
    if (data) headers["Content-Type"] = "application/json";
    const response = await fetch(api + path, {
        method,
        headers,
        body: data ? JSON.stringify(data) : undefined,
        credentials: "omit",
        redirect: "error",
        signal: AbortSignal.timeout(10000),
    });
    if (response.status === 401 && authenticated) {
        if (token === requestToken) {
            const replacement = storedToken();
            if (replacement && replacement !== requestToken) {
                token = replacement;
                resetConversation();
                replacementPending = true;
            } else if (replacement === requestToken) {
                saveToken(null);
            } else {
                token = null;
            }
            pendingDeliveries.clear();
            ready = false;
            showPhoneStatus(false);
            clearReminder();
        }
        throw new Error("Сессия истекла. Подключитесь снова.");
    }
    if (response.status === 404 && path === "") {
        throw new Error("Клиника с таким кодом недоступна.");
    }
    if (!response.ok) {
        if (response.status === 400 && path.startsWith("/phone/")) {
            const result = await response.json().catch(() => null);
            if (typeof result?.detail === "string") throw new Error(result.detail);
        }
        throw new Error("Не удалось выполнить запрос. Попробуйте снова.");
    }
    return response.json();
}

function reply(text, requestId) {
    const data = { text };
    if (requestId) data.request_id = requestId;
    return request("/chat", { method: "POST", data, authenticated: true });
}

async function deliver(text, channel) {
    let delivery = pendingDeliveries.get(channel);
    if (delivery?.text !== text) {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        const requestId = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
        delivery = { text, requestId };
        pendingDeliveries.set(channel, delivery);
    }
    const message = await reply(text, delivery.requestId);
    pendingDeliveries.delete(channel);
    return message;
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
    // Keep the beginning of a long reply readable.
    const offset = bubble.getBoundingClientRect().top - conversation.getBoundingClientRect().top;
    conversation.scrollTop += offset - 12;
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
            actions.append(button);
            currentActions.push(button);
        }
        bubble.append(actions);
    }
    scrollToMessage(bubble);
}

async function perform(task, pendingMessage, notify = showFeedback) {
    if (busy) return;
    busy = true;
    conversationVersion++;
    updateControls();
    notify(pendingMessage);
    try {
        await task();
        notify("");
    } catch (error) {
        const message = error instanceof TypeError || error.name === "TimeoutError"
            ? "Ассистент недоступен. Проверьте соединение и попробуйте снова."
            : error.message;
        notify(message, true);
    } finally {
        busy = false;
        retryButton.hidden = ready;
        updateControls();
        recoverReplacedSession();
        void refreshReminder();
    }
}

async function send(value, label, action = null) {
    if (!ready || busy) return;
    await perform(async () => {
        const message = await deliver(value, "chat");
        addMessage(label, true);
        if (!action && input.value.trim() === value) input.value = "";
        showReply(message);
        if (action && (document.activeElement === action || document.activeElement === document.body)) {
            (currentActions[0] ?? input).focus({ preventScroll: true });
        }
    }, "Ассистент отвечает…");
}

function clearReminder() {
    reminderId = null;
    reminderPanel.hidden = true;
    reminderText.textContent = "";
    reminderActions.replaceChildren();
    pendingDeliveries.delete("reminder");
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
    if (!ready || busy) return;
    await perform(async () => {
        const message = await deliver(value, "reminder");
        const command = value.split(":", 1)[0];
        if (command === "decline" || command === "move") {
            showReminder(message);
        } else {
            if (command === "visits") clearReminder();
            const bubble = addMessage(message.text);
            scrollToMessage(bubble);
            input.focus({ preventScroll: true });
        }
    }, "Обновляем запись…");
}

async function refreshReminder() {
    if (!ready || busy || document.hidden) return;
    if (reminderLoading) {
        reminderRefreshPending = true;
        return;
    }
    reminderLoading = true;
    const version = conversationVersion;
    try {
        const { reminder } = await request("/reminder", { authenticated: true });
        if (version !== conversationVersion || !ready) return;
        if (!reminder) {
            if (reminderId) clearReminder();
        } else if (reminderId !== reminder.id) {
            reminderId = reminder.id;
            showReminder(reminder);
        }
    } catch (error) {
        // A background network failure should not interrupt the conversation.
        if (!ready && !busy) {
            showFeedback(error.message, true);
            retryButton.hidden = false;
            updateControls();
            recoverReplacedSession();
        }
    } finally {
        reminderLoading = false;
        if (reminderRefreshPending) {
            reminderRefreshPending = false;
            void refreshReminder();
        }
    }
}

async function connect() {
    await perform(async () => {
        const profile = await request("");
        document.querySelector("#clinic-name").textContent = "Ассистент клиники «" + profile.name + "»";
        // Check a restored session on a menu request before starting a new demo profile.
        let greeting;
        if (token) {
            try {
                greeting = await reply(openingMessage);
            } catch (error) {
                if (token) throw error;
            }
        }
        if (!greeting) {
            const session = await request("/sessions", { method: "POST" });
            saveToken(session.token);
            greeting = await reply(openingMessage);
        }
        try {
            const { connected } = await request("/phone", { authenticated: true });
            showPhoneStatus(connected === true);
        } catch (error) {
            if (!token) throw error;
        }
        conversation.querySelectorAll(".message").forEach((bubble) => bubble.remove());
        ready = true;
        showReply(greeting);
    }, "Подключаем ассистента…");
}

function resetPhoneForm() {
    phoneChallenge = null;
    phoneForm.reset();
    codeForm.reset();
    phoneChallengeInput.value = "";
    phoneForm.hidden = false;
    codeForm.hidden = true;
    codeExpiry.textContent = "";
    showPhoneFeedback("");
}

phoneButton.addEventListener("click", () => {
    resetPhoneForm();
    phoneDialog.showModal();
});

document.querySelector("#close-phone").addEventListener("click", () => phoneDialog.close());
document.querySelector("#reset-phone").addEventListener("click", () => {
    resetPhoneForm();
    phoneNumber.focus();
});
phoneDialog.addEventListener("cancel", (event) => {
    if (busy) event.preventDefault();
});
phoneDialog.addEventListener("close", resetPhoneForm);

phoneForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!ready || busy) return;
    await perform(async () => {
        const { challenge_id, expires_in } = await request("/phone/challenge", {
            method: "POST",
            data: { phone: phoneNumber.value.trim() },
            authenticated: true,
        });
        phoneChallenge = challenge_id;
        phoneChallengeInput.value = challenge_id;
        const minutes = Math.ceil(expires_in / 60);
        codeExpiry.textContent = "Срок действия кода — " + minutes + " мин.";
        phoneForm.reset();
        phoneForm.hidden = true;
        codeForm.hidden = false;
    }, "Запрашиваем код…", showPhoneFeedback);
    if (phoneChallenge) phoneCode.focus();
});

codeForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!phoneChallenge || !ready || busy) return;
    let verified = false;
    await perform(async () => {
        const { token: verifiedToken } = await request("/phone/verify", {
            method: "POST",
            data: { challenge_id: phoneChallenge, code: phoneCode.value.trim() },
            authenticated: true,
        });
        saveToken(verifiedToken);
        replacementPending = false;
        resetConversation();
        showPhoneStatus(true);
        ready = false;
        verified = true;
    }, "Проверяем код…", showPhoneFeedback);
    if (verified) {
        phoneDialog.close();
        await connect();
        if (ready) input.focus({ preventScroll: true });
    } else {
        phoneCode.value = "";
        phoneCode.focus();
    }
});

function telegramUrl(value) {
    if (!value) return null;
    try {
        const url = new URL(value);
        if (url.protocol === "https:" && url.hostname === "t.me" && !url.username && !url.password) return url.href;
    } catch {
        return null;
    }
    return null;
}

form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (text) void send(text, text);
});

linkButton.addEventListener("click", () => {
    void perform(async () => {
        const link = await request("/link", { method: "POST", authenticated: true });
        const minutes = Math.ceil(link.expires_in / 60);
        const url = telegramUrl(link.telegram_url);
        const command = "/start " + link.code;
        const instruction = url
            ? "Для привязки аккаунта откройте бота или отправьте ему команду " + command
            : "Telegram-бот для этого стенда пока не подключён. Команда для репетиции — " + command;
        const bubble = addMessage(instruction + "\nСрок действия кода — " + minutes + " мин.");
        if (url) {
            const anchor = document.createElement("a");
            anchor.className = "action";
            anchor.href = url;
            anchor.target = "_blank";
            anchor.rel = "noopener noreferrer";
            anchor.textContent = "Открыть Telegram";
            bubble.append(anchor);
        }
        scrollToMessage(bubble);
    }, "Готовим код подключения…");
});

retryButton.addEventListener("click", () => { void connect(); });

if (/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) {
    void connect();
    document.addEventListener("visibilitychange", () => { void refreshReminder(); });
    window.setInterval(() => { void refreshReminder(); }, 60000);
} else {
    showFeedback("Проверьте код клиники в настройках виджета.", true);
}
