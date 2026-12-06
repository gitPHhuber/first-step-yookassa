"use strict";

document.getElementById("receipt-print")?.addEventListener("click", () => window.print());

const target = document.getElementById("receipt-qr");
if (target?.dataset.value && typeof qrcodegen !== "undefined") {
  const qr = qrcodegen.QrCode.encodeText(target.dataset.value, qrcodegen.QrCode.Ecc.MEDIUM);
  const border = 4;
  const size = qr.size + 2 * border;
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${size} ${size}`);
  svg.setAttribute("shape-rendering", "crispEdges");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "QR-код для проверки кассового чека");
  const background = document.createElementNS(ns, "rect");
  background.setAttribute("width", "100%");
  background.setAttribute("height", "100%");
  background.setAttribute("fill", "white");
  const modules = document.createElementNS(ns, "path");
  const path = [];
  for (let y = 0; y < qr.size; y += 1) {
    for (let x = 0; x < qr.size; x += 1) {
      if (qr.getModule(x, y)) path.push(`M${x + border},${y + border}h1v1h-1z`);
    }
  }
  modules.setAttribute("fill", "black");
  modules.setAttribute("d", path.join(""));
  svg.append(background, modules);
  target.append(svg);
}
