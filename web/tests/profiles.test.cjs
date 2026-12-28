// Exercise the shipped page script without adding a browser runtime or build step.
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const html = readFileSync(`${__dirname}/../../src/podle/web/index.html`, "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const settle = () => new Promise(setImmediate);

// Only the DOM surface used by the page; unrelated sliders are absent.
class Element {
  constructor() {
    this.dataset = {};
    this.style = { setProperty: (prop, value) => { this.style[prop] = value; } };
    this.attrs = {};
    this.children = [];
    this.parts = {};
    this.textContent = "";
    this.listeners = {};
    this.classes = new Set();
    this.classList = {
      toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name),
      add: (name) => this.classes.add(name),
      contains: (name) => this.classes.has(name),
    };
  }
  set innerHTML(_) {
    for (const selector of [".band", "b", "small", ".profile-state", "input", ".name", ".chip"]) {
      this.parts[selector] = new Element();
    }
  }
  // Markup the page reaches into without building it first (a swatch's input, a slider's output)
  // answers the same way as one it built, so a part is made on first ask either way.
  querySelector(selector) { return this.parts[selector] ||= new Element(); }
  get parentElement() { return this._parent ||= new Element(); }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
    // A data- attribute shows up under dataset, as it does in the DOM.
    if (name.startsWith("data-")) this.dataset[name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = String(value);
  }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 200, height: 200 }; }
  setPointerCapture() {}
  click() { if (!this.disabled) this.listeners.click(); }
  replaceChildren() { this.children = []; }
  append(...children) { for (const child of children) { this.children.push(child); child._parent = this; } }
  focus() { this.focused = true; }
}

function profile(slug, extra = {}) {
  return { slug, name: slug, theme: "sakura_frost", signals: ["clock"],
           palette: { white: "#FFFFFF", pink: "#FF00FF" }, ...extra };
}

async function page(list = [profile("first"), profile("second")], offline = false) {
  // Elements start in the state the markup gives them, so `disabled` and `hidden` are honoured.
  const elements = Object.fromEntries([...html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)].map((m) => {
    const el = new Element();
    el.disabled = /\sdisabled[\s>=]/.test(m[0]);
    el.hidden = /\shidden[\s>=]/.test(m[0]);
    return [m[1], el];
  }));
  const server = { list, offline, library: [], state: { profile: "first", name: "first", masters: {}, fps: 30 } };
  const posts = [], gets = [], timers = new Map(), intervals = [];
  // The three gradient stops of the case sketch's <linearGradient id="pal">, as in index.html.
  const stops = [new Element(), new Element(), new Element()];
  // The fans in the case drawing are built by the page out of SVG elements, and are found again
  // by class, exactly as the browser finds them.
  const fanGroups = () => elements.fans.children.filter((el) => (el.attrs.class || "").split(" ").includes("fan"));
  // The screen mode buttons carry no id; the page finds them by their data-screens attribute.
  const screenButtons = [...html.matchAll(/<button[^>]*data-screens="(\w+)"[^>]*>/g)].map((m) => {
    const el = new Element();
    el.dataset.screens = m[1];
    return el;
  });
  // The group light switches carry no id either; the page finds them by data-light-group.
  const groupToggles = [...html.matchAll(/<input[^>]*data-light-group="(\w+)"[^>]*>/g)].map((m) => {
    const el = new Element();
    el.dataset.lightGroup = m[1];
    el.checked = true;
    return el;
  });
  const reactButtons = [...html.matchAll(/<button[^>]*data-react="(\w+)"[^>]*>/g)].map((m) => {
    const el = new Element();
    el.dataset.react = m[1];
    return el;
  });
  const document = {
    activeElement: null,
    getElementById: (id) => elements[id],
    createElement: () => new Element(),
    createElementNS: (_ns, tag) => Object.assign(new Element(), { tagName: tag }),
    querySelectorAll: (selector) => selector === ".profile" ? elements.profiles.children
      : selector === "#pal stop" ? stops
      : selector === ".fan" ? fanGroups()
      : selector === "[data-screens]" ? screenButtons
      : selector === "[data-react]" ? reactButtons
      : selector === "[data-light-group]" ? groupToggles : [],
  };
  const response = (data, ok = true) => ({ ok, json: async () => data });
  vm.runInNewContext(script, {
    document,
    fetch: async (path, options) => {
      if (options?.method === "POST") {
        return new Promise((resolve) => posts.push({ path, body: JSON.parse(options.body), resolve }));
      }
      if (server.offline) throw new Error("network unavailable");
      gets.push(path);
      if (path.startsWith("/api/screens/preview")) return { ok: true, blob: async () => ({ preview: path }) };
      // A copy every time, as JSON off the wire is: what the page does with a response of its own
      // cannot reach back into the server's state.
      return response(structuredClone(path === "/api/profiles" ? server.list
        : path === "/api/screens/library" ? server.library : server.state));
    },
    URLSearchParams,
    URL: { createObjectURL: (blob) => `blob:${blob.preview}`, revokeObjectURL: () => {} },
    setTimeout: (fn, delay) => { const id = timers.size + 1; timers.set(id, { fn, delay }); return id; },
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn) => intervals.push(fn),
    matchMedia: () => ({ matches: true }),
  });
  await settle();
  return {
    elements, server, posts, gets, timers, document,
    screen: (mode) => screenButtons.find((b) => b.dataset.screens === mode),
    react: (mode) => reactButtons.find((b) => b.dataset.react === mode),
    groupToggle: (g) => groupToggles.find((t) => t.dataset.lightGroup === g),
    lightRow: (id) => elements.lights.children.find((r) => r.dataset.light === id),
    sketch: () => stops.map((s) => s.attrs["stop-color"]),
    fans: fanGroups,
    fan: (id) => fanGroups().find((el) => el.dataset.fan === id),
    places: () => elements.fans.children.filter((el) => (el.attrs.class || "").startsWith("place")),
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
  p.server.list = [profile("first"), profile("broken", { error: "Invalid TOML", palette: {} })];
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
  // No state has arrived, so nothing owns the colours section yet: it must not show an empty band.
  assert.equal(p.elements["palette-divider"].hidden, true);
  assert.equal(p.elements.palette.hidden, true);
  assert.equal(p.elements.save.disabled, true);
  p.server.offline = false;
  await p.poll();
  assert.equal(p.elements["profile-status"].textContent, "");
  active(p, "first");
});

