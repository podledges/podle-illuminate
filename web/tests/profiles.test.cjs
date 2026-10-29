// Exercise the shipped page script without adding a browser runtime or build step.
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const html = readFileSync(`${__dirname}/../../src/podle/web/index.html`, "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const settle = () => new Promise(setImmediate);

// Only the DOM surface used by the page; unrelated sliders and the sketch are absent.
class Element {
  constructor() {
    this.dataset = {};
    this.style = {};
    this.attrs = {};
    this.children = [];
    this.parts = {};
    this.textContent = "";
    this.listeners = {};
    this.classes = new Set();
    this.classList = { toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name) };
  }
  set innerHTML(_) {
    for (const selector of [".band", "b", "small", ".profile-state"]) this.parts[selector] = new Element();
  }
  querySelector(selector) { return this.parts[selector]; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  click() { if (!this.disabled) this.listeners.click(); }
  replaceChildren() { this.children = []; }
  append(child) { this.children.push(child); }
  focus() { this.focused = true; }
}

function profile(slug, extra = {}) {
  return { slug, name: slug, theme: "sakura_frost", signals: ["clock"], palette: ["#FFFFFF", "#FF00FF"], ...extra };
}

async function page(list = [profile("first"), profile("second")], offline = false) {
  const elements = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map((m) => [m[1], new Element()]));
  const server = { list, offline, state: { profile: "first", name: "first", masters: {}, fps: 30 } };
  const posts = [], timers = new Map(), intervals = [];
  const document = {
    activeElement: null,
    getElementById: (id) => elements[id],
    createElement: () => new Element(),
    querySelectorAll: (selector) => selector === ".profile" ? elements.profiles.children : [],
  };
  const response = (data, ok = true) => ({ ok, json: async () => data });
  vm.runInNewContext(script, {
    document,
    fetch: async (path, options) => {
      if (options?.method === "POST") {
        return new Promise((resolve) => posts.push({ path, body: JSON.parse(options.body), resolve }));
      }
      if (server.offline) throw new Error("network unavailable");
      return response(path === "/api/profiles" ? server.list : server.state);
    },
    setTimeout: (fn, delay) => { const id = timers.size + 1; timers.set(id, { fn, delay }); return id; },
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn) => intervals.push(fn),
    matchMedia: () => ({ matches: true }),
  });
  await settle();
  return {
    elements, server, posts, timers, document,
    tile: (slug) => elements.profiles.children.find((t) => t.dataset.slug === slug),
    poll: async () => { for (const fn of intervals) await fn(); await settle(); },
    reply: async (index, slug, error) => {
      if (!error) server.state = { ...server.state, profile: slug, name: slug };
      posts[index].resolve(response(error ? { error } : server.state, !error));
      await settle();
    },
  };
}

function active(p, slug) {
  assert.deepEqual(p.elements.profiles.children.filter((t) => t.classes.has("active")).map((t) => t.dataset.slug), [slug]);
  assert.equal(p.tile(slug).attrs["aria-pressed"], "true");
  assert.equal(p.tile(slug).querySelector(".profile-state").textContent, "Active");
}

test("one click posts immediately, and only a confirmed response changes the active profile", async () => {
  const p = await page();
  active(p, "first");
  p.tile("second").click();
  assert.equal(p.posts.length, 1, "no debounce or poll is needed to dispatch a click");
  assert.deepEqual(p.posts[0].body, { slug: "second" });
  assert.equal(p.posts[0].path, "/api/profile");
  assert.equal(p.timers.size, 0);
  active(p, "first");
  await p.reply(0, "second");
  active(p, "second");
  assert.equal(p.elements["active-name"].textContent, "second");
});

test("rapid clicks stay serialized and newest wins without a settle delay", async () => {
  const p = await page([profile("first"), profile("second"), profile("third")]);
  p.tile("second").click();
  p.tile("first").click();
  p.tile("third").click();
  assert.equal(p.posts.length, 1);
  await p.reply(0, "second");
  assert.equal(p.posts.length, 2);
  assert.equal(p.posts[1].body.slug, "third");
  await p.reply(1, "third");
  active(p, "third");
});

test("a queued failure retains the last successful install, not the pre-click profile", async () => {
  const p = await page([profile("first"), profile("second"), profile("third")]);
  p.tile("second").click();
  p.tile("third").click();
  await p.reply(0, "second");
  active(p, "second");
  await p.reply(1, null, "no profile 'third'");
  active(p, "second");
  p.tile("first").click();
  await p.reply(2, "first");
  active(p, "first");
  assert.equal(p.elements["profile-error"].textContent, "");
});

test("a disappeared profile leaves the active selection intact and reports a persistent error", async () => {
  const p = await page();
  p.tile("second").click();
  await p.reply(0, null, "no profile 'second'");
  active(p, "first");
  assert.match(p.elements["profile-error"].textContent, /second.*no profile/);
  p.server.list = [profile("first")];
  await p.poll();
  assert.equal(p.tile("second"), undefined);
  assert.match(p.elements["profile-error"].textContent, /no profile/);
  active(p, "first");
});

test("empty and malformed catalogs are readable; new files appear on refresh", async () => {
  const p = await page([]);
  assert.match(p.elements["profile-status"].textContent, /No profiles.*profiles\//);
  p.server.list = [profile("first"), profile("broken", { error: "Invalid TOML", palette: [] })];
  await p.poll();
  assert.equal(p.elements["profile-status"].textContent, "");
  assert.match(p.elements.count.textContent, /2 in profiles\//);
  assert.equal(p.tile("broken").disabled, true);
  assert.match(p.tile("broken").querySelector("small").textContent, /Invalid TOML/);
  p.tile("broken").click();
  assert.equal(p.posts.length, 0);
  active(p, "first");
});

test("an initial network failure recovers on the next poll", async () => {
  const p = await page([profile("first")], true);
  assert.match(p.elements["profile-status"].textContent, /Unable to load profiles/);
  p.server.offline = false;
  await p.poll();
  assert.equal(p.elements["profile-status"].textContent, "");
  active(p, "first");
});

test("catalog refresh preserves keyboard focus when a new profile arrives", async () => {
  const p = await page();
  p.document.activeElement = p.tile("second");
  p.server.list.push(profile("third"));
  await p.poll();
  assert.equal(p.tile("second").focused, true);
});

test("state polling reflects another client's selection without rebuilding unchanged tiles", async () => {
  const p = await page();
  const tile = p.tile("second");
  p.server.state = { ...p.server.state, profile: "second", name: "second" };
  p.server.list[1].active = true;
  await p.poll();
  assert.equal(p.tile("second"), tile);
  active(p, "second");
});
