// Offline check of the Chrome extension (no browser, no network): node test_extension.js
const fs = require("fs"), vm = require("vm"), path = require("path"), assert = require("assert");
const src = (f) => fs.readFileSync(path.join(__dirname, "extension", f), "utf8");

function storage(init) {
  const data = { ...init };
  return { data, local: {
    get: async (k) => Object.fromEntries([].concat(k).filter((x) => x in data).map((x) => [x, structuredClone(data[x])])),
    set: async (o) => { Object.assign(data, structuredClone(o)); },
  }, onChanged: { addListener() {} } };
}
const tweet = (id) => {
  const time = { getAttribute: () => "2026-12-30T17:00:00.000Z", closest: () => ({ getAttribute: () => `/abc/status/${id}` }) };
  return { querySelector: (q) => q === "time" ? time : q === '[data-testid="tweetText"]' ? { innerText: "SPY 735C" } : null };
};

// One X tab with a fake clock. `x.path` is the page; `x.tweets` / `x.rows` what is on it.
function tab(running = true) {
  const x = { y: 0, path: "/notifications", tweets: [], rows: [], now: 1.8e12, loads: [], ss: {} };
  const st = storage({ running, seconds: 30 });
  const boot = () => {
    const ctx = {
      console, structuredClone, setTimeout: () => 0, clearTimeout() {}, setInterval() {},
      Date: class extends Date { constructor(...a) { a.length ? super(...a) : super(x.now); } static now() { return x.now; } },
      window: { innerHeight: 900, scrollTo() { x.y = 0; }, scrollBy(_x, d) { x.y += d; }, dispatchEvent() {} },
      Event: class {},
      sessionStorage: { getItem: (k) => x.ss[k] ?? null, setItem: (k, v) => { x.ss[k] = v; } },
      location: { get pathname() { return x.path; }, reload() { x.loads.push([x.now, x.path]); },
                  assign(p) { x.loads.push([x.now, p]); x.path = p; } },
      document: { querySelector: () => null,
                  querySelectorAll: (q) => q.includes("notification") ? x.rows : q.includes("tweet") ? x.tweets : [] },
      chrome: { storage: st },
    };
    vm.createContext(ctx); vm.runInContext(src("content.js"), ctx); return ctx;
  };
  let ctx = boot();
  x.ctx = () => ctx;
  x.run = async (minutes) => {
    for (let i = 0; i < minutes * 12; i++) {
      x.now += 5000; const n = x.loads.length;
      await ctx.scan();
      if (x.loads.length > n) ctx = boot();   // the page really reloads: only sessionStorage survives
    }
  };
  x.data = st.data;
  return x;
}
const gaps = (x, from) => x.loads.map(([t], i) => Math.round((t - (i ? x.loads[i - 1][0] : from)) / 60000));

