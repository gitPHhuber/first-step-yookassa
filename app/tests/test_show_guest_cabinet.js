"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const {after, before, test} = require("node:test");
const {chromium} = require("playwright");

const origin = "http://scene.test";
const active = {
  scene: true, date: "2027-03-05", clinic: "Клиника доктора Смирнова", patient: "Анна Соколова",
  doctor: "Смирнов", service: "имплантация", total: 340_000, received: 20_000, remaining: 320_000,
  refunded: 0, plan_status: "active", stages: [{name: "Операция", date: "2027-03-10"}],
  payments: [
    {name: "Первый платёж", amount: 20_000, status: "succeeded", paid_at: "2027-03-05T10:00:00+03:00", refunded: 0},
    {name: "Операция", amount: 100_000, status: "scheduled", due: "2027-03-07", paid_at: null, refunded: 0},
    {name: "Коронки", amount: 220_000, status: "scheduled", due: "2027-06-07", paid_at: null, refunded: 0},
  ],
};

let browser;
before(async () => {
  browser = await chromium.launch({executablePath: process.env.CHROME_BIN || undefined});
});
after(async () => browser?.close());

for (const width of [390, 1365]) {
  test(`canceled scene separates past payments and refunds from future charges at ${width} px`, async t => {
    const page = await browser.newPage({viewport: {width, height: 900}});
    t.after(() => page.close());
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    let response = active;
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === "/seller") return route.fulfill({path: path.join(__dirname, "../static/seller.html")});
      if (url.pathname === "/api/seller") return route.fulfill({json: response});
      if (url.pathname.startsWith("/static/")) return route.fulfill({path: path.join(__dirname, "..", url.pathname)});
      return route.fulfill({status: 404});
    });
    await page.goto(origin + "/seller?demo=1&scene=1");
    await page.locator("#seller-scene").waitFor();
    assert.deepEqual(await page.locator("#seller-scene-money dd").allTextContents(),
      ["20 000 ₽", "340 000 ₽", "320 000 ₽"]);

    response = {...active, plan_status: "cancel_requested", remaining: null};
    await page.evaluate(() => refresh());
    assert.deepEqual(await page.locator("#seller-scene-money dt").allTextContents(), ["Ранее получено", "План целиком"]);
    assert.equal(await page.getByText(/^К оплате до /u).count(), 0);
    assert.equal(await page.getByText("Оплата приостановлена", {exact: true}).count(), 2);

    response = {...response, plan_status: "canceled", refunded: 20_000,
      payments: active.payments.map((payment, index) => index
        ? {...payment, status: "stopped"} : {...payment, refunded: 20_000})};
    await page.evaluate(() => refresh());
    assert.deepEqual(await page.locator("#seller-scene-money dt").allTextContents(),
      ["Ранее получено", "План до отмены", "Возвращено"]);
    assert.deepEqual(await page.locator("#seller-scene-money dd").allTextContents(),
      ["20 000 ₽", "340 000 ₽", "20 000 ₽"]);
    assert.equal(await page.getByText("Платёж отменён", {exact: true}).count(), 2);
    assert.equal(await page.getByText(/^К оплате до /u).count(), 0);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    assert.deepEqual(errors, []);
    if (process.env.SCENE_SCREENSHOTS) {
      await page.screenshot({path: path.join(process.env.SCENE_SCREENSHOTS, `canceled-${width}.png`), fullPage: true});
    }
  });
}
