(() => {
  if (document.body.dataset.page !== "cabinet") return;

  const clinics = new Map([["atlas", "АТЛАС"], ["demo-clinic", "Сфера"]]);
  const parameters = new URLSearchParams(location.search);
  const clinic = clinics.has(parameters.get("clinic")) ? parameters.get("clinic") : "atlas";
  const assistantEnabled = parameters.get("assistant") !== "off";
  const patient = window.AtlasPatient;
  const element = (id) => document.getElementById(id);
  const dateFormat = new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Moscow",
  });
  const timeFormat = new Intl.DateTimeFormat("ru-RU", {
    hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
  });
  const rubles = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", minimumFractionDigits: 0, maximumFractionDigits: 2 });
  const visitStates = new Map([
    ["scheduled", "Ожидает подтверждения"], ["confirmed", "Визит подтверждён"], ["cancelled", "Визит отменён"],
  ]);
  const paymentStates = new Map([
    ["not_created", "Счёт ещё не создан"], ["pending", "Ожидает оплаты"],
    ["succeeded", "Оплачено"], ["cancelled", "Оплата отменена"],
  ]);
  let token = patient?.getToken(clinic) ?? null;
  let cabinet = null;
  let requestVersion = 0;
  let activeRequest = null;
  let refreshTimer;
  let actionPending = false;
  let logoutPending = false;
  let assistantScript = null;
  let assistantReady = null;
  const visitActions = window.AtlasVisitActions?.({
    clinic, patient, assistantEnabled,
    onPayment(visit, ownerToken) {
      return access(`pay:${visit.id}:${visit.revision}`, undefined, {
        id: visit.id, revision: visit.revision, token: ownerToken,
      });
    },
    async reload() {
      let result = await refreshCabinet();
      while (activeRequest) result = await activeRequest;
      return result;
    },
  });
  const plans = window.AtlasTreatmentPlans?.({
    clinic, patient, assistantEnabled,
    onSignIn: () => access("plans"),
    onDiscuss: (intent, ownerToken, plan) => access(intent, undefined, undefined, ownerToken, plan),
    onUnauthorized: () => refreshCabinet(),
  });
  const afterVisit = assistantEnabled && window.AtlasAfterVisit?.({
    clinic, patient, onUnauthorized: scheduleRefresh,
  });

  function feedback(message = "", retry = false) {
    element("portal-feedback").textContent = message;
    element("retry-load").hidden = !retry;
  }

  function upcomingVisit() {
    if (cabinet?.verified !== true) return null;
    return (cabinet?.visits ?? [])
      .filter((visit) => visit.visit_status !== "cancelled" && Date.parse(visit.starts_at) > Date.now())
      .sort((a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at))[0];
  }

  function textNode(tag, className, value) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = value;
    return node;
  }

  function visitRow(visit) {
    const row = document.createElement("li");
    row.className = "visit-row";
    row.dataset.visitId = visit.id;
    row.tabIndex = -1;
    row.dataset.visitStatus = visit.visit_status;
    row.dataset.paymentStatus = visit.payment_status;
    const start = new Date(visit.starts_at);
    const when = textNode("div", "visit-when", "");
    when.append(
      textNode("span", "visit-date", dateFormat.format(start)),
      textNode("span", "visit-time", timeFormat.format(start) + " МСК"),
    );
    const main = textNode("div", "visit-main", "");
    main.append(textNode("h3", "visit-service", visit.service_name), textNode("p", "visit-doctor", visit.doctor));
    const details = textNode("div", "visit-details", "");
    details.append(
      textNode("span", "visit-amount", rubles.format(visit.amount)),
      textNode("span", "visit-status", visit.visit_status !== "cancelled" && start.getTime() <= Date.now()
        ? "Время визита прошло" : visitStates.get(visit.visit_status) ?? "Статус визита уточняется"),
      textNode("span", "visit-payment", paymentStates.get(visit.payment_status) ?? "Статус оплаты уточняется"),
    );
    row.append(when, main, details);
    const controls = visitActions?.controls(visit);
    if (controls) row.append(controls);
    row.append(visitReference(visit));
    return row;
  }

  function visitReference(visit) {
    const ownerToken = token;
    const reference = textNode("div", "visit-reference", "");
    const copy = textNode("button", "visit-reference-button", "Скопировать номер визита");
    copy.type = "button";
    copy.setAttribute("aria-label", "Скопировать номер визита: " + visit.service_name + ", " + dateFormat.format(new Date(visit.starts_at)));
    const number = document.createElement("input");
    number.className = "visit-reference-number";
    number.type = "text";
    number.readOnly = true;
    number.spellcheck = false;
    number.value = visit.id;
    number.setAttribute("aria-label", "Номер визита для администратора");
    number.hidden = true;
    const status = textNode("p", "visit-reference-status", "");
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    copy.addEventListener("click", async () => {
      if (!ownerToken || ownerToken !== patient?.getToken(clinic) || !cabinet?.verified) {
        scheduleRefresh();
        return;
      }
      copy.disabled = true;
      try {
        if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
        await navigator.clipboard.writeText(visit.id);
        if (ownerToken === patient.getToken(clinic)) {
          number.hidden = true;
          status.textContent = "Номер визита скопирован. Передайте его администратору для подготовки плана.";
        }
      } catch {
        if (ownerToken === patient.getToken(clinic)) {
          number.hidden = false;
          number.focus();
          number.select();
          status.textContent = "Номер выделен. Скопируйте его и передайте администратору для подготовки плана.";
        }
      } finally {
        copy.disabled = false;
      }
    });
    number.addEventListener("click", () => number.select());
    reference.append(copy, number, status);
    return reference;
  }

  function render() {
    const verified = cabinet?.verified === true;
    const next = upcomingVisit();
    document.body.dataset.patient = verified ? "registered" : "guest";
    element("account-label").textContent = verified ? cabinet.account?.label || "Пациент клиники" : "Гостевой доступ";
    element("account-channel").textContent = verified
      ? cabinet.phone_connected && cabinet.telegram_connected ? "Вы вошли · Телефон и Telegram"
        : cabinet.telegram_connected ? "Вы вошли через Telegram" : "Вы вошли по телефону"
      : "Вход по телефону или через Telegram";
    element("account-login").hidden = verified;
    element("account-logout").hidden = !verified;
    element("account-logout").disabled = logoutPending;
    element("phone-label").textContent = cabinet?.phone_connected ? "Телефон подключён" : "Вход по телефону";
    element("telegram-label").textContent = cabinet?.telegram_connected ? "Telegram подключён" : "Связать Telegram";
    element("assistant-nav").hidden = !verified || !assistantEnabled;
    plans?.setSession(token, verified);
    if (afterVisit) afterVisit.setSession(verified && !logoutPending ? token : null);

    element("scheduling-title").textContent = next
      ? dateFormat.format(new Date(next.starts_at)) + " в " + timeFormat.format(new Date(next.starts_at))
      : "Запланируйте визит";
    element("scheduling-detail").textContent = next
      ? next.service_name + " · " + next.doctor
      : "Выберите удобное время для консультации.";
    if (element("scheduling-status")) {
      element("scheduling-status").hidden = !next;
      element("scheduling-status").textContent = next
        ? (visitStates.get(next.visit_status) ?? "") + " · Время московское"
        : "";
    }
    element("hero-action").textContent = next ? "Управлять визитом"
      : !assistantEnabled && verified ? "Подключить ассистента"
      : verified ? "Выбрать время" : "Войти и записаться";
    const showAssistant = verified && assistantEnabled;
    element("secondary-title").textContent = showAssistant ? "Ассистент клиники" : "Мои визиты";
    element("secondary-text").textContent = showAssistant
      ? "Поможет выбрать время, подтвердить визит и оплатить приём."
      : "Ваши записи и сведения об оплате — в одном месте.";
    element("secondary-action").textContent = showAssistant ? "Открыть чат" : "Открыть визиты";
    element("secondary-icon")?.setAttribute("href", "/demo/icons.svg#" + (showAssistant ? "spark" : "visits"));
    const visits = verified ? (cabinet.visits ?? []) : [];
    element("visits-note").textContent = !verified
      ? "Войдите, чтобы увидеть свои записи и оплату."
      : visits.length ? "Подтвердите приём или измените планы. История записей и оплаты сохранится. Время московское." : "У вас пока нет записей. Выберите время первого визита.";
    const upcoming = visits.filter((visit) => visit.visit_status !== "cancelled" && Date.parse(visit.starts_at) > Date.now())
      .sort((a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at));
    const history = visits.filter((visit) => !upcoming.includes(visit))
      .sort((a, b) => Date.parse(b.starts_at) - Date.parse(a.starts_at));
    element("upcoming-group").hidden = !upcoming.length;
    element("history-group").hidden = !history.length;
    element("upcoming-list").replaceChildren(...upcoming.map(visitRow));
    element("history-list").replaceChildren(...history.map(visitRow));
    element("visits-book").textContent = !assistantEnabled && verified
      ? "Подключить ассистента" : verified ? "Записаться на приём" : "Войти и записаться";
  }

  function syncSession() {
    const current = patient?.getToken(clinic) ?? null;
    if (current !== token) {
      token = current;
      cabinet = null;
      requestVersion += 1;
      visitActions?.reset();
      feedback();
      render();
    }
    return current;
  }

  function refreshCabinet() {
    clearTimeout(refreshTimer);
    const requestedToken = syncSession();
    const version = ++requestVersion;
    const request = (async () => {
      element("visit-list").setAttribute("aria-busy", "true");
      try {
        const result = await patient.getCabinet(clinic);
        if (version !== requestVersion) return;
        if (requestedToken !== patient.getToken(clinic)) {
          scheduleRefresh();
          return;
        }
        cabinet = result?.verified === true ? result : null;
        feedback();
        render();
        plans?.refresh();
        if (afterVisit) afterVisit.refresh();
        return cabinet;
      } catch {
        if (version !== requestVersion) return;
        if (requestedToken !== patient.getToken(clinic)) {
          scheduleRefresh();
          return;
        }
        feedback(cabinet
          ? "Не удалось обновить кабинет. Показаны последние загруженные данные."
          : "Не удалось загрузить кабинет. Проверьте соединение и попробуйте снова.", true);
      } finally {
        if (version === requestVersion) element("visit-list").setAttribute("aria-busy", "false");
      }
    })();
    activeRequest = request;
    request.finally(() => { if (activeRequest === request) activeRequest = null; });
    return request;
  }

  function scheduleRefresh() {
    syncSession();
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refreshCabinet, 40);
  }

  function currentView() {
    const section = new URLSearchParams(location.search).get("section");
    return ["visits", "plans"].includes(section) ? section : "overview";
  }

  function showView(view, navigate = false) {
    if (navigate && view !== currentView()) {
      const url = new URL(location.href);
      if (["visits", "plans"].includes(view)) url.searchParams.set("section", view);
      else url.searchParams.delete("section");
      history.pushState(null, "", url);
    }
    for (const name of ["overview", "visits", "plans"]) {
      element("panel-" + name).hidden = view !== name;
      document.querySelectorAll('[data-view="' + name + '"]').forEach((button) => {
        if (view === name) button.setAttribute("aria-current", "page");
        else button.removeAttribute("aria-current");
      });
    }
    const navigation = document.querySelector(".portal-nav");
    const selected = navigation?.querySelector('[aria-current="page"]');
    if (selected && navigation.scrollWidth > navigation.clientWidth) {
      const bounds = navigation.getBoundingClientRect();
      const item = selected.getBoundingClientRect();
      // Reveal the complete active tab without moving the page vertically.
      navigation.scrollLeft += item.right > bounds.right ? item.right - bounds.right
        : item.left < bounds.left ? item.left - bounds.left : 0;
    }
    plans?.show(view === "plans");
  }

  function mountAssistant() {
    if (!assistantEnabled) return Promise.resolve(false);
    if (assistantReady) return assistantReady;
    assistantReady = new Promise((resolve) => {
      assistantScript = document.createElement("script");
      assistantScript.src = "/widget/embed.js";
      assistantScript.dataset.clinic = clinic;
      assistantScript.addEventListener("load", () => resolve(true), { once: true });
      assistantScript.addEventListener("error", () => {
        assistantScript.remove();
        assistantReady = null;
        feedback("Ассистент временно недоступен. Попробуйте открыть чат ещё раз.");
        resolve(false);
      }, { once: true });
      element("assistant-container").append(assistantScript);
    });
    return assistantReady;
  }

  function currentPaymentVisit(context) {
    if (!assistantEnabled || !context.token || context.token !== patient.getToken(clinic) || !cabinet?.verified) return false;
    const visit = cabinet.visits?.find((item) => item.id === context.id);
    return visit?.revision === context.revision && ["scheduled", "confirmed"].includes(visit.visit_status)
      && ["not_created", "pending"].includes(visit.payment_status) && Date.parse(visit.starts_at) > Date.now();
  }

  async function access(intent, channel, paymentVisit, planToken, plan) {
    if (actionPending || logoutPending) return;
    actionPending = true;
    const trigger = document.activeElement;
    trigger?.setAttribute("aria-busy", "true");
    try {
      if (activeRequest) await activeRequest;
      syncSession();
      if (planToken && (planToken !== patient.getToken(clinic) || !cabinet?.verified)) {
        feedback("Вход в кабинет изменился. Откройте актуальный план лечения.");
        return;
      }
      if (paymentVisit) {
        if (!currentPaymentVisit(paymentVisit)) {
          feedback("Запись или вход в кабинет изменились. Проверьте актуальные визиты.");
          return;
        }
        // Opening a discussion must not reuse a paid, moved or differently owned appointment.
        let fresh = await refreshCabinet();
        while (activeRequest) fresh = await activeRequest;
        if (!fresh?.verified || !currentPaymentVisit(paymentVisit)) {
          feedback(fresh?.verified
            ? "Данные записи изменились. Проверьте её актуальное состояние в кабинете."
            : "Не удалось обновить запись. Проверьте соединение и повторите действие.", !fresh?.verified);
          return;
        }
      }
      const verified = cabinet?.verified === true;
      if (channel || !verified) {
        const accepted = channel ? await patient.manage(clinic, channel, verified) : await patient.signIn(clinic);
        if (!accepted) return;
        await refreshCabinet();
        // A focus or identity event can request fresher data while this load runs.
        while (activeRequest) await activeRequest;
        if (!cabinet?.verified) return;
      }
      if (intent === "account") {
        element("account-logout").focus({ preventScroll: true });
        return;
      }
      if (intent === "plans") {
        showView("plans", true);
        return;
      }
      if (!assistantEnabled) {
        element("enable-assistant").scrollIntoView({ block: "center", behavior: "smooth" });
        element("enable-assistant").focus({ preventScroll: true });
        return;
      }
      const accessToken = syncSession();
      if (plan) {
        if (!afterVisit?.openPlan) throw new Error("Plan routing unavailable");
        // A linked plan already has its own conversation and payment history.
        // Only a successful lookup with no matching binding permits legacy chat.
        if (await afterVisit.openPlan(plan, planToken)) return;
      }
      if (await mountAssistant() && accessToken === patient.getToken(clinic) && cabinet?.verified
        && (!paymentVisit || currentPaymentVisit(paymentVisit)) && (!planToken || planToken === patient.getToken(clinic))
        && (!plan || plan.button.isConnected)) {
        window.dispatchEvent(new CustomEvent("atlas:open-chat", { detail: { clinic, intent } }));
      }
    } catch {
      if (plan?.status.isConnected && planToken === patient.getToken(clinic)) {
        plan.status.textContent = "Не удалось открыть обсуждение плана. Проверьте соединение и попробуйте снова.";
        plan.status.hidden = false;
      } else {
        feedback("Не удалось открыть кабинет. Проверьте соединение и попробуйте снова.", true);
      }
    } finally {
      trigger?.removeAttribute("aria-busy");
      actionPending = false;
    }
  }

  async function logout() {
    if (logoutPending || actionPending) return;
    const departingToken = syncSession();
    if (!departingToken) return;
    logoutPending = true;
    if (afterVisit) afterVisit.setSession(null);
    const logoutButton = element("account-logout");
    logoutButton.disabled = true;
    logoutButton.textContent = "Выходим…";
    try {
      await patient.signOut(clinic);
      if (!syncSession()) {
        element("account-login").focus({ preventScroll: true });
      }
    } catch {
      await refreshCabinet();
      if (syncSession() === departingToken) {
        feedback("Не удалось выйти из кабинета. Проверьте соединение и нажмите «Выйти» ещё раз.");
      } else if (!token) {
        element("account-login").focus({ preventScroll: true });
      }
    } finally {
      logoutPending = false;
      logoutButton.disabled = false;
      logoutButton.textContent = "Выйти";
      if (afterVisit && token && cabinet?.verified) {
        afterVisit.setSession(token);
        afterVisit.refresh();
      }
    }
  }

  document.title = "Личный кабинет · " + clinics.get(clinic);
  element("brand-name").textContent = clinics.get(clinic);
  element("integration-link").href = "/integration?" + new URLSearchParams({ clinic });
  element("clinic-home").href = clinic === "atlas" ? "/" : element("integration-link").href;
  element("clinic-brand").href = element("clinic-home").href;
  element("clinic-brand").setAttribute("aria-label", clinics.get(clinic) + (clinic === "atlas" ? " — главная сайта" : " — стенд клиники"));
  if (clinic !== "atlas") {
    element("clinic-home").querySelector("span").textContent = "К стенду клиники";
  }
  element("today").textContent = new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "long", timeZone: "Europe/Moscow",
  }).format(new Date());
  element("assistant-off").hidden = assistantEnabled;
  const enabledUrl = new URL(location.href);
  enabledUrl.searchParams.delete("assistant");
  enabledUrl.searchParams.delete("intent");
  element("enable-assistant").href = enabledUrl.href;
  render();
  showView(currentView());

  if (!patient) {
    feedback("Вход временно недоступен. Обновите страницу и попробуйте снова.");
    return;
  }
  document.querySelectorAll("[data-view]").forEach((button) => {
    button.addEventListener("click", () => showView(button.dataset.view, true));
  });
  window.addEventListener("popstate", () => showView(currentView()));
  element("hero-action").addEventListener("click", () => {
    if (!upcomingVisit()) return access("book");
    showView("visits", true);
    element("main")?.focus({ preventScroll: true });
  });
  element("visits-book").addEventListener("click", () => access("book"));
  element("secondary-action").addEventListener("click", () => {
    if (cabinet?.verified && assistantEnabled) access("chat");
    else {
      showView("visits", true);
      element("main")?.focus({ preventScroll: true });
    }
  });
  element("assistant-nav").addEventListener("click", () => access("chat"));
  element("account-login").addEventListener("click", () => access("account"));
  element("account-logout").addEventListener("click", logout);
  element("phone-access").addEventListener("click", () => access("chat", "phone"));
  element("telegram-access").addEventListener("click", () => access("chat", "telegram"));
  element("retry-load").addEventListener("click", refreshCabinet);
  for (const eventName of ["atlas:patient-changed", "atlas:session-changed", "atlas:visit-changed"]) {
    window.addEventListener(eventName, (event) => { if (event.detail?.clinic === clinic) scheduleRefresh(); });
  }
  window.addEventListener("focus", scheduleRefresh);
  window.addEventListener("pageshow", (event) => { if (event.persisted) scheduleRefresh(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) scheduleRefresh(); });
  mountAssistant();
  const loaded = refreshCabinet();
  const bookingIntent = parameters.get("intent");
  if (bookingIntent === "book" || /^service:[a-z0-9][a-z0-9_-]{0,47}$/.test(bookingIntent ?? "")) {
    const cleanUrl = new URL(location.href);
    cleanUrl.searchParams.delete("intent");
    history.replaceState(null, "", cleanUrl);
    // Consuming the intent avoids reopening login/chat on reload or Back.
    if (performance.getEntriesByType("navigation")[0]?.type !== "reload") {
      loaded.then(() => access(bookingIntent));
    }
  }
})();
