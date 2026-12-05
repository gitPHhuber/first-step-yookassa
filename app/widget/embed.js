(() => {
    const script = document.currentScript;
    const clinic = script?.dataset.clinic;
    if (!clinic || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) return;
    if (document.querySelector(`[data-atlas-chat="${clinic}"]`)) return;

    const widgetURL = new URL("chat.html", script.src);
    const providerOrigin = widgetURL.origin;
    const sameOrigin = providerOrigin === location.origin;
    const storageKey = "first-step.demo-session." + clinic;
    const intents = new Set(["chat", "book", "visits", "pay", "prices", "reminder"]);
    function acceptsIntent(value) {
        if (typeof value !== "string") return false;
        if (sameOrigin && /^pay:[a-f0-9]{32}:[1-9][0-9]{0,5}$/.test(value)) return true;
        if (sameOrigin && /^plan_stage:[a-f0-9]{32}:[1-9][0-9]{0,8}:[1-9][0-9]{0,2}$/.test(value)) return true;
        return intents.has(value) || /^service:[a-z0-9][a-z0-9_-]{0,47}$/.test(value);
    }
    const channel = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
    widgetURL.searchParams.set("clinic", clinic);
    widgetURL.searchParams.set("parent_origin", location.origin);
    widgetURL.searchParams.set("channel", channel);

    // Isolate the installed module from a clinic's stylesheet.
    const host = document.createElement("div");
    host.dataset.atlasChat = clinic;
    host.style.cssText = "position:fixed;inset:auto 0 0 auto;z-index:1000;";
    const shadow = host.attachShadow({ mode: "open" });
    const stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    stylesheet.href = new URL("launcher.css", script.src).href;
    const launcher = document.createElement("button");
    launcher.className = "launcher";
    launcher.type = "button";
    launcher.hidden = true;
    launcher.setAttribute("aria-label", "Открыть ассистента клиники");
    launcher.setAttribute("aria-expanded", "false");
    launcher.setAttribute("aria-controls", "atlas-chat-panel");
    launcher.innerHTML = '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M19.5 11.5a7.5 7.5 0 0 1-7.5 7.5H5l-3 3v-10a9 9 0 0 1 18 0Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M7 10h8M7 14h5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg><span>Ассистент клиники</span>';
    const panel = document.createElement("div");
    panel.id = "atlas-chat-panel";
    panel.className = "panel";
    panel.hidden = true;
    shadow.append(stylesheet, panel, launcher);
    document.body.append(host);

    let frame = null;
    let frameReady = false;
    let registered = false;
    let opened = false;
    let pendingIntent = null;
    let previousFocus = null;
    let checkedToken = null;
    let authVersion = 0;
    let authPromise = null;
    let authCandidate = null;
    let reminderDue = false;
    let reminderCheck = null;
    let visitVersion = 0;

    function currentToken() {
        if (!sameOrigin) return null;
        try {
            // The host also owns an in-memory fallback when setItem runs out of quota.
            if (typeof window.AtlasPatient?.getToken === "function") {
                const value = window.AtlasPatient.getToken(clinic);
                return typeof value === "string" && value ? value : null;
            }
            const value = localStorage.getItem(storageKey);
            return typeof value === "string" && value ? value : null;
        } catch {
            return null;
        }
    }

    function post(type, extra = {}) {
        frame?.contentWindow?.postMessage({ source: "atlas-widget", type, clinic, channel, ...extra }, providerOrigin);
    }

    function close(restoreFocus = true, discardIntent = true) {
        const wasOpen = opened;
        if (discardIntent) pendingIntent = null;
        opened = false;
        panel.hidden = true;
        launcher.setAttribute("aria-expanded", "false");
        launcher.setAttribute("aria-label", reminderDue ? "Подтвердите визит — открыть ассистента клиники" : "Открыть ассистента клиники");
        post("close");
        if (wasOpen && restoreFocus) {
            const target = previousFocus?.isConnected && previousFocus !== document.body ? previousFocus : launcher;
            if (!target.hidden) target.focus({ preventScroll: true });
        }
    }

    function setAvailability(available) {
        registered = available;
        launcher.hidden = !available;
        if (!available) {
            setReminder(false);
            pendingIntent = null;
            close(false, false);
            if (sameOrigin && frame) {
                frame.remove();
                frame = null;
                frameReady = false;
            }
        }
    }

    function setReminder(due) {
        reminderDue = due;
        launcher.toggleAttribute("data-reminder", due);
        launcher.querySelector("span").textContent = due ? "Подтвердите визит" : "Ассистент клиники";
        if (!opened) launcher.setAttribute("aria-label", due ? "Подтвердите визит — открыть ассистента клиники" : "Открыть ассистента клиники");
    }

    async function refreshReminder() {
        if (!sameOrigin || !registered || reminderCheck) return;
        const candidate = currentToken();
        if (!candidate || candidate !== checkedToken) return;
        const version = authVersion;
        const visits = visitVersion;
        const check = (async () => {
            try {
                const response = await fetch(new URL(`/api/clinics/${clinic}/reminder`, providerOrigin), {
                    headers: { Accept: "application/json", Authorization: "Bearer " + candidate },
                    credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
                });
                if (!response.ok) return;
                const result = await response.json();
                if (registered && version === authVersion && visits === visitVersion && currentToken() === candidate) setReminder(Boolean(result.reminder));
            } catch {
                // Keep the last known due indicator during a transient read failure.
            }
        })();
        reminderCheck = check;
        try { await check; }
        finally {
            if (reminderCheck === check) reminderCheck = null;
            if (visits !== visitVersion) void refreshReminder();
        }
    }

    function createFrame() {
        if (frame) return;
        frame = document.createElement("iframe");
        frame.src = widgetURL.href;
        frame.title = "Ассистент клиники — Первый шаг";
        frame.referrerPolicy = "no-referrer";
        frame.setAttribute("allow", "");
        panel.append(frame);
    }

    function flushIntent() {
        if (!registered || !pendingIntent) return;
        if (sameOrigin && currentToken() !== checkedToken) return;
        if (!opened) {
            previousFocus = shadow.activeElement ?? document.activeElement;
            opened = true;
            panel.hidden = false;
            launcher.setAttribute("aria-expanded", "true");
            launcher.setAttribute("aria-label", "Закрыть ассистента клиники");
        }
        createFrame();
        if (!frameReady) return;
        const intent = pendingIntent;
        pendingIntent = null;
        post("open", { intent });
    }

    async function refreshRegistration() {
        if (!sameOrigin) {
            post("session");
            return registered;
        }
        const candidate = currentToken();
        if (authPromise && candidate === authCandidate) return authPromise;
        const version = ++authVersion;
        if (candidate !== checkedToken) {
            // Do not display the previous patient's conversation while checking a new session.
            const intent = pendingIntent;
            setAvailability(false);
            pendingIntent = intent;
            checkedToken = candidate;
            post("session");
        }
        if (!candidate) {
            setAvailability(false);
            return false;
        }
        authCandidate = candidate;
        const check = (async () => {
            let available = false;
            try {
                const response = await fetch(new URL(`/api/clinics/${clinic}/cabinet`, providerOrigin), {
                    headers: { Accept: "application/json", Authorization: "Bearer " + candidate },
                    credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
                });
                if (response.ok) {
                    const profile = await response.json();
                    available = profile.phone_connected === true || profile.telegram_connected === true;
                }
            } catch {
                // A failed check never unlocks the assistant.
            }
            if (version !== authVersion || currentToken() !== candidate) return false;
            setAvailability(available);
            if (available) {
                flushIntent();
                void refreshReminder();
            }
            return available;
        })();
        authPromise = check;
        try {
            return await check;
        } finally {
            if (authPromise === check) authPromise = null;
        }
    }

    async function open(intent = "chat") {
        if (!acceptsIntent(intent)) return;
        pendingIntent = intent;
        if (sameOrigin) await refreshRegistration();
        flushIntent();
    }

    launcher.addEventListener("click", () => { if (opened) close(); else void open(); });
    window.addEventListener("message", (event) => {
        if (event.origin !== providerOrigin || event.source !== frame?.contentWindow) return;
        const data = event.data;
        if (!data || data.source !== "atlas-widget" || data.channel !== channel || data.clinic !== clinic) return;
        if (data.type === "state" && typeof data.registered === "boolean") {
            frameReady = true;
            if (sameOrigin) {
                // A late frame reply must never unlock a new, unverified host session.
                // Only this parent's protected GET decides availability.
                if (!data.registered) void refreshRegistration();
                else flushIntent();
            } else {
                setAvailability(data.registered);
                if (registered) flushIntent();
            }
        } else if (data.type === "close") {
            close();
        } else if (data.type === "reminder" && !sameOrigin && registered && typeof data.due === "boolean") {
            setReminder(data.due);
        }
    });
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && opened) { event.preventDefault(); close(); }
    });
    if (sameOrigin) {
        window.addEventListener("pagehide", (event) => {
            if (!event.persisted) return;
            authVersion++;
            authPromise = null;
            setAvailability(false);
        });
        window.addEventListener("pageshow", (event) => {
            if (event.persisted) void refreshRegistration();
        });
        // These commands are local DOM events, never accepted through window.postMessage.
        window.addEventListener("atlas:open-chat", (event) => {
            if (event.detail?.clinic === clinic && acceptsIntent(event.detail.intent)) void open(event.detail.intent);
        });
        window.addEventListener("atlas:session-changed", (event) => {
            if (event.detail?.clinic !== clinic) return;
            post("session");
            void refreshRegistration();
        });
        window.addEventListener("atlas:patient-changed", (event) => {
            if (event.detail?.clinic === clinic) void refreshReminder();
        });
        window.addEventListener("atlas:visit-changed", (event) => {
            if (event.detail?.clinic !== clinic) return;
            visitVersion++;
            post("visit-changed");
            void refreshReminder();
        });
        window.addEventListener("storage", (event) => {
            if (event.key === storageKey || event.key === null) {
                post("session");
                void refreshRegistration();
            }
        });
        void refreshRegistration();
    } else {
        // Only the provider-origin frame can check its session. No bearer crosses origins.
        createFrame();
    }
    document.addEventListener("visibilitychange", () => { if (!document.hidden) void refreshRegistration(); });
    window.addEventListener("focus", () => { void refreshRegistration(); });
    window.setInterval(() => { if (!document.hidden) void refreshRegistration(); }, 60000);
})();
