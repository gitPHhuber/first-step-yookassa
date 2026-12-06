"use strict";

// Run with Playwright installed: node --test tests/test_show_chat_dates.js
const assert = require("node:assert/strict");
const path = require("node:path");
const {after, before, test} = require("node:test");
const {chromium} = require("playwright");

const origin = "http://show.test";
const scenario = {
  chat_id: "sample",
  date: "2027-03-08",
  start: "2027-03-05",
  parts: {first: {verified_at: "2027-03-05T07:00:00Z"}},
  payments: [], events: [],
  view: {
    plan: {allowed: true, now: 20_000, total: 340_000},
    order_id: "first", payment_status: "succeeded", received: 20_000,
    schedule: [
      {id: "second", amount: 100_000, stage_index: 0, due: "2027-03-07"},
      {id: "third", amount: 220_000, stage_index: 1, due: "2027-06-07"},
    ],
    messages: [
      {role: "assistant", text: "Завтра, 7 марта, по плану оплата 100 000 ₽."},
      {role: "user", op: "send", text: "Я вчера вроде платил, а мне опять пишут"},
      {role: "assistant", text: "Проверю оплату по этому плану."},
      {role: "user", op: "send", text: "я вчера вроде платил, а мне опять пишут?"},
      {role: "assistant", text: "Оплачено 20 000 ₽, 5 марта. Чек № 001234."},
    ],
    receipts: [{status: "succeeded", number: "001234"}],
  },
};

let browser;
before(async () => {
  browser = await chromium.launch({executablePath: process.env.CHROME_BIN || undefined});
});
after(async () => browser?.close());

async function openShow(t, data = scenario, width = 390) {
  let current = data;
  const page = await browser.newPage({viewport: {width, height: 900}, reducedMotion: "reduce"});
  t.after(() => page.close());
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === "/show") return route.fulfill({path: path.join(__dirname, "../static/show.html")});
    if (url.pathname === "/api/show") return route.fulfill({json: current});
    if (url.pathname.startsWith("/static/")) return route.fulfill({path: path.join(__dirname, "..", url.pathname)});
    return route.fulfill({status: 404});
  });
  await page.goto(origin + "/show?demo=1");
  await page.locator("#telegram-mirror").waitFor();
  assert.equal(await page.title(), "Режим показа · Первый шаг");
  assert.equal(page.url(), origin + "/show?demo=1");
  return {page, update(value) {current = value;}};
}

test("a repeated patient message is explained while both messages and replies remain", async t => {
  const {page} = await openShow(t);
  assert.deepEqual(await page.locator("#mirror-messages .message-text").allTextContents(),
    scenario.view.messages.map(message => message.text));
  const repeated = page.getByText("Пациент повторил сообщение", {exact: true});
  assert.equal(await repeated.count(), 1);
  assert.match(await repeated.locator("..").textContent(), /я вчера вроде платил/u);
  assert.equal(await page.locator("#mirror-messages > li").count(), scenario.view.messages.length);
});

test("repetition matching preserves amounts and internal punctuation", async t => {
  const messages = [
    {role: "user", text: "Можно внести 20 000?"},
    {role: "assistant", text: "Уточню."},
    {role: "user", text: "Можно внести 200 000?"},
    {role: "assistant", text: "Уточню."},
    {role: "user", text: "Нет, спасибо"},
    {role: "assistant", text: "Хорошо."},
    {role: "user", text: "Нет спасибо"},
  ];
  const {page} = await openShow(t, {...scenario, view: {...scenario.view, messages, receipts: []}});
  assert.equal(await page.getByText("Пациент повторил сообщение", {exact: true}).count(), 0);
  assert.deepEqual(await page.locator("#mirror-messages .message-text").allTextContents(), messages.map(m => m.text));
});

test("a receipt already in the assistant reply is not repeated as another message", async t => {
  const {page} = await openShow(t);
  assert.equal(await page.locator("#mirror-messages > li").count(), scenario.view.messages.length);
  assert.equal((await page.locator("#telegram-mirror").textContent()).split("001234").length - 1, 1);
  assert.equal(await page.locator("#mirror-receipts").isVisible(), false);
});

test("additional receipts are a separate summary and similarly numbered receipts remain distinct", async t => {
  const receipts = [
    ...scenario.view.receipts,
    {status: "succeeded", number: "00123"},
    {status: "succeeded", number: "00123"},
    {status: "pending", number: "999999"},
  ];
  const {page} = await openShow(t, {...scenario, view: {...scenario.view, receipts}});
  const summary = page.getByLabel("Чеки по этому плану", {exact: true});
  assert.equal(await summary.count(), 1);
  assert.equal(await summary.textContent(), "Чеки по этому плану: № 00123");
  assert.equal(await page.locator("#mirror-messages > li").count(), scenario.view.messages.length);
  assert.equal(await page.getByText("999999").count(), 0);
});

test("an amount matching a receipt number does not hide the receipt summary", async t => {
  const {page} = await openShow(t, {...scenario, view: {...scenario.view,
    messages: [{role: "assistant", text: "Оплачено 20000 ₽."}],
    receipts: [{status: "succeeded", number: "20000"}],
  }});
  assert.equal(await page.locator("#mirror-receipts").isVisible(), true);
  assert.equal(await page.locator("#mirror-receipts").textContent(), "Чеки по этому плану: № 20000");
});

for (const width of [390, 1365]) {
  test(`the scenario day is distinct from historical relative dates at ${width} px`, async t => {
    const {page} = await openShow(t, scenario, width);
    assert.match(await page.locator("#today").textContent(), /Дата сценария: 8 марта 2027/u);
    assert.equal(await page.locator("#today").getAttribute("datetime"), "2027-03-08");
    assert.equal(await page.locator("#mirror-title").textContent(), "История разговора");
    const context = page.getByText("«Вчера» и «завтра» относятся к дню отправки сообщения.", {exact: true});
    assert.equal(await context.isVisible(), true);
    assert.match(await page.locator("#mirror-messages .message-text").last().textContent(), /5 марта/u);
    assert.match(await page.locator("#parts").textContent(), /7 марта/u);
    assert.match(await page.locator("#parts").textContent(), /7 июня/u);
    assert.deepEqual(await page.locator("#mirror-messages .message-text").allTextContents(),
      scenario.view.messages.map(message => message.text));
    if (process.env.SHOW_SCREENSHOTS) {
      await page.screenshot({path: path.join(process.env.SHOW_SCREENSHOTS, `chat-dates-${width}.png`), fullPage: true});
    }
  });
}

test("polling updates receipt context once and a new chat has no previous repetition label", async t => {
  const {page, update} = await openShow(t);
  const receipt = {status: "succeeded", number: "005678"};
  update({...scenario, view: {...scenario.view, receipts: [...scenario.view.receipts, receipt]}});
  await page.getByText("Чеки по этому плану: № 005678", {exact: true}).waitFor({timeout: 4000});
  assert.equal(await page.locator("#mirror-messages > li").count(), scenario.view.messages.length);
  update({...scenario, chat_id: "another-sample", view: {...scenario.view,
    messages: [scenario.view.messages[3]], receipts: [],
  }});
  await page.waitForFunction(() => document.querySelectorAll("#mirror-messages > li").length === 1);
  assert.equal(await page.getByText("Пациент повторил сообщение", {exact: true}).count(), 0);
  assert.equal(await page.locator("#mirror-receipts").isVisible(), false);
});
