(() => {
  const dateFormat = new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Moscow",
  });
  const timeFormat = new Intl.DateTimeFormat("ru-RU", {
    hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
  });
  const rubles = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", minimumFractionDigits: 0, maximumFractionDigits: 2 });
  const node = (tag, className, text = "") => {
    const result = document.createElement(tag);
    result.className = className;
    result.textContent = text;
    return result;
  };

  window.AtlasVisitActions = ({ clinic, patient, reload, assistantEnabled = false, onPayment }) => {
    const element = (id) => document.getElementById("visit-dialog" + (id ? "-" + id : ""));
    const dialog = element("");
    // Keep an ambiguous delivery's key until a response arrives, including after closing the dialog.
    const deliveries = new Map();
    let current = null;

    function button(label, action, className = "") {
      const result = node("button", "visit-control " + className, label);
      result.type = "button";
      result.addEventListener("click", action);
      return result;
    }

    function summary(visit) {
      const start = new Date(visit.starts_at);
      const time = node("time", "visit-dialog-time", dateFormat.format(start) + " в " + timeFormat.format(start) + " МСК");
      time.dateTime = visit.starts_at;
      const payment = visit.payment_status === "succeeded" ? "Оплачено · "
        : visit.payment_status === "pending" ? "Ожидает оплаты · "
        : visit.payment_status === "cancelled" ? "Оплата отменена · " : "Стоимость приёма · ";
      element("summary").replaceChildren(
        node("h3", "", visit.service_name),
        node("p", "visit-dialog-doctor", visit.doctor), time,
        node("p", "visit-dialog-payment", payment + rubles.format(visit.amount)),
      );
    }

    function close() {
      if (!current?.pending) dialog.close();
    }

    function finished(title, text, visit) {
      element("title").textContent = title;
      element("description").textContent = text;
      if (visit) summary(visit);
      element("options").replaceChildren();
      element("status").textContent = "";
      element("actions").replaceChildren(button("К моим визитам", close, "visit-control-primary"));
    }

    function paidNote(visit) {
      return visit.payment_status === "succeeded"
        ? "Учебная оплата сохранится в истории. Для возврата потребуется обратиться к администратору."
        : visit.payment_status === "pending"
          ? "Запись останется в истории, а ожидающий оплаты счёт будет отменён. Вы сможете записаться снова в удобное время."
        : "Запись останется в истории. Вы сможете записаться снова в удобное время.";
    }

    function options(operation, choices, unavailable = false) {
      element("title").textContent = "Выберите новое время";
      element("description").textContent = "Врач и услуга останутся прежними. Текущая запись сохранится, пока вы не подтвердите перенос.";
      element("status").textContent = unavailable ? "Выбранное время уже недоступно. Выберите другое свободное окно." : "";
      const fieldset = node("fieldset", "visit-slot-options");
      fieldset.append(node("legend", "", "Свободное время · МСК"));
      let selected = null;
      const submit = button("Перенести запись", () => { if (selected) send(operation, selected); }, "visit-control-primary");
      submit.disabled = true;
      for (const choice of choices) {
        const label = node("label", "visit-slot");
        const input = document.createElement("input");
        input.type = "radio";
        input.name = "visit-slot";
        input.value = choice.value;
        input.addEventListener("change", () => {
          selected = input.value;
          submit.disabled = false;
        });
        label.append(input, node("span", "", choice.label));
        fieldset.append(label);
      }
      element("options").replaceChildren(fieldset);
      element("actions").replaceChildren(button("Оставить прежнее время", close), submit);
    }

    async function send(operation, command) {
      if (current !== operation || operation.pending) return;
      if (!isCurrent(operation)) return;
      operation.pending = true;
      dialog.setAttribute("aria-busy", "true");
      const controls = [...dialog.querySelectorAll("button, input")];
      const disabled = new Map(controls.map((control) => [control, control.disabled]));
      controls.forEach((control) => { control.disabled = true; });
      element("status").textContent = command.startsWith("move:") ? "Проверяем свободное время…" : "Сохраняем изменения…";
      const requestId = deliveries.get(command) ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
      deliveries.set(command, requestId);
      let received = false;
      try {
        const reply = await patient.visitAction(clinic, command, requestId);
        received = true;
        if (!isCurrent(operation)) return;
        const fresh = await reload();
        if (!isCurrent(operation)) return;
        if (fresh) deliveries.delete(command);
        // A 200 response may reject a stale revision or offer alternatives to a taken slot.
        // Render the verified appointment before choosing the next action.
        const visit = fresh?.visits?.find((item) => item.id === operation.visit.id);
        const action = command.split(":")[0];
        const before = operation.visit;
        const choices = (reply.actions ?? []).filter((item) =>
          typeof item.value === "string" && item.value.startsWith(`reslot:${before.id}:${before.revision}:`));
        const moved = action === "reslot" && (reply.actions ?? []).some((item) => item.value === `confirm:${before.id}:${before.revision + 1}`);
        if (!fresh) {
          finished("Проверьте состояние записи", "Ответ клиники получен, но обновить кабинет не удалось. Повторите проверку, чтобы увидеть актуальное состояние.");
          element("actions").replaceChildren(
            button("Закрыть", close),
            button("Обновить запись", () => send(operation, command), "visit-control-primary"),
          );
        } else if (!visit || visit.revision !== before.revision + (moved ? 1 : 0)) {
          finished("Данные записи изменились", "Время или состояние приёма изменилось. Проверьте обновлённую запись в кабинете и выберите действие заново.", visit);
        } else if (visit.visit_status === "cancelled") {
          finished("Визит отменён", visit.payment_status === "succeeded"
            ? "Учебная оплата сохранена в истории. Отмена визита не означает возврат оплаты — обратитесь к администратору."
            : visit.payment_status === "cancelled" ? "Запись сохранена в истории. Ожидавший оплаты счёт также отменён."
            : "Запись сохранена в истории. Можно выбрать новое время приёма в кабинете.", visit);
        } else if (Date.parse(visit.starts_at) <= Date.now()) {
          finished("Время визита прошло", "Для уточнения или изменения этой записи обратитесь к администратору клиники.", visit);
        } else if (choices.length) {
          options(operation, choices, action === "reslot");
        } else if (moved && visit.visit_status !== "cancelled") {
          finished("Время визита обновлено", "Мы сохранили новое время. Подтвердите, что сможете прийти, в разделе «Мои визиты».", visit);
        } else if (action === "confirm" && visit.visit_status === "confirmed") {
          finished("Ждём вас на приёме", "Визит подтверждён. Если планы изменятся, здесь можно перенести или отменить запись.", visit);
        } else {
          finished("Проверьте запись", reply.text || "Не удалось изменить запись. Проверьте её состояние и повторите действие.", visit);
        }
      } catch {
        if (!isCurrent(operation)) return;
        element("status").textContent = received
          ? "Ответ клиники получен, но проверить запись не удалось. Обновите кабинет перед следующим действием."
          : "Не удалось получить ответ клиники. Запрос мог выполниться. Повторите проверку — повторная отправка не изменит запись дважды.";
        element("options").replaceChildren();
        element("actions").replaceChildren(
          button("Закрыть", close),
          button("Проверить ещё раз", () => send(operation, command), "visit-control-primary"),
        );
      } finally {
        if (current === operation) {
          operation.pending = false;
          dialog.removeAttribute("aria-busy");
          for (const [control, wasDisabled] of disabled) control.disabled = wasDisabled;
          element("close").disabled = false;
          element("title").focus({ preventScroll: true });
        }
        if (patient.getToken(clinic) === operation.token) {
          window.dispatchEvent(new CustomEvent("atlas:visit-changed", { detail: { clinic } }));
        }
      }
    }

    function open(visit, kind, trigger) {
      const token = patient.getToken(clinic);
      if (!token || dialog.open) return;
      const operation = { visit, token, trigger, pending: false };
      current = operation;
      dialog.removeAttribute("aria-busy");
      element("close").disabled = false;
      element("title").textContent = kind === "cancel" ? "Отменить визит?" : kind === "move" ? "Перенести визит" : "Подтверждение визита";
      element("description").textContent = kind === "cancel" ? paidNote(visit) : "";
      summary(visit);
      element("options").replaceChildren();
      element("status").textContent = "";
      const leave = button(kind === "cancel" ? "Оставить запись" : "Закрыть", close, "visit-control-primary");
      element("actions").replaceChildren(leave);
      if (kind === "cancel") {
        element("actions").append(button("Да, отменить визит", () => send(operation, `cancel:${visit.id}:${visit.revision}`), "visit-control-danger"));
      }
      dialog.showModal();
      leave.focus();
      if (kind !== "cancel") send(operation, `${kind}:${visit.id}:${visit.revision}`);
    }

    function controls(visit) {
      if (!patient || !visit.id || !Number.isInteger(visit.revision)
        || !["scheduled", "confirmed"].includes(visit.visit_status) || Date.parse(visit.starts_at) <= Date.now()) return null;
      const container = node("div", "visit-controls");
      container.setAttribute("role", "group");
      container.setAttribute("aria-label", "Управление записью: " + visit.doctor + ", " + dateFormat.format(new Date(visit.starts_at)));
      const ownerToken = patient.getToken(clinic);
      const showPayment = assistantEnabled && typeof onPayment === "function"
        && ["not_created", "pending"].includes(visit.payment_status);
      const actions = [
        ...(visit.visit_status === "scheduled" ? [["confirm", "Я приду", "visit-control-primary"]] : []),
        ...(showPayment ? [["payment", visit.payment_status === "pending" ? "Продолжить оплату" : "Обсудить оплату", ""]] : []),
        ["move", "Перенести", ""], ["cancel", "Отменить запись", "visit-control-cancel"],
      ];
      for (const [kind, label, style] of actions) {
        const control = button(label, () => kind === "payment" ? onPayment(visit, ownerToken) : open(visit, kind, control), style);
        control.dataset.visitAction = kind;
        container.append(control);
      }
      return container;
    }

    function reset() {
      current = null;
      deliveries.clear();
      dialog.close();
      element("summary").replaceChildren();
      element("options").replaceChildren();
      element("actions").replaceChildren();
      element("description").textContent = "";
      element("status").textContent = "";
    }

    function isCurrent(operation) {
      if (current !== operation) return false;
      if (patient.getToken(clinic) === operation.token) return true;
      reset();
      return false;
    }

    element("close").addEventListener("click", close);
    dialog.addEventListener("cancel", (event) => { if (current?.pending) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      const previous = current;
      current = null;
      if (previous?.trigger.isConnected) previous.trigger.focus({ preventScroll: true });
      else {
        const row = [...document.querySelectorAll(".visit-row")].find((item) => item.dataset.visitId === previous?.visit.id);
        (row ?? document.getElementById("main"))?.focus({ preventScroll: true });
      }
    });
    return { controls, reset };
  };
})();
