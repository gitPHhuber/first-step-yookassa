(() => {
  const clinics = new Map([
    ["atlas", "АТЛАС"],
    ["demo-clinic", "Сфера"],
  ]);
  const parameters = new URLSearchParams(location.search);
  const requestedClinic = parameters.get("clinic");
  const clinic = clinics.has(requestedClinic) ? requestedClinic : "atlas";
  const bookingRequested = parameters.get("intent") === "book";

  function cabinetUrl(profile, assistantEnabled = true, book = false) {
    const query = new URLSearchParams({ clinic: profile });
    if (!assistantEnabled) query.set("assistant", "off");
    if (book) query.set("intent", "book");
    return "/cabinet?" + query;
  }

  function loadCabinet() {
    const name = clinics.get(clinic);
    document.title = "Личный кабинет · " + name;
    document.querySelector(".brand").textContent = name;
    document.getElementById("integration-link").href =
      "/integration?" + new URLSearchParams({ clinic });

    if (parameters.get("assistant") === "off") {
      document.getElementById("assistant-off").hidden = false;
      document.getElementById("enable-assistant").href = cabinetUrl(clinic, true, bookingRequested);
      return;
    }

    const moduleScript = document.createElement("script");
    moduleScript.src = "/widget/embed.js";
    moduleScript.dataset.clinic = clinic;
    if (bookingRequested) moduleScript.dataset.intent = "book";
    moduleScript.defer = true;
    const mount = document.getElementById("assistant-container");
    moduleScript.addEventListener("error", () => {
      mount.textContent = "Ассистент временно недоступен. Обновите страницу через несколько секунд.";
    });
    mount.append(moduleScript);
  }

  function loadIntegration() {
    const clinicChoice = document.getElementById("clinic-choice");
    const code = document.getElementById("embed-code");
    const feedback = document.getElementById("copy-feedback");
    const moduleUrl = new URL("/widget/embed.js", location.origin);
    clinicChoice.value = clinic;

    function render() {
      const profile = clinicChoice.value;
      code.value = `<script src="${moduleUrl}" data-clinic="${profile}" defer></script>`;
      document.getElementById("without-assistant").href = cabinetUrl(profile, false);
      document.getElementById("with-assistant").href = cabinetUrl(profile);
      feedback.textContent = "";
    }

    clinicChoice.addEventListener("change", () => {
      const url = new URL(location.href);
      url.searchParams.set("clinic", clinicChoice.value);
      history.replaceState(null, "", url);
      render();
    });
    document.getElementById("copy-code").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(code.value);
        feedback.textContent = "Код скопирован";
      } catch {
        code.focus();
        code.select();
        feedback.textContent = "Код выделен. Скопируйте его с клавиатуры.";
      }
    });
    render();
  }

  if (document.body.dataset.page === "cabinet") loadCabinet();
  if (document.body.dataset.page === "integration") loadIntegration();
})();
