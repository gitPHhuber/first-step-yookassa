(() => {
  const clinic = "atlas";
  let opening = false;
  const patient = window.AtlasPatient;
  const accountLink = document.querySelector(".account-link");
  const accountLabel = accountLink.querySelector("[data-cabinet-label]");
  let accountVersion = 0;

  async function refreshAccountLink() {
    const version = ++accountVersion;
    const token = patient?.getToken(clinic);
    accountLink.removeAttribute("data-signed-in");
    accountLabel.textContent = token ? "Личный кабинет" : "Войти в кабинет";
    if (!token) return;
    try {
      const account = await patient.getCabinet(clinic);
      if (version !== accountVersion || token !== patient.getToken(clinic)) return;
      accountLink.toggleAttribute("data-signed-in", account?.verified === true);
      accountLabel.textContent = account?.verified ? "Мой кабинет" : "Войти в кабинет";
    } catch {
      // The cabinet link also works while account status is unavailable.
    }
  }

  window.addEventListener("atlas:patient-changed", (event) => {
    if (event.detail?.clinic === clinic) void refreshAccountLink();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) void refreshAccountLink();
  });
  void refreshAccountLink();

  document.addEventListener("click", async (event) => {
    const trigger = event.target.closest("[data-book-visit]");
    if (!trigger || event.defaultPrevented || event.button > 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (opening) return;
    const service = trigger.dataset.bookService;
    const intent = typeof service === "string" && /^[a-z0-9][a-z0-9_-]{0,47}$/.test(service)
      ? "service:" + service : "book";
    if (!document.querySelector('[data-atlas-chat="' + clinic + '"]')) {
      location.assign(trigger.href || "/cabinet?" + new URLSearchParams({ clinic, intent }));
      return;
    }
    opening = true;
    trigger.setAttribute("aria-busy", "true");
    let feedback = trigger.parentElement.querySelector(".booking-feedback");
    if (!feedback) {
      feedback = document.createElement("span");
      feedback.className = "booking-feedback";
      feedback.setAttribute("role", "status");
      trigger.after(feedback);
    }
    feedback.textContent = "";
    try {
      if (!patient) throw new Error("Patient access is unavailable");
      const cabinet = await patient.getCabinet(clinic);
      if (!cabinet?.verified && !await patient.signIn(clinic)) return;
      window.dispatchEvent(new CustomEvent("atlas:open-chat", { detail: { clinic, intent } }));
    } catch {
      feedback.textContent = "Не удалось открыть запись. Проверьте соединение и попробуйте снова.";
    } finally {
      trigger.removeAttribute("aria-busy");
      opening = false;
    }
  });
})();
