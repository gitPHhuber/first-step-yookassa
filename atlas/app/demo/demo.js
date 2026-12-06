(() => {
  const clinics = new Map([
    ["atlas", "АТЛАС"],
    ["demo-clinic", "Сфера"],
  ]);
  const parameters = new URLSearchParams(location.search);
  const requestedClinic = parameters.get("clinic");
  const clinic = clinics.has(requestedClinic) ? requestedClinic : "atlas";

  function cabinetUrl(profile, assistantEnabled = true) {
    const query = new URLSearchParams({ clinic: profile });
    if (!assistantEnabled) query.set("assistant", "off");
    return "/cabinet?" + query;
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
      document.getElementById("preview-clinic").textContent = clinics.get(profile);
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

  if (document.body.dataset.page === "integration") loadIntegration();
})();
