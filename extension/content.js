// Runs on x.com. On /home it stays there and reads the feed. On /notifications it opens the bell
// bundle and stays on the /i/timeline page behind it, hopping back only to refresh; other notifications are never read.
// Results go to chrome.storage.local; background.js POSTs new rows to xtracker-v2.
const MAX_POSTS = 500;
let refreshRun = 0;   // only the newest schedule() may fire

// Chrome runs a hidden or covered tab's timers about once a minute. The background worker is
// not slowed, so ask it to wake us; the page timer stays as the fallback.
function later(fn, ms) {
  let done = false;
  const end = Date.now() + ms;
  const once = () => { if (!done) { done = true; fn(); } };
  setTimeout(once, ms);
  const ask = () => {
    const left = end - Date.now();
    if (done) return;
    if (left <= 0) { once(); return; }
    try {
      chrome.runtime.sendMessage({ type: "sleep", ms: Math.min(left, 20000) }, (r) => {
        if (chrome.runtime.lastError || !r) return;
        ask();
      });
    } catch (e) { /* no worker: the page timer still fires */ }
  };
  ask();
}

const page = () => {
  const p = location.pathname;
  if (p.startsWith("/notifications")) return "notifications";
  if (p === "/home") return "home";
  if (p.startsWith("/i/timeline")) return "timeline";
  return null;
};
const clean = (s) => (s || "").replace(/\s+/g, " ").trim();

function avatarFrom(el) {
  const img =
    el?.querySelector('[data-testid="Tweet-User-Avatar"] img') ||
    el?.querySelector('img[src*="profile_images"]') ||
    el?.querySelector('img[src*="pbs.twimg.com"]');
  const src = img?.getAttribute("src") || "";
  return src && src.startsWith("http") ? src.replace("_normal.", "_bigger.") : "";
}

function parseTweet(a) {
  const timeEl = a.querySelector("time");
  const href = timeEl?.closest("a")?.getAttribute("href") || "";
  const m = href.match(/^\/([^/]+)\/status\/(\d+)/);
  if (!m) return null;
  const count = (id) => (a.querySelector(`[data-testid="${id}"]`)?.innerText || "").trim() || "0";
  return {
    id: m[2], handle: "@" + m[1],
    name: a.querySelector('[data-testid="User-Name"] span')?.innerText || "",
    text: a.querySelector('[data-testid="tweetText"]')?.innerText || "",
    time: timeEl.getAttribute("datetime"),
    replies: count("reply"), reposts: count("retweet"), likes: count("like"),
    avatar: avatarFrom(a),
    url: "https://x.com" + href,
    source: page() || "timeline"
  };
}

// Posts from accounts with the bell on arrive as one summary row ("New post notifications
// for OX and 7 others") with no post text or link. The posts are only on the page that row
// opens, an /i/timeline that X serves only when reached by clicking it (loading the URL
// redirects to /home). refresh() opens it; the summary row itself is not a post.
const BELL_BUNDLE = /^new post notifications? for\b/i;
const bellBundle = () =>
  [...document.querySelectorAll('article[data-testid="notification"]')]
    .find((n) => BELL_BUNDLE.test(clean(n.innerText)));

let lastDebug = "";
async function report(pageName, count) {
  const d = JSON.stringify({ pageName, count, path: location.pathname });
  if (d === lastDebug) return;
  lastDebug = d;
  await chrome.storage.local.set({ debug: { pageName, count, path: location.pathname, at: Date.now() } });
}

// A blank or stuck X page does not recover by itself: clicking X's own links does nothing.
// Reload after 2 minutes without a post on screen, then wait 5 and then 10 minutes
// between tries in case X is limiting requests. Kept in sessionStorage: one per tab,
// and it survives the reload.
const RELOAD_WAITS = [2, 5, 10].map((m) => m * 60 * 1000);
const HEALTH_KEY = "xtrackerHealth";
let reloading = false;
// True from a timeline refresh until notifications is reached. If X is frozen the old posts stay
// on screen, and re-reading those must not count as a healthy page.
let leaving = false;

function health() {
  try {
    const h = JSON.parse(sessionStorage.getItem(HEALTH_KEY));
    if (h && h.since) return h;
  } catch (e) { /* start over */ }
  return setHealth(0);
}
function setHealth(reloads) {
  const h = { since: Date.now(), reloads };
  sessionStorage.setItem(HEALTH_KEY, JSON.stringify(h));
  return h;
}

async function recoverIfStuck() {
  const { running = false, seconds = 30 } = await chrome.storage.local.get(["running", "seconds"]);
  if (!running) { setHealth(0); return; }
  const h = health();
  // A slow refresh setting must not look like a stuck page.
  const wait = Math.max(RELOAD_WAITS[Math.min(h.reloads, RELOAD_WAITS.length - 1)], seconds * 2000 + 30000);
  if (reloading || !page() || Date.now() - h.since < wait) return;
  reloading = true;
  setHealth(h.reloads + 1);
  // Reloading /i/timeline would land on Home, so load notifications instead.
  if (page() === "timeline") location.assign("/notifications");
  else location.reload();
}

// One read at a time: two overlapping reads would overwrite each other's queued posts.
let reading = Promise.resolve();
function scan() {
  reading = reading.then(readPage, readPage);
  return reading;
}