const tests = {
  async "blank page reloads after 2, 5, then 10 minutes"() {
    const x = tab(); const t0 = x.now; await x.run(40);
    assert.deepStrictEqual(gaps(x, t0), [2, 5, 10, 10, 10]);
  },
  async "reading a bell post resets the waits"() {
    const x = tab(); await x.run(8); assert.equal(x.loads.length, 2);
    x.path = "/i/timeline"; x.tweets = [tweet("1")]; await x.run(1);
    x.path = "/notifications"; const t = x.now; x.loads = []; await x.run(3);
    assert.deepStrictEqual(gaps(x, t), [2]);
  },
  async "normal cycle never reloads"() {
    const x = tab(); x.tweets = [tweet("1")];
    for (let i = 0; i < 40; i++) { x.path = "/i/timeline"; await x.run(1 / 12); x.path = "/notifications"; await x.run(5 / 12); }
    assert.equal(x.loads.length, 0);
  },
  async "blank bell timeline goes to notifications, not Home"() {
    const x = tab(); x.path = "/i/timeline"; await x.run(3);
    assert.equal(x.loads[0][1], "/notifications");
  },
  async "stopped extension and other X pages never reload"() {
    const a = tab(false); await a.run(30); assert.equal(a.loads.length, 0);
    const b = tab(); b.path = "/someone"; await b.run(30); b.path = "/notifications"; await b.run(1);
    assert.equal(b.loads.length, 0);
  },
  async "other notifications are not saved, bell posts are"() {
    const x = tab(); x.tweets = [tweet("1")]; x.rows = [tweet("2")];
    x.path = "/notifications"; await x.run(1);
    assert.equal(x.data.posts, undefined); assert.equal(x.data.lastRead, undefined);
    x.path = "/i/timeline"; await x.run(1);
    assert.deepStrictEqual(Object.keys(x.data.posts), ["1"]); assert.equal(x.data.pendingSync.length, 1);
  },
  async "Home is read in place, and reloads in place when blank"() {
    const x = tab(); x.path = "/home"; x.tweets = [tweet("1")]; await x.run(30);
    assert.equal(x.loads.length, 0); assert.equal(x.path, "/home"); assert.equal(x.data.posts["1"].source, "home");
    x.tweets = []; await x.run(3); assert.deepStrictEqual(x.loads.map((l) => l[1]), ["/home"]);
  },
  async "bell timeline: hops to notifications to refresh, then stays"() {
    const x = tab(), trail = [], timers = []; x.path = "/i/timeline"; x.tweets = [tweet("1")];
    const c = x.ctx(); c.setTimeout = (f, ms) => timers.push([f, ms]);
    const link = { click: () => { x.path = "/notifications"; trail.push("notifications"); } };
    c.document.querySelector = (q) => q.includes("Notifications_Link") ? link : null;
    const row = { innerText: "New post notifications for OX and 7 others", click: () => { x.path = "/i/timeline"; trail.push("timeline"); } };
    c.refresh(); assert.deepStrictEqual(trail, ["notifications"]); assert.equal(timers[0][1], 3000);
    timers.shift()[0]();                       // row not loaded yet: keeps trying
    assert.equal(x.path, "/notifications"); x.rows = [row];
    timers.shift()[0](); assert.deepStrictEqual(trail, ["notifications", "timeline"]);
    while (timers.length) timers.shift()[0]();
    await x.run(1); assert.equal(x.path, "/i/timeline"); assert.equal(trail.length, 2);
  },
  async "frozen bell timeline still showing old posts gets reloaded"() {
    const x = tab(); x.path = "/i/timeline"; x.tweets = [tweet("1")]; await x.run(1);
    const c = x.ctx(); c.document.querySelector = () => ({ click() {} });   // X ignores the click
    const t = x.data.lastRead; c.refresh(); await x.run(3);
    assert.equal(x.data.lastRead, t); assert.equal(x.loads[0][1], "/notifications");
  },
  async "bell timeline is scrolled: 20 new posts are all read, then it stops early when none are new"() {
    const x = tab(), timers = []; x.path = "/i/timeline"; const c = x.ctx();
    let all = Array.from({ length: 20 }, (_, i) => tweet(String(100 + i)));
    c.document.querySelectorAll = (q) => { const k = Math.min(Math.round(x.y / 720) * 3, 15); return q.includes("tweet") ? all.slice(k, k + 5) : []; };
    c.setTimeout = (f, ms) => { if (ms === 900) timers.push([f, ms]); };   // not the 30s refresh
    const drain = async () => { for (let i = 0; i < 200; i++) { await new Promise(setImmediate); const t = timers.shift(); if (t) t[0](); } };
    await c.readTimeline(); await drain();
    assert.equal(Object.keys(x.data.posts).length, 20); assert.equal(x.data.pendingSync.length, 20);
    assert.equal(x.y, 0); assert.equal(x.data.lastPass.added, 15);   // 5 were read as the page opened
    assert.equal(x.data.lastPass.full, false);
    await c.readTimeline(); await drain();
    assert.equal(x.data.lastPass.screens, 2); assert.equal(x.data.pendingSync.length, 20);
    all = [];                                   // a page that never loads: gives up at the limit
    await c.readTimeline(); await drain(); assert.equal(x.data.lastPass.screens, 10);
  },
  async "scrolling stops when the page starts leaving"() {
    const x = tab(), timers = []; x.path = "/i/timeline"; x.tweets = [tweet("1")]; const c = x.ctx();
    c.setTimeout = (f, ms) => { if (ms === 900) timers.push([f, ms]); };
    await c.readTimeline(); assert.equal(timers.length, 1);
    x.path = "/notifications"; timers.shift()[0](); await new Promise(setImmediate); assert.equal(timers.length, 0);
  },
  async "overlapping reads do not lose queued posts"() {
    const x = tab(); x.path = "/i/timeline"; const c = x.ctx();
    x.tweets = [tweet("1")]; const a = c.scan(); await Promise.resolve();
    x.tweets = [tweet("1"), tweet("2")]; await Promise.all([a, c.scan()]);
    assert.deepStrictEqual(x.data.pendingSync.map((p) => p.id), ["1", "2"]);
  },
  async "waits use the background worker, fire once, and fall back to the page timer"() {
    const x = tab(), c = x.ctx(), timers = [], asked = []; let fired = 0;
    c.setTimeout = (f) => timers.push(f);
    c.chrome.runtime = { sendMessage: (m, cb) => { asked.push(m.ms); x.now += m.ms; cb({ ok: true }); } };
    c.later(() => fired++, 45000);
    assert.deepStrictEqual(asked, [20000, 20000, 5000]); assert.equal(fired, 1);
    timers.pop()(); assert.equal(fired, 1);
    c.chrome.runtime = { lastError: {}, sendMessage: (m, cb) => cb() };   // worker unavailable
    c.later(() => fired++, 1000); assert.equal(fired, 1); timers.pop()(); assert.equal(fired, 2);
  },
  async "heartbeat is sent, and posts queued mid-send are kept"() {
    const st = storage({ seconds: 30, running: true, lastRead: 123, pendingSync: [{ id: "1" }] });
    const sent = []; let during = () => {};
    const on = { addListener() {} };
    const ctx = vm.createContext({ console, fetch: async (_u, o) => { sent.push(JSON.parse(o.body)); during(); return { ok: true, text: async () => '{"accepted":1}' }; },
      chrome: { storage: st, alarms: { create() {}, onAlarm: on }, action: { onClicked: on }, windows: { onRemoved: on },
                runtime: { onMessage: on, onInstalled: on } } });
    vm.runInContext(src("background.js"), ctx);
    during = () => st.data.pendingSync.push({ id: "2" });
    await ctx.flushPending(); assert.deepStrictEqual(st.data.pendingSync, [{ id: "2" }]);
    during = () => {}; await ctx.flushPending(); await ctx.flushPending(); assert.equal(sent.length, 2);
    await ctx.flushPending(true); assert.equal(sent.length, 3);
    assert.deepStrictEqual(sent[2], { posts: [], feed: { lastRead: 123, running: true, seconds: 30 } });
  },
};
(async () => {
  let ok = 0;
  for (const [name, fn] of Object.entries(tests)) {
    try { await fn(); ok++; console.log("OK ", name); } catch (e) { console.log("BAD", name, "\n   ", e.message); }
  }
  const n = Object.keys(tests).length;
  console.log(`${ok}/${n} passed`); process.exitCode = ok === n ? 0 : 1;
})();
