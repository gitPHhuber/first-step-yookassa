// Local browser regression; no model, Telegram or payment-provider calls.
// Run with Playwright available to Node:
// PLAYWRIGHT_MODULE=/path/to/playwright CHROMIUM_EXECUTABLE=/path/to/chrome \
//   node tests/cabinet_plan_route.cjs
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const root = process.env.CABINET_APP_ROOT || path.resolve(__dirname, "..");
const visitA = "a1".repeat(16);
const visitB = "b2".repeat(16);
const chatA = "c3".repeat(16);
const chatB = "d4".repeat(16);
const patientToken = "local-browser-patient";
const storage = "first-step.demo-session.atlas";
const contentTypes = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".woff2": "font/woff2", ".webp": "image/webp" };
const followup = (visit = visitA, version = 1) => ({ visit_id: visit, version, message: "Сообщение куратора для " + visit });
const plan = (visit) => ({
  id: visit, visit_id: visit, version: 1, status: "approved", title: "План лечения " + visit.slice(0, 2),
  doctor: "Учебный врач", service_name: "Консультация", approved_at: "2026-12-05T12:00:00Z",
  visit_starts_at: "2026-12-05T10:00:00Z", currency: "RUB", amount_kopecks: 34000000,
  amount_kopecks_exact: "34000000", stages: [
    { position: 1, title: "Операция", description: "Аванс 20 000 ₽ и доплата 100 000 ₽", currency: "RUB", amount_kopecks: 12000000, amount_kopecks_exact: "12000000" },
    { position: 2, title: "Коронки", description: "Следующий этап", currency: "RUB", amount_kopecks: 22000000, amount_kopecks_exact: "22000000" },
  ],
});

let state;
let origin;
const reset = () => { state = { followups: [followup(), followup(visitB)], listStatus: 200, openStatus: 200, listCount: 0, opens: [], invalidAuth: [], revoked: false, delayList: null, delayOpen: null }; };
const server = http.createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  const json = (status, data) => {
    response.writeHead(status, { "Content-Type": "application/json" });
    response.end(JSON.stringify(data));
  };
  const authorized = request.headers.authorization === "Bearer " + patientToken && !state.revoked;
  if (url.pathname === "/api/clinics/atlas/cabinet") {
    return json(200, { verified: authorized, account: { label: "Учебный пациент" }, phone_connected: authorized, visits: [] });
  }
  if (url.pathname.startsWith("/api/clinics/atlas/")) {
    if (!authorized) return json(401, {});
    if (request.headers.authorization !== "Bearer " + patientToken) state.invalidAuth.push(url.pathname);
    if (url.pathname.endsWith("/plans")) return json(200, { plans: [plan(visitA), plan(visitB)] });
    if (url.pathname.endsWith("/after-visit")) {
      state.listCount++;
      if (state.delayList) await state.delayList;
      return json(state.listStatus, state.malformed || { followups: state.followups });
    }
    const binding = url.pathname.match(/\/after-visit\/([a-f0-9]{32})\/(\d+)\/web$/);
    if (binding) {
      assert.equal(request.method, "POST");
      state.opens.push([binding[1], Number(binding[2])]);
      if (state.delayOpen) await state.delayOpen;
      if (state.openStatus !== 200) return json(state.openStatus, {});
      const chat = binding[1] === visitA ? chatA : chatB;
      return json(200, state.invalidUrl || { web_url: origin + "/?chat=" + chat, embed_url: origin + "/embed?chat=" + chat });
    }
    return json(404, {});
  }
  if (url.pathname === "/widget/embed.js") {
    response.setHeader("Content-Type", "text/javascript");
    return response.end('window.legacyEvents = []; window.addEventListener("atlas:open-chat", e => window.legacyEvents.push(e.detail));');
  }
  if (url.pathname === "/embed") {
    response.setHeader("Content-Type", "text/html; charset=utf-8");
    return response.end(`<!doctype html><title>Куратор</title><h1>План ${url.searchParams.get("chat")}</h1><p>Оплачено 120 000 ₽ · Осталось 220 000 ₽</p><p>Чек 20 000 ₽ · Чек 100 000 ₽</p>`);
  }
  try {
    const file = path.join(root, url.pathname === "/cabinet" ? "demo/cabinet.html" : url.pathname);
    response.setHeader("Content-Type", contentTypes[path.extname(file)] || "application/octet-stream");
    response.end(await fs.readFile(file));
  } catch {
    response.writeHead(404);
    response.end();
  }
});

