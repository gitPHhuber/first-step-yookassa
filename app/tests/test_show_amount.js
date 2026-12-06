"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/show.js"), "utf8");
const renderPlan = source.slice(source.indexOf("function renderPlan()"), source.indexOf("function renderWorkload("));

function render(view) {
  const nodes = new Map();
  const context = {
    view,
    scene: {},
    numbers: new Intl.NumberFormat("ru-RU"),
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {classList: {toggle() {}}});
      return nodes.get(id);
    },
    buyerQuote: () => "План лечения",
    showAmount: amount => `${amount} ₽`,
    renderPath() {},
  };
  vm.runInNewContext(renderPlan + "\nrenderPlan();", context);
  return nodes;
}

test("the proposed advance matches the payment button before accepting the discount", () => {
  const nodes = render({
    plan: {allowed: true, now: 20_000, total: 340_000},
    received: 0,
    actions: [{op: "pay", text: "Начать с 18 000 ₽", amount: 18_000}],
  });
  assert.equal(nodes.get("show-amount").textContent.replace(/\s/g, ""), "18000");
  assert.equal(nodes.get("payment-status").textContent, "К оплате сейчас");
});

test("accepted and expired offers use the current plan advance", () => {
  for (const now of [18_000, 20_000]) {
    const nodes = render({plan: {allowed: true, now, total: 340_000}, received: 0, actions: [{op: "pay"}]});
    assert.equal(nodes.get("show-amount").textContent.replace(/\s/g, ""), String(now));
  }
});

test("an existing payment takes precedence over an offered advance", () => {
  const nodes = render({
    plan: {allowed: true, now: 20_000, total: 340_000},
    received: 20_000,
    payment_part: {amount: 100_000},
    actions: [{op: "pay", amount: 18_000}],
  });
  assert.equal(nodes.get("show-amount").textContent.replace(/\s/g, ""), "100000");
});
