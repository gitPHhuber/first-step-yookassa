"use strict";

function showTelegramIntegration(section, settings, shopNames = null) {
  function element(tag, text = "", className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
  }

  function button(text, action) {
    const node = element("button", text, "btn ghost s");
    node.type = "button";
    node.addEventListener("click", async () => {
      node.disabled = true;
      status.textContent = "";
      try {
        await action();
      } catch (error) {
        status.textContent = error.message || "Повторите через несколько секунд.";
      } finally {
        node.disabled = false;
      }
    });
    return node;
  }

  function row(title, hint, action, extra) {
    const item = element("li");
    const text = element("div");
    text.append(element("b", title), element("span", hint, "sub"));
    if (extra) text.append(extra);
    item.append(text);
    if (action) item.append(action);
    rows.append(item);
  }

  async function copy(value, field) {
    try {
      await navigator.clipboard.writeText(value);
      status.textContent = "Скопировано.";
    } catch {
      field.focus();
      field.select();
      status.textContent = document.execCommand("copy") ? "Скопировано." : "Текст выделен для копирования.";
    }
  }

  async function request(path, data) {
    const options = data === undefined ? {cache: "no-store"} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
    };
    const response = await fetch(path, options);
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Проверьте данные.");
    return result;
  }

  const title = element("h2", "Встроить в Telegram-бот", "h2");
  const rows = element("ul", "", "rows plain telegram-rows");
  const status = element("p", "", "small muted");
  status.setAttribute("role", "status");
  const selector = shopNames ? element("label", "Магазин ", "label") : null;
  let select;
  if (selector) {
    select = element("select", "", "field");
    for (const [id, name] of Object.entries(shopNames)) {
      const option = element("option", name);
      option.value = id;
      select.append(option);
    }
    selector.append(select);
    select.addEventListener("change", load);
  }
  section.replaceChildren(title, ...[selector].filter(Boolean), rows, status);
  section.hidden = false;

  function draw(config) {
    rows.replaceChildren();
    const base = "/api/seller/telegram/" + encodeURIComponent(config.shop);

    const url = element("input", "", "field");
    url.value = config.tg_url;
    url.readOnly = true;
    url.setAttribute("aria-label", "Ссылка мини-приложения");
    row("Кнопка в меню", "В BotFather задайте ссылку кнопки «Оплата по частям».",
      button("Копировать ссылку", () => copy(url.value, url)), url);

    const details = element("details", "", "fold telegram-details");
    details.append(element("summary", "Пример запроса и ключ"));
    const code = element("textarea", "", "field");
    code.readOnly = true;
    code.rows = 3;
    code.setAttribute("aria-label", "Пример запроса для бота");
    code.value = `curl "${new URL("/api/bot/turn", config.tg_url).href}" \\\n  -H "Authorization: Bearer $SHOP_BOT_KEY" -H "Content-Type: application/json" \\\n  -d '{"chat_id":"42","text":"Сколько стоит операция?"}'`;
    const keyField = element("input", "", "field");
    keyField.readOnly = true;
    keyField.setAttribute("aria-label", "Новый ключ магазина");
    const copyKey = button("Копировать ключ", () => copy(keyField.value, keyField));
    const keyPanel = element("div", "", "telegram-key");
    keyPanel.append(element("p", "Сохраните ключ. После ухода со страницы его можно только перевыпустить.", "sub"),
      keyField, copyKey);
    function showKey(value) {
      keyField.value = value || "";
      keyPanel.hidden = !value;
    }
    showKey(config.bot_key);
    details.append(code, button("Копировать пример", () => copy(code.value, code)),
      button("Выпустить новый ключ", async () => {
        const result = await request(base + "/key", {});
        showKey(result.bot_key);
        status.textContent = "Новый ключ готов. Прежний ключ больше не действует.";
      }), keyPanel);
    row("Вызов из вашего кода", "Передавайте сообщения в API с ключом магазина.", null, details);

    if (config.telegram_url) {
      const link = element("a", "Открыть бота", "link small");
      link.href = config.telegram_url;
      row("Бот под нашим управлением", "Токен подключён.", link);
    } else {
      const token = element("input", "", "field");
      token.type = "password";
      token.autocomplete = "new-password";
      token.placeholder = "Токен от BotFather";
      token.setAttribute("aria-label", "Токен бота Telegram");
      token.maxLength = 256;
      if (config.managed_configurable) {
        row("Бот под нашим управлением", "Вставьте токен отдельного бота.",
          button("Подключить", async () => {
            if (!token.value.trim()) throw new Error("Введите токен бота Telegram.");
            const result = await request(base + "/managed", {token: token.value.trim()});
            draw({...config, bot_key: keyField.value, ...result});
            status.textContent = "Бот подключён.";
          }), token);
      } else {
        const env = element("input", "", "field");
        env.value = "BUYER_TG_BOT_TOKEN=";
        env.readOnly = true;
        env.setAttribute("aria-label", "Переменная токена бота");
        row("Бот под нашим управлением", "Для встроенного магазина задайте токен в окружении сервиса.",
          button("Копировать", () => copy(env.value, env)), env);
      }
    }
  }

  async function load() {
    const shop = select.value;
    status.textContent = "";
    rows.replaceChildren();
    try {
      const config = await request("/api/seller/telegram/" + encodeURIComponent(shop));
      if (select.value === shop) draw(config);
    } catch (error) {
      if (select.value === shop) status.textContent = error.message;
    }
  }

  if (settings) draw(settings);
  else load();
}
