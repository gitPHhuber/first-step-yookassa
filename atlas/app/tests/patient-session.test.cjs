// Run with node --test app/tests/patient-session.test.cjs (no npm dependencies).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(process.env.ATLAS_PATIENT_SCRIPT || path.join(__dirname, "../demo/patient.js"), "utf8");
const sessionKey = (clinic = "atlas") => "first-step.demo-session." + clinic;
const tick = () => new Promise((resolve) => setImmediate(resolve));

class Events {
  listeners = new Map();
  addEventListener(name, callback) {
    if (!this.listeners.has(name)) this.listeners.set(name, new Set());
    this.listeners.get(name).add(callback);
  }
  removeEventListener(name, callback) { this.listeners.get(name)?.delete(callback); }
  dispatchEvent(event) {
    for (const listener of this.listeners.get(event.type) || []) listener(event);
  }
  emit(type) {
    return Promise.all([...this.listeners.get(type) || []].map((listener) => listener({ type, preventDefault() {} })));
  }
}

// Only the DOM surface used by the real login handlers; requests and events stay asynchronous.
class Element extends Events {
  value = "";
  hidden = false;
  disabled = false;
  textContent = "";
  dataset = {};
  attributes = new Map();
  setAttribute(key, value) { this.attributes.set(key, value); }
  removeAttribute(key) { this.attributes.delete(key); }
  toggleAttribute(key, value) { if (value) this.setAttribute(key, ""); else this.removeAttribute(key); }
  focus() {}
  reset() {}
  remove() { this.removed = true; }
  close() { this.open = false; }
  showModal() { this.open = true; }
}

class Dialog extends Element {
  nodes = new Map();
  querySelector(selector) {
    if (!this.nodes.has(selector)) this.nodes.set(selector, new Element());
    return this.nodes.get(selector);
  }
  querySelectorAll(selector) {
    if (selector === "[data-method]" || selector === "[data-panel]") {
      const property = selector === "[data-method]" ? "method" : "panel";
      return ["phone", "telegram"].map((value) => {
        const node = this.querySelector(`[data-${property}="${value}"]`);
        node.dataset[property] = value;
        return node;
      });
    }
    return [...this.nodes.values()];
  }
}

function origin({ locks = true, storage = true } = {}) {
  const values = new Map([[sessionKey(), "old-token"]]);
  const tabs = [];
  const queues = new Map();
  const manager = locks ? {
    request(name, callback) {
      const result = (queues.get(name) || Promise.resolve()).then(() => callback({ name }));
      const tail = result.catch(() => {});
      queues.set(name, tail);
      void tail.then(() => { if (queues.get(name) === tail) queues.delete(name); });
      return result;
    },
  } : undefined;
  return { values, tabs, manager, storage };
}

function browser(shared = origin()) {
  const window = new Events();
  window.setInterval = () => 1;
  const document = new Events();
  const dialogs = [];
  document.body = { append(dialog) { dialogs.push(dialog); } };
  document.createElement = () => new Dialog();
  const requests = [];
  const broadcast = (key, oldValue, newValue) => {
    for (const other of shared.tabs) {
      if (other !== window) queueMicrotask(() => other.dispatchEvent({ type: "storage", key, oldValue, newValue }));
    }
  };
  const localStorage = {
    get length() { return shared.values.size; },
    key(index) { return [...shared.values.keys()][index] ?? null; },
    getItem(key) {
      if (!shared.storage) throw new Error("Storage denied");
      return shared.values.get(key) ?? null;
    },
    setItem(key, value) {
      if (!shared.storage) throw new Error("Storage denied");
      const oldValue = this.getItem(key);
      shared.values.set(key, String(value));
      if (oldValue !== String(value)) broadcast(key, oldValue, String(value));
    },
    removeItem(key) {
      if (!shared.storage) throw new Error("Storage denied");
      const oldValue = this.getItem(key);
      shared.values.delete(key);
      if (oldValue !== null) broadcast(key, oldValue, null);
    },
  };
  shared.tabs.push(window);
  vm.runInNewContext(source, {
    window, document, localStorage, navigator: { locks: shared.manager },
    AbortSignal, URL, setTimeout, clearInterval() {},
    CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } },
    fetch(url, options) {
      return new Promise((resolve, reject) => {
        requests.push({ url, ...options, reject, taken: false,
          reply(status, body = {}) { resolve({ status, ok: status >= 200 && status < 300, json: async () => body }); },
        });
      });
    },
  }, { filename: "patient.js" });
  return { api: window.AtlasPatient, dialogs, requests, shared, localStorage, window,
    take(suffix, method = "GET") {
      const request = requests.find((request) => !request.taken && request.method === method && request.url.endsWith(suffix));
      assert.ok(request, `expected ${method} ${suffix}`);
      request.taken = true;
      return request;
    },
  };
}

