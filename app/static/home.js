"use strict";

const telegram = document.getElementById("demo-bot");
const qr = document.getElementById("qr");
qr.querySelector(".q").append(shareQr(telegram.href, "QR-код учебного плана в Telegram"));
qr.hidden = false;