test("a state the page cannot draw is not reported as a server that isn't there", async () => {
  // The remedies differ: restarting `illuminate serve` fixes nothing when the server answered.
  const p = await page();
  assert.match(p.elements.conn.textContent, /30 fps/);
  const groups = [{ name: "top fans", position: "top", unavailable: null,
                    fans: [{ id: "top-1", label: "top 1", lcd: null }] }];
  p.server.state = { ...p.server.state, fans: { groups, held: {} } };
  await p.poll();
  assert.doesNotMatch(p.elements.conn.textContent, /offline/);
  assert.match(p.elements.conn.textContent, /could not show/);

  p.server.offline = true;  // and a server that really is gone still says so
  await p.poll();
  assert.match(p.elements.conn.textContent, /offline: run illuminate serve/);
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

test("a colour edit debounces into /api/palette, and Save posts the active profile", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8" } };
  await p.poll();
  const row = p.elements.palette.children[0];
  assert.equal(row.dataset.color, "white");
  const input = row.querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.equal(row.style["--swatch-color"], "#112233");
  assert.equal(p.posts.length, 0, "a drag waits for the same debounce as the sliders");
  for (const timer of p.timers.values()) timer.fn();
  await settle();
  assert.equal(p.posts.at(-1).path, "/api/palette");
  assert.deepEqual(p.posts.at(-1).body, { slug: "first", colors: { white: "#112233" } });

  p.server.state = { ...p.server.state, colors: { white: "#112233", pink: "#FF9ED8" } };
  await p.reply(p.posts.length - 1, "first");

  p.elements.save.click();
  assert.equal(p.posts.at(-1).path, "/api/save");
  assert.deepEqual(p.posts.at(-1).body, { slug: "first" });
  await p.reply(p.posts.length - 1, "first");
  assert.equal(p.elements["save-note"].textContent, "Saved.");
});

test("swatches rebuild only when the profile's colour names change", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8" } };
  await p.poll();
  const row = p.elements.palette.children[0];
  p.server.state = { ...p.server.state, colors: { white: "#000000", pink: "#FF9ED8" } };
  await p.poll();
  assert.equal(p.elements.palette.children[0], row, "same colour names: the DOM node is reused");
  assert.equal(row.querySelector("input").value, "#000000");

  p.server.state = { ...p.server.state, colors: { red: "#FF0000" } };
  await p.poll();
  assert.equal(p.elements.palette.children.length, 1);
  assert.equal(p.elements.palette.children[0].dataset.color, "red");
});

test("a colour picker left open is not overwritten by a poll", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  const input = p.elements.palette.children[0].querySelector("input");
  p.document.activeElement = input;
  p.server.state = { ...p.server.state, colors: { white: "#ABCDEF" } };
  await p.poll();
  assert.notEqual(input.value, "#ABCDEF");
});

test("Save waits for a still-debounced colour edit instead of writing the previous colour", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.equal(p.posts.length, 0, "the edit is still waiting out its debounce");

  p.elements.save.click();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].path, "/api/palette", "the newest colour reaches the server before the file is written");
  assert.deepEqual(p.posts[0].body, { slug: "first", colors: { white: "#112233" } });

  p.server.state = { ...p.server.state, colors: { white: "#112233" } };
  await p.reply(0, "first");
  assert.equal(p.posts.length, 2);
  assert.equal(p.posts[1].path, "/api/save");
  assert.equal(p.elements["save-note"].textContent, "Saving…", "nothing is claimed until the write comes back");
  await p.reply(1, "first");
  assert.equal(p.elements["save-note"].textContent, "Saved.");
});

test("an edit after a save clears the stale Saved. note", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  p.elements.save.click();
  await p.reply(0, "first");
  assert.equal(p.elements["save-note"].textContent, "Saved.");

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.equal(p.elements["save-note"].textContent, "", "an unsaved colour must not read as saved");
});

test("a refused colour is never written by a Save queued behind it", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  p.elements.save.click();

  await p.reply(0, null, "unknown palette colour 'white'");
  assert.equal(p.posts.length, 1, "the save is dropped with the colour the server refused");
  assert.equal(p.elements["save-note"].textContent, "");
  assert.match(p.elements["palette-error"].textContent, /unknown palette colour/);
});

test("a profile that has no palette of its own hides the swatches and disables Save", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  assert.equal(p.elements.palette.hidden, false);
  assert.equal(p.elements.save.disabled, false);

  p.server.state = { ...p.server.state, profile: "second", name: "second", colors: {} };
  await p.poll();
  assert.equal(p.elements["palette-divider"].hidden, true);
  assert.equal(p.elements.palette.hidden, true);
  assert.match(p.elements["palette-hint"].textContent, /theme/i);
  assert.equal(p.elements.save.disabled, true);
  p.elements.save.click();
  assert.equal(p.posts.length, 0, "a disabled Save sends nothing");
});

test("the case sketch follows a live colour edit, not just the saved palette", async () => {
  const p = await page();
  assert.deepEqual(p.sketch(), ["#FFFFFF", "#FF00FF", "#FF00FF"], "the tile band tints the sketch before any edit");

  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8", cyan: "#5CE1E6" } };
  await p.poll();
  assert.deepEqual(p.sketch(), ["#FFF1E6", "#FF9ED8", "#5CE1E6"]);

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.deepEqual(p.sketch(), ["#112233", "#FF9ED8", "#5CE1E6"], "the drawing moves with the picker, before Save");
});

test("Save is dead until real state arrives, so it can never hang on \"Saving…\"", async () => {
  const p = await page([profile("first")], true);  // the server never answers
  assert.equal(p.elements.save.disabled, true);
  p.elements.save.click();
  assert.equal(p.posts.length, 0, "a click with no known palette sends nothing");
  assert.equal(p.elements["save-note"].textContent, "", "and leaves no note that can never clear");
});

test("switching profiles abandons a Save queued for the profile being left", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  p.elements.save.click();
  assert.equal(p.posts[0].path, "/api/palette");

  p.tile("second").click();  // the user moves on before the save lands
  await p.reply(0, "first");
  assert.equal(p.posts[1].path, "/api/profile", "the switch wins the queue");
  await p.reply(1, "second");
  assert.equal(p.posts.length, 2, "no /api/save fires against the profile the user left");
  assert.equal(p.elements["save-note"].textContent, "");
  assert.equal(p.elements["palette-error"].textContent, "");
});

test("a failed switch leaves the queued Save to fire against the profile still active", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  p.elements.save.click();
  assert.equal(p.posts[0].path, "/api/palette");

  p.tile("second").click();  // the user tries to move on while the save is still queued
  await p.reply(0, "first");
  assert.equal(p.posts[1].path, "/api/profile");
  await p.reply(1, null, "audio: no WASAPI loopback device");  // the new profile's signal won't start

  assert.equal(p.posts[2].path, "/api/save", "the save the user asked for is not silently dropped");
  assert.deepEqual(p.posts[2].body, { slug: "first" }, "and goes to the profile that is still active");
  await p.reply(2, "first");
  active(p, "first");
  assert.match(p.elements["profile-error"].textContent, /Could not switch to "second"/);
  assert.equal(p.elements["save-note"].textContent, "Saved.");
});

test("each swatch is labelled with its colour name, whatever that name contains", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { 'ice"blue': "#4FC3F7" } };
  await p.poll();

  const label = p.elements.palette.children[0];
  assert.equal(label.querySelector("input").attrs["aria-label"], 'ice"blue', "the name reaches the input intact");
  assert.equal(label.querySelector(".name").textContent, 'ice"blue');
});

test("the active tile's own band follows a live colour edit, like the sketch", async () => {
  const p = await page();
  const strip = (slug) => p.tile(slug).querySelector(".band").style.background;
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8" } };
  await p.poll();
  assert.equal(strip("first"), "linear-gradient(110deg, #FFF1E6, #FF9ED8)");

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();

  assert.equal(strip("first"), "linear-gradient(110deg, #112233, #FF9ED8)", "the edited tile keeps up");
  assert.equal(strip("second"), "linear-gradient(110deg, #FFFFFF, #FF00FF)", "other tiles still show their own");
});

test("a tile stops showing an abandoned colour edit once its profile is no longer active", async () => {
  const p = await page();
  const strip = (slug) => p.tile(slug).querySelector(".band").style.background;
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8" } };
  await p.poll();

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.equal(strip("first"), "linear-gradient(110deg, #112233, #FF9ED8)");

  p.tile("second").click();  // the user moves on without ever saving that colour
  assert.equal(p.posts[0].path, "/api/profile");
  await p.reply(0, "second");

  assert.equal(strip("first"), "linear-gradient(110deg, #FFFFFF, #FF00FF)",
    "the abandoned edit is in no file, so the tile must show what is on disk");
});