async function beginLogin(tab, channel, clinic = "atlas") {
  const result = tab.api.manage(clinic, channel, false);
  const dialog = tab.dialogs.at(-1);
  let form, submitted;
  if (channel === "phone") {
    dialog.querySelector("#patient-number").value = "+79000000000";
    const challenge = dialog.querySelector('[data-form="phone"]').emit("submit");
    await tick();
    const session = tab.requests.find((request) => !request.taken && request.url.endsWith("/sessions"));
    if (session) { session.taken = true; session.reply(200, { token: "old-token" }); await tick(); }
    tab.take("/phone/challenge", "POST").reply(200, { challenge_id: "test-challenge", expires_in: 300 });
    await challenge;
    dialog.querySelector("#patient-code").value = "123456";
    form = dialog.querySelector('[data-form="code"]');
    submitted = form.emit("submit");
  } else {
    dialog.querySelector("#patient-telegram-code").value = "a".repeat(24);
    form = dialog.querySelector('[data-form="telegram-login"]');
    submitted = form.emit("submit");
    await tick();
    const session = tab.requests.find((request) => !request.taken && request.url.endsWith("/sessions"));
    if (session) { session.taken = true; session.reply(200, { token: "old-token" }); await tick(); }
    tab.take("/cabinet").reply(200, { verified: false });
  }
  await tick();
  const post = tab.take(channel === "phone" ? "/phone/verify" : "/telegram/login", "POST");
  return { result, dialog, form, submitted, post };
}

