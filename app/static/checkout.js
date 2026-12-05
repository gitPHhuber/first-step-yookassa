"use strict";

const checkout = document.querySelector("main[data-status]");
const checkoutForm = checkout?.querySelector("form");
const checkoutURL = location.pathname + location.search;
const returnLink = checkout?.querySelector("a[data-checkout-return]") ||
  [...(checkout?.querySelectorAll("a[href]") || [])].find(link => link.textContent.trim() === "Вернуться в чат");
const showCheckout = self !== parent && returnLink &&
  new URL(returnLink.href).searchParams.get("shop") === "show-room";

function notifyShow(type) {
  if (showCheckout) parent.postMessage({type, url: checkoutURL}, location.origin);
}

if (showCheckout) {
  returnLink.addEventListener("click", event => {
    event.preventDefault();
    notifyShow("checkout:return");
  });
}
if (checkout?.dataset.status === "succeeded") notifyShow("checkout:paid");

if (checkoutForm) {
  let submitted = false;
  const button = checkoutForm.querySelector('button[type="submit"],input[type="submit"],button');
  let status = checkout.querySelector("[data-checkout-status]");
  if (!status) {
    status = document.createElement("p");
    status.setAttribute("role", "status");
    checkoutForm.after(status);
  }

  checkoutForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (submitted) return;
    submitted = true;
    const body = new URLSearchParams(new FormData(checkoutForm));
    if (button) button.disabled = true;
    status.textContent = "Проверяем оплату";
    try {
      await fetch(checkoutURL, {method: "POST", body, redirect: "manual", signal: AbortSignal.timeout(8000)});
    } catch {
      // The payment may have been recorded before its response was lost.
    }
    for (let attempt = 0; attempt < 5; attempt++) {
      if (attempt) await new Promise(resolve => setTimeout(resolve, 750));
      try {
        const response = await fetch(checkoutURL, {
          headers: {Accept: "application/json"}, cache: "no-store", signal: AbortSignal.timeout(3000),
        });
        if (response.ok && (await response.json()).status === "succeeded") {
          checkout.dataset.status = "succeeded";
          checkoutForm.hidden = true;
          status.textContent = "Деньги получены. Чек появится в чате.";
          notifyShow("checkout:paid");
          return;
        }
      } catch {
        // A failed read consumes one of the five attempts.
      }
    }
    status.textContent = "Оплата обрабатывается. Вернитесь в чат, там появится результат";
  });
}