// Saves the posts on screen. Returns how many there were and how many were new.
async function readPage() {
  const p = page();
  if (!p) {
    setHealth(health().reloads);   // browsing elsewhere in this tab is not a stuck page
    report("other", 0);
    return { count: 0, added: 0 };
  }
  if (p === "notifications") {
    report(p, document.querySelectorAll('article[data-testid="notification"]').length);
    await recoverIfStuck();
    return { count: 0, added: 0 };
  }
  const found = [...document.querySelectorAll('article[data-testid="tweet"]')].map(parseTweet).filter(Boolean);
  report(p, found.length);
  if (!found.length || leaving) {
    await recoverIfStuck();
    return { count: 0, added: 0 };
  }
  setHealth(0);
  await chrome.storage.local.set({ lastRead: Date.now() });

  const { posts = {}, pendingSync = [] } = await chrome.storage.local.get(["posts", "pendingSync"]);
  const now = Date.now();
  let added = 0;
  const fresh = [];
  for (const f of found) {
    const old = posts[f.id];
    if (!old) {
      added++;
      fresh.push(f);
    }
    f.seen = old ? old.seen : now;
    if (!f.time) f.time = old ? old.time : new Date(now).toISOString();
    posts[f.id] = f;
  }
  // Keep the latest seen, not the latest posted: a repost of an old post would be dropped
  // here and then count as new again on every read.
  const trimmed = Object.values(posts)
    .sort((a, b) => (b.seen - a.seen) || (new Date(b.time) - new Date(a.time)))
    .slice(0, MAX_POSTS);
  const update = { posts: Object.fromEntries(trimmed.map((x) => [x.id, x])) };
  if (added) {
    update.lastScan = now;
    // Queue only brand-new ids for ingest (cap pending)
    const pending = [...pendingSync, ...fresh].slice(-200);
    update.pendingSync = pending;
  }
  await chrome.storage.local.set(update);
  return { count: found.length, added };
}

// X only keeps the few posts near the screen in the page, so scroll down the bell timeline
// until two screens in a row have nothing new (or MAX_SCREENS), then go back to the top.
const MAX_SCREENS = 10;
const SCREEN_WAIT = 900;
async function readTimeline(pass = { screens: 0, idle: 0, added: 0, started: Date.now() }) {
  if (page() !== "timeline" || leaving) return;
  const { count, added } = await scan();
  if (page() !== "timeline" || leaving) return;
  pass.screens++;
  pass.added += added;
  if (added) pass.idle = 0;
  else if (count) pass.idle++;          // an empty screen is still loading, not "nothing new"
  if (pass.idle >= 2 || pass.screens >= MAX_SCREENS) {
    window.scrollTo({ top: 0 });
    await chrome.storage.local.set({ lastPass: {
      at: Date.now(), ms: Date.now() - pass.started, screens: pass.screens, added: pass.added,
      full: pass.idle < 2, hidden: document.hidden === true } });
    return;
  }
  window.scrollBy(0, Math.round(window.innerHeight * 0.8));
  window.dispatchEvent(new Event("scroll"));   // a hidden tab does not fire its own
  later(() => readTimeline(pass), SCREEN_WAIT);
}

function refresh() {
  const p = page();
  if (!p) return;
  window.scrollTo({ top: 0 });
  if (p === "home") {
    const pill = [...document.querySelectorAll('button, [role="button"]')]
      .find((b) => /^show \d+\+? posts?$/i.test(b.innerText.trim()));
    if (pill) pill.click();
    else document.querySelector('[data-testid="AppTabBar_Home_Link"]')?.click();
    later(scan, 4000);
  } else if (p === "timeline") {
    // The open page never gets new posts and a reload lands on Home, so refreshing means
    // going to notifications and opening the bell bundle again. The tab then stays here.
    leaving = true;
    const link = document.querySelector('[data-testid="AppTabBar_Notifications_Link"]');
    if (link) link.click();
    else { location.assign("/notifications"); return; }
    later(openBell, BELL_WAIT);
  } else {
    openBell();
  }
}

// Open the bell bundle from notifications and stay on its page. The row can take a few
// seconds to load; if it never shows, the next refresh tries again.
const BELL_WAIT = 3000;
function openBell(tries = 8) {
  if (page() !== "notifications") return;
  leaving = false;
  const bundle = bellBundle();
  if (bundle) {
    bundle.click();
    later(readTimeline, 2000);
  } else if (tries > 1) {
    later(() => openBell(tries - 1), 1000);
  } else {
    document.querySelector('[data-testid="AppTabBar_Notifications_Link"]')?.click();
  }
}

const minGap = () => (page() === "timeline" ? 30 : 15);

async function schedule(fromStart) {
  const run = ++refreshRun;
  const { running = false, seconds = 30, nextRefresh = 0 } =
    await chrome.storage.local.get(["running", "seconds", "nextRefresh"]);
  if (!running || run !== refreshRun) return;
  const gap = Math.max(minGap(), seconds) * 1000;
  const wait = fromStart ? 0 : nextRefresh > Date.now() ? nextRefresh - Date.now() : gap;
  later(() => { if (run === refreshRun) tick(); }, wait);
}

async function tick() {
  const { seconds = 30 } = await chrome.storage.local.get("seconds");
  await chrome.storage.local.set({ nextRefresh: Date.now() + Math.max(minGap(), seconds) * 1000 });
  refresh();
  schedule(false);
}

chrome.storage.onChanged.addListener((c) => {
  if (c.running) schedule(!!c.running.newValue);
  else if (c.seconds) chrome.storage.local.set({ nextRefresh: 0 }).then(() => schedule(false));
});

schedule(false);
scan();
setInterval(scan, 5000);
