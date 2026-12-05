(() => {
    const script = document.currentScript;
    const clinic = script?.dataset.clinic;
    if (!clinic || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(clinic)) return;

    const url = new URL("chat.html", script.src);
    url.searchParams.set("clinic", clinic);
    if (script.dataset.intent === "book") url.searchParams.set("intent", "book");

    const frame = document.createElement("iframe");
    frame.src = url.href;
    frame.title = "Ассистент клиники «Первый шаг»";
    frame.referrerPolicy = "no-referrer";
    frame.style.cssText = "display:block;width:100%;height:clamp(420px,68vh,590px);border:0";
    script.insertAdjacentElement("afterend", frame);
})();
