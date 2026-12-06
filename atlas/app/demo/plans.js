(() => {
  window.AtlasTreatmentPlans = ({ clinic, patient, assistantEnabled, onSignIn, onDiscuss, onUnauthorized }) => {
    const element = (id) => document.getElementById(id);
    const list = element("plans-list");
    const state = element("plans-state");
    if (!assistantEnabled) element("plans-intro").textContent = "Этапы, которые утвердил ваш врач, и их стоимость. Вы можете вернуться к плану в любое время.";
    const wholeRubles = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });
    const date = new Intl.DateTimeFormat("ru-RU", {
      day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Moscow",
    });
    const time = new Intl.DateTimeFormat("ru-RU", {
      hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
    });
    let token = null;
    let verified = false;
    let visible = false;
    let version = 0;
    let pending = null;
    let controller = null;

    class InvalidAmount extends Error {}

    function amountKopecks(value) {
      const legacy = value.amount_kopecks;
      if (Object.prototype.hasOwnProperty.call(value, "amount_kopecks_exact")) {
        const exact = value.amount_kopecks_exact;
        if (typeof exact !== "string" || !/^[1-9][0-9]*$/.test(exact)) throw new InvalidAmount();
        const amount = BigInt(exact);
        // The legacy JSON number can be rounded by JavaScript, but must be
        // consistent with the exact string. Never use it for arithmetic.
        if (!Number.isInteger(legacy) || legacy <= 0 || legacy !== Number(amount)) throw new InvalidAmount();
        return amount;
      }
      if (!Number.isSafeInteger(legacy) || legacy <= 0) throw new InvalidAmount();
      return BigInt(legacy);
    }

    function money(kopecks) {
      const fraction = kopecks % 100n;
      return wholeRubles.format(kopecks / 100n) + (fraction ? "," + String(fraction).padStart(2, "0") : "") + "\u00a0₽";
    }

    const node = (tag, className, value = "") => {
      const result = document.createElement(tag);
      result.className = className;
      result.textContent = value;
      return result;
    };

    function showState(kind) {
      const messages = {
        guest: ["Ваш план — в личном кабинете", "Войдите по телефону или через Telegram, чтобы увидеть план, который подготовил для вас врач."],
        loading: ["Загружаем ваш план", "Проверяем актуальную версию и стоимость этапов."],
        empty: ["План появится после консультации", "Когда врач подготовит и утвердит план, здесь будут его назначения, последовательность этапов и стоимость."],
        error: ["Не удалось загрузить план", "Проверьте соединение и попробуйте ещё раз. Для обсуждения этапов нужна актуальная версия плана."],
        invalid: ["Не удалось проверить стоимость плана", "Суммы в полученном плане не согласованы. Попробуйте загрузить его снова или обратитесь в клинику для уточнения."],
      };
      state.hidden = false;
      state.dataset.state = kind;
      element("plans-state-title").textContent = messages[kind][0];
      element("plans-status").textContent = messages[kind][1];
      element("plans-login").hidden = kind !== "guest";
      element("plans-retry").hidden = !["error", "invalid"].includes(kind);
      element("plans-visits").hidden = kind !== "empty";
    }

    // Amounts come only from the approved version; a partial or inconsistent
    // response must never produce a plausible-looking treatment estimate.
    function approvedPlans(body) {
      if (!Array.isArray(body?.plans)) throw new Error("Invalid plans response");
      const latest = new Map();
      for (const plan of body.plans) {
        if (!/^[a-f0-9]{32}$/.test(plan.visit_id) || plan.id !== plan.visit_id
          || plan.status !== "approved" || !Number.isSafeInteger(plan.version) || plan.version < 1
          || ![plan.title, plan.doctor, plan.service_name].every((value) => typeof value === "string" && value.trim())
          || !Number.isFinite(Date.parse(plan.approved_at)) || !Number.isFinite(Date.parse(plan.visit_starts_at))
          || plan.currency !== "RUB"
          || !Array.isArray(plan.stages) || !plan.stages.length) throw new Error("Invalid approved plan");
        const expectedTotal = amountKopecks(plan);
        let total = 0n;
        for (const [index, stage] of plan.stages.entries()) {
          if (stage.position !== index + 1 || typeof stage.title !== "string" || !stage.title.trim()
            || typeof stage.description !== "string" || stage.currency !== "RUB") throw new Error("Invalid plan stage");
          total += amountKopecks(stage);
        }
        if (total !== expectedTotal) throw new InvalidAmount();
        if (!latest.has(plan.visit_id) || latest.get(plan.visit_id).version < plan.version) latest.set(plan.visit_id, plan);
      }
      return [...latest.values()].sort((a, b) => Date.parse(b.approved_at) - Date.parse(a.approved_at));
    }

    function planCard(plan, ownerToken) {
      const card = node("article", "treatment-plan");
      card.dataset.planId = plan.id;
      card.dataset.planVersion = plan.version;
      const heading = node("div", "plan-heading");
      const labels = node("div", "plan-labels");
      labels.append(node("span", "plan-approval", "Утверждён врачом"), node("span", "plan-version", "Версия " + plan.version));
      if (plan.is_demo) labels.append(node("span", "plan-demo", "Учебный план"));
      const title = node("h2", "", plan.title);
      title.id = "plan-" + plan.id;
      card.setAttribute("aria-labelledby", title.id);
      const meta = node("dl", "plan-meta");
      for (const [label, value] of [["Ваш врач", plan.doctor], ["Дата утверждения", date.format(new Date(plan.approved_at))]]) {
        const row = node("div", "");
        row.append(node("dt", "", label), node("dd", "", value));
        meta.append(row);
      }
      const source = node("div", "plan-source");
      const visitTime = new Date(plan.visit_starts_at);
      source.append(node("dt", "", "Исходная консультация"), node("dd", "", plan.service_name),
        node("dd", "plan-source-time", date.format(visitTime) + " · " + time.format(visitTime) + " МСК"));
      meta.append(source);
      heading.append(labels, title, meta);
      const stages = node("ol", "plan-stages");
      stages.setAttribute("aria-label", "Этапы лечения");
      for (const stage of plan.stages) {
        const row = node("li", "plan-stage");
        row.dataset.stagePosition = stage.position;
        const number = node("span", "plan-stage-number", String(stage.position).padStart(2, "0"));
        number.setAttribute("aria-hidden", "true");
        const copy = node("div", "plan-stage-copy");
        copy.append(node("h3", "", stage.title));
        if (stage.description) copy.append(node("p", "plan-stage-description", stage.description));
        const price = node("div", "plan-stage-price");
        price.append(node("span", "plan-stage-price-label", "Стоимость этапа"), node("span", "plan-stage-amount", money(amountKopecks(stage))));
        if (assistantEnabled) {
          const button = node("button", "visit-control plan-discuss", "Спросить куратора");
          const status = node("p", "plan-stage-description");
          status.setAttribute("role", "status");
          status.hidden = true;
          copy.append(status);
          button.type = "button";
          button.setAttribute("aria-label", "Спросить куратора: «" + stage.title + "»");
          button.addEventListener("click", async () => {
            if (!verified || token !== ownerToken || patient?.getToken(clinic) !== ownerToken) {
              setSession(patient?.getToken(clinic) ?? null, false);
              onUnauthorized();
              return;
            }
            button.disabled = true;
            button.setAttribute("aria-busy", "true");
            status.hidden = true;
            try {
              await onDiscuss(`plan_stage:${plan.visit_id}:${plan.version}:${stage.position}`, ownerToken, {
                visitId: plan.visit_id, version: plan.version, button, status,
              });
            } finally {
              button.disabled = false;
              button.removeAttribute("aria-busy");
            }
          });
          price.append(button);
        }
        row.append(number, copy, price);
        stages.append(row);
      }
      const total = node("div", "plan-total");
      total.append(node("span", "plan-total-label", "Итого по плану"), node("strong", "plan-total-amount", money(amountKopecks(plan))));
      card.append(heading, stages, total);
      return card;
    }

    function setSession(nextToken, nextVerified) {
      if (token === nextToken && verified === nextVerified) return;
      version += 1;
      controller?.abort();
      pending = null;
      token = nextToken;
      verified = Boolean(nextToken && nextVerified);
      list.replaceChildren();
      list.setAttribute("aria-busy", "false");
      showState(verified ? "loading" : "guest");
    }

    function refresh() {
      if (!visible || !verified || !token) return Promise.resolve();
      if (patient?.getToken(clinic) !== token) {
        setSession(patient?.getToken(clinic) ?? null, false);
        return Promise.resolve();
      }
      if (pending) return pending;
      const ownerToken = token;
      const requestVersion = ++version;
      const active = new AbortController();
      controller = active;
      const timeout = setTimeout(() => active.abort(), 10000);
      list.replaceChildren();
      list.setAttribute("aria-busy", "true");
      showState("loading");
      const current = () => requestVersion === version && verified && token === ownerToken && patient?.getToken(clinic) === ownerToken;
      const request = (async () => {
        try {
          const response = await fetch("/api/clinics/" + encodeURIComponent(clinic) + "/plans", {
            headers: { Accept: "application/json", Authorization: "Bearer " + ownerToken },
            credentials: "omit", cache: "no-store", redirect: "error", signal: active.signal,
          });
          if (!current()) return;
          if (response.status === 401 || response.status === 403) {
            setSession(ownerToken, false);
            onUnauthorized();
            return;
          }
          if (!response.ok) throw new Error("Plans unavailable");
          const plans = approvedPlans(await response.json());
          if (!current()) return;
          list.replaceChildren(...plans.map((plan) => planCard(plan, ownerToken)));
          if (plans.length) state.hidden = true;
          else showState("empty");
        } catch (error) {
          if (current()) showState(error instanceof InvalidAmount ? "invalid" : "error");
        } finally {
          clearTimeout(timeout);
          if (requestVersion === version) list.setAttribute("aria-busy", "false");
          if (requestVersion === version) pending = null;
        }
      })();
      pending = request;
      return request;
    }

    element("plans-login").addEventListener("click", onSignIn);
    element("plans-retry").addEventListener("click", refresh);
    return Object.freeze({ setSession, refresh, show(value) { visible = value; if (visible) refresh(); } });
  };
})();