test("a tile keeps a just-saved colour when the user switches away before the next poll", async () => {
  const p = await page();
  const strip = (slug) => p.tile(slug).querySelector(".band").style.background;
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6", pink: "#FF9ED8" } };
  await p.poll();

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  p.elements.save.click();
  await p.reply(0, "first");  // the colour edit
  p.server.state = { ...p.server.state, colors: { white: "#112233", pink: "#FF9ED8" } };
  await p.reply(1, "first");  // the save: the file now holds #112233
  assert.equal(p.elements["save-note"].textContent, "Saved.");

  p.tile("second").click();  // before /api/profiles has had a chance to notice the new file
  await p.reply(2, "second");

  assert.equal(strip("first"), "linear-gradient(110deg, #112233, #FF9ED8)",
    "the colour is in the file, so the tile must not fall back to the pre-save catalog");
});

test("an unrelated queued request does not swallow the save's own outcome", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  p.elements.save.click();
  assert.equal(p.posts[0].path, "/api/save");

  p.elements.save.click();  // an impatient second click queues behind the first
  await p.reply(0, "first");

  assert.equal(p.elements["save-note"].textContent, "Saved.", "the file was written, so say so");
  assert.equal(p.posts[1].path, "/api/save", "and the queued one still goes out");
});

test("a Save clicked during a profile switch is dropped, not sent against the profile being left", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();

  p.tile("second").click();  // the switch is in flight...
  assert.equal(p.posts[0].path, "/api/profile");
  p.elements.save.click();  // ...and Save still captures the profile being left
  assert.equal(p.elements["save-note"].textContent, "Saving…");

  await p.reply(0, "second");
  assert.equal(p.posts.length, 1, "no /api/save fires against the profile the user left");
  assert.equal(p.elements["save-note"].textContent, "", "and the note never sticks on Saving…");
  assert.equal(p.elements["palette-error"].textContent, "");
});

test("a profile overriding only part of its theme palette still tints the whole sketch", async () => {
  const theme = { deep: "#001018", ice: "#8FE6FF", aurora: "#6CFFC2" };
  const p = await page([profile("first", { theme: "glacier_aurora", palette: theme })]);
  assert.deepEqual(p.sketch(), ["#001018", "#8FE6FF", "#6CFFC2"], "the band is the rendered palette");

  p.server.state = { ...p.server.state, colors: { ice: "#00E5FF" } };  // the one key the file overrides
  await p.poll();
  assert.deepEqual(p.elements.palette.children.map((l) => l.dataset.color), ["ice"], "only the override is editable");
  assert.deepEqual(p.sketch(), ["#001018", "#00E5FF", "#6CFFC2"], "the theme's other colours stay on the sketch");

  const input = p.elements.palette.children[0].querySelector("input");
  input.value = "#112233";
  input.listeners.input();
  assert.deepEqual(p.sketch(), ["#001018", "#112233", "#6CFFC2"]);
});

test("a Save refusal reports the error and leaves the active profile untouched", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, colors: { white: "#FFF1E6" } };
  await p.poll();
  p.elements.save.click();
  const error = 'palette colour(s) white aren\'t simple "#RRGGBB" lines; refusing to rewrite';
  p.posts.at(-1).resolve({ ok: false, json: async () => ({ error }) });
  await settle();
  assert.match(p.elements["palette-error"].textContent, /refusing to rewrite/);
  assert.equal(p.elements["save-note"].textContent, "");

  p.server.state = { ...p.server.state, profile: "second", name: "second", colors: { white: "#FFFFFF" } };
  await p.poll();  // whoever switched, one profile's refusal must not sit under another's swatches
  assert.equal(p.elements["palette-error"].textContent, "");
});

// --- fans ----------------------------------------------------------------------
// The server's fan catalogue, as GET /api/state reports it. A fresh one per test: the page owns
// what a response hands it, and holds what it is shown.
const fanState = (held = {}, lcd = [true, false]) => ({
  groups: [
    { name: "rear fans", position: "rear", unavailable: null,
      fans: [{ id: "rear-lcd", label: "rear LCD", lcd: lcd[0] },
             { id: "rear-plain", label: "rear plain", lcd: lcd[1] }] },
    { name: "bottom fans", position: "bottom", unavailable: "not bound in L-Connect (78:f3:ae:72:ab:3c)",
      fans: [{ id: "bottom-1", label: "bottom 1", lcd: null }, { id: "bottom-2", label: "bottom 2", lcd: null }] },
  ],
  held,
});

async function withFans(fans = fanState(), wireless = null) {
  const p = await page();
  p.server.state = { ...p.server.state, fans, wireless };
  await p.poll();
  return p;
}

test("the case draws a fan per fan, and a position label per group", async () => {
  const p = await withFans();
  assert.deepEqual(p.fans().map((g) => g.dataset.fan), ["rear-lcd", "rear-plain", "bottom-1", "bottom-2"]);
  assert.deepEqual(p.places().map((t) => t.textContent), ["rear", "bottom · unbound"]);
  assert.deepEqual(p.fans().map((g) => g.attrs["aria-label"]), ["rear LCD", "rear plain", undefined, undefined]);
  // The short tag inside each fan drops the position it is already standing at.
  const tag = (g) => g.children.find((c) => c.attrs.class === "tag").textContent;
  assert.deepEqual(p.fans().map(tag), ["LCD", "plain", "1", "2"]);
});

test("picking a fan sends nothing until it is given a colour", async () => {
  const p = await withFans();
  assert.equal(p.elements["fan-picked"].textContent, "No fan picked.");
  assert.equal(p.elements["fan-swatch"].querySelector("input").disabled, true);

  p.fan("rear-lcd").listeners.click();
  assert.equal(p.posts.length, 0, "picking is this browser's own state, not the server's");
  assert.equal(p.elements["fan-picked"].textContent, "1 fan: rear LCD");
  assert.equal(p.fan("rear-lcd").classes.has("picked"), true);
  assert.equal(p.elements["fan-swatch"].querySelector("input").disabled, false);
  assert.equal(p.elements["fan-brightness"].disabled, false);
  assert.equal(p.elements["fan-release"].disabled, true, "nothing is held yet, so there is nothing to release");

  p.fan("rear-lcd").listeners.click();
  assert.equal(p.elements["fan-picked"].textContent, "No fan picked.");
  assert.equal(p.fan("rear-lcd").classes.has("picked"), false);
});

test("a colour and a brightness debounce into one /api/fans hold", async () => {
  const p = await withFans();
  p.fan("rear-lcd").listeners.click();
  const color = p.elements["fan-swatch"].querySelector("input");
  color.value = "#ff9ed8";
  color.listeners.input();
  p.elements["fan-brightness"].value = "40";
  p.elements["fan-brightness"].listeners.input();
  assert.equal(p.posts.length, 0, "a drag does not post per step");

  for (const t of p.timers.values()) t.fn();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].path, "/api/fans");
  assert.deepEqual(p.posts[0].body, { fans: ["rear-lcd"], color: "#FF9ED8", brightness: 0.4 });
  // The drawing answers at once, at the brightness the engine will really paint.
  assert.equal(p.fan("rear-lcd").classes.has("held"), true);
  assert.equal(p.fan("rear-lcd").style["--fan-color"], "#663f56");
});

