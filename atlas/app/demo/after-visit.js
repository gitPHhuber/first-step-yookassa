(() => {
  const allowedLocalHosts = new Set(["127.0.0.1", "localhost"]);

  function privateUrl(value) {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      if (url.username || url.password) return null;
      const local = url.protocol === "http:" && allowedLocalHosts.has(url.hostname);
      return url.protocol === "https:" || local ? url : null;
    } catch {
      return null;
    }
  }

  window.AtlasAfterVisit = ({ clinic, patient, onUnauthorized }) => {
    const section = document.getElementById("after-visit");
    const messages = document.getElementById("after-visit-messages");
    const template = document.getElementById("after-visit-card");
    const dialog = document.getElementById("after-visit-chat");
    const separateLink = document.getElementById("after-visit-separate");
    const frameTemplate = document.getElementById("after-visit-frame-template");
    let token = null;
    let pending = null;
    const opening = new Set();
    let frame = null;
    let currentChat = null;
    let chatTrigger = null;
    let signature = "";

    function clearChat() {
      chatTrigger = null;
      if (dialog.open) dialog.close();
      frame?.remove();
      frame = null;
      separateLink.removeAttribute("href");
      currentChat = null;
    }

    function isCurrent(ownerToken) {
      return Boolean(ownerToken && ownerToken === token && ownerToken === patient.getToken(clinic));
    }

    function validMessages(items) {
      return items.flatMap((item) => {
        if (!item || !/^[a-f0-9]{32}$/.test(item.visit_id)
          || !Number.isSafeInteger(item.version) || item.version < 1
          || typeof item.message !== "string" || !item.message.trim()) return [];
        return [{
          visitId: item.visit_id,
          version: item.version,
          id: item.visit_id + ":" + item.version,
          message: item.message,
        }];
      });
    }

    async function loadMessages(ownerToken, controller) {
      const response = await fetch(`/api/clinics/${encodeURIComponent(clinic)}/after-visit`, {
        headers: { Accept: "application/json", Authorization: "Bearer " + ownerToken },
        cache: "no-store", credentials: "omit", redirect: "error",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
      });
      if (!isCurrent(ownerToken) || controller.signal.aborted) return null;
      if (response.status === 401 || response.status === 403) {
        setSession(null);
        onUnauthorized();
        return null;
      }
      if (!response.ok) throw new Error("Plan bindings unavailable");
      const result = await response.json();
      if (!isCurrent(ownerToken) || controller.signal.aborted) return null;
      if (!Array.isArray(result?.followups)) throw new Error("Invalid plan bindings");
      const items = validMessages(result.followups);
      if (items.length !== result.followups.length) throw new Error("Invalid plan bindings");
      return items;
    }

    async function openChat(item, ownerToken, button, status) {
      if (!isCurrent(ownerToken)) {
        setSession(null);
        return;
      }
      if (currentChat?.id === item.id) {
        chatTrigger = button;
        if (!dialog.open) dialog.showModal();
        return;
      }
      const controller = new AbortController();
      opening.add(controller);
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      status.hidden = true;
      try {
        const response = await fetch(`/api/clinics/${encodeURIComponent(clinic)}/after-visit/${item.visitId}/${item.version}/web`, {
          method: "POST",
          headers: { Accept: "application/json", Authorization: "Bearer " + ownerToken },
          cache: "no-store",
          credentials: "omit",
          redirect: "error",
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
        });
        if (!isCurrent(ownerToken) || !button.isConnected || controller.signal.aborted) return;
        if (response.status === 401 || response.status === 403) {
          setSession(null);
          onUnauthorized();
          return;
        }
        if (response.status === 409) {
          status.textContent = "План сейчас недоступен. Обновите страницу или обратитесь в клинику.";
          status.hidden = false;
          return;
        }
        if (!response.ok) throw new Error("Chat unavailable");
        const result = await response.json();
        if (!isCurrent(ownerToken) || !button.isConnected || controller.signal.aborted) return;
        const web = privateUrl(result?.web_url);
        const embed = privateUrl(result?.embed_url);
        const chatId = web?.searchParams.get("chat");
        if (!web || web.origin !== embed?.origin || embed.pathname !== "/embed"
          || !/^[a-f0-9]{32}$/.test(chatId) || chatId !== embed.searchParams.get("chat")) {
          throw new Error("Invalid chat address");
        }
        frame?.remove();
        frame = frameTemplate.content.firstElementChild.cloneNode(true);
        frame.src = embed.href;
        dialog.append(frame);
        chatTrigger = button;
        if (!dialog.open) dialog.showModal();
        separateLink.href = web.href;
        currentChat = item;
      } catch {
        if (isCurrent(ownerToken) && button.isConnected && !controller.signal.aborted) {
          status.textContent = "Не удалось открыть чат. Проверьте соединение и попробуйте снова.";
          status.hidden = false;
        }
      } finally {
        opening.delete(controller);
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }

    async function openPlan(plan, ownerToken) {
      const { visitId, version, button, status } = plan;
      if (!/^[a-f0-9]{32}$/.test(visitId) || !Number.isSafeInteger(version) || version < 1) {
        throw new Error("Invalid plan binding");
      }
      if (!isCurrent(ownerToken)) {
        setSession(null);
        onUnauthorized();
        return true;
      }
      const controller = new AbortController();
      opening.add(controller);
      const current = () => isCurrent(ownerToken) && button.isConnected && !controller.signal.aborted;
      try {
        // Do not infer the destination from an old reminder or another visit.
        const items = await loadMessages(ownerToken, controller);
        if (!items || !current()) return true;
        const matches = items.filter((item) => item.visitId === visitId);
        // False is reserved for a verified absence, never an unavailable server.
        if (!matches.length) return false;
        if (matches.length !== 1 || matches[0].version !== version) {
          status.textContent = "План обновился. Обновите страницу, чтобы открыть его актуальную версию.";
          status.hidden = false;
          return true;
        }
        await openChat(matches[0], ownerToken, button, status);
        return true;
      } catch {
        if (current()) {
          status.textContent = "Не удалось проверить обсуждение плана. Проверьте соединение и попробуйте снова.";
          status.hidden = false;
        }
        return true;
      } finally {
        opening.delete(controller);
      }
    }

    function render(items, ownerToken) {
      const nextSignature = JSON.stringify(items);
      if (nextSignature === signature) return;
      signature = nextSignature;
      if (currentChat && !items.some((item) => item.id === currentChat.id)) {
        clearChat();
      }
      messages.replaceChildren(...items.map((item) => {
        const card = template.content.cloneNode(true);
        const button = card.querySelector("button");
        const [message, status] = card.querySelectorAll("p");
        message.textContent = item.message;
        button.addEventListener("click", () => openChat(item, ownerToken, button, status));
        return card;
      }));
      section.hidden = !items.length;
    }

    function setSession(nextToken) {
      if (token === nextToken) return;
      pending?.abort();
      pending = null;
      for (const controller of opening) controller.abort();
      opening.clear();
      token = nextToken;
      clearChat();
      render([], token);
    }

    async function refresh() {
      const ownerToken = token;
      if (!isCurrent(ownerToken) || pending) return;
      const controller = new AbortController();
      pending = controller;
      try {
        const items = await loadMessages(ownerToken, controller);
        if (items) render(items, ownerToken);
      } catch {
        // A temporary connection failure leaves the last verified messages visible.
      } finally {
        if (pending === controller) pending = null;
      }
    }

    window.setInterval(() => { if (!document.hidden) refresh(); }, 60000);
    window.addEventListener("pagehide", () => setSession(null));
    dialog.addEventListener("close", () => {
      const trigger = chatTrigger;
      chatTrigger = null;
      if (isCurrent(token) && trigger?.isConnected && !trigger.disabled) trigger.focus({ preventScroll: true });
    });
    separateLink.addEventListener("click", (event) => {
      if (!isCurrent(token)) {
        event.preventDefault();
        setSession(null);
      }
    });
    return { setSession, refresh, openPlan };
  };
})();
