(() => {
  if (window.AtlasPatient) return;

  const sessionPrefix = "first-step.demo-session.";
  const memory = new Map();
  const temporary = new Set();
  const pendingSessions = new Map();
  let activeDialog = null;

  function validClinic(clinic) {
    if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) throw new Error("Проверьте выбранную клинику.");
    return clinic;
  }

  function getToken(clinic) {
    validClinic(clinic);
    if (temporary.has(clinic)) return memory.get(clinic) ?? null;
    try {
      const token = localStorage.getItem(sessionPrefix + clinic);
      memory.set(clinic, token);
      return token;
    } catch {
      temporary.add(clinic);
      return memory.get(clinic) ?? null;
    }
  }

  function announce(clinic) {
    for (const name of ["atlas:session-changed", "atlas:patient-changed"]) {
      window.dispatchEvent(new CustomEvent(name, { detail: { clinic } }));
    }
  }

  function saveToken(clinic, token) {
    memory.set(clinic, token);
    try {
      if (token) localStorage.setItem(sessionPrefix + clinic, token);
      else localStorage.removeItem(sessionPrefix + clinic);
      temporary.delete(clinic);
    } catch {
      temporary.add(clinic);
    }
    announce(clinic);
  }

  async function request(clinic, path, { method = "GET", data, token = getToken(clinic) } = {}) {
    const headers = { Accept: "application/json" };
    if (token) headers.Authorization = "Bearer " + token;
    if (data) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch("/api/clinics/" + encodeURIComponent(validClinic(clinic)) + path, {
        method, headers, body: data ? JSON.stringify(data) : undefined,
        credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10000),
      });
    } catch {
      throw new Error("Не удалось связаться с клиникой. Проверьте соединение и повторите попытку.");
    }
    if (response.status === 401) {
      if (getToken(clinic) === token) saveToken(clinic, null);
      const error = new Error("Сессия истекла. Запросите новый код для входа.");
      error.status = 401;
      throw error;
    }
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      const detail = typeof body?.detail === "string" && response.status < 500 ? body.detail : null;
      throw new Error(detail || "Не удалось выполнить запрос. Попробуйте ещё раз.");
    }
    return response.status === 204 ? null : response.json();
  }

  async function getCabinet(clinic) {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const token = getToken(clinic);
      if (!token) return null;
      try {
        const cabinet = await request(clinic, "/cabinet", { token });
        // Never render another patient's result after a change in a second tab.
        if (getToken(clinic) === token) return cabinet;
      } catch (error) {
        if (error.status !== 401) throw error;
        const replacement = getToken(clinic);
        if (!replacement || replacement === token) return null;
      }
    }
    throw new Error("Вход изменился в другой вкладке. Повторите действие.");
  }

  async function ensureSession(clinic) {
    if (getToken(clinic)) return getToken(clinic);
    if (!pendingSessions.has(clinic)) {
      pendingSessions.set(clinic, request(clinic, "/sessions", { method: "POST", token: null })
        .then(({ token }) => {
          const current = getToken(clinic);
          if (current) return current;
          saveToken(clinic, token);
          return token;
        }).finally(() => pendingSessions.delete(clinic)));
    }
    return pendingSessions.get(clinic);
  }

  function requireCurrentSession(clinic, token) {
    if (getToken(clinic) !== token) throw new Error("Вход изменился в другой вкладке. Повторите действие.");
  }

  async function signOut(clinic) {
    const token = getToken(clinic);
    if (!token) return;
    try {
      await request(clinic, "/sessions/current", { method: "DELETE", token });
    } catch (error) {
      if (error.status !== 401 && getToken(clinic) === token) throw error;
    }
    if (getToken(clinic) === token) saveToken(clinic, null);
  }

  async function visitAction(clinic, text, requestId) {
    const token = getToken(clinic);
    if (!token) throw new Error("Войдите в кабинет, чтобы изменить запись.");
    const reply = await request(clinic, "/chat", {
      method: "POST", data: { text, request_id: requestId }, token,
    });
    requireCurrentSession(clinic, token);
    return reply;
  }

  function telegramAddress(value) {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      return url.protocol === "https:" && url.hostname === "t.me" && !url.username && !url.password ? url.href : null;
    } catch {
      return null;
    }
  }

  function openAccess(clinic, preferredChannel = "phone", verified = false) {
    validClinic(clinic);
    if (activeDialog?.clinic === clinic) return activeDialog.promise;
    if (activeDialog) activeDialog.close(false);

    let resolve;
    const promise = new Promise((complete) => { resolve = complete; });
    const previousFocus = document.activeElement;
    const dialog = document.createElement("dialog");
    dialog.className = "patient-access";
    dialog.setAttribute("aria-labelledby", "patient-access-title");
    dialog.innerHTML = `
      <button class="patient-close" type="button" aria-label="Закрыть вход">×</button>
      <h2 id="patient-access-title">Ваш кабинет</h2>
      <p class="patient-intro">Записи, напоминания и помощь клиники — под рукой.</p>
      <div class="patient-methods" role="group" aria-label="Способ входа">
        <button type="button" data-method="phone" aria-pressed="true">Войти по телефону</button>
        <button type="button" data-method="telegram" aria-pressed="false">Telegram</button>
      </div>
      <section data-panel="phone">
        <form class="patient-form" data-form="phone">
          <label for="patient-number">Номер телефона</label>
          <input id="patient-number" name="phone" type="tel" autocomplete="tel" inputmode="tel" placeholder="+7 900 000-00-00" maxlength="30" required>
          <p class="patient-hint">Для показа используйте вымышленный номер. Учебный код выдаёт организатор в локальном терминале.</p>
          <button class="patient-primary" type="submit">Получить код</button>
        </form>
        <form class="patient-form" data-form="code" hidden>
          <p class="patient-code-info"></p>
          <label for="patient-challenge">Идентификатор запроса</label>
          <div class="patient-copy-row">
            <input id="patient-challenge" readonly spellcheck="false">
            <button type="button" data-copy aria-label="Копировать идентификатор">Копировать</button>
          </div>
          <label for="patient-code">Код из терминала</label>
          <input id="patient-code" name="code" type="text" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" placeholder="6 цифр" required>
          <button class="patient-primary" type="submit">Войти</button>
          <button class="patient-text-button" data-back type="button">Изменить номер</button>
        </form>
      </section>
      <section data-panel="telegram" hidden>
        <form class="patient-form" data-form="telegram-login">
          <label for="patient-telegram-code">Код из Telegram</label>
          <p class="patient-hint" id="patient-telegram-code-hint">В меню бота нажмите «👤 Войти на сайт» или отправьте <code>/login</code>. Вставьте сюда одноразовый код из личного чата.</p>
          <input id="patient-telegram-code" name="code" type="text" autocomplete="one-time-code" autocapitalize="none" spellcheck="false" maxlength="24" aria-describedby="patient-telegram-code-hint" required>
          <button class="patient-primary" type="submit">Войти через Telegram</button>
        </form>
        <div class="patient-telegram-linking">
          <p class="patient-hint" data-telegram-note></p>
          <button class="patient-text-button" data-telegram type="button">Подключить Telegram</button>
          <a class="patient-primary" data-telegram-link target="_blank" rel="noopener noreferrer" hidden>Открыть Telegram</a>
          <button class="patient-text-button" data-telegram-check type="button" hidden>Я подключил Telegram</button>
          <button class="patient-text-button" data-use-phone type="button" hidden>Войти по телефону</button>
        </div>
      </section>
      <p class="patient-feedback" role="status" aria-live="polite"></p>
      <p class="patient-storage-note" hidden>В этом браузере вход сохранится до обновления страницы.</p>`;
    document.body.append(dialog);
    const query = (selector) => dialog.querySelector(selector);
    const feedback = query(".patient-feedback");
    const phoneForm = query('[data-form="phone"]');
    const codeForm = query('[data-form="code"]');
    const telegramForm = query('[data-form="telegram-login"]');
    const phoneInput = query("#patient-number");
    const codeInput = query("#patient-code");
    const telegramCode = query("#patient-telegram-code");
    const challengeInput = query("#patient-challenge");
    const telegramLink = query("[data-telegram-link]");
    const telegramStart = query("[data-telegram]");
    const telegramCheck = query("[data-telegram-check]");
    let closed = false;
    let busy = false;
    let channel = preferredChannel;
    let challenge = null;
    let telegramLinkRequest = null;
    let checking = false;
    telegramForm.hidden = verified;
    query("[data-telegram-note]").textContent = verified
      ? "Подключите Telegram к своему кабинету, чтобы продолжить общение в боте клиники."
      : "Для первого входа можно создать кабинет через Telegram.";
    if (!verified) telegramStart.textContent = "Создать кабинет через Telegram";

    function message(text, isError = false) {
      feedback.textContent = text;
      feedback.toggleAttribute("data-error", isError);
    }

    function resetCode() {
      challenge = null;
      codeForm.reset();
      codeForm.hidden = true;
      phoneForm.hidden = false;
    }

    function resetTelegramLink() {
      telegramLinkRequest = null;
      telegramLink.removeAttribute("href");
      telegramLink.hidden = true;
      telegramCheck.hidden = true;
      telegramStart.hidden = false;
    }

    function chooseMethod(method) {
      channel = method;
      dialog.querySelectorAll("[data-method]").forEach((button) => {
        button.setAttribute("aria-pressed", String(button.dataset.method === method));
      });
      dialog.querySelectorAll("[data-panel]").forEach((panel) => { panel.hidden = panel.dataset.panel !== method; });
      message("");
      if (method === "phone") (challenge ? codeInput : phoneInput).focus();
      else if (!telegramLink.hidden) telegramLink.focus();
      else (telegramForm.hidden ? telegramStart : telegramCode).focus();
    }

    function close(success) {
      if (closed) return;
      closed = true;
      clearInterval(poll);
      window.removeEventListener("focus", checkTelegram);
      document.removeEventListener("visibilitychange", checkTelegram);
      window.removeEventListener("atlas:session-changed", sessionChanged);
      phoneForm.reset();
      codeForm.reset();
      telegramForm.reset();
      resetTelegramLink();
      dialog.close();
      dialog.remove();
      if (activeDialog?.promise === promise) activeDialog = null;
      if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
      resolve(success);
    }

    function completed() {
      announce(clinic);
      close(true);
    }

    async function perform(task, pendingMessage) {
      if (busy || closed) return;
      busy = true;
      dialog.setAttribute("aria-busy", "true");
      dialog.querySelectorAll("button, input").forEach((element) => { element.disabled = true; });
      message(pendingMessage);
      try {
        await task();
      } catch (error) {
        if (error.status === 401 || (challenge && challenge.token !== getToken(clinic))) resetCode();
        message(error.message, true);
      } finally {
        busy = false;
        dialog.removeAttribute("aria-busy");
        dialog.querySelectorAll("button, input").forEach((element) => { element.disabled = false; });
        query(".patient-storage-note").hidden = !temporary.has(clinic);
      }
    }

    async function checkTelegram() {
      if (closed || document.hidden || channel !== "telegram" || !telegramLinkRequest || checking || busy) return;
      const currentLink = telegramLinkRequest;
      if (Date.now() >= currentLink.expires) {
        resetTelegramLink();
        message("Ссылка истекла. Получите новую для подключения.");
        return;
      }
      checking = true;
      try {
        const cabinet = await getCabinet(clinic);
        if (closed || busy || channel !== "telegram" || currentLink !== telegramLinkRequest
          || currentLink.token !== getToken(clinic)) return;
        if (cabinet?.telegram_connected) completed();
        else message("Ожидаем подключения в Telegram. После перехода нажмите «Начать» в боте.");
      } catch (error) {
        if (!closed) message(error.message, true);
      } finally {
        checking = false;
      }
    }

    function sessionChanged(event) {
      if (event.detail?.clinic !== clinic || closed || busy) return;
      if (challenge && challenge.token !== getToken(clinic)) {
        resetCode();
        message("Вход изменился в другой вкладке. При необходимости запросите новый код.");
      }
      if (telegramLinkRequest && telegramLinkRequest.token !== getToken(clinic)) resetTelegramLink();
      void checkTelegram();
    }

    phoneForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      await perform(async () => {
        const token = await ensureSession(clinic);
        if (closed) return;
        const result = await request(clinic, "/phone/challenge", { method: "POST", token, data: { phone: phoneInput.value.trim() } });
        if (closed) return;
        requireCurrentSession(clinic, token);
        challenge = { id: result.challenge_id, token };
        challengeInput.value = result.challenge_id;
        query(".patient-code-info").textContent = "Передайте организатору идентификатор запроса. Код действует " + Math.ceil(result.expires_in / 60) + " мин.";
        phoneForm.hidden = true;
        codeForm.hidden = false;
        codeInput.value = "";
        message("");
      }, "Получаем код…");
      if (!closed && challenge) codeInput.focus();
    });

    codeForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!challenge || busy) return;
      if (challenge.token !== getToken(clinic)) {
        resetCode();
        message("Вход изменился. Запросите новый код.", true);
        return;
      }
      await perform(async () => {
        const token = challenge.token;
        const result = await request(clinic, "/phone/verify", {
          method: "POST", token, data: { challenge_id: challenge.id, code: codeInput.value.trim() },
        });
        if (closed) return;
        requireCurrentSession(clinic, token);
        saveToken(clinic, result.token);
        completed();
      }, "Подтверждаем вход…");
      if (!closed) { codeInput.value = ""; (challenge ? codeInput : phoneInput).focus(); }
    });

    telegramForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const code = telegramCode.value.trim();
      if (!/^[A-Za-z0-9_-]{24}$/.test(code)) {
        message("Вставьте код из сообщения бота целиком.", true);
        telegramCode.focus();
        return;
      }
      await perform(async () => {
        const token = await ensureSession(clinic);
        if (closed) return;
        const cabinet = await request(clinic, "/cabinet", { token });
        if (closed) return;
        requireCurrentSession(clinic, token);
        if (cabinet?.verified) {
          throw new Error("В браузере уже открыт кабинет. Сначала выйдите из него.");
        }
        const result = await request(clinic, "/telegram/login", { method: "POST", token, data: { code } });
        if (closed) return;
        requireCurrentSession(clinic, token);
        saveToken(clinic, result.token);
        completed();
      }, "Подтверждаем вход через Telegram…");
      if (!closed) {
        telegramCode.value = "";
        telegramCode.focus();
      }
    });

    telegramStart.addEventListener("click", () => {
      void perform(async () => {
        const token = await ensureSession(clinic);
        if (closed) return;
        const cabinet = await request(clinic, "/cabinet", { token });
        if (closed) return;
        requireCurrentSession(clinic, token);
        if (cabinet?.telegram_connected) { completed(); return; }
        const result = await request(clinic, "/link", { method: "POST", token });
        if (closed) return;
        requireCurrentSession(clinic, token);
        const url = telegramAddress(result.telegram_url);
        if (!url) {
          message("Telegram-бот этой клиники пока не подключён. Войдите по телефону.");
          query("[data-use-phone]").hidden = false;
          return;
        }
        telegramLink.href = url;
        telegramLink.hidden = false;
        telegramStart.hidden = true;
        telegramCheck.hidden = false;
        telegramLinkRequest = { token, expires: Date.now() + result.expires_in * 1000 };
        message("Перейдите по ссылке и нажмите «Начать». Кабинет откроется после привязки.");
        telegramLink.focus();
      }, "Готовим подключение…");
    });
    telegramCheck.addEventListener("click", () => { void checkTelegram(); });
    query("[data-use-phone]").addEventListener("click", () => chooseMethod("phone"));
    query("[data-back]").addEventListener("click", () => { resetCode(); message(""); phoneInput.focus(); });
    query("[data-copy]").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(challengeInput.value);
        message("Идентификатор скопирован.");
      } catch {
        challengeInput.focus();
        challengeInput.select();
        message("Идентификатор выделен. Скопируйте его с клавиатуры.");
      }
    });
    dialog.querySelectorAll("[data-method]").forEach((button) => {
      button.addEventListener("click", () => chooseMethod(button.dataset.method));
    });
    query(".patient-close").addEventListener("click", () => close(false));
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); if (!busy) close(false); });
    const poll = window.setInterval(() => { void checkTelegram(); }, 3000);
    window.addEventListener("focus", checkTelegram);
    document.addEventListener("visibilitychange", checkTelegram);
    window.addEventListener("atlas:session-changed", sessionChanged);
    activeDialog = { clinic, promise, close };
    dialog.showModal();
    chooseMethod(preferredChannel);
    return promise;
  }

  window.addEventListener("storage", (event) => {
    if (event.key === null) {
      activeDialog?.close(false);
      const clinics = [...memory.keys()];
      memory.clear();
      temporary.clear();
      clinics.forEach(announce);
    } else if (event.key.startsWith(sessionPrefix)) {
      const clinic = event.key.slice(sessionPrefix.length);
      if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) return;
      if (event.newValue === null && activeDialog?.clinic === clinic) activeDialog.close(false);
      memory.set(clinic, event.newValue);
      temporary.delete(clinic);
      announce(clinic);
    }
  });

  window.AtlasPatient = Object.freeze({
    getToken,
    getCabinet,
    visitAction,
    signOut,
    signIn: (clinic) => openAccess(clinic),
    manage: (clinic, channel, verified) => openAccess(clinic, channel === "telegram" ? "telegram" : "phone", verified),
  });
})();