test("a brightness-only hold carries the colour the picker is showing", async () => {
  // Without it the server seeds a new hold at its own white while the sketch paints the picker's
  // colour, so the fan in the case goes white and the page says otherwise.
  const p = await withFans();
  p.elements["fan-swatch"].querySelector("input").value = "#ff9ed8";  // what the markup starts at
  p.fan("rear-lcd").listeners.click();
  p.elements["fan-brightness"].value = "40";
  p.elements["fan-brightness"].listeners.input();
  for (const t of p.timers.values()) t.fn();
  assert.deepEqual(p.posts.at(-1).body, { fans: ["rear-lcd"], brightness: 0.4, color: "#FF9ED8" });
  assert.equal(p.fan("rear-lcd").style["--fan-color"], "#663f56");

  // A fan that is already held keeps its own colour: that hold is not being recoloured.
  const q = await withFans(fanState({ "rear-lcd": { color: "#5CE1E6", brightness: 1 } }));
  q.fan("rear-lcd").listeners.click();
  q.elements["fan-brightness"].value = "20";
  q.elements["fan-brightness"].listeners.input();
  for (const t of q.timers.values()) t.fn();
  assert.deepEqual(q.posts.at(-1).body, { fans: ["rear-lcd"], brightness: 0.2 });
  assert.equal(q.fan("rear-lcd").style["--fan-color"], "#122d2e");
});

test("a position label takes its whole group, and takes it back", async () => {
  const p = await withFans();
  p.places()[0].listeners.click();
  assert.equal(p.elements["fan-picked"].textContent, "2 fans: rear LCD, rear plain");
  p.places()[0].listeners.click();
  assert.equal(p.elements["fan-picked"].textContent, "No fan picked.");

  p.fan("rear-lcd").listeners.click();
  p.places()[0].listeners.click();  // a part-picked group goes to fully picked, not empty
  assert.equal(p.elements["fan-picked"].textContent, "2 fans: rear LCD, rear plain");
});

test("a group L-Connect does not have bound cannot be picked", async () => {
  const p = await withFans(fanState(), { sending: true, unavailable: { "bottom fans": "not bound in L-Connect" } });
  assert.equal(p.fan("bottom-1").classes.has("off"), true);
  assert.equal(p.fan("bottom-1").listeners.click, undefined, "an unbound fan has nothing to click");
  assert.equal(p.fan("bottom-1").attrs.tabindex, undefined);
  assert.equal(p.places()[1].listeners.click, undefined);
  assert.match(p.elements.unavailable.textContent, /bottom fans/);
});

test("the banner says why each device is out, not one guessed reason", async () => {
  // The server has three distinct reasons and only one of them is fixed by binding in L-Connect:
  // an LED count devices.toml disagrees with is fixed there instead, so the reason must survive.
  const unavailable = {
    "bottom fans": "devices.toml has 52 LEDs, L-Connect has 78",
    "HS II S1": "gone from L-Connect's registry (12:0e:e4:e5:66:e1)",
  };
  const p = await withFans(fanState(), { sending: true, unavailable });
  const said = p.elements.unavailable.textContent;
  for (const [name, why] of Object.entries(unavailable)) {
    assert.match(said, new RegExp(name + " - " + why.replace(/[().]/g, "\\$&")));
  }
});

test("Release gives back the picked fans, or every held fan when none are picked", async () => {
  const p = await withFans(fanState({ "rear-lcd": { color: "#FF9ED8", brightness: 1 } }));
  assert.equal(p.fan("rear-lcd").classes.has("held"), true);
  assert.equal(p.elements["fan-release"].textContent, "Release all");
  assert.equal(p.elements["fan-release"].disabled, false);
  p.elements["fan-release"].click();
  assert.deepEqual(p.posts.at(-1).body, { release: true });
  assert.equal(p.fan("rear-lcd").classes.has("held"), false, "the drawing lets go at once");

  const q = await withFans(fanState({ "rear-lcd": { color: "#FF9ED8", brightness: 1 } }));
  q.fan("rear-plain").listeners.click();
  assert.equal(q.elements["fan-release"].textContent, "Release");
  assert.equal(q.elements["fan-release"].disabled, true, "that fan is not held");
  q.fan("rear-lcd").listeners.click();
  assert.equal(q.elements["fan-release"].disabled, false);
  q.elements["fan-release"].click();
  assert.deepEqual(q.posts.at(-1).body, { fans: ["rear-plain", "rear-lcd"], release: true });
});

test("the swatch shows what the picked fans hold, and the server's answer wins", async () => {
  const held = { "rear-lcd": { color: "#5CE1E6", brightness: 0.5 }, "rear-plain": { color: "#FF0000", brightness: 1 } };
  const p = await withFans(fanState(held));
  p.fan("rear-lcd").listeners.click();
  assert.equal(p.elements["fan-swatch"].querySelector("input").value, "#5CE1E6");
  assert.equal(p.elements["fan-brightness"].value, 50);

  p.places()[0].listeners.click();  // two fans holding different colours agree on neither
  assert.equal(p.elements["fan-brightness"].value, 100);
});

test("a refused hold is reported and the server's state stands", async () => {
  const p = await withFans();
  p.fan("rear-lcd").listeners.click();
  const color = p.elements["fan-swatch"].querySelector("input");
  color.value = "#ff0000";
  color.listeners.input();
  for (const t of p.timers.values()) t.fn();
  p.posts.at(-1).resolve({ ok: false, json: async () => ({ error: "unknown fan 'rear-lcd'" }) });
  await settle();
  assert.match(p.elements["fan-error"].textContent, /unknown fan/);

  await p.poll();  // the poll brings back what is really held: nothing
  assert.equal(p.fan("rear-lcd").classes.has("held"), false);
  assert.match(p.elements["fan-error"].textContent, /unknown fan/, "the refusal stands until something new is tried");

  color.value = "#00ff00";  // and the next attempt starts clean, as a profile click does
  color.listeners.input();
  for (const t of p.timers.values()) t.fn();
  assert.equal(p.elements["fan-error"].textContent, "");
});

test("a fan L-Connect reports a screen on is marked, whatever its label says", async () => {
  const p = await withFans(fanState({}, [true, false]));
  const screen = (g) => g.children.some((c) => c.attrs.class === "screen");
  assert.deepEqual(p.fans().map(screen), [true, false, false, false]);

  // He swaps the plain rear fan for one with a screen: the mark moves, the label does not.
  p.server.state = { ...p.server.state, fans: fanState({}, [true, true]) };
  await p.poll();
  assert.deepEqual(p.fans().map(screen), [true, true, false, false]);
  assert.deepEqual(p.fans().map((g) => g.attrs["aria-label"]), ["rear LCD", "rear plain", undefined, undefined]);
});

test("Refresh re-reads L-Connect and says what came back", async () => {
  const p = await withFans(fanState(), { sending: true, unavailable: { "bottom fans": "not bound in L-Connect" } });
  assert.equal(p.elements.refresh.hidden, false);
  assert.match(p.elements.unavailable.textContent, /bottom fans/);

  p.elements.refresh.click();
  assert.equal(p.posts.length, 1, "a click goes out at once, with no debounce");
  assert.equal(p.posts.at(-1).path, "/api/refresh");
  assert.match(p.elements["refresh-note"].textContent, /Re-reading/);

  // L-Connect now has the bottom fans bound, so the server answers with them drivable.
  const groups = fanState().groups.map((g) => ({ ...g, unavailable: null }));
  p.server.state = { ...p.server.state, fans: { groups, held: {} }, wireless: { sending: true, unavailable: {} } };
  p.posts.at(-1).resolve({ ok: true, json: async () => ({
    ...p.server.state, refresh: { restored: ["bottom fans"], lost: {}, changed: {}, unknown: [] },
  }) });
  await settle();
  assert.equal(p.elements["refresh-note"].textContent, "back: bottom fans");

  await p.poll();
  assert.equal(p.elements.unavailable.textContent, "");
  assert.equal(p.fan("bottom-1").classes.has("off"), false, "and it can be picked now");
  p.fan("bottom-1").listeners.click();
  assert.equal(p.elements["fan-picked"].textContent, "1 fan: bottom 1");
});