async function main() {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  origin = "http://127.0.0.1:" + server.address().port;
  const browser = await chromium.launch({
    ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}),
    args: ["--disable-dev-shm-usage"],
  });
  let cases = 0;
  async function check(name, run, width = 1440) {
    reset();
    const context = await browser.newContext({ viewport: { width, height: 900 } });
    const errors = [];
    await context.route("**/*", (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await context.addInitScript(({ storage, patientToken }) => localStorage.setItem(storage, patientToken), { storage, patientToken });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on("pageerror", (error) => errors.push(error.message));
    try {
      await page.goto(origin + "/cabinet?view=plans");
      await page.locator("#account-logout").waitFor();
      await page.locator('[data-view="plans"]').click();
      await page.locator(".plan-discuss").first().waitFor();
      await page.locator("#after-visit button").first().waitFor();
      await run(page);
      assert.deepEqual(errors, [], "uncaught browser errors");
      assert.deepEqual(state.invalidAuth, [], "requests keep patient ownership");
      console.log("passed: " + name);
      cases++;
    } finally { await context.close(); }
  }
  const button = (page, visit = visitA, stage = 1) => page.locator(`[data-plan-id="${visit}"] [data-stage-position="${stage}"] .plan-discuss`);
  const status = (page) => page.locator(`[data-plan-id="${visitA}"] [role="status"]`).first();
  async function noChat(page) {
    assert.equal(await page.locator("#after-visit-frame").count(), 0);
    assert.deepEqual(await page.evaluate(() => window.legacyEvents), []);
  }
  try {
    for (const width of [1440, 390]) {
      await check("linked plan shares receipts and conversation, width " + width, async (page) => {
        const listsBefore = state.listCount;
        await button(page, visitA, 2).click();
        await page.frameLocator("#after-visit-frame").getByText("Оплачено 120 000 ₽", { exact: false }).waitFor();
        assert.equal(await page.locator("#after-visit-frame").getAttribute("src"), origin + "/embed?chat=" + chatA);
        assert.equal(await page.locator("#after-visit-separate").getAttribute("href"), origin + "/?chat=" + chatA);
        assert(state.listCount > listsBefore, "binding must be refreshed on click");
        assert.deepEqual(state.opens, [[visitA, 1]]);
        await page.getByRole("button", { name: "Закрыть", exact: true }).click();
        await page.waitForFunction((visit) => document.activeElement === document.querySelector(`[data-plan-id="${visit}"] [data-stage-position="2"] .plan-discuss`), visitA);
        await page.locator("#after-visit button").first().click();
        assert.equal(await page.locator("#after-visit-frame").getAttribute("src"), origin + "/embed?chat=" + chatA);
        assert.deepEqual(state.opens, [[visitA, 1]], "reopen reuses existing chat");
        await page.getByRole("button", { name: "Закрыть", exact: true }).click();
        await button(page, visitB).click();
        await page.waitForFunction((chat) => document.querySelector("#after-visit-frame")?.src.endsWith(chat), chatB);
        assert.deepEqual(state.opens, [[visitA, 1], [visitB, 1]]);
        assert.deepEqual(await page.evaluate(() => window.legacyEvents), []);
        const bounds = await page.locator("#after-visit-chat").boundingBox();
        assert(bounds.x >= 0 && bounds.width <= width);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      }, width);
    }
    await check("unlinked plan keeps exact legacy intent even when another visit is linked", async (page) => {
      state.followups = [followup(visitB)];
      await button(page, visitA, 2).click();
      await page.waitForFunction(() => window.legacyEvents.length === 1);
      assert.deepEqual(await page.evaluate(() => window.legacyEvents), [{ clinic: "atlas", intent: `plan_stage:${visitA}:1:2` }]);
      assert.deepEqual(state.opens, []);
      assert.equal(await page.locator("#after-visit-frame").count(), 0);
    });
    for (const failure of ["server", "malformed", "invalid_item", "version", "duplicate", "open502", "open404", "open409", "invalid_url"]) {
      await check("no fallback or wrong chat on " + failure, async (page) => {
        if (failure === "server") state.listStatus = 502;
        if (failure === "malformed") state.malformed = { followups: null };
        if (failure === "invalid_item") state.followups = [{ visit_id: visitA, version: 1 }];
        if (failure === "version") state.followups = [followup(visitA, 2)];
        if (failure === "duplicate") state.followups = [followup(), followup()];
        if (failure.startsWith("open")) state.openStatus = Number(failure.slice(4));
        if (failure === "invalid_url") state.invalidUrl = { web_url: origin + "/?chat=" + chatA, embed_url: origin + "/embed?chat=" + chatB };
        await button(page).click();
        await status(page).waitFor();
        assert.match(await status(page).textContent(), /Не удалось|План/);
        await noChat(page);
        assert.equal(await button(page).isEnabled(), true, "retry is possible");
      });
    }
    for (const phase of ["list", "open"]) {
      await check("identity change during " + phase + " discards old result", async (page) => {
        let release;
        state[phase === "list" ? "delayList" : "delayOpen"] = new Promise((resolve) => { release = resolve; });
        const before = state.listCount;
        await button(page).click();
        while (phase === "list" ? state.listCount <= before : state.opens.length === 0) await new Promise((resolve) => setTimeout(resolve, 10));
        await page.evaluate((storage) => {
          localStorage.setItem(storage, "another-local-patient");
          window.dispatchEvent(new CustomEvent("atlas:session-changed", { detail: { clinic: "atlas" } }));
        }, storage);
        release();
        await page.waitForFunction(() => document.querySelector("#account-label")?.textContent === "Гостевой доступ");
        await noChat(page);
      });
    }
    await check("failed open can retry the same plan without legacy fallback", async (page) => {
      state.openStatus = 502;
      await button(page).click();
      await status(page).waitFor();
      await noChat(page);
      state.openStatus = 200;
      await button(page).click();
      await page.frameLocator("#after-visit-frame").getByRole("heading", { name: "План " + chatA }).waitFor();
      assert.deepEqual(state.opens, [[visitA, 1], [visitA, 1]]);
      assert.deepEqual(await page.evaluate(() => window.legacyEvents), []);
    });
    await check("server denies expired patient session", async (page) => {
      state.revoked = true;
      await button(page).click();
      await page.waitForFunction(() => document.querySelector("#account-label")?.textContent === "Гостевой доступ");
      await noChat(page);
      assert.deepEqual(state.opens, []);
    });
    await check("double click does not create concurrent opens", async (page) => {
      let release;
      state.delayOpen = new Promise((resolve) => { release = resolve; });
      await button(page).evaluate((element) => { element.click(); element.click(); });
      while (!state.opens.length) await new Promise((resolve) => setTimeout(resolve, 10));
      release();
      await page.locator("#after-visit-frame").waitFor();
      assert.deepEqual(state.opens, [[visitA, 1]]);
    });
    console.log("PASS: " + cases + " local browser cases");
  } finally {
    await browser.close();
    await new Promise((resolve) => server.close(resolve));
  }
}
main().catch((error) => { console.error(error); server.close(); process.exitCode = 1; });
