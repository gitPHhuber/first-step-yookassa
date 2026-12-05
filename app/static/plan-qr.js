const params = new URLSearchParams(location.search);
const code = params.get("start") || "";
const shop = params.get("shop") || "";
const bot = params.get("tg") || "";
const box = document.getElementById("plan-qr");
if (/^[A-Za-z0-9_-]{32}$/.test(code) && /^[a-z0-9][a-z0-9_-]{0,39}$/.test(shop)) {
  const url = /^[A-Za-z0-9_]{5,32}$/.test(bot)
    ? new URL("https://t.me/" + bot)
    : new URL("/", location.origin);
  if (url.origin === location.origin) url.searchParams.set("shop", shop);
  url.searchParams.set("start", code);
  const link = document.getElementById("plan-link");
  link.href = url.href;
  link.hidden = false;
  box.append(shareQr(url.href, "QR-код личной ссылки на план"));
} else {
  box.textContent = "Проверьте ссылку на QR-код.";
}