test("Refresh reports a device that went, one whose identity moved, and one it does not know", async () => {
  const p = await withFans(fanState(), { sending: true, unavailable: {} });
  p.elements.refresh.click();
  p.posts.at(-1).resolve({ ok: true, json: async () => ({
    ...p.server.state,
    refresh: {
      restored: [],
      lost: { "side fans": "gone from L-Connect's registry (b1:10:dc:62:32:e1)" },
      changed: { "rear fans": "LCD screens fans 1 -> fans 1, 2" },
      unknown: ["aa:bb:cc:dd:ee:ff"],
    },
  }) });
  await settle();
  const note = p.elements["refresh-note"].textContent;
  assert.match(note, /gone: side fans \(gone from L-Connect's registry/);
  assert.match(note, /rear fans: LCD screens fans 1 -> fans 1, 2/);
  assert.match(note, /bound but not in devices\.toml: aa:bb:cc:dd:ee:ff/);
});

test("Refresh says so when nothing changed, and when it could not read at all", async () => {
  const p = await withFans(fanState(), { sending: true, unavailable: {} });
  p.elements.refresh.click();
  p.posts.at(-1).resolve({ ok: true, json: async () => ({
    ...p.server.state, refresh: { restored: [], lost: {}, changed: {}, unknown: [] },
  }) });
  await settle();
  assert.equal(p.elements["refresh-note"].textContent, "Nothing changed.");

  p.elements.refresh.click();
  p.posts.at(-1).resolve({ ok: false, json: async () => ({ error: "savedDevices.config is not there" }) });
  await settle();
  assert.match(p.elements["refresh-note"].textContent, /Could not re-read L-Connect: savedDevices/);
});

test("with no wireless output there is no registry to re-read, so no button", async () => {
  const p = await withFans();
  assert.equal(p.elements.refresh.hidden, true);
});

// --- fan screens ------------------------------------------------------------------------------

const FIT = { x: 0, y: 0, zoom: 1, rotate: 0 };
function screensState(extra = {}) {
  const fan = (serial, label, index) => ({
    serial, label, index, kind: "tl", shape: "circle", size: 400, modes: ["off", "photo", "identify", "stats"],
    available: true, unavailable_reason: null, sending: extra.sending !== false,
    mode: "off", frames: 0, last_ms: 0, age_s: null, error: null,
    image: null, picture: null, placement: { ...FIT },
  });
  return {
    sending: true, notes: [], readings: {},
    screens: [fan("69F1BC42741E1666", "side 1", 1), fan("E6920940141F0866", "rear LCD", 2)],
    ...extra,
  };
}

// The cooling panel only shows what /api/state's "cooling" block says; it has nothing to post.
function coolingReplay(extra = {}) {
  return {
    source: "replay", trace: "demo", index: 4, length: 130, t: 4, state: "ok", faults: [], problems: [],
    cpu: { value: 68.44, age_s: 0.25, fault: null }, water: { value: 33.6, age_s: 0 },
    targets: [
      { name: "rear fans", kind: "fans", duty: 230, rpm: [1781.4, 1780], age_s: 0 },
      { name: "HS II S1", kind: "pump", code: 45, rpm: [3100], age_s: 1.5 },
    ],
    ...extra,
  };
}

test("the fan screens block stays hidden when the server drives no screens", async () => {
  const p = await page();
  assert.equal(p.elements["screens-box"].hidden, true);
});

test("a screen mode button posts that mode for the picked screen and lights up once confirmed", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, screens: screensState() };
  await p.poll();
  assert.equal(p.elements["screens-box"].hidden, false);
  assert.equal(p.elements["screens-list"].children.length, 2);
  assert.match(p.elements["screens-list"].children[0].textContent, /^1\. side 1 · off · nothing sent$/);
  p.screen("identify").click();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].path, "/api/screens");
  assert.deepEqual(p.posts[0].body, { mode: "identify", serials: ["69F1BC42741E1666"] });
  const after = screensState();
  Object.assign(after.screens[0], { mode: "identify", frames: 1, age_s: 0.2 });
  p.server.state = { ...p.server.state, screens: after };
  p.posts[0].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  assert.equal(p.screen("identify").attrs["aria-pressed"], "true");
  assert.equal(p.screen("off").attrs["aria-pressed"], "false");
  assert.match(p.elements["screens-list"].children[0].textContent, /side 1 · identify · 1 sent, 0.2s ago/);
  assert.match(p.elements["screens-list"].children[1].textContent, /rear LCD · off · nothing sent/);
  p.elements["screens-pick"].value = "E6920940141F0866";
  p.elements["screens-pick"].listeners.change();
  assert.equal(p.screen("identify").attrs["aria-pressed"], "false");
  assert.equal(p.screen("off").attrs["aria-pressed"], "true");
});

test("a screen whose last frame failed says why, and the others are unaffected", async () => {
  const p = await page();
  const sc = screensState();
  Object.assign(sc.screens[0], { mode: "stats", error: "RuntimeError: screen 69F1BC42741E1666 is not attached" });
  Object.assign(sc.screens[1], { mode: "stats", frames: 4, age_s: 0.5 });
  p.server.state = { ...p.server.state, screens: sc };
  await p.poll();
  const [bad, good] = p.elements["screens-list"].children;
  assert.match(bad.textContent, /error: RuntimeError: screen 69F1BC42741E1666 is not attached/);
  assert.equal(bad.className, "text-error");
  assert.match(good.textContent, /stats · 4 sent/);
});

test("a dry-run server says nothing reaches the screens", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, screens: screensState({ sending: false }) };
  await p.poll();
  const items = p.elements["screens-list"].children;
  assert.equal(items[items.length - 1].textContent, "dry run: nothing reaches the screens");
});

test("a refused screen change shows the server's reason", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, screens: screensState() };
  await p.poll();
  p.screen("stats").click();
  p.posts[0].resolve({ ok: false, json: async () => ({ error: "screen mode must be one of off, photo, identify, stats" }) });
  await settle();
  assert.equal(p.elements["screens-error"].textContent, "screen mode must be one of off, photo, identify, stats");
});

test("Photo names the picked screen, and Off names none so it reaches every screen", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, screens: screensState() };
  await p.poll();
  assert.ok(p.screen("photo"), "the Photo button is there");
  p.screen("photo").click();
  assert.equal(p.posts[0].path, "/api/screens");
  assert.deepEqual(p.posts[0].body, { mode: "photo", serials: ["69F1BC42741E1666"] });
  p.elements["screens-pick"].value = "E6920940141F0866";
  p.posts[0].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  p.screen("stats").click();
  assert.deepEqual(p.posts[1].body, { mode: "stats", serials: ["E6920940141F0866"] });
  p.posts[1].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  p.screen("off").click();
  assert.deepEqual(p.posts[2].body, { mode: "off" });
});

test("cooling shows L-Connect in charge when nothing is replayed", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: { source: "none", state: "disabled" } };
  await p.poll();
  assert.equal(p.elements["cooling-state"].textContent, "disabled");
  assert.equal(p.elements["cooling-source"].textContent, "L-Connect drives fans and pump");
  assert.equal(p.elements["cooling-cpu"].hidden, true);
  assert.equal(p.elements["cooling-targets"].children.length, 0);
  assert.equal(p.posts.length, 0);
});