for (const channel of ["telegram", "phone"]) {
  for (const topology of ["same-tab", "two-tabs", "same-tab-no-web-locks", "two-tabs-no-web-locks"]) {
    test(`${channel}: delayed successful rotation survives stale GET (${topology})`, async () => {
      const shared = origin({ locks: !topology.endsWith("no-web-locks") });
      const tab = browser(shared);
      const reader = topology.startsWith("two-tabs") ? browser(shared) : tab;
      const login = await beginLogin(tab, channel);
      let settled = false;
      const cabinet = reader.api.getCabinet("atlas").then((value) => { settled = true; return value; });
      reader.take("/cabinet").reply(401);
      await tick();
      assert.equal(settled, false, "background read waits for the rotating bearer");
      assert.equal(tab.api.getToken("atlas"), "old-token");
      login.post.reply(200, { token: "new-token" });
      await login.submitted;
      await new Promise((resolve) => setTimeout(resolve, 60));
      const retry = reader.take("/cabinet");
      assert.equal(retry.headers.Authorization, "Bearer new-token");
      retry.reply(200, { verified: true, patient: "patient-a" });
      assert.equal((await cabinet).patient, "patient-a");
      assert.equal(await login.result, true);
      assert.equal(tab.api.getToken("atlas"), "new-token");
    });
  }

  test(`${channel}: repeated submit cannot send another POST or erase the pending code`, async () => {
    const tab = browser();
    const login = await beginLogin(tab, channel);
    const field = login.dialog.querySelector(channel === "phone" ? "#patient-code" : "#patient-telegram-code");
    const value = field.value;
    await login.form.emit("submit");
    assert.equal(field.value, value);
    assert.equal(tab.requests.filter((request) => request.url === login.post.url).length, 1);
    login.post.reply(200, { token: "new-token" });
    await login.submitted;
    assert.equal(await login.result, true);
  });

  for (const change of ["logout", "other-tab-logout", "account", "close", "clinic"]) {
    test(`${channel}: ${change} prevents a late successful login`, async () => {
      const tab = browser();
      const other = browser(tab.shared);
      const login = await beginLogin(tab, channel);
      let logout;
      if (change.endsWith("logout")) {
        const actor = change === "logout" ? tab : other;
        logout = actor.api.signOut("atlas");
        actor.take("/sessions/current", "DELETE").reply(401);
      } else if (change === "account") {
        other.localStorage.setItem(sessionKey(), "other-account");
      } else if (change === "clinic") {
        tab.api.manage("another-clinic", "phone", false);
      } else {
        await login.dialog.querySelector(".patient-close").emit("click");
      }
      // Release before storage events too: the logout marker must be checked synchronously.
      login.post.reply(200, { token: "late-token" });
      if (change !== "account") {
        await tick();
        const revoke = tab.take("/sessions/current", "DELETE");
        assert.equal(revoke.headers.Authorization, "Bearer late-token");
        revoke.reply(204);
      }
      await login.submitted;
      if (logout) await logout;
      assert.notEqual(tab.api.getToken("atlas"), "late-token");
      if (change === "account") assert.equal(tab.api.getToken("atlas"), "other-account");
      else assert.equal(await login.result, false);
      if (change === "clinic") assert.equal(tab.api.getToken("another-clinic"), null);
    });
  }

  test(`${channel}: denied storage still supports an in-memory login`, async () => {
    const tab = browser(origin({ locks: false, storage: false }));
    const login = await beginLogin(tab, channel);
    const cabinet = tab.api.getCabinet("atlas");
    tab.take("/cabinet").reply(401);
    await tick();
    login.post.reply(200, { token: "memory-token" });
    await login.submitted;
    await tick();
    tab.take("/cabinet").reply(200, { verified: true });
    assert.equal((await cabinet).verified, true);
    assert.equal(tab.api.getToken("atlas"), "memory-token");
  });

  test(`${channel}: an invalid code can be retried without losing the guest session`, async () => {
    const tab = browser();
    const login = await beginLogin(tab, channel);
    login.post.reply(400, { detail: "Invalid code" });
    await login.submitted;
    assert.equal(tab.api.getToken("atlas"), "old-token");
    assert.equal([...tab.shared.values.keys()].some((key) => key.startsWith("first-step.demo-rotation.")), false);
    const field = login.dialog.querySelector(channel === "phone" ? "#patient-code" : "#patient-telegram-code");
    field.value = channel === "phone" ? "654321" : "b".repeat(24);
    const retried = login.form.emit("submit");
    await tick();
    if (channel === "telegram") { tab.take("/cabinet").reply(200, { verified: false }); await tick(); }
    tab.take(channel === "phone" ? "/phone/verify" : "/telegram/login", "POST").reply(200, { token: "retry-token" });
    await retried;
    assert.equal(await login.result, true);
    assert.equal(tab.api.getToken("atlas"), "retry-token");
  });
}

test("failed rotation releases a waiting GET and permits a fresh login", async () => {
  const tab = browser();
  const login = await beginLogin(tab, "telegram");
  const cabinet = tab.api.getCabinet("atlas");
  tab.take("/cabinet").reply(401);
  await tick();
  login.post.reject(new Error("connection lost"));
  await login.submitted;
  assert.equal(await cabinet, null);
  assert.equal(tab.api.getToken("atlas"), null);
  assert.match(login.dialog.querySelector(".patient-feedback").textContent, /Не удалось связаться/);
  await login.dialog.querySelector(".patient-close").emit("click");
  tab.localStorage.setItem(sessionKey(), "fresh-guest");
  const retry = await beginLogin(tab, "telegram");
  retry.post.reply(200, { token: "fresh-login" });
  await retry.submitted;
  assert.equal(await retry.result, true);
});

test("rotation's own 401 does not deadlock on its Web Lock", async () => {
  const tab = browser();
  const login = await beginLogin(tab, "telegram");
  login.post.reply(401);
  await login.submitted;
  assert.equal(tab.api.getToken("atlas"), null);
  assert.match(login.dialog.querySelector(".patient-feedback").textContent, /Сессия истекла/);
});

