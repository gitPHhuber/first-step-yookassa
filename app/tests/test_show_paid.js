"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/show.js"), "utf8");
const renderSource = source.slice(source.indexOf("function renderPlan()"), source.indexOf("function eventLabel("));

function render({view = {}, scene = {}, report = {}} = {}) {
  const nodes = new Map();
  const context = {
    view,
    scene,
    numbers: new Intl.NumberFormat("ru-RU"),
    $: id => {
      if (!nodes.has(id)) nodes.set(id, {classList: {toggle() {}}});
      return nodes.get(id);
    },
    buyerQuote: () => "План лечения",
    showAmount: amount => `${amount} ₽`,
    renderPath() {},
    report: {returned_patients: 0, returned_paid: 0, waiting: 100_000, automatic_actions: 3, ...report},
  };
  vm.runInNewContext(renderSource + "\nrenderPlan(); renderWorkload(report);", context);
  return {nodes, context};
}

const plan = {allowed: true, now: 20_000, total: 340_000};
const normalized = text => text.replace(/\s/gu, " ");

test("a verified advance and the next 30 days use different, explicit labels", () => {
  const {nodes} = render({view: {plan, order_id: "first", payment_status: "succeeded", received: 20_000}});
  assert.equal(normalized(nodes.get("show-amount").textContent), "20 000");
  assert.equal(nodes.get("payment-status").textContent, "Получено по плану");
  assert.equal(normalized(nodes.get("plan-workload-value").textContent),
    "По этому плану к оплате в ближайшие 30 дней: 100 000 ₽");
  assert.equal(nodes.get("plan-workload-value").hidden, false);
  assert.equal(nodes.get("plan-workload-total").textContent, "Сделано без администратора: 3 действий");
});

test("the returned-patient cohort is not presented as this plan's paid balance", () => {
  const {nodes} = render({
    view: {plan, received: 20_000},
    report: {returned_patients: 1, returned_paid: 340_000},
  });
  assert.doesNotMatch(nodes.get("plan-workload-value").textContent, /Вернулись|оплачено|340/iu);
  assert.match(normalized(nodes.get("plan-workload-value").textContent), /100 000 ₽$/u);
});

test("an unverified first payment is due, not received, and has no scheduled reminder amount", () => {
  const {nodes} = render({
    view: {plan, order_id: "first", payment_status: "pending", received: 0,
      payment_part: {amount: 20_000}, actions: [{op: "pay"}]},
    report: {waiting: 0},
  });
  assert.equal(normalized(nodes.get("show-amount").textContent), "20 000");
  assert.equal(nodes.get("payment-status").textContent, "К оплате сейчас");
  assert.equal(nodes.get("plan-workload-value").hidden, true);
  assert.equal(nodes.get("plan-workload-value").textContent, "");
});

test("a proposed discount changes only the amount due until it is paid", () => {
  const {nodes} = render({
    view: {plan, issued_plan: {offer_status: "made"}, received: 0, actions: [{op: "pay", amount: 18_000}]},
    report: {waiting: 0},
  });
  assert.equal(normalized(nodes.get("show-amount").textContent), "18 000");
  assert.equal(nodes.get("payment-status").textContent, "К оплате сейчас");
  assert.equal(nodes.get("plan-workload-value").textContent, "");
});

test("a paid discounted advance retains the verified amount and its own future schedule", () => {
  const {nodes} = render({
    view: {plan: {...plan, now: 18_000, total: 306_000}, received: 18_000, payment_status: "succeeded"},
    report: {waiting: 90_000},
  });
  assert.equal(normalized(nodes.get("show-amount").textContent), "18 000");
  assert.equal(nodes.get("payment-status").textContent, "Получено по плану");
  assert.match(normalized(nodes.get("plan-workload-value").textContent), /30 дней: 90 000 ₽$/u);
});

test("a confirmed refund does not leave the cancelled plan's future amount visible", () => {
  const {nodes, context} = render({view: {plan, received: 20_000}, report: {waiting: 100_000}});
  context.view = {plan, received: 20_000, refunded: 20_000, plan_status: "canceled"};
  context.scene = {parts: {first: {returned: 20_000}}};
  context.report.waiting = 0;
  vm.runInNewContext(renderSource + "\nrenderPlan(); renderWorkload(report);", context);
  assert.equal(nodes.get("payment-status").textContent, "Возвращено");
  assert.equal(normalized(nodes.get("show-amount").textContent), "20 000");
  assert.equal(nodes.get("plan-workload-value").hidden, true);
  assert.equal(nodes.get("plan-workload-value").textContent, "");
});

test("a partial refund stays separate from received money and the upcoming payment", () => {
  const {nodes} = render({
    view: {plan, received: 20_000, refunded: 5_000, plan_status: "cancel_requested"},
    scene: {parts: {first: {returned: 5_000}}},
    report: {waiting: 0},
  });
  assert.equal(nodes.get("headline").textContent, "Клиника проверяет возврат");
  assert.equal(nodes.get("payment-status").textContent, "Получено по плану");
  assert.equal(normalized(nodes.get("show-amount").textContent), "20 000");
  assert.equal(nodes.get("plan-workload-value").textContent, "");
});

test("no workload report hides the whole summary", () => {
  const {nodes, context} = render({view: {plan, received: 20_000}});
  context.report = undefined;
  vm.runInNewContext(renderSource + "\nrenderWorkload(report);", context);
  assert.equal(nodes.get("plan-workload").hidden, true);
});