test("a replayed cooling frame shows what each target is asked and what it reads", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: coolingReplay() };
  await p.poll();
  assert.match(p.elements["cooling-source"].textContent, /replay of "demo" · second 5 of 130 · shown only, nothing is sent/);
  assert.equal(p.elements["cooling-state"].textContent, "ok");
  assert.ok(p.elements["cooling-state"].className.includes("badge-success"));
  assert.equal(p.elements["cooling-cpu"].textContent, "CPU 68.4 °C · 0.3 s old");
  const cards = p.elements["cooling-targets"].children.map((c) => c.children.map((l) => l.textContent));
  assert.deepEqual(cards, [
    ["rear fans", "asks 90% · 230/255", "reads 1781 / 1780 rpm · 0.0 s old"],
    ["HS II S1", "asks code 45 · 3100 rpm", "reads 3100 rpm · 1.5 s old"],
  ]);
  assert.equal(p.posts.length, 0);
});

test("a non-finite tach reads n/a, never 0 rpm", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: coolingReplay({
    targets: [{ name: "rear fans", kind: "fans", duty: 230, rpm: [null, 1500], age_s: null }],
  }) };
  await p.poll();
  const card = p.elements["cooling-targets"].children[0].children.map((l) => l.textContent);
  assert.deepEqual(card, ["rear fans", "asks 90% · 230/255", "reads n/a / 1500 rpm"]);
});

test("a disabled replay says targets are disabled, not unverified", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: coolingReplay({
    state: "disabled",
    targets: [
      { name: "rear fans", kind: "fans", duty: null, rpm: [1500], age_s: 0 },
      { name: "HS II S1", kind: "pump", code: null, rpm: [3100], age_s: 0 },
    ],
  }) };
  await p.poll();
  const cards = p.elements["cooling-targets"].children.map((c) => c.children[1].textContent);
  assert.deepEqual(cards, ["not written: disabled", "not written: disabled"]);
});

test("a latched cooling fault is named, and an unwritable target says so", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: coolingReplay({
    state: "unverified", faults: ["stale:cpu", "identity:HS II S1"],
    cpu: { value: null, age_s: null, fault: "stale:cpu" },
    targets: [
      { name: "rear fans", kind: "fans", duty: 255, rpm: [1900, 1900], age_s: 0 },
      { name: "HS II S1", kind: "pump", code: null, rpm: [], age_s: null },
    ],
  }) };
  await p.poll();
  assert.ok(p.elements["cooling-state"].className.includes("badge-warning"));
  assert.equal(p.elements["cooling-cpu"].textContent, "CPU unavailable (stale:cpu)");
  assert.match(p.elements["cooling-faults"].textContent, /Latched: stale:cpu · identity:HS II S1\./);
  const pump = p.elements["cooling-targets"].children[1].children.map((l) => l.textContent);
  assert.deepEqual(pump, ["HS II S1", "not written: unverified", "no tach"]);
});

test("latched cooling faults don't hide why, such as a stale fan map", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: coolingReplay({
    state: "unverified", faults: ["identity:rear fans"], error: "stale fan map: restart with a new capture",
  }) };
  await p.poll();
  assert.match(p.elements["cooling-faults"].textContent, /identity:rear fans\..*stale fan map/);
});

test("a latched fault in a cooling dry run lasts until a restart", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, cooling: {
    source: "dry-run", mode: "fixed-full", state: "unverified", faults: ["missed-deadline", "identity:rear fans"],
    error: null, cpu: null, water: null, targets: [],
  } };
  await p.poll();
  assert.equal(p.elements["cooling-faults"].textContent,
    "Latched: missed-deadline · identity:rear fans. Full speed on verified targets until a restart.");
});

test("a cooling dry run says its readings are simulated, and hides the CPU it doesn't use", async () => {
  const p = await page();
  const dry = { source: "dry-run", mode: "fixed-full", state: "starting", faults: [], error: null, cpu: null, water: null, targets: [] };
  p.server.state = { ...p.server.state, cooling: dry };
  await p.poll();
  assert.equal(p.elements["cooling-source"].textContent, "fixed-full dry run · simulated readings, nothing is sent");
  assert.equal(p.elements["cooling-state"].textContent, "starting");
  assert.equal(p.elements["cooling-water"].hidden, true);
  p.server.state = { ...p.server.state, cooling: {
    ...dry, state: "ok", water: { value: 30, age_s: 0 },
    targets: [
      { name: "rear fans", kind: "fans", duty: 255, rpm: [1900, 1900], age_s: 0 },
      { name: "HS II S1", kind: "pump", code: 0, rpm: [3200], age_s: 0 },
    ],
  } };
  await p.poll();
  assert.equal(p.elements["cooling-cpu"].hidden, true);
  assert.equal(p.elements["cooling-water"].textContent, "water 30.0 °C · 0.0 s old");
  const cards = p.elements["cooling-targets"].children.map((c) => c.children[1].textContent);
  assert.deepEqual(cards, ["asks 100% · 255/255", "asks code 0 · 3200 rpm"]);
  assert.equal(p.posts.length, 0);
});

// --- a screen's picture and placement --------------------------------------------------------

const REAR = "E6920940141F0866";
function pickerState(rear = {}) {
  const sc = screensState({ library: true, sending: false });
  Object.assign(sc.screens[1], rear);
  return sc;
}
async function picker(rear) {
  const p = await page();
  p.server.library = [
    { id: "aaaaaaaaaaaaaaaa", name: "sky", width: 1600, height: 900 },
    { id: "bbbbbbbbbbbbbbbb", name: "tall", width: 900, height: 1600 },
  ];
  p.server.state = { ...p.server.state, screens: pickerState(rear) };
  await p.poll();
  p.elements["screens-pick"].value = REAR;
  p.elements["screens-pick"].listeners.change();
  await settle();
  return p;
}
const fire = (p) => { for (const [id, t] of [...p.timers]) { p.timers.delete(id); t.fn(); } };
const tiles = (p) => p.elements["screens-gallery"].children;
const key = (p, k, extra = {}) => p.elements["screens-face"].listeners.keydown({ key: k, preventDefault() {}, ...extra });

test("the picture editor stays hidden unless the run keeps a picture library", async () => {
  const p = await page();
  p.server.state = { ...p.server.state, screens: screensState() };
  await p.poll();
  assert.equal(p.elements["screens-editor"].hidden, true);
  assert.ok(!p.gets.includes("/api/screens/library"));
});

test("the gallery lists the library, and a screen with no picture says so and posts nothing", async () => {
  const p = await picker();
  assert.equal(p.elements["screens-editor"].hidden, false);
  assert.equal(tiles(p).length, 2);
  assert.equal(tiles(p)[0].querySelector(".pick").attrs["aria-label"], "Show sky");
  assert.equal(tiles(p)[0].querySelector(".pick").querySelector("img").src, "/api/screens/picture/aaaaaaaaaaaaaaaa?thumb=1");
  assert.equal(p.elements["screens-empty"].hidden, false);
  assert.equal(p.elements["screens-zoom"].disabled, true);
  key(p, "ArrowLeft");
  fire(p);
  assert.equal(p.posts.length, 0, "nothing to move before a picture is picked");
});

test("picking a picture posts it for the picked screen only, at the default fit, and previews it", async () => {
  const p = await picker();
  tiles(p)[1].querySelector(".pick").click();
  assert.equal(p.posts.length, 0, "picks are debounced like sliders");
  fire(p);
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].path, "/api/screens");
  assert.deepEqual(p.posts[0].body, { serials: [REAR], image: "bbbbbbbbbbbbbbbb", placement: FIT });
  await settle();
  const preview = p.gets.filter((g) => g.startsWith("/api/screens/preview")).at(-1);
  assert.equal(preview, `/api/screens/preview?serial=${REAR}&image=bbbbbbbbbbbbbbbb&x=0&y=0&zoom=1&rotate=0`);
  assert.equal(p.elements["screens-preview"].src, `blob:${preview}`);
  assert.equal(p.elements["screens-preview"].hidden, false);
});