test("logout network failure keeps its bearer available for an explicit retry", async () => {
  const tab = browser();
  const logout = tab.api.signOut("atlas");
  const failure = assert.rejects(logout, /Не удалось связаться/);
  tab.take("/sessions/current", "DELETE").reject(new Error("offline"));
  await failure;
  assert.equal(tab.api.getToken("atlas"), "old-token");
  const retry = tab.api.signOut("atlas");
  tab.take("/sessions/current", "DELETE").reply(204);
  await retry;
  assert.equal(tab.api.getToken("atlas"), null);
});

test("late logout success cannot clear a different account", async () => {
  const tab = browser();
  const logout = tab.api.signOut("atlas");
  const request = tab.take("/sessions/current", "DELETE");
  tab.localStorage.setItem(sessionKey(), "other-account");
  request.reply(204);
  await logout;
  assert.equal(tab.api.getToken("atlas"), "other-account");
});

test("ordinary expired session still clears without any rotation", async () => {
  const tab = browser();
  const cabinet = tab.api.getCabinet("atlas");
  tab.take("/cabinet").reply(401);
  assert.equal(await cabinet, null);
  assert.equal(tab.api.getToken("atlas"), null);
});

test("without Web Locks, a losing POST cannot invalidate another tab's successful rotation", async () => {
  const shared = origin({ locks: false });
  const first = browser(shared);
  const second = browser(shared);
  const winner = await beginLogin(first, "telegram");
  const loser = await beginLogin(second, "phone");
  loser.post.reply(401);
  await tick();
  assert.equal(first.api.getToken("atlas"), "old-token");
  winner.post.reply(200, { token: "winning-token" });
  await Promise.all([winner.submitted, loser.submitted]);
  assert.equal(await winner.result, true);
  assert.equal(second.api.getToken("atlas"), "winning-token");
  assert.equal([...shared.values.keys()].some((key) => key.startsWith("first-step.demo-rotation.")), false);
});

test("abandoned rotation markers expire, and another clinic never blocks session cleanup", async () => {
  const shared = origin({ locks: false });
  const expired = "first-step.demo-rotation.atlas.abandoned";
  shared.values.set(expired, String(Date.now() - 1));
  shared.values.set("first-step.demo-rotation.other-clinic.active", String(Date.now() + 15000));
  const tab = browser(shared);
  const cabinet = tab.api.getCabinet("atlas");
  tab.take("/cabinet").reply(401);
  assert.equal(await cabinet, null);
  assert.equal(shared.values.has(expired), false);
});

for (const response of ["401", "network error"]) {
  test(`discarded login cannot reopen even if replacement revocation returns ${response}`, async () => {
    const tab = browser();
    const login = await beginLogin(tab, "telegram");
    await login.dialog.querySelector(".patient-close").emit("click");
    login.post.reply(200, { token: "discarded-token" });
    await tick();
    const revoke = tab.take("/sessions/current", "DELETE");
    if (response === "401") revoke.reply(401);
    else revoke.reject(new Error("offline"));
    await login.submitted;
    assert.equal(await login.result, false);
    assert.equal(tab.api.getToken("atlas"), null);
    assert.equal([...tab.shared.values.keys()].some((key) => key.startsWith("first-step.demo-rotation.")), false);
  });
}

test("reopening a closed dialog cannot start a second POST while the first is pending", async () => {
  const tab = browser();
  const login = await beginLogin(tab, "telegram");
  await login.dialog.querySelector(".patient-close").emit("click");
  tab.api.manage("atlas", "telegram", false);
  const reopened = tab.dialogs.at(-1);
  reopened.querySelector("#patient-telegram-code").value = "b".repeat(24);
  const submitted = reopened.querySelector('[data-form="telegram-login"]').emit("submit");
  await tick();
  tab.take("/cabinet").reply(200, { verified: false });
  await submitted;
  assert.match(reopened.querySelector(".patient-feedback").textContent, /Вход уже подтверждается/);
  assert.equal(tab.requests.filter((request) => request.url.endsWith("/telegram/login")).length, 1);
  login.post.reply(200, { token: "discarded-token" });
  await tick();
  tab.take("/sessions/current", "DELETE").reply(204);
  await login.submitted;
  assert.equal(tab.api.getToken("atlas"), null);
});
