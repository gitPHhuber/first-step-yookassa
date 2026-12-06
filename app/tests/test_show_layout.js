"use strict";

// Run with Playwright installed: node --test tests/test_show_layout.js
const assert = require("node:assert/strict");
const path = require("node:path");
const {after, before, test} = require("node:test");
const {chromium} = require("playwright");

const staticDir = path.join(__dirname, "../static");
const origin = "http://show.test";
const notice = "В учебном входе действия выключены";
const scenario = {
  chat_id: "sample",
  date: "2027-03-01",
  start: "2027-03-01",
  parts: {second: {declined: true}},
  payments: [{mode: "first", status: "succeeded", amount: 20_000, created: "2027-03-01"}],
  events: [{id: "example", tool: "get_payment", result: "succeeded"}],
  view: {
    plan: {allowed: true, now: 20_000, total: 340_000},
    order_id: "first",
    payment_status: "succeeded",
    received: 20_000,
    schedule: [
      {id: "second", amount: 100_000, stage_index: 0, due: "2027-04-01"},
      {id: "third", amount: 220_000, stage_index: 1, due: "2027-06-01"},
    ],
    messages: [{role: "user", text: "Что с оплатой?"}],
  },
};

let browser;
before(async () => {
  browser = await chromium.launch({executablePath: process.env.CHROME_BIN || undefined});
});
after(async () => browser?.close());

async function openShow(t, viewport, showResponse = route => route.fulfill({json: scenario})) {
  const page = await browser.newPage({viewport, reducedMotion: "reduce"});
  t.after(() => page.close());
  const errors = [];
  page.on("pageerror", err => errors.push(err.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === "/show") return route.fulfill({path: path.join(staticDir, "show.html")});
    if (url.pathname === "/api/show") return showResponse(route);
    if (url.pathname.startsWith("/static/")) {
      return route.fulfill({path: path.join(__dirname, "..", url.pathname)});
    }
    return route.fulfill({status: 404});
  });
  await page.goto(origin + "/show?demo=1");
  await page.locator("#headline").waitFor();
  assert.equal(await page.locator("#headline").textContent(), "Банк отказал в списании");
  await page.evaluate(text => window.setError(text), notice);
  if (process.env.SHOW_SCREENSHOTS) {
    await page.screenshot({
      path: path.join(process.env.SHOW_SCREENSHOTS, viewport.width + ".png"), fullPage: true,
    });
  }
  return page;
}

async function assertNoticeDoesNotOverlap(page) {
  const banner = await page.locator("#action-error").boundingBox();
  const intro = await page.locator(".show-step").boundingBox();
  const headline = await page.locator("#headline").boundingBox();
  assert.ok(banner.y + banner.height <= headline.y, "the notice must finish before the headline starts");
  assert.ok(headline.y + headline.height <= intro.y, "the explanation sits with the route below the headline");
}

test("the guest show scrolls at 390 px and its controls and schedule are readable", async t => {
  const page = await openShow(t, {width: 390, height: 844});
  const feed = page.getByRole("button", {name: "Лента", exact: true});
  const payments = page.getByRole("button", {name: "Платежи", exact: true});
  const cabinet = page.getByRole("button", {name: "Кабинет", exact: true});
  for (const control of [feed, payments, cabinet]) {
    const {width, height} = await control.boundingBox();
    assert.ok(height >= 44 && width >= 44, "show controls must be tappable");
  }
  const {scrollWidth, scrollHeight, innerWidth, innerHeight} = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth, scrollHeight: document.documentElement.scrollHeight,
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
  }));
  assert.ok(scrollHeight > innerHeight, "the phone view must extend below the fold");
  assert.equal(scrollWidth, innerWidth, "the phone view must fit without horizontal scrolling");
  await assertNoticeDoesNotOverlap(page);
  const amount = page.locator("#show-amount");
  assert.ok((await amount.boundingBox()).height >= 32);
  assert.deepEqual(await page.locator("#parts b").allTextContents(), ["20 000 ₽", "100 000 ₽", "220 000 ₽"]);
  const chat = page.getByText("Что с оплатой?", {exact: true});
  await chat.scrollIntoViewIfNeeded();
  assert.ok(await page.evaluate(() => window.scrollY > 0), "the patient chat must be reachable by scrolling");
  await feed.click();
  const panel = page.getByRole("dialog", {name: "Что сделал помощник"});
  await panel.waitFor();
  await page.keyboard.press("Escape");
  await panel.waitFor({state: "hidden"});
  await payments.click();
  await page.getByRole("dialog", {name: "Платежи", exact: true}).waitFor();
  assert.match(await page.locator("#operation-list").textContent(), /20\s000\s₽/u);
});

test("the wide show retains its fitted 16:9 stage without covering the headline", async t => {
  const page = await openShow(t, {width: 1365, height: 900});
  const stage = await page.locator("#stage").boundingBox();
  assert.ok(Math.abs(stage.width - 1365) < 1);
  assert.ok(Math.abs(stage.width / stage.height - 16 / 9) < 0.001);
  assert.ok(Math.abs(2 * stage.y + stage.height - 900) < 1);
  assert.ok(await page.locator(".route").isVisible());
  await assertNoticeDoesNotOverlap(page);
});

test("a polling failure marks the displayed amount as stale until data returns", async t => {
  let response = scenario;
  const page = await openShow(t, {width: 1365, height: 900}, route => {
    return response ? route.fulfill({json: response}) : route.abort();
  });
  const status = page.getByText("Данные не обновились. Показано последнее полученное состояние.", {exact: true});
  const amount = page.locator("#show-amount");
  const alert = page.getByRole("alert");
  response = null;
  await status.waitFor({timeout: 6000});
  assert.equal(await status.getAttribute("role"), "status");
  assert.equal(await amount.textContent(), "20 000");
  assert.equal(await alert.textContent(), notice);
  await assertNoticeDoesNotOverlap(page);

  response = {...scenario, view: {...scenario.view, received: 120_000}};
  await status.waitFor({state: "hidden", timeout: 4000});
  assert.equal(await amount.textContent(), "120 000");
  assert.equal(await alert.textContent(), notice);
});