test("arrows move, plus zooms about the centre, rotate turns, and reset goes back to the fit", async () => {
  const p = await picker({ image: "aaaaaaaaaaaaaaaa", picture: "library" });
  key(p, "ArrowRight");
  key(p, "ArrowDown", { shiftKey: true });
  fire(p);
  assert.deepEqual(p.posts[0].body.placement, { x: 0.02, y: 0.1, zoom: 1, rotate: 0 });
  assert.equal(p.posts[0].body.image, undefined, "a move keeps the screen's picture");
  p.posts[0].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  key(p, "+");
  fire(p);
  assert.deepEqual(p.posts[1].body.placement, { x: 0.022, y: 0.11, zoom: 1.1, rotate: 0 });
  p.posts[1].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  p.elements["screens-rotate"].listeners.click();
  fire(p);
  assert.equal(p.posts[2].body.placement.rotate, 90);
  p.posts[2].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  p.elements["screens-reset"].listeners.click();
  fire(p);
  assert.deepEqual(p.posts[3].body.placement, FIT);
});

test("zoom and moves stay inside what the server accepts", async () => {
  const p = await picker({ image: "aaaaaaaaaaaaaaaa", picture: "library", placement: { x: 0.99, y: 0, zoom: 3.9, rotate: 0 } });
  key(p, "ArrowRight", { shiftKey: true });
  key(p, "+");
  fire(p);
  const sent = p.posts[0].body.placement;
  assert.ok(sent.x <= 1 && sent.zoom <= 4, JSON.stringify(sent));
});

test("dragging moves the picture by the distance dragged, as a share of the screen", async () => {
  const p = await picker({ image: "aaaaaaaaaaaaaaaa", picture: "library" });
  const face = p.elements["screens-face"].listeners;
  face.pointerdown({ pointerId: 1, button: 0, clientX: 100, clientY: 100 });
  face.pointermove({ pointerId: 1, clientX: 150, clientY: 80 });
  face.pointerup({ pointerId: 1 });
  face.pointermove({ pointerId: 1, clientX: 190, clientY: 80 });  // after release: ignored
  fire(p);
  assert.deepEqual(p.posts[0].body.placement, { x: 0.25, y: -0.1, zoom: 1, rotate: 0 });
});

test("a pick goes out before a mode click, so Photo shows the newest picture, and Off still wins last", async () => {
  const p = await picker();
  tiles(p)[0].querySelector(".pick").click();
  p.screen("photo").click();
  assert.equal(p.posts[0].body.image, "aaaaaaaaaaaaaaaa");
  p.posts[0].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  assert.deepEqual(p.posts[1].body, { mode: "photo", serials: [REAR] });
  key(p, "ArrowLeft");
  p.screen("off").click();
  p.posts[1].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  assert.equal(p.posts[2].body.placement.x, -0.02);
  p.posts[2].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  assert.deepEqual(p.posts[3].body, { mode: "off" });
});

test("a refused pick shows the server's reason and the view goes back to what the server has", async () => {
  const p = await picker({ image: "aaaaaaaaaaaaaaaa", picture: "library" });
  key(p, "+");
  fire(p);
  assert.equal(p.elements["screens-zoom"].value, 110);
  p.posts[0].resolve({ ok: false, json: async () => ({ error: "placement zoom must be between 0.25 and 4" }) });
  await settle();
  assert.equal(p.elements["screens-error"].textContent, "placement zoom must be between 0.25 and 4");
  assert.equal(p.elements["screens-zoom"].value, 100);
});

test("when the server withholds the picture library, polls and screen modes never touch picture endpoints", async () => {
  const p = await page();
  const lanScreens = pickerState({ image: "aaaaaaaaaaaaaaaa", picture: "library" });
  lanScreens.library = false;
  p.server.state = { ...p.server.state, screens: lanScreens };
  await p.poll();
  p.screen("photo").click();
  p.posts[0].resolve({ ok: true, json: async () => structuredClone(p.server.state) });
  await settle();
  await p.poll();
  p.elements["screens-pick"].value = REAR;
  p.elements["screens-pick"].listeners.change();
  await settle();
  assert.equal(p.elements["screens-editor"].hidden, true);
  assert.ok(!p.gets.some((g) => g.startsWith("/api/screens/")));
  assert.equal(p.elements["screens-error"].textContent, "");
});

test("wheel zoom updates the zoom slider even while it holds focus", async () => {
  const p = await picker({ image: "aaaaaaaaaaaaaaaa", picture: "library" });
  p.document.activeElement = p.elements["screens-zoom"];
  p.elements["screens-face"].listeners.wheel({ deltaY: -100, clientX: 100, clientY: 100, preventDefault() {} });
  assert.equal(p.elements["screens-zoom"].value, 122);
  assert.equal(p.elements["screens-zoom"].parentElement.querySelector("output").textContent, "122");
});

// --- light switches ------------------------------------------------------------
// GET /api/state's "lights", as Controller.state reports it: a fresh one per test.
const lightState = (over = {}) => ({
  groups: {
    fans: { on: true, brightness: 1, devices: ["rear-fans", "bottom-fans"] },
    strimer: { on: true, brightness: 1, devices: ["gpu-strimer"] },
    pump: { on: true, brightness: 1, devices: [] },
  },
  devices: {
    "rear-fans": { name: "rear fans", group: "fans", on: true, brightness: 1, unavailable: null },
    "bottom-fans": { name: "bottom fans", group: "fans", on: true, brightness: 0.5, unavailable: "not bound in L-Connect (78:f3:ae:72:ab:3c)" },
    "gpu-strimer": { name: "GPU strimer", group: "strimer", on: false, brightness: 1, unavailable: null },
  },
  ...over,
});

async function withLights(lights = lightState()) {
  const p = await page();
  p.server.state = { ...p.server.state, lights };
  await p.poll();
  return p;
}

test("every device the server names gets its own light row, with its switch and brightness", async () => {
  const p = await withLights();
  assert.deepEqual(p.elements.lights.children.map((r) => r.dataset.light), ["rear-fans", "bottom-fans", "gpu-strimer"]);
  const [toggle, label, note] = p.lightRow("gpu-strimer").children;
  assert.equal(toggle.checked, false);
  assert.equal(label.children[1].value, 100);
  assert.equal(note.textContent, "");
  const bottom = p.lightRow("bottom-fans");
  assert.equal(bottom.children[1].children[1].value, 50);
  assert.equal(bottom.children[2].textContent, "not driven - not bound in L-Connect (78:f3:ae:72:ab:3c)");
  assert.equal(bottom.classes.has("off"), true);
});

test("a poll with the same devices updates the rows instead of rebuilding them", async () => {
  const p = await withLights();
  const row = p.lightRow("rear-fans");
  p.server.state.lights.devices["rear-fans"].on = false;
  await p.poll();
  assert.equal(p.lightRow("rear-fans"), row);
  assert.equal(row.children[0].checked, false);
});

test("a device switch posts at once, and a brightness drag debounces into one /api/lights", async () => {
  const p = await withLights();
  const [toggle, label] = p.lightRow("rear-fans").children;
  toggle.checked = false;
  toggle.listeners.change();
  assert.equal(p.posts.length, 1);
  assert.deepEqual([p.posts[0].path, p.posts[0].body], ["/api/lights", { device: "rear-fans", on: false }]);
  await p.reply(0, "first");

  const range = label.children[1];
  range.value = "30";
  range.listeners.input();
  range.value = "20";
  range.listeners.input();
  assert.equal(p.posts.length, 1, "a drag does not post per step");
  for (const t of p.timers.values()) t.fn();
  assert.deepEqual(p.posts[1].body, { device: "rear-fans", brightness: 0.2 });
});

test("a group switch posts its group, and a poll shows the server's word for it", async () => {
  const p = await withLights();
  p.groupToggle("strimer").checked = false;
  p.groupToggle("strimer").listeners.change();
  assert.deepEqual(p.posts[0].body, { group: "strimer", on: false });
  p.server.state.lights.groups.strimer.on = false;
  await p.reply(0, "first");
  assert.equal(p.groupToggle("strimer").checked, false);
  p.server.state.lights.groups.strimer.on = true;  // Home Assistant switched it back on
  await p.poll();
  assert.equal(p.groupToggle("strimer").checked, true);
});

test("a refused light change is reported and the server's state stands", async () => {
  const p = await withLights();
  const toggle = p.lightRow("rear-fans").children[0];
  toggle.checked = false;
  toggle.listeners.change();
  await p.reply(0, "first", "unknown device 'rear-fans'");
  assert.equal(p.elements["lights-error"].textContent, "unknown device 'rear-fans'");
  await p.poll();
  assert.equal(toggle.checked, true);
});

test("switching to the square CPU cooler sets square preview shape and disables fan-only controls", async () => {
  const p = await page();
  p.server.library = [{ id: "aaaaaaaaaaaaaaaa", name: "sky", width: 1600, height: 900 }];
  const sc = screensState({ library: true, sending: true });
  for (const s of sc.screens) Object.assign(s, { image: "aaaaaaaaaaaaaaaa", picture: "library" });
  sc.screens.push({
    serial: "H2S-120EE4E566E1", label: "CPU cooler", index: 3, kind: "h2s", shape: "square", size: 480,
    modes: ["off", "photo"], available: false,
    unavailable_reason: "Connect the cooler USB 2.0 cable and pin [h2s] serial in state/screens.toml",
    sending: false, mode: "off", frames: 0, last_ms: 0, age_s: null, error: null,
    image: "aaaaaaaaaaaaaaaa", picture: "library", placement: { ...FIT },
  });
  p.server.state = { ...p.server.state, screens: sc };
  await p.poll();

  // Fan selected initially: round preview, all mode buttons enabled
  assert.equal(p.elements["screens-face"].dataset.shape, "circle");
  assert.equal(p.screen("identify").disabled, false);
  assert.equal(p.screen("stats").disabled, false);
  assert.equal(p.screen("photo").disabled, false);

  // Switch to CPU cooler: square preview, identify/stats/photo disabled (unavailable), off still enabled
  p.elements["screens-pick"].value = "H2S-120EE4E566E1";
  p.elements["screens-pick"].listeners.change();
  await settle();
  assert.equal(p.elements["screens-face"].dataset.shape, "square");
  assert.equal(p.screen("identify").disabled, true);
  assert.equal(p.screen("stats").disabled, true);
  assert.equal(p.screen("photo").disabled, true);
  assert.equal(p.screen("off").disabled, false);
  assert.match(p.elements["screens-list"].children[2].textContent, /CPU cooler · unavailable · Connect the cooler USB 2\.0/);

  // Switch back to fan: round preview restored and buttons re-enabled
  p.elements["screens-pick"].value = "69F1BC42741E1666";
  p.elements["screens-pick"].listeners.change();
  await settle();
  assert.equal(p.elements["screens-face"].dataset.shape, "circle");
  assert.equal(p.screen("identify").disabled, false);
  assert.equal(p.screen("photo").disabled, false);
});

const reacting = (mode, source = {}, extra = {}) => ({
  react: { mode, modes: ["off", "music", "voice"], delay: mode === "off" ? "" : "After 2 seconds.", audio: null, voice: null, ...source },
  ...extra,
});

test("a reactivity click posts at once, and only the server's answer lights the button", async () => {
  const p = await page();
  Object.assign(p.server.state, reacting("off"));
  await p.poll();
  assert.equal(p.elements.react.hidden, false);
  assert.equal(p.react("off").attrs["aria-pressed"], "true");
  assert.equal(p.elements["react-source"].hidden, true);
  p.react("music").click();
  assert.deepEqual(p.posts.map(({ path, body }) => ({ path, body })), [{ path: "/api/react", body: { mode: "music" } }]);
  assert.equal(p.react("music").attrs["aria-pressed"], "false");
  Object.assign(p.server.state, reacting("music", { audio: { state: "hearing", device: "THX Spatial -> WH-1000XM6", error: null } }));
  await p.reply(0, "first");
  assert.equal(p.react("music").attrs["aria-pressed"], "true");
  assert.equal(p.elements["react-text"].textContent, "Hearing THX Spatial -> WH-1000XM6");
});

test("a refused reactivity change says why and leaves the mode as it was", async () => {
  const p = await page();
  Object.assign(p.server.state, reacting("off"));
  await p.poll();
  p.react("voice").click();
  await p.reply(0, null, "no websockets");
  assert.match(p.elements["react-error"].textContent, /voice: no websockets/);
  assert.equal(p.react("off").attrs["aria-pressed"], "true");
});

test("silence, a failing output, and agents that aren't running are each said in words", async () => {
  const p = await page();
  const say = async (state) => {
    Object.assign(p.server.state, state);
    await p.poll();
    return [p.elements["react-dot"].className.trim(), p.elements["react-text"].textContent, p.elements["react-note"].textContent];
  };
  const audio = (state, error = null) => ({ audio: { state, device: "TV", error } });
  assert.deepEqual(await say(reacting("music", audio("silent"))), ["status", "TV is quiet", "Play something and the lights will follow."]);
  assert.match((await say(reacting("music", audio("searching"))))[1], /No sound from TV/);
  const failed = await say(reacting("music", audio("failed", "OSError: gone")));
  assert.equal(failed[0], "status status-error");
  assert.match(failed[2], /OSError: gone/);
  assert.match((await say(reacting("voice", { voice: { state: "offline", persona: null, error: "x" } })))[1], /aren't running/);
  assert.match((await say(reacting("voice", { voice: { state: "speaking", persona: "Liann", error: null } })))[1], /^Liann is speaking/);
});

test("the delay is only promised for the real lights", async () => {
  const p = await page();
  const voice = { voice: { state: "idle", persona: "Liann", error: null } };
  Object.assign(p.server.state, reacting("voice", voice));
  await p.poll();
  assert.equal(p.elements["react-note"].textContent, "");
  Object.assign(p.server.state, { wireless: { sending: true, uploads: 1, unavailable: {} } });
  await p.poll();
  assert.equal(p.elements["react-note"].textContent, "After 2 seconds.");
});

test("another device, which is not told what is heard, still sees the mode and can change it", async () => {
  const p = await page();
  p.server.state.react = { mode: "music", modes: ["off", "music", "voice"], delay: "After 2 seconds." };
  p.server.state.wireless = { sending: true, uploads: 1, unavailable: {} };
  await p.poll();
  assert.equal(p.react("music").attrs["aria-pressed"], "true");
  assert.equal(p.elements["react-source"].hidden, true);
  assert.equal(p.elements["react-note"].textContent, "After 2 seconds.");
  p.react("off").click();
  assert.deepEqual(p.posts[0].body, { mode: "off" });
});
