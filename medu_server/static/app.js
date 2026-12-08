"use strict";
const $ = id => document.getElementById(id);
let token = "", user = null, items = [], radio = null, polling = null, devicePolling = null;
let noticeTimer;
// The dashboard's socket (see "The dashboard's socket" below).
let dash = null, dashSent = "", dashSeen = {}, dashFallback = null, dashPolling = false;
// Current Jellyfin scheme; newer servers reject the legacy X-Emby-Token header.
const CLIENT = 'MediaBrowser Client="MEDU Server", Device="Browser", DeviceId="medu-server-dashboard", Version="0.2.0"';
function authorization() { return token ? `${CLIENT}, Token="${token}"` : CLIENT; }
// The token survives a page refresh but not closing the tab. Never store the password.
const SESSION_KEY = "medu-session";
let knownAdmin = false; // from the saved session, until /me answers
function remember(name) {
  try { sessionStorage.setItem(SESSION_KEY, JSON.stringify({ token, name, admin: Boolean(user?.administrator) })); } catch {}
}
const isAdmin = () => (user ? Boolean(user.administrator) : knownAdmin);
function recall() {
  try { return JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null"); } catch { return null; }
}
function forgetSession() { try { sessionStorage.removeItem(SESSION_KEY); } catch {} }
function notice(message, error = false) {
  if (error) failLoading();
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
  $("notice").hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 6500);
}
let inflight = 0;
function busyBar(delta) { inflight = Math.max(0, inflight + delta); document.body.classList.toggle("loading", inflight > 0); }
async function api(path, options = {}) {
  busyBar(+1);
  try { return await request(path, options); } finally { busyBar(-1); }
}
async function request(path, options) {
  const response = await fetch(path, {
    ...options, headers: { "Content-Type": "application/json", Authorization: authorization(), ...options.headers }
  });
  const text = await response.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; } catch { throw new Error("The server returned an unexpected response."); }
  if (!response.ok) {
    if (response.status === 401 && token) signout();
    throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${response.status}).`);
  }
  return data;
}
function library() { return $("library").value; }
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`); svg.append(use); return svg;
}
// A cover from Jellyfin: the item's own Primary image, else its album's.
function coverUrl(id, size = 96) { return id ? `/Items/${encodeURIComponent(id)}/Images/Primary?fillHeight=${size}&fillWidth=${size}&quality=88` : ""; }
function cover(id, size) {
  if (!id) { const ph = document.createElement("span"); ph.className = "cover none"; ph.append(icon("music")); return ph; }
  const img = document.createElement("img"); img.className = "cover"; img.loading = "lazy"; img.alt = "";
  img.src = coverUrl(id, size);
  img.addEventListener("error", () => img.replaceWith(cover(null)));
  return img;
}
function trackImage(item) { return item.ImageTags?.Primary ? item.Id : (item.AlbumId || null); }
function loading(title) {
  $("result-title").textContent = title;
  $("result-source").replaceChildren(el("span", "spinner"), " Finding songs…");
  emptyText(""); $("save-playlist").hidden = true; $("next-radio").hidden = true; $("vibe-radio").hidden = true;
  $("results").replaceChildren(...Array.from({ length: 8 }, () => {
    const li = el("li", "song skeleton"); li.append(el("span", "cover"), el("div", "song-info sk-lines")); return li;
  }));
  $("results").setAttribute("aria-busy", "true");
}
function failLoading() {
  if (!$("results").querySelector(".skeleton")) return;
  $("results").replaceChildren(); $("results").removeAttribute("aria-busy");
  $("result-source").textContent = "";
  emptyText("That didn't work. Try again in a moment.");
}
function emptyText(text) { $("empty").querySelector("p").textContent = text; $("empty").hidden = !text; }
// Writes that leave the page alone when nothing changed: a live page is redrawn only where
// something is new, so nothing flickers, and focus, scroll and selection stay put.
const nodeOf = n => typeof n === "string" ? $(n) : n;
function setText(n, text) { n = nodeOf(n); text = String(text ?? ""); if (n && n.textContent !== text) n.textContent = text; }
function setHidden(n, hidden) { n = nodeOf(n); hidden = Boolean(hidden); if (n && n.hidden !== hidden) n.hidden = hidden; }
function setClass(n, cls) { n = nodeOf(n); if (n && n.className !== cls) n.className = cls; }
function setWidth(n, width) { n = nodeOf(n); if (n && n.style.width !== width) n.style.width = width; }
function setDisabled(n, off) { n = nodeOf(n); off = Boolean(off); if (n && n.disabled !== off) n.disabled = off; }
// Rebuilds a node's children only when what they show (`what`) changed.
function fill(n, what, build) {
  n = nodeOf(n); const sig = JSON.stringify(what);
  if (n._sig === sig) return false;
  n._sig = sig; n.replaceChildren(...build()); return true;
}
// Puts `nodes` in `parent` in this order, moving only what is out of place.
function place(parent, nodes) {
  nodes.forEach((child, i) => { if (parent.children[i] !== child) parent.insertBefore(child, parent.children[i] || null); });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
}

// ------------------------------------------------------------ Views (sidebar)
const VIEWS = ["status", "discover", "fm", "voices", "ads", "music", "settings", "devices", "data"];
// Pages only administrators see; everyone else is sent to Discover.
const ADMIN_VIEWS = ["status", "fm", "voices", "ads", "music", "settings", "devices"];
// Each page has a real URL (/backend/status, /backend/discover…). Old #hash links still work.
const LEGACY = { server: "status", discover: "discover", devices: "devices", data: "data" };
function requested() {
  const hash = location.hash.slice(1);
  if (LEGACY[hash]) { history.replaceState(null, "", `/backend/${LEGACY[hash]}`); }
  const page = location.pathname.replace(/^\/backend\/?/, "").replace(/\/$/, "");
  if (stationInPath()) return "fm";
  return VIEWS.includes(page) ? page : "";
}
// A station's own page: /backend/fm/<id>[/<tab>].
const ST_TABS = ["live", "show", "ads", "music", "songs"];
function stationInPath() {
  const m = location.pathname.match(/^\/backend\/fm\/([0-9a-f]{32})(?:\/([a-z]+))?\/?$/);
  return m ? { id: m[1], tab: ST_TABS.includes(m[2]) ? m[2] : "live" } : null;
}
function showView() {
  let view = requested();
  // Until /me answers, trust the saved role, or the address itself, so a reload never flashes
  // another page first. A non-admin still ends up on Discover once /me answers.
  const admin = user ? Boolean(user.administrator) : (knownAdmin || ADMIN_VIEWS.includes(view));
  if (!view) view = admin ? "status" : "discover";
  if (ADMIN_VIEWS.includes(view) && !admin) view = "discover";
  for (const link of document.querySelectorAll(".nav a[data-view]")) link.hidden = ADMIN_VIEWS.includes(link.dataset.view) && !admin;
  for (const section of document.querySelectorAll(".view")) section.hidden = section.dataset.view !== view;
  for (const link of document.querySelectorAll(".nav a")) {
    if (link.dataset.view === view) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  if (!(view === "fm" && stationInPath()) && location.pathname !== `/backend/${view}`) history.replaceState(null, "", `/backend/${view}`);
  if (view === "fm" && user?.administrator) stationRoute();
  if (["voices", "settings", "ads", "music"].includes(view) && user?.administrator) loadAI().catch(error => notice(error.message, true));
  if (view === "ads" && user?.administrator) openStationAds($("ads-home"), AD_LIBRARY).catch(error => notice(error.message, true));
  if (view === "music" && user?.administrator) openStationBeds($("music-home"), BED_LIBRARY).catch(error => notice(error.message, true));
  dashSubscribe();
}
document.addEventListener("click", event => {
  const link = event.target.closest('a[href^="/backend/"]');
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
  const page = link.getAttribute("href").replace(/^\/backend\/?/, "");
  if (page && !VIEWS.includes(page) && !/^fm\/[0-9a-f]{32}(\/[a-z]+)?$/.test(page)) return; // e.g. /backend/docs: a real page
  event.preventDefault();
  if (location.pathname !== link.getAttribute("href")) history.pushState(null, "", link.getAttribute("href"));
  showView(); scrollTo(0, 0);
});
addEventListener("popstate", showView);
function greeting(name) {
  const h = new Date().getHours();
  return `${h < 5 ? "Good night" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening"}${name ? ", " + name : ""}`;
}
function scope() { return library() ? { library_id: library() } : {}; }
async function action(button, work) {
  button.disabled = true; button.classList.add("busy"); button.setAttribute("aria-busy", "true");
  try { await work(); } catch (error) { notice(error.message, true); }
  finally { button.disabled = false; button.classList.remove("busy"); button.removeAttribute("aria-busy"); }
}
function signout() {
  closePlayer();
  token = ""; user = null; radio = null; items = []; forgetSession();
  clearTimeout(polling); polling = null; clearTimeout(devicePolling); devicePolling = null; dashClose();
  $("workspace").hidden = true; $("login-panel").hidden = false;
  $("identity").textContent = "";
  $("results").replaceChildren(); $("password").value = "";
}
$("login-form").addEventListener("submit", event => {
  event.preventDefault();
  action($("signin"), async () => {
    const login = await api("/Users/AuthenticateByName", { method: "POST", body: JSON.stringify({ Username: $("username").value, Pw: $("password").value }) });
    token = login.AccessToken;
    if (!token) throw new Error("Jellyfin did not issue a login token.");
    $("password").value = "";
    // A fresh sign-in always opens Server status (non-admins fall back to Discover in showView).
    // Without this, the page picked before /me answers (Discover) stuck in the address bar.
    history.replaceState(null, "", "/backend/status");
    await enter($("username").value);
  });
});
function showWorkspace(name) {
  $("identity").textContent = name || "You";
  $("avatar").textContent = (name || "?").trim().charAt(0).toUpperCase();
  $("greeting").textContent = greeting(name);
  $("workspace").hidden = false; $("login-panel").hidden = true;
  showView();
}
async function enter(name) {
  // Show the workspace before the session check so a refresh doesn't blank the page.
  showWorkspace(name);
  try { user = await api("/backend/v1/me"); } catch (error) { signout(); throw error; }
  remember(name);
  $("role").textContent = user.administrator ? "Administrator" : "Listener";
  showView();
  try {
    const views = await api(`/Users/${encodeURIComponent(user.user_id)}/Views`);
    $("library").replaceChildren(new Option("All my music", ""));
    for (const view of views.Items || []) {
      if (view.CollectionType === "music") $("library").append(new Option(view.Name, view.Id));
    }
  } catch { notice("Signed in. Library selection is unavailable; using your music access."); }
  // Everything the dashboard shows that changes comes over its socket; until it is open (or
  // if it can't be), over HTTP.
  dashConnect();
  loadOptions().then(loadTaste);
  if (user.administrator) loadStations();
}
// The login panel starts hidden so a restored session doesn't flash it on refresh.
const saved = recall();
if (saved?.token) {
  token = saved.token; knownAdmin = Boolean(saved.admin);
  enter(saved.name || "").catch(() => notice("Your session expired. Please sign in again.", true));
} else {
  $("login-panel").hidden = false;
}
$("logout").addEventListener("click", async () => {
  try { await api("/Sessions/Logout", { method: "POST" }); } finally { signout(); }
});
const ACTIVE_TASK = new Set(["NEW", "PENDING", "QUEUED", "STARTED", "PROGRESS", "RUNNING"]);
// percent: number for a determinate bar, null for an indeterminate one, undefined to hide.
function meter(id, percent) {
  const bar = $(id);
  setHidden(bar, percent === undefined);
  if (bar.classList.contains("indeterminate") !== (percent === null)) bar.classList.toggle("indeterminate", percent === null);
  setWidth(bar.firstElementChild, percent == null ? "" : `${Math.max(0, Math.min(100, percent))}%`);
}
function duration(seconds) {
  if (!Number.isFinite(seconds)) return "";
  const d = Math.floor(seconds / 86400), h = Math.floor(seconds % 86400 / 3600);
  const m = Math.floor(seconds % 3600 / 60);
  if (d) return `${d}d ${h}h`;
  return h ? `${h}h ${m}m` : `${m}m ${Math.floor(seconds % 60)}s`;
}
// ETAs are computed by the backend (eta_seconds); null means "still estimating".
function eta(seconds) {
  return Number.isFinite(seconds) ? `~${duration(seconds)} left` : "estimating…";
}
function since(iso) {
  const t = Date.parse(iso); if (!Number.isFinite(t)) return "";
  return ago(t / 1000);
}
function span(startIso, endIso) {
  const a = Date.parse(startIso), b = endIso ? Date.parse(endIso) : Date.now();
  return Number.isFinite(a) && Number.isFinite(b) ? duration((b - a) / 1000) : "";
}
function facts(id, rows) {
  const shown = rows.filter(([, v]) => v !== "" && v != null).map(([k, v]) => [k, String(v)]);
  fill(id, shown, () => shown.flatMap(([k, v]) => [el("dt", "", k), el("dd", "", v)]));
}
function stateBadge(id, text, tone) { setText(id, text); setClass(id, `pill-state ${tone || ""}`); }
const n = v => Number.isFinite(v) ? v.toLocaleString() : "—";
const pct = (a, b) => b ? Math.round(a / b * 1000) / 10 : 0;
const MODELS = {
  clap: ["CLAP", "Text-to-music: powers vibe search and steering"],
  musicnn: ["MusiCNN", "Genre and mood tags: powers taste and similar songs"],
  lyrics: ["Lyrics", "Words in the songs"],
  "neural-fingerprint": ["Neural fingerprint", "Finds duplicate recordings"],
};
let capabilities = null, health = null, ready = null, lastDevices = [], updatedAt = 0;
async function loadServerFacts() {
  [capabilities, health, ready] = await Promise.all([
    api("/backend/v1/capabilities").catch(() => null),
    api("/backend/v1/health").catch(() => null),
    api("/backend/v1/ready").catch(() => null),
  ]);
}
// Read over HTTP: while the dashboard's socket is down, and by the Refresh button.
async function refresh() {
  if (!capabilities) await loadServerFacts();
  else [health, ready] = await Promise.all([api("/backend/v1/health").catch(() => null), api("/backend/v1/ready").catch(() => null)]);
  const status = await api("/backend/v1/admin/status");
  updatedAt = Date.now();
  return renderStatus(status);
}
// From the socket: it says itself whether Jellyfin answers, and the server's version.
function statusPushed(status) {
  health = { status: "ok", version: status.version }; ready = status.jellyfin_ready ? { status: "ready" } : null;
  updatedAt = Date.now(); renderStatus(status); setHidden("server-view-loading", true);
  if (!capabilities) api("/backend/v1/capabilities").then(c => { capabilities = c; renderStatus(status); }, () => {});
}
// Draws the status page from what the server said. Run again with the same status it changes
// nothing, except times written relative to now ("2 minutes ago").
function renderStatus(status) {
  const tracks = status.catalogue.tracks;
  const sync = status.catalogue.last_run;
  const syncing = sync?.state === "running";

  // Catalogue
  setText("catalogue-count", n(tracks));
  // Jellyfin's own count from the server's check every 5 minutes: new downloads show here
  // before the sync that adds them has run.
  const upstream = status.catalogue.upstream?.tracks, waiting = !syncing && Number.isFinite(upstream) ? upstream - tracks : 0;
  const waitingText = waiting > 0 ? `Jellyfin has ${n(waiting)} new songs · syncing within 5 minutes`
    : waiting < 0 ? `${n(-waiting)} songs were removed in Jellyfin · syncing within 5 minutes` : "";
  setText("catalogue-state", waitingText || (sync ? (syncing ? `Syncing · ${n(sync.count)} songs read${tracks ? " · " + eta(sync.eta_seconds) : ""}` : `Last sync ${sync.state} ${since(sync.finished)}`) : "No sync yet"));
  const syncTotal = sync?.total || tracks;
  meter("catalogue-meter", syncing ? (syncTotal ? (sync.count / syncTotal) * 100 : null) : undefined);
  facts("catalogue-facts", sync ? [["Started", new Date(sync.started).toLocaleString()], ["Took", span(sync.started, sync.finished)], ["Songs read", n(sync.count)], ["Error", sync.error || ""]] : []);

  // Local acoustic
  const run = status.acoustic.last_run;
  const analysing = run?.state === "running";
  const done = run ? run.processed + run.skipped + run.failed : 0;
  setText("acoustic-count", n(status.acoustic.analyzed));
  setText("acoustic-state", run
    ? (analysing ? `Analysing · ${n(done)} / ${n(tracks)} checked · ${eta(run.eta_seconds)}` : `Last run ${run.state} ${since(run.finished)}`)
    : status.acoustic.available ? "Ready · acoustic baseline, not neural" : "Configure mounts and FFmpeg");
  const total = run?.total || tracks;
  meter("acoustic-meter", analysing ? (total ? (done / total) * 100 : null) : undefined);
  facts("acoustic-facts", [
    ["Available", status.acoustic.available ? "Yes" : "No (mounts or FFmpeg missing)"],
    ["Method", status.acoustic.version || ""],
    ["Folder mappings", status.path_mapping_count ?? ""],
    ...(run ? [["New", n(run.processed)], ["Unchanged", n(run.skipped)], ["Failed", n(run.failed)], ["Took", span(run.started, run.finished)], ["Error", run.error || ""]] : []),
  ]);

  // AudioMuse
  const muse = status.audiomuse, task = muse.task, models = muse.models?.models || {};
  const clap = models.clap?.local;
  stateBadge("provider-state", muse.reachable ? "Connected" : muse.configured ? "Unreachable" : "Not configured", muse.reachable ? "ok" : muse.configured ? "bad" : "");
  // Coverage = library tracks AudioMuse knows. Its unique-song total is lower whenever the same
  // song sits in several playlist folders (analysed once), so it must not be read as progress.
  // Exact coverage: MĒDU asks AudioMuse about every track (its own totals don't match the
  // library). Until every track has been checked once, say so instead of showing a number.
  const cov = muse.coverage || null, songsIn = task?.songs_analyzed;
  const covered = cov?.complete ? cov.known : null;
  const notYet = cov?.complete ? cov.missing_count : 0;
  setText("provider-detail", muse.reachable
    ? [covered != null ? `AudioMuse has analysed ${n(covered)} of your ${n(tracks)} tracks.`
        : cov ? `Checking which tracks AudioMuse has analysed: ${n(cov.checked)} of ${n(cov.tracks)} checked so far.` : "Connected.",
       notYet ? `${n(notYet)} haven't been analysed yet, so vibe search, taste and smart mixes don't know them.` : "",
       clap && clap.count === 0 && clap.total > 0 ? `The vibe search index isn't built yet (${n(clap.total)} songs waiting).` : ""].filter(Boolean).join(" ")
    : muse.error || "Add AUDIOMUSE_URL to enable neural features.");
  const museBusy = Boolean(task && ACTIVE_TASK.has(task.status.toUpperCase()));
  const musePercent = covered != null && tracks
    ? Math.min(100, covered / tracks * 100)
    : Number.isFinite(task?.progress) ? task.progress : null;
  setHidden("ai-task", !task);
  if (task) {
    setText("ai-task-title", museBusy ? "Analysis running" : "Last analysis run");
    stateBadge("ai-task-status", task.status.charAt(0) + task.status.slice(1).toLowerCase(), museBusy ? "busy" : task.status.toUpperCase() === "SUCCESS" ? "ok" : "bad");
    meter("provider-meter", museBusy ? musePercent : undefined);
    // AudioMuse reports progress in albums ("Albums 95/95"); say it in songs instead.
    const albumsOnly = /^Albums \d+\/\d+$/.test(task.message || "");
    const runSongs = Number.isFinite(task.tracks_analyzed) ? task.tracks_analyzed : null;
    const message = !albumsOnly ? task.message
      : museBusy ? (runSongs != null ? `${n(runSongs)} new songs analysed so far` : "Analysing")
      : runSongs != null ? (runSongs ? `Analysed ${n(runSongs)} new songs` : notYet ? `Finished without analysing anything, but ${n(notYet)} songs are still missing (MĒDU retries once by itself)` : "Nothing new to analyse — every song was already done") : "";
    setText("provider-task", [message,
      !museBusy && notYet && runSongs !== 0 ? `${n(notYet)} songs in your library still aren't analysed.` : "",
      ...(task.failed_reasons || [])].filter(Boolean).join(" · "));
    facts("ai-task-facts", [
      ["Type", (task.task_type || "").replaceAll("_", " ")],
      ["Tracks analysed", covered != null ? `${n(covered)} of ${n(tracks)}` : cov ? "checking…" : ""],
      ["Unique songs", Number.isFinite(task.songs_analyzed) ? n(task.songs_analyzed) : ""],
      ["Tracks this run", Number.isFinite(task.tracks_analyzed) ? n(task.tracks_analyzed) : ""],
      ["Running time", Number.isFinite(task.running_seconds) ? duration(task.running_seconds) : ""],
      ["Time left", museBusy ? eta(task.eta_seconds) : ""],
    ]);
  }
  fill("ai-models", models, () => Object.entries(models).map(([key, m]) => {
    const [name, what] = MODELS[key] || [key, ""];
    const local = m.local || {}, p = Number.isFinite(local.percentage) ? local.percentage : null;
    const row = el("div", "model" + (m.enabled ? "" : " off"));
    const head = el("div", "model-head");
    head.append(el("b", "", name), el("span", `pill-state ${m.enabled ? (p >= 99.9 ? "ok" : "busy") : ""}`, m.enabled ? (p == null ? "On" : `${p}%`) : "Off"));
    const bar = el("div", "meter on"); const fill = el("span"); fill.style.width = `${p ?? 0}%`; bar.append(fill);
    row.append(head, el("p", "dim small", what),
      el("p", "faint small model-count", m.enabled && Number.isFinite(local.count) ? `${n(local.count)} of ${n(local.total)} unique songs` : m.enabled ? "" : "Turned off in AudioMuse"), bar);
    return row;
  }));
  setText("ai-server", muse.models?.server_id ? `AudioMuse server ${muse.models.server_id}` : "");

  // Headline numbers
  const coverage = status.audiomuse.coverage;
  const analysed = coverage?.complete ? coverage.known : null;
  setText("st-tracks", n(tracks));
  setText("st-tracks-sub", waiting > 0 ? `+${n(waiting)} new in Jellyfin, syncing soon` : sync?.finished ? `synced ${since(sync.finished)}` : "");
  const exactPct = v => { const p = tracks ? (v / tracks) * 100 : 0; return p >= 99.95 && v < tracks ? "99.9" : p.toFixed(p < 100 && p >= 99 ? 1 : 0); };
  setText("st-ai", Number.isFinite(analysed) ? `${exactPct(analysed)}%` : coverage ? "Checking…" : "—");
  setText("st-ai-sub", Number.isFinite(analysed)
    ? `${n(analysed)} of ${n(tracks)} tracks` + (tracks - analysed > 0 ? ` · ${n(tracks - analysed)} not analysed` : " · nothing waiting")
    : coverage ? `${n(coverage.checked)} of ${n(coverage.tracks)} tracks checked` : muse.reachable ? "" : "AudioMuse not connected");
  setWidth("st-ai-bar", `${Number.isFinite(analysed) && tracks ? (analysed / tracks) * 100 : 0}%`);
  renderMuseMissing(coverage);
  setText("st-clap", clap ? n(clap.count) : "—");
  // CLAP counts unique songs (a song kept in several playlist folders counts once).
  setText("st-clap-sub", !clap ? "needs AudioMuse CLAP"
    : Number.isFinite(analysed) ? `unique songs · ${n(analysed)} of ${n(tracks)} tracks searchable` : "unique songs searchable by description");
  renderDeviceStat();

  // Health
  const checks = [
    ["MĒDU Server", health?.status === "ok", health?.version ? `v${health.version}` : "not answering"],
    ["Jellyfin", ready?.status === "ready", ready?.status === "ready" ? "reachable" : "not reachable"],
    ["AudioMuse AI", muse.reachable, muse.reachable ? "connected" : muse.configured ? "unreachable" : "not configured"],
    ["Catalogue", sync?.state === "completed" || syncing, syncing ? "syncing" : sync ? sync.state : "never synced"],
    ["Indexing account", status.indexing_configured, status.indexing_configured ? "set" : "missing"],
  ];
  fill("checks", checks, () => checks.map(([name, good, text]) => {
    const c = el("div", "check " + (good ? "ok" : "bad")); c.append(el("i"), el("b", "", name), el("span", "", text)); return c;
  }));
  const bad = checks.filter(c => !c[1]).map(c => c[0]);
  const busy = syncing || analysing || museBusy;
  setClass("health", "health " + (bad.length ? "bad" : busy ? "busy" : notYet ? "warn" : "ok"));
  setText("health-title", bad.length ? `Needs attention: ${bad.join(", ")}` : busy ? "Working"
    : notYet ? `Running · ${n(notYet)} songs not analysed by AudioMuse yet` : "Everything is running");
  setText("health-detail", busy
    ? [syncing && "syncing the catalogue", analysing && "analysing local files", museBusy && "AudioMuse is analysing"].filter(Boolean).join(" · ")
    : bad.length ? "" : `${n(tracks)} songs · vibe search ready for ${clap ? n(clap.count) : 0}`);

  // Features
  const cap = capabilities || {};
  const FEATURES = [["jellyfin_gateway", "Jellyfin gateway"], ["per_user_login", "Sign in per user"], ["vibe_search", "Vibe search"], ["vibe_steering", "Vibe steering"],
    ["taste_profile", "Taste pills"], ["personal_recommendations", "Personal suggestions"], ["smart_mix", "Smart Instant Mix"], ["radio", "Radio"], ["radio_sync", "Radio sync"],
    ["devices", "MĒDU Party"], ["exclusive_playback", "One device at a time"], ["live_audio", "MĒDU Echo"], ["local_acoustic", "Local acoustic"], ["catalogue_sync", "Catalogue sync"]];
  fill("features", cap, () => FEATURES.map(([key, label]) => {
    const v = cap[key], on = Boolean(v);
    const f = el("div", "feat" + (on ? " on" : ""));
    f.append(el("i"), el("span", "", label));
    if (key === "live_audio" && v && typeof v === "object") f.title = `UDP ${v.udp ? "on" : "off"} · relay ${v.relay ? "on" : "off"} · ${(v.codecs || []).join(", ")}`;
    return f;
  }));

  lastStatus = status; renderSchedule(status.schedule || {}); renderHistory();
  setText("diagnostics", JSON.stringify({ status, capabilities, health, ready }, null, 2));
  setDisabled("sync", !status.indexing_configured || syncing);
  setDisabled("analyze-local", !status.acoustic.available || analysing);
  setDisabled("analyze-ai", !muse.reachable || museBusy);
  setHidden("server-badge", !busy);
  tickUpdated();
  return busy;
}
let lastStatus = null, histTab = "audiomuse";
function inHours(seconds) {
  if (!Number.isFinite(seconds)) return "";
  return seconds < 90 ? "in a moment" : `in ${duration(seconds).replace(/ \d+s$/, "")}`;
}
function renderSchedule(sch) {
  setText("sch-sync", sch.sync_interval_hours ? `Every ${sch.sync_interval_hours} hours, and within 5 minutes whenever songs are added or removed in Jellyfin` : "Within 5 minutes whenever songs are added or removed in Jellyfin (no timed full sync: set SYNC_INTERVAL_HOURS)");
  // next_sync_at is a time, so the countdown runs here between pushes.
  const next = Number.isFinite(sch.next_sync_at) ? Math.max(0, (sch.next_sync_at - Date.now()) / 1000) : sch.next_sync_seconds;
  stateBadge("sch-sync-next", sch.sync_interval_hours ? `Next ${inHours(next)}` : "Manual", sch.sync_interval_hours ? "ok" : "");
  stateBadge("sch-acoustic", sch.acoustic_after_sync ? "On" : "Off", sch.acoustic_after_sync ? "ok" : "");
  if (!$("sch-ai").disabled) $("sch-ai").checked = Boolean(sch.audiomuse_after_sync);  // not while it is being saved
  const last = sch.audiomuse_auto_last;
  setText("sch-ai-last", last ? last.reason === "retry" ? `Last started automatically ${since(last.at)}, to retry ${n(last.added)} songs AudioMuse had skipped` : `Last started automatically ${since(last.at)}, for ${n(last.added)} new songs` : "");
}
$("sch-ai").addEventListener("change", async event => {
  const box = event.currentTarget, on = box.checked;
  box.disabled = true;
  try {
    renderSchedule(await api("/backend/v1/admin/settings", { method: "PUT", body: JSON.stringify({ audiomuse_after_sync: on }) }));
    notice(on ? "AudioMuse will analyse new songs whenever a sync finds the library changed." : "Automatic AudioMuse analysis is off.");
  } catch (error) { box.checked = !on; notice(error.message, true); }
  finally { box.disabled = false; }
});
for (const tab of document.querySelectorAll("#hist-tabs .tab")) tab.addEventListener("click", () => {
  histTab = tab.dataset.hist;
  for (const t of document.querySelectorAll("#hist-tabs .tab")) t.setAttribute("aria-selected", t === tab);
  renderHistory();
});
function when(iso) {
  const t = Date.parse(iso); if (!Number.isFinite(t)) return "";
  return new Date(t).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
function renderHistory() {
  if (!lastStatus) return;
  const table = $("hist-table"), cell = (tag, text, cls) => el(tag, cls || "", text ?? "");
  let head = [], rows = [], note = "";
  const tone = state => /complet|success/i.test(state) ? "ok" : /run|start|progress|pend|queue/i.test(state) ? "busy" : "bad";
  const badge = state => { const b = el("span", `pill-state ${tone(state || "")}`, (state || "").toLowerCase()); return b; };
  if (histTab === "catalogue") {
    head = ["Started", "Took", "Result", "New songs found", "Removed", "Songs in library"];
    rows = (lastStatus.catalogue.recent || []).map(r => [when(r.started), r.finished ? span(r.started, r.finished) : "running", badge(r.state), r.added == null ? "—" : n(r.added), r.removed == null ? "—" : n(r.removed), n(r.count)]);
    note = "Each sync reads every song from Jellyfin. New songs found are the ones it hadn't seen before; older runs that didn't count them show —.";
  } else if (histTab === "acoustic") {
    head = ["Started", "Took", "Result", "Songs checked", "Needed analysis", "Analysed", "Failed", "Held for retry"];
    rows = (lastStatus.acoustic.recent || []).map(r => [when(r.started), r.finished ? span(r.started, r.finished) : "running", badge(r.state),
      n((r.processed || 0) + (r.skipped || 0) + (r.failed || 0) + (r.held || 0)), n((r.processed || 0) + (r.failed || 0)), n(r.processed), n(r.failed), n(r.held || 0)]);
    note = "Songs checked = every file looked at. Needed analysis = new or changed files; the rest were already analysed and skipped. Held = files that failed before, waiting for Retry in Failed files.";
  } else {
    head = ["Started", "Finished", "Ran for", "Result", "Waiting at start", "Analysed", "Still waiting"];
    const known = v => Number.isFinite(v);
    rows = (lastStatus.audiomuse.history || []).map(r => {
      const waiting = known(r.songs_first) && known(r.library_first) ? Math.max(0, r.library_first - r.songs_first) : null;
      const done = known(r.songs_first) && known(r.songs_last) ? Math.max(0, r.songs_last - r.songs_first) : null;
      const left = known(r.songs_last) && known(r.library_last) ? Math.max(0, r.library_last - r.songs_last) : null;
      return [r.started ? when(r.started) : "before " + when(r.first_seen), r.finished ? when(r.finished) : /SUCCESS|FAIL|REVOK/i.test(r.status) ? "before " + when(r.first_seen) : "—",
        Number.isFinite(r.running_seconds) ? duration(r.running_seconds) : "", badge(r.status), waiting == null ? "—" : n(waiting), done == null ? "—" : n(done), left == null ? "—" : n(left)];
    });
    note = "Songs, not albums: waiting = songs in the library AudioMuse hadn't analysed yet. MĒDU Server counts these itself while a run is going, so runs it first saw already finished show —.";
  }
  const shown = JSON.stringify([head, rows.map(r => r.map(v => v instanceof Node ? [v.className, v.textContent] : v))]);
  if (table._sig !== shown) {
    table._sig = shown;
    table.replaceChildren(el("thead"), el("tbody"));
    const tr = el("tr"); head.forEach(h => tr.append(cell("th", h))); table.tHead.append(tr);
    for (const r of rows) {
      const row = el("tr");
      r.forEach(v => { const td = el("td"); if (v instanceof Node) td.append(v); else td.textContent = v; row.append(td); });
      table.tBodies[0].append(row);
    }
    if (!rows.length) { const row = el("tr"); const td = el("td", "faint", "Nothing yet."); td.colSpan = head.length; row.append(td); table.tBodies[0].append(row); }
  }
  setText("hist-note", note);
}
// ------------------------------------------------------------ Analysis progress (line chart)
// One chart, one axis (songs per hour), a line per job. Failures use the reserved red.
// Order = the pipeline: a sync adds songs, local analysis runs after it, AudioMuse last.
const SERIES = [
  { key: "added", name: "Added to Jellyfin", short: "Added", color: "--s-added" },
  { key: "local", name: "Analysed locally", short: "Local", color: "--s-local" },
  { key: "audiomuse", name: "Analysed by AudioMuse", short: "AudioMuse", color: "--s-muse" },
  { key: "pending", name: "Pending (not fully analysed)", short: "Pending", color: "--s-pending", level: true },
  { key: "failed", name: "Failed", short: "Failed", color: "--danger" },
];
const hiddenSeries = new Set();
let activityAt = 0, activityData = null, activityDays = 1; // default view: last 24 hours
for (const tab of document.querySelectorAll("#activity-range .tab")) tab.addEventListener("click", () => {
  activityDays = Number(tab.dataset.days);
  for (const t of document.querySelectorAll("#activity-range .tab")) t.setAttribute("aria-selected", String(t === tab));
  $("activity-sub").textContent = `Songs added, analysed and failed every 15 minutes over the last ${activityDays === 1 ? "24 hours" : activityDays + " days"}`;
  $("activity-chart").classList.add("stale"); // keep the old chart dimmed while the new range loads
  if (dashLive()) dashSubscribe(); else loadActivity(true);
});
const SVGNS = "http://www.w3.org/2000/svg";
// "style" goes through CSSOM: the page's CSP blocks inline style attributes.
function svg(tag, attrs = {}) { const node = document.createElementNS(SVGNS, tag); for (const [k, v] of Object.entries(attrs)) { if (k === "style") node.style.cssText = v; else node.setAttribute(k, v); } return node; }
const hourLabel = iso => new Date(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const dayKey = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
async function loadActivity(force = false) {
  if (!force && Date.now() - activityAt < 60000) return;
  activityAt = Date.now();
  try {
    activityData = await api(`/backend/v1/admin/activity?days=${activityDays}`);
    activityShown();
  } catch (error) {
    $("activity-chart").removeAttribute("aria-busy"); $("activity-chart").classList.remove("stale");
    $("activity-note").textContent = `Couldn't load analysis progress: ${error.message}`;
  }
}
function niceMax(v) {
  if (v <= 5) return 5;
  const p = 10 ** Math.floor(Math.log10(v)), m = v / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p;
}
function nowChip(step, label, running, lines, tone = "") {
  const chip = el("div", `now-chip ${running ? "on" : ""} ${tone}`);
  const dot = el("span", "now-dot"); dot.setAttribute("aria-hidden", "true");
  const head = el("b", ""); if (step) head.append(el("span", "now-step", String(step))); head.append(label);
  chip.append(dot, head);
  for (const line of lines.filter(Boolean)) chip.append(el("span", "dim", line));
  return chip;
}
function activityShown() {
  if ($("activity-chart").classList.contains("stale")) $("activity-chart").classList.remove("stale");
  renderActivity();
}
const latest = (list, key) => { for (let i = list.length - 1; i >= 0; i--) if (list[i][key] != null) return list[i][key]; return null; };
function renderActivity() {
  const data = activityData; if (!data) return;
  const hours = data.points || [], now = data.now || {};
  const sum = (key, list) => list.reduce((a, h) => a + (h[key] || 0), 0);
  const last24 = hours.slice(-96); // 96 × 15 min
  const failed24 = sum("failed", last24);
  // Right now: is each job running, and how fast.
  const speed = v => (v == null ? "" : `${n(v)} songs/h`);
  const pending = now.pending || {};
  const state = (job, rate) => job?.running ? `Running · ${speed(rate) || "measuring speed…"}` : "Idle";
  const waiting = v => (v == null ? null : v ? `${n(v)} waiting` : "Nothing waiting");
  fill("activity-now", [now, sum("added", last24), failed24, lastFailures.length], () => [
    nowChip(1, "Catalogue sync", now.sync?.running, [now.sync?.running ? "Running" : "Idle", `${n(sum("added", last24))} added in 24 h`]),
    nowChip(2, "Local analysis", now.local?.running, [state(now.local, now.local?.per_hour),
      waiting(pending.local) + (lastFailures.length ? ` · ${n(lastFailures.length)} failed, held` : "")]),
    nowChip(3, "AudioMuse", now.audiomuse?.running, [state(now.audiomuse, now.audiomuse?.per_hour), waiting(pending.audiomuse)]),
    nowChip(null, pending.total == null ? "Pending" : pending.total ? `${n(pending.total)} pending` : "Nothing pending", false,
      [pending.total ? "not fully analysed yet"
        : pending.failed ? `${n(pending.failed)} failed file${pending.failed === 1 ? "" : "s"} held — see Failed files`
        : now.tracks != null ? `all ${n(now.tracks)} tracks analysed` : ""], pending.total ? "warn" : "good"),
    nowChip(null, failed24 ? `${n(failed24)} failed` : "No failures", false, ["last 24 h"], failed24 ? "bad" : "good"),
  ]);
  // Legend = toggles.
  const figures = SERIES.map(s => s.level ? (latest(hours, s.key) == null ? "—" : `${n(latest(hours, s.key))} now`) : n(sum(s.key, hours)));
  fill("activity-legend", [figures, [...hiddenSeries]], () => SERIES.map((s, i) => {
    const b = el("button", "legend-item"); b.type = "button"; b.setAttribute("aria-pressed", String(!hiddenSeries.has(s.key)));
    const key = el("span", "legend-key"); key.style.background = `var(${s.color})`;
    const figure = figures[i];
    b.append(key, document.createTextNode(`${s.name} · ${figure}`));
    b.addEventListener("click", () => { hiddenSeries.has(s.key) ? hiddenSeries.delete(s.key) : hiddenSeries.add(s.key); renderActivity(); });
    return b;
  }));
  drawLines(hours);
  // Day-by-day table (the values without hovering).
  const days = new Map();
  for (const h of hours) {
    const k = dayKey(new Date(h.at));
    const d = days.get(k) || { added: 0, audiomuse: null, local: 0, failed: 0, peakLocal: 0, peakMuse: 0, pending: null };
    if (h.pending != null) d.pending = h.pending; // last value of the day
    d.added += h.added; d.local += h.local; d.failed += h.failed;
    if (h.audiomuse != null) { d.audiomuse = (d.audiomuse || 0) + h.audiomuse; d.peakMuse = Math.max(d.peakMuse, h.audiomuse); }
    d.peakLocal = Math.max(d.peakLocal, h.local); days.set(k, d);
  }
  const table = $("activity-table"), daySig = JSON.stringify([...days]);
  if (table._sig !== daySig) { table._sig = daySig; table.replaceChildren(el("thead"), el("tbody"));
  const head = el("tr"); ["Day", "Added", "Locally analysed", "Local top speed", "AudioMuse analysed", "AudioMuse top speed", "Pending at day end", "Failed"].forEach(h => head.append(el("th", "", h))); table.tHead.append(head);
  for (const [k, d] of [...days].reverse()) {
    const row = el("tr");
    [new Date(`${k}T12:00:00`).toLocaleDateString([], { weekday: "long", day: "numeric", month: "short" }), n(d.added), n(d.local), `${n(d.peakLocal * 4)}/h`,
      d.audiomuse == null ? "—" : n(d.audiomuse), d.audiomuse == null ? "—" : `${n(d.peakMuse * 4)}/h`, d.pending == null ? "—" : n(d.pending), n(d.failed)].forEach(v => row.append(el("td", "", v)));
    table.tBodies[0].append(row);
  } }
  const notes = ["Each point is 15 minutes; speeds are that 15 minutes × 4 = songs per hour."];
  notes.push("Pending is a level, not a rate: library tracks still waiting for local analysis or AudioMuse at that moment. A song kept in several playlist folders is several tracks but one AudioMuse analysis, so it isn't counted as waiting.");
  notes.push("While AudioMuse runs, the songs it has analysed so far count as done: AudioMuse only confirms them song by song once its run ends.");
  if (data.pending_since) notes.push(`It is measured every 5 minutes since ${hourLabel(data.pending_since)}.`);
  else notes.push("Its line starts within a few minutes.");
  if (data.audiomuse_since) notes.push(`AudioMuse doesn't date its work, so MĒDU Server measures it itself since ${hourLabel(data.audiomuse_since)}; earlier hours have no AudioMuse line.`);
  if (data.local_estimated_until) notes.push(`Local analysis before ${hourLabel(data.local_estimated_until)} is each run's total spread evenly over its run time.`);
  else notes.push("Local analysis so far is each run's total spread evenly over its run time; exact hourly counts start with the next run.");
  setText("activity-note", notes.join(" "));
  setText("activity-updated", `Updated ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`);
}
function drawLines(hours) {
  const box = $("activity-chart"); if (box.hasAttribute("aria-busy")) box.removeAttribute("aria-busy");
  const W = Math.max(320, box.clientWidth || 900), H = 320, L = 62, R = 120, T = 22, B = 56;
  // Drawn again only when the numbers, the lines shown, the range or the width changed.
  const sig = JSON.stringify([hours, [...hiddenSeries], activityDays, W]);
  if (box._sig === sig && box.firstElementChild) return;
  box._sig = sig;
  const pw = W - L - R, ph = H - T - B;
  const shown = SERIES.filter(s => !hiddenSeries.has(s.key));
  const max = niceMax(Math.max(1, ...hours.flatMap(h => shown.map(s => h[s.key] ?? 0))));
  const x = i => L + (hours.length < 2 ? 0 : (i / (hours.length - 1)) * pw), y = v => T + ph - (v / max) * ph;
  const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "lines", role: "img",
    "aria-label": "Songs per 15 minutes over the last 7 days: " + SERIES.map(s => s.name).join(", ") });
  for (let i = 0; i <= 4; i++) {
    const v = (max / 4) * i, yy = Math.round(y(v)) + .5;
    chart.append(svg("line", { x1: L, x2: L + pw, y1: yy, y2: yy, class: i ? "grid" : "axis" }));
    const t = svg("text", { x: L - 6, y: yy + 4, class: "tick", "text-anchor": "end" }); t.textContent = n(v); chart.append(t);
  }
  // Axes: a y axis line with its title, an x axis line with 6-hour tick marks and its title.
  chart.append(svg("line", { x1: L + .5, x2: L + .5, y1: T, y2: T + ph, class: "axis" }));
  const yTitle = svg("text", { x: 14, y: T + ph / 2, class: "axis-title", "text-anchor": "middle", transform: `rotate(-90 14 ${T + ph / 2})` });
  yTitle.textContent = "Songs"; chart.append(yTitle);
  const xTitle = svg("text", { x: L + pw / 2, y: H - 4, class: "axis-title", "text-anchor": "middle" });
  xTitle.textContent = `Time (last ${activityDays === 1 ? "24 hours" : activityDays + " days"}, 15-minute steps)`; chart.append(xTitle);
  hours.forEach((h, i) => {
    const d = new Date(h.at);
    const every = activityDays === 1 ? 2 : activityDays === 3 ? 3 : 6;
    if (d.getMinutes() === 0 && d.getHours() % every === 0) {
      const xx = Math.round(x(i)) + .5, major = d.getHours() === 0;
      chart.append(svg("line", { x1: xx, x2: xx, y1: T + ph, y2: T + ph + (major ? 8 : 4), class: "axis" }));
      if (!major && pw / (activityDays * 24 / every) > 30) { const t = svg("text", { x: xx, y: T + ph + 16, class: "tick small-tick", "text-anchor": "middle" }); t.textContent = String(d.getHours()).padStart(2, "0"); chart.append(t); }
    }
  });
  // Day dividers at local midnight, day names between them.
  hours.forEach((h, i) => {
    const d = new Date(h.at);
    if (d.getHours() === 0 && d.getMinutes() === 0 && i > 0) chart.append(svg("line", { x1: Math.round(x(i)) + .5, x2: Math.round(x(i)) + .5, y1: T, y2: T + ph, class: "day" }));
    if ((d.getHours() === 12 && d.getMinutes() === 0) || (i === hours.length - 1 && d.getHours() < 12)) {
      const t = svg("text", { x: x(i), y: T + ph + 32, class: "tick day-tick", "text-anchor": "middle" });
      t.textContent = i >= hours.length - 24 && dayKey(d) === dayKey(new Date()) ? "Today" : d.toLocaleDateString([], { weekday: "short", day: "numeric" });
      chart.append(t);
    }
  });
  // Lines (gaps where a value is unknown), end labels kept apart.
  const ends = [];
  for (const s of shown) {
    let dpath = "", pen = false;
    hours.forEach((h, i) => { const v = h[s.key]; if (v == null) { pen = false; return; } dpath += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`; pen = true; });
    if (!dpath) continue;
    chart.append(svg("path", { d: dpath, class: "series", style: `stroke: var(${s.color})` }));
    const lastI = hours.map(h => h[s.key]).findLastIndex(v => v != null);
    chart.append(svg("circle", { cx: x(lastI), cy: y(hours[lastI][s.key]), r: 4, class: "end-dot", style: `fill: var(${s.color})` }));
    ends.push({ s, y: y(hours[lastI][s.key]) });
  }
  ends.sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 15);
  // Keep the stack inside the plot: push it up from the bottom if it overflows.
  for (let i = ends.length - 1; i >= 0; i--) ends[i].y = Math.min(ends[i].y, (i === ends.length - 1 ? T + ph : ends[i + 1].y - 15));
  for (const e of ends) { const t = svg("text", { x: L + pw + 10, y: e.y + 4, class: "end-label" }); t.textContent = e.s.short; chart.append(t); }
  // Crosshair + one tooltip with every series at that hour.
  const cross = svg("line", { y1: T, y2: T + ph, class: "cross", visibility: "hidden" });
  const hit = svg("rect", { x: L, y: T, width: pw, height: ph, class: "hit", tabindex: "0" });
  chart.append(cross, hit);
  let at = hours.length - 1;
  const show = i => {
    at = Math.max(0, Math.min(hours.length - 1, i)); const h = hours[at], xx = Math.round(x(at)) + .5;
    cross.setAttribute("x1", xx); cross.setAttribute("x2", xx); cross.setAttribute("visibility", "visible");
    const end = new Date(new Date(h.at).getTime() + 15 * 60000);
    const tip = $("activity-tip"); tip.replaceChildren(el("span", "tip-when", `${hourLabel(h.at)} – ${end.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`));
    for (const s of SERIES) {
      const row = el("div", "tip-row"); const k = el("span", "tip-key"); k.style.background = `var(${s.color})`;
      const label = s.level ? (h.pending == null ? s.name : `Pending · local ${n(h.pending_local ?? 0)}, AudioMuse ${n(h.pending_audiomuse ?? 0)}`)
        : h[s.key] ? `${s.name} · ${n(h[s.key] * 4)}/h` : s.name;
      row.append(k, el("strong", "", h[s.key] == null ? "—" : n(h[s.key])), el("span", "", label)); tip.append(row);
    }
    if (h.failed) tip.append(el("span", "tip-when", `Failed: ${[h.failed_local && `${n(h.failed_local)} local`, h.failed_audiomuse && `${n(h.failed_audiomuse)} AudioMuse`, h.failed_sync && `${n(h.failed_sync)} sync`].filter(Boolean).join(", ")}`));
    tip.hidden = false;
    const panel = $("activity").getBoundingClientRect(), r = box.getBoundingClientRect();
    const px = r.left - panel.left + (xx / W) * r.width;
    tip.style.top = `${r.top - panel.top + 8}px`;
    tip.style.left = `${px + 14 + tip.offsetWidth > panel.width - 8 ? px - tip.offsetWidth - 14 : px + 14}px`;
  };
  const fromPointer = e => { const r = hit.getBoundingClientRect(); show(Math.round(((e.clientX - r.left) / r.width) * (hours.length - 1))); };
  hit.addEventListener("pointermove", fromPointer); hit.addEventListener("pointerenter", fromPointer);
  hit.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); $("activity-tip").hidden = true; });
  hit.addEventListener("focus", () => show(at)); hit.addEventListener("blur", () => { cross.setAttribute("visibility", "hidden"); $("activity-tip").hidden = true; });
  hit.addEventListener("keydown", e => { if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); show(at + (e.key === "ArrowRight" ? 1 : -1)); } });
  box.replaceChildren(chart);
}
// ------------------------------------------------------------ Tracks AudioMuse hasn't analysed
function renderMuseMissing(cov) {
  const box = $("muse-missing"); if (!box) return;
  const list = cov?.complete ? cov.missing || [] : [];
  setHidden(box, !list.length);
  if (!list.length) return;
  setText("muse-missing-title", `Not analysed by AudioMuse (${n(cov.missing_count)})`);
  const ul = $("muse-missing-list"), sig = JSON.stringify([list, cov.missing_count]);
  if (ul._sig === sig) return;
  ul._sig = sig; ul.replaceChildren();
  for (const m of list) {
    const li = el("li"); li.append(el("span", "", m.name), el("span", "faint small", ` · ${m.folder}${m.added ? " · added " + new Date(m.added).toLocaleDateString([], { day: "numeric", month: "short" }) : ""}`));
    ul.append(li);
  }
  if (cov.missing_count > list.length) ul.append(el("li", "faint small", `and ${n(cov.missing_count - list.length)} more`));
}
// ------------------------------------------------------------ Failed files (held until Retry)
let failuresAt = 0, lastFailures = [];
async function loadFailures(force = false) {
  if (!force && Date.now() - failuresAt < 60000) return;
  failuresAt = Date.now();
  try { lastFailures = (await api("/backend/v1/admin/acoustic/failures")).failures || []; renderFailures(); }
  catch (error) { $("failures-note").textContent = `Couldn't load failed files: ${error.message}`; }
}
function fileParts(path) {
  const parts = String(path || "").split("/").filter(Boolean);
  return { file: parts.pop() || "", folder: parts.pop() || "" };
}
async function retryFiles(ids) {
  const r = await api("/backend/v1/admin/acoustic/retry", { method: "POST", body: JSON.stringify(ids ? { item_ids: ids } : {}) });
  notice(r.released ? `Retrying ${n(r.released)} file${r.released === 1 ? "" : "s"} — local analysis started.` : "Nothing to retry.");
  failuresAt = 0; activityAt = 0; await poll(); await loadFailures(true);
}
async function deleteFiles(list) {
  const names = list.map(f => f.name || fileParts(f.path).file);
  const what = list.length === 1 ? `“${names[0]}”` : `these ${n(list.length)} files`;
  if (!confirm(`Delete ${what} from disk?\n\nThis can't be undone. Copycat won't download ${list.length === 1 ? "it" : "them"} again on its normal checks; a full sync of the playlist would.`)) return;
  const r = await api("/backend/v1/admin/acoustic/failures/delete", { method: "POST", body: JSON.stringify({ item_ids: list.map(f => f.item_id) }) });
  const outcomes = Object.values(r.results || {});
  const done = outcomes.filter(o => o === "deleted" || o === "already gone").length;
  const problems = outcomes.filter(o => o !== "deleted" && o !== "already gone");
  notice(problems.length ? `Deleted ${n(done)}; ${problems.length} not deleted: ${problems[0]}` : `Deleted ${n(done)} file${done === 1 ? "" : "s"}.`, problems.length > 0);
  failuresAt = 0; await loadFailures(true);
}
function renderFailures() {
  const table = $("failures-table"), sig = JSON.stringify(lastFailures);
  setHidden("retry-all", lastFailures.length < 2);
  setHidden("delete-all-failed", lastFailures.length < 2);
  if (table._sig === sig) return;
  table._sig = sig; table.replaceChildren(el("thead"), el("tbody"));
  const head = el("tr"); ["Song", "Folder", "Why it failed", "What ffmpeg said", "Last tried", "Tries", ""].forEach(h => head.append(el("th", "", h)));
  table.tHead.append(head);
  for (const f of lastFailures) {
    const { file, folder } = fileParts(f.path);
    const row = el("tr");
    const song = el("td"); song.append(el("div", "", f.name || file)); if (f.name && file) song.append(el("div", "faint small", file));
    const cell = el("td", "row-actions-cell");
    const retry = button("Retry", () => retryFiles([f.item_id])); retry.setAttribute("aria-label", `Retry ${f.name || file}`);
    const del = button("Delete", () => deleteFiles([f])); del.classList.add("danger-ghost"); del.setAttribute("aria-label", `Delete ${f.name || file} from disk`);
    cell.append(retry, del);
    row.append(song, el("td", "", folder), el("td", "fail-reason", f.reason), el("td", "faint", f.detail || "—"),
      el("td", "", when(f.last_failed)), el("td", "", n(f.attempts)), cell);
    table.tBodies[0].append(row);
  }
  if (!lastFailures.length) { const row = el("tr"); const td = el("td", "faint", "No failed files. Everything local analysis tried was read."); td.colSpan = 7; row.append(td); table.tBodies[0].append(row); }
  setText("failures-note", lastFailures.length
    ? "Files failing now, not a lifetime log: a file leaves this list when a retry works, when you delete it, or when it leaves the library. Usually the file itself is broken (a cut-off download or a silent track)."
    : "");
}
$("retry-all").addEventListener("click", event => action(event.currentTarget, () => retryFiles(null)));
$("delete-all-failed").addEventListener("click", event => action(event.currentTarget, () => deleteFiles(lastFailures)));
addEventListener("resize", () => { if (activityData && !$("activity").closest(".view").hidden) drawLines(activityData.points || []); });
function renderDeviceStat() {
  if (!$("st-devices")) return;
  const online = lastDevices.filter(d => d.online), playing = lastDevices.filter(d => d.now_playing && !d.now_playing.paused);
  setText("st-devices", n(online.length));
  setText("st-devices-sub", `${n(lastDevices.length)} known · ${n(playing.length)} playing`);
}
function tickUpdated() {
  if (dashLive()) { setText("updated", "Live"); return; }
  if (!updatedAt) return;
  const s = Math.round((Date.now() - updatedAt) / 1000);
  setText("updated", s < 5 ? "Updated just now" : `Updated ${s} s ago`);
}
setInterval(tickUpdated, 1000);
// Times written relative to now ("synced 3 minutes ago") move on by themselves; drawing the
// same status again changes only those.
setInterval(() => { if (lastStatus && !document.hidden) renderStatus(lastStatus); }, 30000);
// Read over HTTP while the dashboard's socket is down: every 3 s while something runs,
// every 15 s when idle. Never overlapping.
async function poll() {
  clearTimeout(polling);
  let busy = false;
  try { busy = await refresh(); setHidden("server-view-loading", true); if (!dashLive()) { loadActivity(); loadFailures(); } }
  catch (error) {
    setClass("health", "health bad");
    setText("health-title", "Couldn't load the server status");
    setText("health-detail", error.message);
  }
  if (token && user?.administrator && !dashLive()) polling = setTimeout(poll, busy ? 3000 : 15000);
}
$("refresh").addEventListener("click", event => action(event.currentTarget, async () => { activityAt = 0; await poll(); }));
for (const [id, path, body, message] of [
  ["sync", "/backend/v1/admin/catalogue/sync", {}, "Catalogue sync started."],
  ["analyze-local", "/backend/v1/admin/acoustic/start", {}, "Local acoustic analysis started."],
  ["analyze-ai", "/backend/v1/admin/audiomuse/analysis", { recent_albums: 0 }, "AudioMuse analysis queued."],
  ["cancel-sync", "/backend/v1/admin/catalogue/cancel", {}, "Catalogue cancellation requested."],
  ["cancel-local", "/backend/v1/admin/acoustic/cancel", {}, "Local analysis will stop after the current file."]
]) $(id).addEventListener("click", event => action(event.currentTarget, async () => {
  await api(path, { method: "POST", body: JSON.stringify(body) }); notice(message); await poll();
}));
function button(label, work) {
  const node = document.createElement("button"); node.type = "button"; node.className = "ghost small-btn";
  node.textContent = label; node.addEventListener("click", () => action(node, work)); return node;
}
function act(name, tip, work, extra = "") {
  const node = document.createElement("button"); node.type = "button"; node.className = `act ${extra}`;
  node.dataset.tip = tip; node.setAttribute("aria-label", tip); node.append(icon(name));
  node.addEventListener("click", () => action(node, work)); return node;
}
function show(result, title, search = false) {
  vibe = null; $("refine").hidden = true; $("vibe-radio").hidden = true;
  items = result.items || result.Items || [];
  $("result-title").textContent = title;
  $("result-source").textContent = result.source ? `${result.source.replaceAll("_", " ")} · ${result.reason?.replaceAll("_", " ") || ""}` : "Your library";
  emptyText(items.length ? "" : "No matching tracks available for your account. Try another seed or finish analysis first.");
  $("save-playlist").hidden = !items.length || search;
  $("next-radio").hidden = !radio;
  $("results").replaceChildren(); $("results").removeAttribute("aria-busy");
  for (const item of items) {
    const row = document.createElement("li"); row.className = "song"; row.dataset.id = item.Id;
    if (playing?.Id === item.Id) row.classList.add("playing");
    const info = document.createElement("div"); info.className = "song-info";
    const name = document.createElement("p"); name.className = "song-title"; name.textContent = item.Name || "Untitled";
    const meta = document.createElement("p"); meta.className = "song-meta";
    meta.textContent = [item.Artists?.join(", "), item.Album].filter(Boolean).join(" · ");
    info.append(name, meta);
    const actions = document.createElement("div"); actions.className = "actions";
    actions.append(act("play", "Preview", () => preview(item), "play"));
    actions.append(act("audio-lines", "More like this", async () => {
      radio = null;
      const params = new URLSearchParams({ limit: 30, ...scope() });
      loading(`More like ${item.Name}`);
      show(await api(`/backend/v1/tracks/${encodeURIComponent(item.Id)}/similar?${params}`), `More like ${item.Name}`);
    }));
    actions.append(act("radio", "Start a radio", async () => {
      const session = await api("/backend/v1/radio/sessions", { method: "POST", body: JSON.stringify({ seed_id: item.Id, ...scope() }) });
      radio = session.session_id; await nextRadio();
    }));
    actions.append(act("cast", "Play on a device", async () => deviceMenu(row, actions, item)));
    const like = act("heart", "Like", async () => {
      await api("/backend/v1/feedback", { method: "POST", body: JSON.stringify({ item_id: item.Id, rating: "like" }) });
      like.classList.add("liked"); notice("Saved to your taste.");
      loadTaste();
    });
    actions.append(like);
    actions.append(act("thumbs-down", "Less like this", async () => {
      await api("/backend/v1/feedback", { method: "POST", body: JSON.stringify({ item_id: item.Id, rating: "dislike" }) });
      row.style.opacity = .4; notice("Excluded from your future recommendations.");
      loadTaste();
    }));
    row.append(cover(trackImage(item)), info, actions);
    row.addEventListener("dblclick", () => action(row, () => preview(item)));
    $("results").append(row);
  }
}

// ------------------------------------------------------------ Preview player
let playing = null;
const audio = $("preview-player");
function clock(seconds) {
  if (!Number.isFinite(seconds)) return "0:00";
  return `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}
async function preview(item) {
  const params = new URLSearchParams({ Static: "true", ApiKey: token });
  audio.src = `/Audio/${encodeURIComponent(item.Id)}/stream?${params}`;
  playing = item;
  $("pb-title").textContent = item.Name || "Untitled";
  $("pb-artist").textContent = [item.Artists?.join(", "), item.Album].filter(Boolean).join(" · ");
  const id = trackImage(item);
  $("pb-art").src = id ? coverUrl(id, 120) : ""; $("pb-art").hidden = !id;
  $("playerbar").hidden = false;
  for (const row of $("results").children) row.classList.toggle("playing", row.dataset.id === item.Id);
  try { await audio.play(); } finally { syncPlayer(); }
}
function closePlayer() {
  audio.pause(); audio.removeAttribute("src"); audio.load(); playing = null;
  $("playerbar").hidden = true;
  for (const row of $("results").children) row.classList.remove("playing");
}
function syncPlayer() {
  $("pb-toggle").querySelector("use").setAttribute("href", audio.paused ? "#i-play" : "#i-pause");
  $("pb-toggle").setAttribute("aria-label", audio.paused ? "Play" : "Pause");
  $("pb-pos").textContent = clock(audio.currentTime); $("pb-dur").textContent = clock(audio.duration);
  $("pb-bar").firstElementChild.style.width = audio.duration ? `${audio.currentTime / audio.duration * 100}%` : "0";
}
for (const ev of ["play", "pause", "timeupdate", "loadedmetadata", "ended"]) audio.addEventListener(ev, syncPlayer);
// Volume: 70% to start; the level you pick is remembered in this browser.
let savedVolume = 70;
try { const v = Number(localStorage.getItem("medu-preview-volume")); if (localStorage.getItem("medu-preview-volume") !== null && Number.isFinite(v)) savedVolume = Math.min(100, Math.max(0, v)); } catch {}
function syncVolume() {
  const v = Number($("pb-volume").value);
  audio.volume = v / 100;
  $("pb-volume").style.setProperty("--fill", `${v}%`);
  const silent = audio.muted || v === 0;
  $("pb-mute").querySelector("use").setAttribute("href", silent ? "#i-volume-x" : "#i-volume-2");
  $("pb-mute").setAttribute("aria-label", silent ? "Unmute" : "Mute");
}
$("pb-volume").value = savedVolume; syncVolume();
$("pb-volume").addEventListener("input", () => {
  audio.muted = false; syncVolume();
  try { localStorage.setItem("medu-preview-volume", $("pb-volume").value); } catch {}
});
$("pb-mute").addEventListener("click", () => { audio.muted = !audio.muted; syncVolume(); });
$("pb-toggle").addEventListener("click", () => (audio.paused ? audio.play() : audio.pause()));
$("pb-close").addEventListener("click", closePlayer);
$("pb-bar").addEventListener("click", event => {
  const r = event.currentTarget.getBoundingClientRect();
  if (audio.duration) audio.currentTime = (event.clientX - r.left) / r.width * audio.duration;
});
async function nextRadio() {
  loading("Your radio");
  const result = await api(`/backend/v1/radio/sessions/${encodeURIComponent(radio)}/next?limit=20`, { method: "POST", body: "{}" });
  show(result, "Your radio, continued");
  if (result.exhausted) notice("No more unheard matches in this radio pool. Try another seed.");
}
$("next-radio").addEventListener("click", event => action(event.currentTarget, nextRadio));
$("search-form").addEventListener("submit", event => {
  event.preventDefault(); const submit = event.currentTarget.querySelector("button");
  action(submit, async () => {
    radio = null;
    const params = new URLSearchParams({ Recursive: true, IncludeItemTypes: "Audio", SearchTerm: $("track-query").value, Limit: 25 });
    if (library()) params.set("ParentId", library());
    loading("Pick your starting point");
    show(await api(`/Users/${encodeURIComponent(user.user_id)}/Items?${params}`), "Pick your starting point", true);
  });
});
// ------------------------------------------------------------ Vibe search
// vibe: the search on screen ({query, title, steering: Map term -> "more"|"less"}), so the
// steering panel can re-run it. Cleared by any other kind of result.
let vibe = null, options = null, refineTimer;
async function runVibe() {
  loading(vibe.title);
  const steering = [...vibe.steering].map(([term, direction]) => ({ term, direction, weight: 3 }));
  const result = await api("/backend/v1/search/vibe", { method: "POST", body: JSON.stringify({ query: vibe.query, limit: 30, steering, ...scope() }) });
  const current = vibe;
  show(result, vibe.title);
  vibe = current; renderRefine();
  $("vibe-radio").hidden = !items.length;
  if (result.weak_match && items.length) {
    emptyText("Nothing in your music matches that closely. These are the nearest sounds.");
  }
}
function searchVibe(query, title = query, steering = []) {
  radio = null;
  vibe = { query, title, steering: new Map(steering.map(t => [t.term, t.direction || "more"])) };
  return runVibe();
}
$("vibe-form").addEventListener("submit", event => {
  event.preventDefault(); const submit = event.currentTarget.querySelector("button");
  action(submit, () => searchVibe($("vibe-query").value));
});
$("suggestions").addEventListener("click", event => {
  const node = event.target.closest(".prompt"); if (!node) return;
  $("vibe-query").value = node.textContent; $("vibe-query").focus();
});
function renderSuggestions() {
  const list = options?.suggestions || [];
  $("more-suggestions").hidden = list.length <= 3;
  if (!list.length) return;
  const picks = [...list].sort(() => Math.random() - .5).slice(0, 3);
  $("suggestions").replaceChildren(...picks.map(text => {
    const node = document.createElement("button"); node.type = "button"; node.className = "prompt";
    node.textContent = text; return node;
  }));
}
$("more-suggestions").addEventListener("click", renderSuggestions);
async function loadOptions() {
  try { options = await api("/backend/v1/search/vibe/options"); } catch { options = null; }
  renderSuggestions();
}
function renderRefine() {
  const groups = options?.concepts?.categories || [];
  $("refine").hidden = !vibe || !groups.length;
  if ($("refine").hidden) return;
  const max = options.concepts.max_terms || 10;
  $("refine-count").textContent = vibe.steering.size ? `${vibe.steering.size} of ${max}` : "";
  $("refine-clear").hidden = !vibe.steering.size;
  $("refine-groups").replaceChildren(...groups.map(group => {
    const row = document.createElement("div"); row.className = "refine-group";
    const label = document.createElement("span"); label.className = "label"; label.textContent = group.label || group.category;
    row.append(label, ...group.terms.map(term => {
      const node = document.createElement("button"); node.type = "button"; node.className = "term";
      node.textContent = term; node.dataset.term = term;
      const dir = vibe.steering.get(term); if (dir) node.dataset.dir = dir;
      node.setAttribute("aria-label", dir ? `${dir} ${term}` : term);
      return node;
    }));
    return row;
  }));
}
$("refine-groups").addEventListener("click", event => {
  const node = event.target.closest(".term"); if (!node || !vibe) return;
  const term = node.dataset.term, now = vibe.steering.get(term);
  if (!now && vibe.steering.size >= (options.concepts.max_terms || 10)) return notice("That's as many words as one search can take.");
  if (!now) vibe.steering.set(term, "more");
  else if (now === "more") vibe.steering.set(term, "less");
  else vibe.steering.delete(term);
  renderRefine();
  // Wait for a short pause in tapping, then search once.
  clearTimeout(refineTimer);
  refineTimer = setTimeout(() => runVibe().catch(error => notice(error.message, true)), 450);
});
$("refine-clear").addEventListener("click", () => {
  vibe.steering.clear(); renderRefine(); runVibe().catch(error => notice(error.message, true));
});
$("vibe-radio").addEventListener("click", event => action(event.currentTarget, async () => {
  if (!items.length) return;
  const session = await api("/backend/v1/radio/sessions", { method: "POST", body: JSON.stringify({ seed_id: items[0].Id, ...scope() }) });
  radio = session.session_id; await nextRadio();
}));

// ------------------------------------------------------------ Taste pills
async function loadTaste(refresh = false) {
  let taste;
  try { taste = await api(`/backend/v1/taste?${new URLSearchParams({ ...scope(), ...(refresh ? { refresh: true } : {}) })}`); }
  catch { $("taste").hidden = true; return; }
  const pills = taste.pills || [];
  $("taste").hidden = !pills.length;
  $("taste-pills").replaceChildren(...pills.map(pill => {
    const node = document.createElement("button"); node.type = "button";
    node.className = "pill" + (pill.strength >= .75 ? " strong" : "");
    node.textContent = pill.label;
    if (pill.kind === "artist") {
      const kind = document.createElement("span"); kind.className = "kind"; kind.textContent = "artist"; node.append(kind);
    }
    node.addEventListener("click", () => action(node, async () => {
      for (const other of $("taste-pills").children) other.setAttribute("aria-pressed", String(other === node));
      await openPill(pill);
    }));
    return node;
  }));
}
async function openPill(pill) {
  const title = `Because you're into ${pill.label}`;
  if (pill.kind === "vibe") return searchVibe(pill.query, title, pill.steering || []);
  radio = null;
  const params = new URLSearchParams({ limit: 30, ...scope() });
  loading(title);
  show(await api(`/backend/v1/tracks/${encodeURIComponent(pill.artist_id)}/similar?${params}`), title);
}

$("personal").addEventListener("click", event => action(event.currentTarget, async () => {
  radio = null;
  loading("Made for you");
  show(await api(`/backend/v1/recommendations/home?${new URLSearchParams({ limit: 30, ...scope() })}`), "Made for you");
}));
$("save-playlist").addEventListener("click", event => action(event.currentTarget, async () => {
  const name = prompt("Playlist name", $("result-title").textContent.slice(0, 120));
  if (!name?.trim()) return;
  await api("/backend/v1/playlists", { method: "POST", body: JSON.stringify({ name, item_ids: items.map(i => i.Id) }) });
  notice("Saved as a private playlist in your Jellyfin account.");
}));
$("forget").addEventListener("click", event => action(event.currentTarget, async () => {
  if (!confirm("Delete your backend listening history, feedback and radio sessions? Jellyfin history is unchanged.")) return;
  await api("/backend/v1/me/history", { method: "DELETE" }); radio = null; notice("Your backend history has been deleted.");
}));
$("library").addEventListener("change", () => { radio = null; show({ items: [] }, "Your next discovery"); loadTaste(); });

// ---------------------------------------------------------------- MĒDU Party
function ago(epoch) {
  if (!Number.isFinite(epoch)) return "";
  const seconds = Math.max(0, Date.now() / 1000 - epoch);
  return seconds < 90 ? "just now" : `${duration(seconds).split(" ")[0]} ago`;
}
function deviceCommand(device, body, message) {
  return async () => {
    await api("/backend/v1/devices/command", { method: "POST", body: JSON.stringify({ device_id: device.device_id, ...body }) });
    if (message) notice(message);
    setTimeout(pollDevices, 800);
  };
}
function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
function kindIcon(device) {
  const c = `${device.client || ""} ${device.name || ""}`.toLowerCase();
  return /android|phone|ios|mobile/.test(c) ? "smartphone" : "monitor";
}
function renderDevices(list) {
  lastDevices = list; renderDeviceStat();
  setHidden("devices-empty", list.length > 0);
  const online = list.filter(d => d.online).length;
  setText("devices-badge", online); setHidden("devices-badge", !online);
  const playingSomewhere = list.some(d => d.now_playing && !d.now_playing.paused) || list.some(d => d.resume);
  const grid = $("devices");
  if (grid.hasAttribute("aria-busy")) grid.removeAttribute("aria-busy");
  // A card is made again only when what it shows changed; where the song has got to moves
  // on by itself (deviceTick), so time passing redraws nothing.
  const old = new Map([...grid.children].filter(li => li.dataset.device).map(li => [li.dataset.device, li]));
  place(grid, list.map(device => {
    // A device that was paused because another one started playing is idle, not "paused":
    // it gets the same card as any other idle device (last song + Move music here).
    const someoneElse = list.some(d => d !== device && d.now_playing && !d.now_playing.paused);
    const parked = device.now_playing?.paused && someoneElse;
    const now = parked ? null : device.now_playing;
    const resume = parked ? { track: device.now_playing.track, position_seconds: device.now_playing.position_seconds, fm: device.now_playing.fm } : device.resume;
    const live = now && !now.paused;
    const shown = now || resume;
    const still = { ...device, now_playing: device.now_playing && { ...device.now_playing, position_seconds: null },
      resume: device.resume && { ...device.resume, position_seconds: null }, last_seen: device.online ? null : device.last_seen };
    const sig = JSON.stringify([still, parked, playingSomewhere]);
    let card = old.get(device.device_id);
    if (!card || card._sig !== sig) {
      const made = deviceCard(device, now, resume, live, playingSomewhere);
      made._sig = sig; made.dataset.device = device.device_id;
      if (card) card.replaceWith(made);  // in its place: the cards around it don't move
      card = made;
    }
    const pos = shown?.position_seconds;
    card._clock = Number.isFinite(pos) ? { pos, dur: shown.track?.duration_seconds, at: Date.now(), running: Boolean(live) } : null;
    card._seen = device.online ? null : device.last_seen;
    deviceTickOne(card);
    return card;
  }));
}
function deviceCard(device, now, resume, live, playingSomewhere) {
  const card = el("li", "dev" + (live ? " live" : ""));
  const head = el("div", "dev-head");
  const ic = el("span", "dev-icon"); ic.append(icon(kindIcon(device)));
  const name = el("div", "dev-name"); name.append(el("b", "", device.name || "Device"), el("span", "", device.client || ""));
  const state = el("span", "state" + (live ? " play" : device.online ? " on" : ""),
    live ? "Playing" : now ? "Paused" : device.online ? "Online" : `Seen ${ago(device.last_seen)}`);
  card._state = state;
  head.append(ic, name, state); card.append(head);
  const shown = now || resume;
  if (shown) {
    const t = shown.track || {};
    const box = el("div", "dev-track");
    // A station is shown as the station: its name, and only the name of what is on air.
    const station = shown.fm;
    const text = el("div");
    if (station) text.append(el("b", "", [station.frequency, station.name].filter(Boolean).join(" ") || "FM station"),
      el("span", "", ["FM station", now ? `on air: ${t.name || "…"}` : "last played"].join(" · ")));
    else text.append(el("b", "", t.name || "Untitled"), el("span", "", [t.artists?.join(", "), now ? "" : "last played"].filter(Boolean).join(" · ")));
    box.append(cover(t.image_id || t.album_id || null, 104), text);
    if (!station && Number.isFinite(shown.position_seconds)) {
      const prog = el("div", "dev-progress"); const bar = el("i"); const fill = el("b");
      bar.append(fill);
      const at = el("span", "", ""); card._at = at; card._fill = fill;
      prog.append(at, bar, el("span", "", t.duration_seconds ? clock(t.duration_seconds) : ""));
      box.append(prog);
    }
    card.append(box);
  }
  const actions = el("div", "dev-actions");
  if (device.controllable && now) {
    actions.append(button(now.paused ? "Play" : "Pause", deviceCommand(device, { action: "play_pause" })));
    if (!now.fm) actions.append(button("Next", deviceCommand(device, { action: "next" })));
  }
  if (device.controllable && !now && playingSomewhere) {
    const move = button("Move music here", async () => {
      await api("/backend/v1/devices/transfer", { method: "POST", body: JSON.stringify({ to: device.device_id }) });
      notice(`Moved to ${device.name}.`); setTimeout(pollDevices, 800);
    });
    move.className = "primary small-btn"; actions.append(move);
  }
  if (!device.controllable && device.online) actions.append(el("span", "note", "Can't be controlled from here"));
  if (actions.children.length) card.append(actions);
  return card;
}
// Where each playing song has got to, and when an offline device was last seen.
function deviceTickOne(card) {
  const c = card._clock;
  if (c && card._at) {
    const pos = c.running ? c.pos + (Date.now() - c.at) / 1000 : c.pos;
    const at = c.dur ? Math.min(pos, c.dur) : pos;
    setText(card._at, clock(at));
    setWidth(card._fill, c.dur ? `${Math.min(100, at / c.dur * 100)}%` : "0px");
  }
  if (card._seen != null && card._state) setText(card._state, `Seen ${ago(card._seen)}`);
}
setInterval(() => { if (!document.hidden && !$("devices").closest(".view").hidden) for (const card of $("devices").children) deviceTickOne(card); }, 1000);
// Every 5 s while the tab is visible; the list is cheap (one Jellyfin call).
// The socket keeps them current; this reads them once after a command, and every 5 s while
// the socket is down and the tab is visible.
async function pollDevices() {
  clearTimeout(devicePolling);
  if (!token) return;
  if (!document.hidden) {
    try { renderDevices((await api("/backend/v1/devices")).devices); } catch {}
  }
  if (token && !dashLive()) devicePolling = setTimeout(pollDevices, 5000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && token && !dashLive()) pollDevices(); });

// ------------------------------------------------------------ FM stations (admins)
let fmEditing = null;
// A station is made of any number of sources, each a block in the form: a sound, or picks
// (playlists, artists, genres, albums, single songs).
const FM_KIND = {
  vibe: { title: "A sound", one: "sound", many: "sounds" },
  playlist: { title: "Playlists", one: "playlist", many: "playlists", hint: "tick one or more", ticks: true },
  artist: { title: "Artists", one: "artist", many: "artists", hint: "add one or more" },
  genre: { title: "Genres", one: "genre", many: "genres", hint: "tick one or more", ticks: true },
  album: { title: "Albums", one: "album", many: "albums", hint: "add one or more" },
  song: { title: "Songs", one: "song", many: "songs", hint: "add one or more" },
};
// Songs that sound like picks of a kind: the same pickers, then similar songs from them.
for (const of of ["song", "playlist", "artist", "album", "genre"]) {
  const base = FM_KIND[of];
  FM_KIND[`like_${of}`] = { ...base, like: of, title: `Sounds like ${of === "artist" || of === "album" ? "an" : "a"} ${of}`, hint: `${base.hint}; the station plays songs that sound like them` };
}
let fmBlocks = [];
// Every playlist, and every genre that has songs: read once each time the form opens.
let fmOptions = {};
function fmLoadOptions(kind) {
  const id = encodeURIComponent(user.user_id);
  const path = kind === "playlist"
    ? `/Users/${id}/Items?${new URLSearchParams({ IncludeItemTypes: "Playlist", Recursive: "true", SortBy: "SortName" })}`
    : `/MusicGenres?${new URLSearchParams({ UserId: user.user_id, SortBy: "SortName", IncludeItemTypes: "Audio" })}`;
  fmOptions[kind] ||= api(path).then(page => (page.Items || []).map(o => ({ id: o.Id, name: o.Name || "", count: (kind === "playlist" ? o.ChildCount : o.SongCount) || 0 })), () => null);
  return fmOptions[kind];
}
function fmSearchPath(kind, term) {
  if (kind === "artist") return `/Artists?${new URLSearchParams({ SearchTerm: term, UserId: user.user_id, Limit: "20" })}`;
  return `/Users/${encodeURIComponent(user.user_id)}/Items?${new URLSearchParams({ SearchTerm: term, IncludeItemTypes: kind === "album" ? "MusicAlbum" : "Audio", Recursive: "true", Limit: "20" })}`;
}
function fmAddBlock(kind, source = null) {
  const about = FM_KIND[kind], node = el("section", "fm-block"), head = el("div", "fm-block-head"), count = el("span", "count dim small");
  const remove = el("button", "ghost", "Remove"); remove.type = "button"; remove.setAttribute("aria-label", `Remove ${about.title}`);
  head.append(el("h3", "", about.title), count, remove); node.append(head);
  const block = { kind, node, picks: new Map(), base: about.like || kind };
  remove.addEventListener("click", () => { fmBlocks = fmBlocks.filter(b => b !== block); node.remove(); });
  if (kind === "vibe") {
    const grid = el("div", "fm-grid"), sound = el("label", "wide", "Sound"), size = el("label", "", "Songs");
    const query = el("input"), songs = el("input");
    query.maxLength = 500; query.placeholder = "Describe it: late night jazz with soft saxophone"; query.value = source?.query || "";
    songs.type = "number"; songs.min = 5; songs.max = 200; songs.value = source?.size || 40;
    sound.append(query); size.append(songs); grid.append(sound, size); node.append(grid);
    if (source?.songs) count.textContent = `${source.songs} songs now`;
    block.focus = () => query.focus();
    block.source = () => {
      if (!query.value.trim()) { query.focus(); throw new Error("Describe the sound, or remove it."); }
      return { type: "vibe", query: query.value.trim(), size: Math.min(200, Math.max(5, Number(songs.value) || 40)), steering: source?.steering || [] };
    };
  } else {
    const names = Object.fromEntries((source?.picks || []).map(pick => [pick.id, pick.name]));
    for (const id of source?.ids || []) block.picks.set(id, names[id] || "");
    const label = el("label", "", about.ticks ? `Find ${about.one === "album" ? "an" : "a"} ${about.one} ` : `Search for ${/^[aeiou]/.test(about.one) ? "an" : "a"} ${about.one} `), find = el("input");
    find.type = "search"; find.maxLength = 200; label.append(el("span", "faint small", about.hint), find);
    const grid = el("div", "fm-grid"); label.className = "wide"; grid.append(label); node.append(grid);
    block.focus = () => find.focus();
    block.source = () => {
      if (!block.picks.size) { find.focus(); throw new Error(`${about.title}: ${about.ticks ? "tick" : "add"} at least one, or remove them.`); }
      if (block.picks.size > 50) throw new Error(`${about.title}: up to 50 at a time. Add another lot for more.`);
      if (about.like) return { type: "like", of: about.like, ids: [...block.picks.keys()], include: include.checked, size: Math.min(200, Math.max(5, Number(songs.value) || 40)) };
      return { type: kind, ids: [...block.picks.keys()] };
    };
    const include = el("input"), songs = el("input");
    if (about.like) {
      const size = el("label", "", "Songs"), own = el("label", "check");
      songs.type = "number"; songs.min = 5; songs.max = 200; songs.value = source?.size || 40;
      include.type = "checkbox"; include.checked = Boolean(source?.include);
      size.append(songs); own.append(include, ` Play the ${about.many} themselves too`);
      grid.append(size, own);
      if (source?.songs) count.textContent = `${source.songs} songs now`;
    }
    if (about.ticks) fmTicks(block, find, count); else fmSearch(block, find, count);
  }
  fmBlocks.push(block); $("fm-blocks").append(node);
  return block;
}
// A tick list (playlists, genres) with a box to narrow it down.
async function fmTicks(block, find, count) {
  const about = FM_KIND[block.kind], list = el("ul", "fm-checks"); list.setAttribute("aria-label", about.title);
  block.node.append(list); count.textContent = `Loading your ${about.many}…`;
  const options = await fmLoadOptions(block.base);
  if (!options) { count.textContent = `Your ${about.many} couldn't be loaded.`; return; }
  const had = new Set(block.picks.keys());
  const said = () => {
    const chosen = block.picks.size, songs = options.filter(o => block.picks.has(o.id)).reduce((sum, o) => sum + o.count, 0);
    count.textContent = !options.length && !chosen ? `There are no ${about.many} in Jellyfin yet.` : chosen ? `${chosen} chosen${songs ? ` · ${songs} ${songs === 1 ? "song" : "songs"}` : ""}` : "None chosen yet";
  };
  const render = () => {
    const term = find.value.trim().toLowerCase();
    // One the station has that Jellyfin no longer lists stays, so it can be unticked.
    const gone = [...block.picks].filter(([id]) => !options.some(o => o.id === id)).map(([id, name]) => ({ id, name: name || "No longer in Jellyfin", gone: true }));
    // What the station already had comes first, so it is in sight when changing it.
    const shown = [...gone, ...options.filter(o => had.has(o.id)), ...options.filter(o => !had.has(o.id))].filter(o => o.gone || !term || o.name.toLowerCase().includes(term));
    list.replaceChildren(...shown.map(option => {
      const li = el("li", option.gone ? "gone" : ""), label = el("label"), box = el("input");
      box.type = "checkbox"; box.checked = block.picks.has(option.id);
      box.addEventListener("change", () => { if (box.checked) block.picks.set(option.id, option.name); else block.picks.delete(option.id); said(); });
      label.append(box, el("span", "name", option.name));
      if (option.gone) label.append(el("span", "faint small", "gone")); else if (option.count) label.append(el("span", "faint small", String(option.count)));
      li.append(label); return li;
    }));
    if (!shown.length && options.length) list.append(el("li", "dim small", `No ${about.many} match that.`));
    said();
  };
  find.addEventListener("input", render); render();
}
// Search and add (artists, albums, songs): what is added shows as chips that come off again.
function fmSearch(block, find, count) {
  const about = FM_KIND[block.kind], results = el("ol", "fm-songs"), picked = el("ul", "fm-picked"); picked.setAttribute("aria-label", `${about.title} on this station`);
  block.node.append(results, picked);
  const render = () => {
    picked.replaceChildren(...[...block.picks].map(([id, name]) => {
      const li = el("li"), off = el("button");
      off.type = "button"; off.title = "Take off"; off.setAttribute("aria-label", `Take ${name || "it"} off`); off.append(icon("x"));
      off.addEventListener("click", () => { block.picks.delete(id); render(); });
      li.append(el("span", "", name || "No longer in Jellyfin"), off); return li;
    }));
    for (const b of results.querySelectorAll("button")) b.setAttribute("aria-pressed", String(block.picks.has(b.dataset.id)));
    count.textContent = block.picks.size ? `${block.picks.size} added` : "None added yet";
  };
  let timer;
  find.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const term = find.value.trim();
      if (!term) { results.replaceChildren(); return; }
      const page = await api(fmSearchPath(block.base, term)).catch(() => ({}));
      if (term !== find.value.trim()) return;  // an older answer
      const found = page.Items || [];
      results.replaceChildren(...found.map(item => {
        const by = block.base === "album" ? item.AlbumArtist : block.base === "song" ? item.Artists?.join(", ") : "";
        const name = [item.Name, by].filter(Boolean).join(" · ");
        const li = el("li"), b = el("button", "", name);
        b.type = "button"; b.dataset.id = item.Id;
        b.prepend(cover(block.base === "song" ? trackImage(item) : item.ImageTags?.Primary ? item.Id : null, 48));
        b.addEventListener("click", () => { if (block.picks.has(item.Id)) block.picks.delete(item.Id); else block.picks.set(item.Id, name); render(); });
        li.append(b); return li;
      }));
      if (!found.length) results.replaceChildren(el("li", "dim small", `No ${about.many} match that.`));
      render();
    }, 250);
  });
  render();
}
$("fm-add").closest(".fm-add").addEventListener("click", event => {
  const add = event.target.closest("[data-add]"); if (!add) return;
  const block = fmAddBlock(add.dataset.add); block.node.scrollIntoView({ block: "nearest", behavior: "smooth" }); block.focus();
});
function fmOpen(station = null, show = true) {
  fmEditing = station; fmOptions = {};
  $("fm-form-title").textContent = station ? `Change ${station.name}` : "New station";
  $("fm-save").textContent = station ? "Save" : "Put on air";
  $("fm-name").value = station?.name || ""; $("fm-frequency").value = station?.frequency || "";
  $("fm-description").value = station?.description || ""; $("fm-order").value = station?.order || "shuffle";
  $("fm-library").replaceChildren(...[...$("library").options].map(o => new Option(o.value ? o.text : "All libraries", o.value)));
  $("fm-library").value = station?.library_id || "";
  for (const [id, value] of [["fm-crossfade", station?.crossfade || 0], ["fm-talk-over", station?.talk_over || 0]]) {
    if (![...$(id).options].some(o => o.value === String(value))) $(id).append(new Option(`${value} seconds`, String(value)));
    $(id).value = String(value);
  }
  $("fm-talk-under").value = station?.talk_under || 35; $("fm-talk-under").dispatchEvent(new Event("input"));
  for (const option of [...$("fm-refresh").options]) if (option.dataset.own) option.remove();
  $("fm-refresh").value = String(station?.refresh_hours || (station && station.source !== "song" ? 0 : 24));
  if ($("fm-refresh").selectedIndex < 0) {  // set some other way: keep it
    const own = new Option(`Every ${station.refresh_hours} hours`, station.refresh_hours); own.dataset.own = "1";
    $("fm-refresh").append(own); $("fm-refresh").value = String(station.refresh_hours);
  }
  fmBlocks = []; $("fm-blocks").replaceChildren();
  for (const source of station?.sources || []) fmAddBlock(source.type === "like" ? `like_${source.of}` : source.type, source);
  fmBreaksForm(station);
  $("fm-form").hidden = !show; if (show) $("fm-name").focus();
}
$("fm-new").addEventListener("click", () => fmOpen());
$("fm-cancel").addEventListener("click", () => { $("fm-form").hidden = true; fmEditing = null; });
async function fmSave() {
  if (!$("fm-name").value.trim()) throw new Error("Give the station a name.");
  if (!fmBlocks.length) throw new Error("Add where the station's songs come from: a sound, playlists, artists, genres, albums or songs.");
  const body = { name: $("fm-name").value.trim(), frequency: $("fm-frequency").value.trim(),
    description: $("fm-description").value.trim(), order: $("fm-order").value, library_id: $("fm-library").value,
    crossfade: Number($("fm-crossfade").value), talk_fade: $("fm-talk-fade").value === "" || Number($("fm-talk-fade").value) < 0 ? null : Number($("fm-talk-fade").value), talk_over: Number($("fm-talk-over").value), talk_under: Number($("fm-talk-under").value),
    refresh_hours: Number($("fm-refresh").value), sources: fmBlocks.map(block => block.source()),
    ...fmBreaksBody() };
  const editing = fmEditing;
  const saved = await api(editing ? `/backend/v1/admin/fm/${editing.id}` : "/backend/v1/admin/fm",
    { method: editing ? "PUT" : "POST", body: JSON.stringify(body) });
  notice(editing ? `${saved.name}: saved.` : `${saved.name} is on air with ${saved.songs} ${saved.songs === 1 ? "song" : "songs"}.`);
  if (stPage) { stPage.station = saved; stPage.filled = false; if (desk && !desk.els.text?.value) desk = null; stationPageShow(); return; }
  // A new station: straight to its own page.
  $("fm-form").hidden = true; fmEditing = null;
  history.pushState(null, "", `/backend/fm/${saved.id}/show`); showView(); scrollTo(0, 0);
}
$("fm-form").addEventListener("submit", event => { event.preventDefault(); action($("fm-save"), fmSave); });
for (const save of document.querySelectorAll(".st-save")) save.addEventListener("click", () => action(save, fmSave));
// Where a station's songs come from, in plain words: "A sound · 2 playlists · Artists: A, B".
function fmFrom(station) {
  const sources = station.sources || [];
  if (sources.length === 1 && sources[0].type === "song" && sources[0].ids.length === 1) return "One song on a loop";
  return sources.map(source => {
    if (source.type === "vibe") return sources.length === 1 ? `From a sound: "${source.query}"` : `A sound: "${source.query}"`;
    if (source.type === "like") { const names = (source.picks || []).map(p => p.name).filter(Boolean); return `Sounds like ${names.length && names.length <= 3 ? names.join(", ") : `${source.ids.length} ${source.ids.length === 1 ? FM_KIND[source.of].one : FM_KIND[source.of].many}`}`; }
    const { one, many } = FM_KIND[source.type], names = (source.picks || []).map(p => p.name).filter(Boolean), n = source.ids.length;
    if (source.type === "song" || names.length !== n || n > 3 || sources.length > 3) return `${n} ${n === 1 ? one : many}`;
    return `${(n === 1 ? one : many).replace(/^./, c => c.toUpperCase())}: ${names.join(", ")}`;
  }).join(" · ");
}
// "3 hours", "2 days": how far apart two moments are, roughly.
function fmSpan(ms) {
  const minutes = Math.max(0, ms) / 60000;
  const [n, unit] = minutes < 90 ? [Math.max(1, Math.round(minutes)), "minute"] : minutes < 36 * 60 ? [Math.round(minutes / 60), "hour"] : [Math.round(minutes / 1440), "day"];
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}
const fmAgo = ms => ms < 90000 ? "just now" : `${fmSpan(ms)} ago`;
function fmRefreshLine(station, now) {
  if (station.source === "song") return "";
  const every = { 0: "Doesn't refresh by itself", 6: "Refreshes every 6 hours", 24: "Refreshes every day", 168: "Refreshes every week" }[station.refresh_hours] || `Refreshes every ${station.refresh_hours} hours`;
  const read = `songs last read ${fmAgo(now - station.read)}`;
  const next = station.next_refresh == null ? "" : station.next_refresh <= now ? " · due now" : ` · next in ${fmSpan(station.next_refresh - now)}`;
  return `${every} · ${read}${next}`;
}
let fmAIReady = Promise.resolve();
let fmTimer, fmStations = [], fmOnAir = {}, fmServerTime = 0;
async function fmListen(station) {
  const fresh = await api(`/backend/v1/fm/${station.id}`);
  await preview(fresh.now.item);
  audio.currentTime = Math.max(0, (fresh.server_time - fresh.now.start) / 1000);
}
// Show the stations whose words hold every word typed, in any order.
$("fm-talk-under").addEventListener("input", () => setText("fm-talk-under-says", `${$("fm-talk-under").value}%`));
$("fm-sort").value = localStorage.getItem("fm-sort") || "listeners";
if (!$("fm-sort").value) $("fm-sort").value = "listeners";
$("fm-sort").addEventListener("change", () => { localStorage.setItem("fm-sort", $("fm-sort").value); if (fmLast) stationsShow(...fmLast); });
let fmLast = null;
function fmFilter() {
  const words = $("fm-search").value.toLowerCase().split(/\s+/).filter(Boolean);
  let shown = 0;
  for (const li of $("fm-stations").children) {
    setHidden(li, !words.every(w => li.dataset.find.includes(w)));
    if (!li.hidden) shown++;
  }
  setHidden("fm-none", shown > 0 || !$("fm-stations").children.length);
}
$("fm-search").addEventListener("input", fmFilter);
$("fm-search").addEventListener("keydown", e => { if (e.key === "Escape") { e.target.value = ""; fmFilter(); } });
async function loadStations() {
  clearTimeout(fmTimer);
  if (stPage) return;  // a station's own page reads only that station
  fmAIReady = loadAI().catch(error => notice(error.message, true));
  let settings, live;
  try {
    [settings, live] = await Promise.all([api("/backend/v1/admin/fm"), api("/backend/v1/fm")]);
  } catch (error) { notice(error.message, true); return; }
  stationsShow(settings, live);
  // While the socket is down, "on air" is read again when the first of those songs ends,
  // while this page is showing. With the socket, the server says when it changed.
  const ends = live.stations.map(s => s.now.start + s.now.seconds * 1000 - live.server_time).filter(ms => ms > 0);
  if (ends.length && !dashLive()) fmTimer = setTimeout(() => { if (!document.querySelector('.view[data-view="fm"]').hidden && !document.hidden && !dashLive()) loadStations(); }, Math.min(...ends) + 1000);
}
// The list of stations, each card made again only when what it shows changed; the time left
// of the song on air counts down by itself (stationsTick).
function stationsShow(settings, live) {
  fmLast = [settings, live];
  const onAir = Object.fromEntries(live.stations.map(s => [s.id, s]));
  setHidden("fm-empty", settings.stations.length > 0);
  fmStations = settings.stations; fmOnAir = onAir; fmServerTime = settings.server_time;
  setHidden($("fm-search").closest(".fm-search"), settings.stations.length < 2);
  const list = $("fm-stations");
  const old = new Map([...list.children].map(li => [li.dataset.station, li]));
  // The order: the most listened to first (then up the dial), up the dial, or by name.
  const order = $("fm-sort").value, dial = s => { const n = parseFloat(s.frequency); return Number.isFinite(n) ? n : Infinity; };
  const sorted = [...settings.stations].map((s, n) => [s, n]).sort(([a, i], [b, j]) =>
    (order === "name" ? a.name.localeCompare(b.name, undefined, { sensitivity: "base", numeric: true })
      : order === "listeners" ? (b.listeners || 0) - (a.listeners || 0) : 0) || dial(a) - dial(b) || i - j).map(([s]) => s);
  place(list, sorted.map(station => {
    const now = onAir[station.id]?.now;
    const refreshes = fmRefreshLine(station, settings.server_time);
    const failed = station.refresh_error ? `The last refresh, ${fmAgo(settings.server_time - station.refresh_failed)}, couldn't read everything; what it couldn't read kept the songs it had. ${station.refresh_error}` : "";
    // Only what the card shows: a song's play counts and the like don't redraw it.
    const sig = JSON.stringify([station, now && [now.item.Id, now.item.Name, now.item.Artists, trackImage(now.item), now.start, now.seconds], refreshes, failed]);
    let li = old.get(station.id);
    if (!li || li._sig !== sig) {
      const made = stationCard(station, onAir[station.id], refreshes, failed); made._sig = sig;
      if (li) li.replaceWith(made);  // in its place: the cards around it don't move
      li = made;
    }
    // When the song on air ends, in this computer's time.
    li._ends = now ? Date.now() + (now.start + now.seconds * 1000 - onAir[station.id].server_time) : null;
    stationTickOne(li);
    return li;
  }));
  fmFilter();
}
function stationCard(station, live, refreshes, failed) {
  const li = el("li", "fm-station"); li.dataset.station = station.id;
  // What the search box matches: the station's name, number and description, what it is
  // made of, and the song on air.
  const playing = live?.now?.item;
  li.dataset.find = [station.name, station.frequency, station.description, fmFrom(station),
    playing?.Name, ...(playing?.Artists || [])].filter(Boolean).join(" ").toLowerCase();
  const info = el("div");
  info.append(el("h3", "", station.name));
  const order = station.songs === 1 ? "" : station.order === "in_order" ? " · in order" : " · shuffled";
  info.append(el("p", "dim small", `${fmFrom(station)} · ${station.songs} ${station.songs === 1 ? "song" : "songs"}, ${duration(station.seconds)}${order}`));
  if (station.description) info.append(el("p", "faint small", station.description));
  const extras = [station.rj?.enabled && `${/^(rj|dj)\b/i.test(station.rj.name) ? station.rj.name : `RJ ${station.rj.name || ""}`.trim()} talks after every ${station.rj.every === 1 ? "song" : `${station.rj.every} songs`}`,
    station.ads?.enabled && `${station.ads.per_break === 1 ? "an ad" : `${station.ads.per_break} ads`} after every ${station.ads.every} songs`].filter(Boolean);
  if (extras.length) info.append(el("p", "faint small", extras.join(" · ")));
  if (refreshes) info.append(el("p", "faint small", refreshes));
  if (failed) info.append(el("p", "small refresh-failed", failed));
  const now = live?.now;
  if (now) {
    const row = el("div", "on-air");
    const text = el("span", "small", `On air: ${now.item.Name}${now.item.Artists?.length ? ` · ${now.item.Artists.join(", ")}` : ""} · `);
    li._left = el("span", "", ""); text.append(li._left, " left");
    row.append(cover(trackImage(now.item), 72), text);
    info.append(row);
  }
  const actions = el("div", "row-actions");
  if (now) actions.append(button("Listen", () => fmListen(station)));
  const open = el("a", "st-open", "Open studio"); open.href = `/backend/fm/${station.id}`;
  actions.append(open);
  info.append(el("span", `fm-listening${station.listeners ? " on" : ""}`, station.listeners === 1 ? "1 device listening" : `${station.listeners || 0} devices listening`));
  li.append(el("span", "fm-dial", station.frequency || "FM"), info, actions);
  // The whole card opens the station's page.
  li.addEventListener("click", event => { if (!event.target.closest("button, a")) open.click(); });
  return li;
}
function stationTickOne(li) {
  if (li._left && li._ends != null) setText(li._left, clock(Math.max(0, (li._ends - Date.now()) / 1000)));
}
setInterval(() => { if (!document.hidden && !$("fm-stations").closest(".view").hidden) for (const li of $("fm-stations").children) stationTickOne(li); }, 1000);

// ------------------------------------------------------------ A station's own page
// Everything about one station: on air (the desk and the schedule), its hosts and show, its
// ads and news, its music and jingles, its songs. The settings are the station form's parts,
// moved into the tabs while the page is open; Save on any tab saves them all.
let stPage = null;  // {id, tab, filled, station}
const ST_TITLE = document.title;
function stationRoute() {
  const at = stationInPath();
  if (!at) {
    stationPageClose();
    // With the socket up, the list comes from it (dashSubscribe, from showView).
    if (dashLive() && $("fm-stations").children.length) fmAIReady = loadAI().catch(error => notice(error.message, true));
    else loadStations();
    return;
  }
  if (stPage?.id !== at.id) { stationPageClose(); stPage = { id: at.id, tab: at.tab, filled: false, station: null }; }
  stPage.tab = at.tab;
  const view = $("st-page").closest(".view");
  view.classList.add("station-open"); $("st-page").hidden = false;
  stationTab();
  if (stPage.station) { stationLive(); return; }
  // Only this station is read: quick, however many stations there are.
  const page = stPage;
  if (!fmAI) fmAIReady = loadAI().catch(error => notice(error.message, true));
  api(`/backend/v1/admin/fm/${page.id}/rundown`).then(plan => {
    if (stPage !== page) return;
    page.station = plan.station; page.plan = plan; stationPageShow();
  }, error => { notice(error.message, true); history.replaceState(null, "", "/backend/fm"); showView(); });
}
function stationPageClose() {
  if (!stPage) return;
  stPage = null; desk = null; stationSocket(); clearTimeout(musicTimer); document.title = ST_TITLE;
  const view = $("st-page").closest(".view");
  view.classList.remove("station-open"); $("st-page").hidden = true;
  // The form's parts and the panels go back where they live.
  for (const part of document.querySelectorAll("[data-part]")) if (part._home) part._home.replaceWith(part), part._home = null;
  $("fm-form").hidden = true; fmEditing = null;
  for (const id of ["fm-spots", "fm-beds"]) { $(id).hidden = true; $("fm-ai").after($(id)); }
  adStation = null; bedsStation = null; $("st-live").replaceChildren();
}
function stationTab() {
  for (const tab of $("st-tabs").children) tab.setAttribute("aria-selected", String(tab.dataset.tab === stPage.tab));
  for (const section of document.querySelectorAll(".st-tab")) section.hidden = section.dataset.tab !== stPage.tab;
}
$("st-tabs").addEventListener("click", event => {
  const tab = event.target.closest("[data-tab]"); if (!tab || !stPage) return;
  history.pushState(null, "", `/backend/fm/${stPage.id}${tab.dataset.tab === "live" ? "" : `/${tab.dataset.tab}`}`);
  stPage.tab = tab.dataset.tab; stationTab();
});
// Called whenever the stations are read: the header always, the rest when first opened or saved.
function stationPageShow() {
  const station = stPage.station;
  document.title = `${station.name} · MĒDU FM`;
  $("st-dial").textContent = station.frequency || "FM"; $("st-name").textContent = station.name;
  $("st-desc").textContent = station.description || ""; $("st-desc").hidden = !station.description;
  const order = station.songs === 1 ? "" : station.order === "in_order" ? " · in order" : " · shuffled";
  $("st-from").textContent = `${fmFrom(station)} · ${station.songs} ${station.songs === 1 ? "song" : "songs"}, ${duration(station.seconds)}${order}`;
  const actions = [button("Listen", () => fmListen(station))];
  if (station.rj?.enabled) actions.push(button("Hear the RJ", async () => {
    notice("Writing and speaking a link…");
    const said = await api(`/backend/v1/admin/fm/${station.id}/sample`, { method: "POST", body: "{}" });
    notice(`${station.rj.name || "The RJ"}: "${said.text}"`);
    await hear(said.audio, station.rj.name || "RJ", station.name);
  }));
  $("st-actions").replaceChildren(...actions);
  const refreshes = fmRefreshLine(station, Date.now() - (desk?.shift || 0));
  $("st-refresh").textContent = [refreshes, station.refresh_error && `The last refresh couldn't read everything: ${station.refresh_error}`].filter(Boolean).join(" · ");
  stationLive();
  if (stPage.filled) return;
  stPage.filled = true;
  stationFill(station);
}
async function stationFill(station) {
  await fmAIReady;  // the voices and moods its settings offer
  if (stPage?.id !== station.id) return;
  // The station form's parts, in the tabs.
  fmOpen(station, false);
  for (const part of document.querySelectorAll("[data-part]")) {
    if (!part._home) { part._home = document.createComment(part.dataset.part); part.replaceWith(part._home); }
    $(`st-${part.dataset.part}`).append(part);
  }
  // The ads and news it plays, and its talk-over music.
  adStation = null; bedsStation = null; $("fm-spots").hidden = true;
  loadStationAds().catch(error => notice(error.message, true));
}
function stationLive() {
  if (!desk || desk.station.id !== stPage.id) deskBuild(stPage.station); else desk.station = stPage.station;
  if (stPage.plan && !desk.plan) deskUpdate(stPage.plan);
  stationSocket();
}
$("st-reread").addEventListener("click", () => action($("st-reread"), async () => {
  const saved = await api(`/backend/v1/admin/fm/${stPage.id}/refresh`, { method: "POST" });
  notice(`${saved.name}: ${saved.songs} ${saved.songs === 1 ? "song" : "songs"}.${saved.refresh_error ? ` Some couldn't be read again. ${saved.refresh_error}` : ""}`, Boolean(saved.refresh_error));
  stPage.station = saved; stationPageShow();
}));
$("st-delete").addEventListener("click", () => action($("st-delete"), async () => {
  const station = stPage.station;
  if (!confirm(`Take ${station.name} off air for good? Its ads and jingles are deleted too.`)) return;
  await api(`/backend/v1/admin/fm/${station.id}`, { method: "DELETE" });
  history.pushState(null, "", "/backend/fm"); showView();
}));

// ------------------------------------------------------------ MĒDU FM: RJ, ads, schedule
let fmAI = null, fmAdList = [], adStation = null;
// Audio from the backend (it needs the sign-in header), in the preview player.
async function hear(url, title, artist = "") {
  const response = await fetch(url, { headers: { Authorization: authorization() } });
  if (!response.ok) throw new Error("That audio can't be played yet.");
  audio.src = URL.createObjectURL(await response.blob());
  playing = { Id: "", Name: title };
  $("pb-title").textContent = title; $("pb-artist").textContent = artist;
  $("pb-art").hidden = true; $("playerbar").hidden = false;
  try { await audio.play(); } finally { syncPlayer(); }
}
function fillSelect(node, entries, value) {
  node.replaceChildren(...entries.map(([v, label]) => new Option(label, v)));
  if (value != null) node.value = value;
}
function voiceOptions(empty) {
  const ready = (fmAI?.voices || []).filter(v => v.ready);
  return [["", ready.length ? empty : "Make a voice first (AI & voices)"], ...ready.map(v => [v.id, v.name])];
}
let fmBeds = {};
// An edit form opens inside the row being edited (a new one: at the top of its list), and
// stays there when the list is drawn again.
function shopPlace(shop, list, key) {
  const host = key && [...list.children].find(li => li.dataset.key === key);
  if (host) host.append(shop); else list.before(shop);
  shop.dataset.at = key || ""; shop.dataset.list = list.id; shop.classList.add("inline");
}
function listDraw(list, shops, rows) {
  // Out of the rows about to go: a form inside one, closed or not, would go with it.
  const inside = shops.map(id => $(id)).filter(shop => shop && list.contains(shop));
  for (const shop of inside) list.before(shop);
  const open = inside.filter(shop => !shop.hidden && shop.dataset.list === list.id);
  list.replaceChildren(...rows);
  for (const shop of open) shopPlace(shop, list, shop.dataset.at);
}
async function loadAI() {
  fmAI = await api("/backend/v1/admin/fm/ai");
  fmBeds = (await api("/backend/v1/admin/fm/beds")).moods;
  const ai = fmAI;
  $("ai-llm-url").value = ai.llm.url; $("ai-llm-model").value = ai.llm.model;
  $("ai-llm-key").value = ""; $("ai-llm-key-state").textContent = ai.llm.key_set ? "A key is saved. Leave this empty to keep it." : "";
  $("ai-comfy-url").value = ai.comfyui.url; $("ai-comfy-keep").checked = ai.comfyui.keep_loaded !== false;
  fillSelect($("ai-comfy-engine"), Object.entries(ai.engines).map(([k, e]) => [k, e.label]), ai.comfyui.engine || "qwen");
  setHidden("ai-comfy-engine-all", !["voxcpm", "qwen", "chatterbox", "chatterbox_turbo"].includes($("ai-comfy-engine").value));
  $("ai-search-provider").value = ai.search.provider; $("ai-search-url").value = ai.search.url;
  $("ai-search-key").value = ""; $("ai-search-key-state").textContent = ai.search.key_set ? "A key is saved. Leave this empty to keep it." : "";
  searchRows();
  const languages = ai.languages.map(l => [l, l]);
  if (!$("voice-engine").options.length) {
    fillSelect($("voice-engine"), Object.entries(ai.engines).map(([k, e]) => [k, e.label]), "qwen");
    fillSelect($("voice-language"), languages, "English");
  }
  listDraw($("fm-voices"), ["voice-shop"], ai.voices.map(voice => {
    const li = el("li", "fm-voice"); li.dataset.key = voice.id;
    const info = el("div");
    info.append(el("b", "", voice.name), el("p", "faint small", `${ai.engines[voice.engine]?.label || voice.engine} · ${voice.description}`));
    if (!voice.ready) info.append(el("p", "small refresh-failed", voice.error || "Not made yet"));
    const actions = el("div", "row-actions");
    if (voice.ready) actions.append(button("Play", () => hear(`/backend/v1/admin/fm/voices/${voice.id}/audio`, voice.name, "Voice sample")));
    actions.append(button("Edit", () => voiceShop(voice)));
    actions.append(button("Duplicate", async () => {
      const copy = await api(`/backend/v1/admin/fm/voices/${voice.id}/duplicate`, { method: "POST" });
      await loadAI(); notice(`${copy.name} made. Press Edit to change it.`);
    }));
    actions.append(button("Delete", async () => {
      if (!confirm(`Delete the voice ${voice.name}?`)) return;
      await api(`/backend/v1/admin/fm/voices/${voice.id}`, { method: "DELETE" }); await loadAI();
    }));
    li.append(info, actions); return li;
  }));
  if (!ai.voices.length) $("fm-voices").append(el("li", "faint small", "No voices yet."));
  rjList();
  loadFound();
  loadCast();
  fillSelect($("spot-voice"), voiceOptions("The station's ad voice"), $("spot-voice").value);
  if (!$("spot-language").options.length) fillSelect($("spot-language"), [["", "The station's language"], ...languages], "");
}
// The ready-made RJ cast.
async function loadCast() {
  const { cast } = await api("/backend/v1/admin/fm/voices/cast");
  listDraw($("fm-cast"), ["voice-shop"], cast.map(c => {
    const li = el("li", "fm-voice"); li.dataset.key = c.key;
    const info = el("div");
    info.append(el("b", "", `${c.name} · ${c.role}`), el("p", "faint small", c.description));
    const actions = el("div", "row-actions");
    if (c.voice_id) actions.append(button("Play", () => hear(`/backend/v1/admin/fm/voices/${c.voice_id}/audio`, c.name, c.role)));
    // Opens the workshop filled in with this RJ: nothing is made or saved until you say so.
    actions.append(button(c.voice_id ? "Edit" : "Add voice", () => {
      const made = c.voice_id && fmAI.voices.find(v => v.id === c.voice_id);
      voiceShop(made || null, made ? null : [$("fm-cast"), c.key]);
      if (!made) {
        voiceCast = c.key; voiceTakes();
        $("voice-form-title").textContent = `Add ${c.name} · ${c.role}`;
        $("voice-name").value = c.name; $("voice-description").value = c.description; $("voice-text").value = c.text || "";
        setText("voice-state", "Change anything you like, then Generate to hear them. Nothing is saved until you press Save.");
      }
    }));
    li.append(info, actions); return li;
  }));
}
function searchRows() {
  const provider = $("ai-search-provider").value;
  $("ai-search-url-row").hidden = !["searxng", "navigator"].includes(provider); $("ai-search-key-row").hidden = !["brave", "navigator"].includes(provider);
  $("ai-search-url-label").textContent = provider === "navigator" ? "Navigator address" : "SearXNG address";
  $("ai-search-key-label").textContent = provider === "navigator" ? "Navigator API key" : "Brave API key";
}
$("ai-search-provider").addEventListener("change", searchRows);
$("fm-spots-close").addEventListener("click", () => { $("fm-spots").hidden = true; adStation = null; });
// Ads and news are made on their own (the Ads & news page) and any station can play them.
// The panel that lists and makes them lives on that page.
const AD_LIBRARY = { id: "", library: true, name: "", rj: {} }, BED_LIBRARY = { library: true, name: "", rj: {} };
const AD_BASE = "/backend/v1/admin/fm/ads";
async function openStationAds(li, station) {
  const panel = $("fm-spots");
  adStation = station; li.append(panel); panel.hidden = false;
  $("fm-spots-title").textContent = "Your ads & news"; $("fm-spots-close").hidden = true;
  adClose(); await loadStationAds();
}
async function loadStationAds() {
  fmAdList = (await api(AD_BASE)).ads;
  adsSig = ""; if (adStation) adsRefresh(); deskPlay(); adPoll(); stationPicks();
}
const adPath = (ad, rest = "") => `${AD_BASE}/${ad.id}${rest}`;
// The ads a station plays in its breaks: ticked from all there are.
function stationPicks() {
  const box = $("st-picks"), station = stPage?.station;
  if (!box || !station) return;
  const list = el("ul", "takes");
  for (const ad of fmAdList) {
    const li = el("li", ""), about = el("label", "take-about pick");
    const tick = el("input"); tick.type = "checkbox"; tick.checked = fmAdIds.includes(ad.id);
    tick.addEventListener("change", () => { fmAdIds = tick.checked ? [...new Set([...fmAdIds, ad.id])] : fmAdIds.filter(id => id !== ad.id); notice("Press Save to put the change on air."); });
    const text = el("span", ""); text.append(el("b", "", ad.name), el("span", "faint small", ` ${ad.spot === "news" ? "News" : "Ad"}${ad.status === "ready" ? ` · ${Math.round(ad.length)}s` : " · not made yet"}${ad.enabled ? "" : " · turned off"}`));
    about.append(tick, text);
    const actions = el("div", "row-actions");
    if (ad.status === "ready") actions.append(button("Play", () => hear(adPath(ad, "/audio"), ad.name, ad.spot === "news" ? "News" : "Ad")));
    li.append(about, actions); list.append(li);
  }
  const head = el("p", "small"); head.append(el("b", "", "The ads and news this station plays"), el("span", "faint", " in its breaks. Any of them can also be put on air by hand from the studio. "));
  const more = el("a", "", fmAdList.length ? "Make or change ads" : "Make your first ad"); more.href = "/backend/ads"; head.append(more);
  box.replaceChildren(head, list);
  if (!fmAdList.length) list.append(el("li", "faint small", "No ads or news yet."));
}
$("ai-save").addEventListener("click", event => action(event.currentTarget, async () => {
  const body = {
    llm: { url: $("ai-llm-url").value.trim(), model: $("ai-llm-model").value.trim(), key: $("ai-llm-key").value.trim() },
    comfyui: { url: $("ai-comfy-url").value.trim(), keep_loaded: $("ai-comfy-keep").checked, engine: $("ai-comfy-engine").value },
    search: { provider: $("ai-search-provider").value, url: $("ai-search-url").value.trim(), key: $("ai-search-key").value.trim() } };
  await api("/backend/v1/admin/fm/ai", { method: "PUT", body: JSON.stringify(body) });
  await loadAI(); notice("Saved.");
}));
$("ai-check").addEventListener("click", event => action(event.currentTarget, async () => {
  const check = await api("/backend/v1/admin/fm/ai/check", { method: "POST" });
  const box = $("ai-check-result"); box.replaceChildren(); box.hidden = false;
  const line = (ok, title, text) => { const p = el("p", ok ? "small ok" : "small refresh-failed"); p.append(el("b", "", `${ok ? "✓" : "✗"} ${title}: `), text); box.append(p); };
  const llm = check.llm;
  line(llm.ok, "Language model", llm.ok ? `answered in ${llm.seconds}s` : llm.error);
  if (llm.models) fillSelect($("ai-llm-models"), llm.models.map(m => [m, m]));
  const comfy = check.comfyui;
  line(comfy.ok, "ComfyUI", comfy.ok ? "reached" : comfy.error);
  if (comfy.ok) {
    const list = el("ul", "engines");
    for (const engine of comfy.engines) {
      const li = el("li", "small");
      li.append(el("b", "", `${engine.ready ? "✓" : "–"} ${engine.label}${engine.id === comfy.recommended ? " (recommended)" : ""}`),
        el("span", "faint", engine.ready ? ` · ${engine.about}` : ` · not in this ComfyUI (needs ${engine.missing.join(", ")})`));
      list.append(li);
    }
    for (const other of comfy.others) list.append(el("li", "small faint", `Also there: ${other}`));
    box.append(list);
  }
  line(check.search.ok, "Web search", check.search.ok ? `${check.search.results} results for a test search` : check.search.error);
}));
// The voice workshop: generate a take, listen, change, generate again, then save.
let voiceEdit = null, voiceCast = "";
const VOICE_START = "A warm, upbeat FM radio host in their late twenties, smiling while they talk, energetic but smooth, clear studio microphone, lively radio delivery.";
// What the connections offer right now, read from them: the language model server's models
// (the Model field completes from them) and the speech models ComfyUI has.
let fmFound = null;
async function loadFound() {
  try { fmFound = await api("/backend/v1/admin/fm/ai/found"); } catch { return; }
  const { llm, comfyui } = fmFound;
  fillSelect($("ai-llm-models"), llm.models.map(m => [m, m]));
  setText("ai-llm-found", llm.error ? (fmAI.llm.url ? "The server's models couldn't be read. Check the address." : "")
    : llm.models.length ? `${llm.models.length} model${llm.models.length === 1 ? "" : "s"} found on the server. Start typing to pick one.` : "The server lists no models.");
  const ready = comfyui.engines.filter(e => e.ready);
  setText("ai-comfy-found", comfyui.error ? (fmAI.comfyui.url ? "ComfyUI couldn't be reached. Check the address." : "")
    : ready.length ? `Speech models found in this ComfyUI: ${[...ready.map(e => e.label), ...comfyui.others].join("; ")}.` : "This ComfyUI has no speech model MĒDU can use yet.");
  voiceEngines();
}
// The voice models to pick from: the ones this ComfyUI really has (the rest are greyed out).
let voiceHow = "design";
function voiceEngines() {
  const select = $("voice-engine"), chosen = select.value;
  const found = fmFound && !fmFound.comfyui.error ? fmFound.comfyui : null;
  const options = Object.entries(fmAI?.engines || {}).filter(([id]) => voiceHow !== "clone" || id !== "indic_parler").map(([id, e]) => {
    const here = !found || found.engines.find(x => x.id === id)?.ready;
    const option = new Option(here ? e.label : `${e.label} (not in your ComfyUI)`, id);
    option.disabled = !here;
    return option;
  });
  select.replaceChildren(...options);
  const usable = options.filter(o => !o.disabled).map(o => o.value);
  const mine = fmAI?.comfyui?.engine || "qwen";
  select.value = usable.includes(chosen) ? chosen : usable.includes(mine) ? mine : usable.includes(found?.recommended) ? found.recommended : usable[0] || chosen;
  setText("voice-engine-about", fmAI?.engines?.[select.value]?.about || "");
}
$("voice-engine").addEventListener("change", () => setText("voice-engine-about", fmAI?.engines?.[$("voice-engine").value]?.about || ""));
function voiceMode(how) {
  voiceHow = how;
  for (const tab of $("voice-how").children) tab.setAttribute("aria-selected", String(tab.dataset.how === how));
  $("voice-design").hidden = how !== "design"; $("voice-clone").hidden = how !== "clone";
  setText($("voice-generate"), how === "clone" ? "Clone this recording" : "Generate");
  setText("voice-state", how === "clone" ? "The recording becomes the voice. It takes a few seconds." : "Takes from a few seconds to two minutes.");
  voiceEngines();
}
$("voice-how").addEventListener("click", event => { const tab = event.target.closest("[data-how]"); if (tab) voiceMode(tab.dataset.how); });
async function voiceClone() {
  const file = $("voice-file").files[0];
  if (!file) { $("voice-file").focus(); throw new Error("Choose a recording first."); }
  if (file.size > 50 * 1024 * 1024) throw new Error("That file is too big: 50 MB at most.");
  setText("voice-state", "Sending the recording…");
  const query = new URLSearchParams({ said: $("voice-said").value.trim(), engine: $("voice-engine").value, language: $("voice-language").value, of: voiceOf() });
  const response = await fetch(`/backend/v1/admin/fm/voices/clone?${query}`, { method: "POST", body: file, headers: { Authorization: authorization(), "Content-Type": "application/octet-stream" } });
  if (!response.ok) { setText("voice-state", "That didn't work."); throw new Error((await response.json().catch(() => ({}))).detail || "The recording couldn't be used."); }
  const take = await response.json();
  voiceFresh = take.id; voiceAll = false; await voiceTakes(take.id);
  setText("voice-state", "It is the first take below. Type a line and press Say it to hear the clone speak; save it when it sounds right.");
}
function voiceShop(voice, where) {
  shopPlace($("voice-shop"), ...(where || [$("fm-voices"), voice?.id || ""]));
  voiceEdit = voice || null; voiceCast = ""; voiceAll = false; voiceFresh = "";
  $("voice-shop").hidden = false;
  $("voice-form-title").textContent = voice ? `Edit ${voice.name}` : "New voice";
  $("voice-name").value = voice?.name || ""; $("voice-description").value = voice?.description || VOICE_START;
  $("voice-engine").value = voice?.engine || fmAI?.comfyui?.engine || "qwen"; $("voice-language").value = voice?.language || "English";
  $("voice-text").value = ""; $("voice-line").value = "";
  $("voice-take").hidden = true; $("voice-rename").hidden = !voice;
  $("voice-state").textContent = voice ? "Generate to hear the change. The voice on air stays as it is until you save." : "Takes from a few seconds to two minutes.";
  voiceMode("design"); voiceTakes(); $("voice-file").value = ""; $("voice-said").value = "";
  if (voice) setText("voice-state", "Generate to hear the change. The voice on air stays as it is until you save.");
  if (voice?.engine) { $("voice-engine").value = voice.engine; setText("voice-engine-about", fmAI?.engines?.[voice.engine]?.about || ""); }
  $("voice-shop").scrollIntoView({ behavior: "smooth", block: "nearest" });
  (voice ? $("voice-description") : $("voice-name")).focus();
}
// Every take generated is kept (the last 30 for each voice), each with its own player, to
// hear again and choose between. A voice being changed, a ready-made RJ being added and a
// new voice each have their own; "All voices" lists every take, tagged with where it is from.
const voiceOf = () => voiceEdit?.id || voiceCast || "";
let voiceAll = false, voiceFresh = "";
const takeSounds = new Map();  // take id -> object URL of its audio, fetched once
async function takeSound(take) {
  if (!takeSounds.has(take.id)) {
    const response = await fetch(`/backend/v1/admin/fm/voices/${take.id}/audio`, { headers: { Authorization: authorization() } });
    if (!response.ok) throw new Error("That take couldn't be read.");
    takeSounds.set(take.id, URL.createObjectURL(await response.blob()));
  }
  return takeSounds.get(take.id);
}
async function voiceSaveTake(take) {
  const name = $("voice-name").value.trim();
  if (!name) { $("voice-name").focus(); throw new Error("Give the voice a name."); }
  const saved = await api("/backend/v1/admin/fm/voices/keep", { method: "POST", body: JSON.stringify({ take: take.id, name, ...(voiceEdit ? { into: voiceEdit.id } : voiceCast ? { cast: voiceCast } : {}) }) });
  voiceShopClose(); await loadAI(); notice(`${saved.name} is saved.`);
}
async function voiceTakes(play = "") {
  const of = voiceOf(), all = voiceAll;
  let data;
  try { data = await api(`/backend/v1/admin/fm/voices/takes?${all ? "all=true" : `of=${of}`}`); } catch { return; }
  if (of !== voiceOf() || all !== voiceAll || $("voice-shop").hidden) return;  // another form is open by now
  for (const tab of $("voice-takes-which").children) tab.setAttribute("aria-selected", String((tab.dataset.which === "all") === all));
  const whose = voiceEdit?.name || $("voice-name").value.trim() || "this voice";
  $("voice-takes-which").firstElementChild.textContent = voiceEdit ? `${voiceEdit.name}'s` : "This voice";
  setText("voice-take-title", all ? "Takes of every voice" : `Takes for ${whose}`);
  setText("voice-history-note", data.takes.length ? `${data.takes.length}, newest first. The last ${data.kept} of each voice are kept.` : "");
  setHidden("voice-takes-none", data.takes.length > 0);
  $("voice-take").hidden = false;
  const saveAs = voiceEdit ? `Save as ${voiceEdit.name}'s voice` : "Save as the voice";
  $("voice-takes").replaceChildren(...data.takes.map(take => {
    const li = el("li", take.id === voiceFresh ? "new" : "");
    const when = new Date(take.created);
    const made = `${when.toLocaleDateString([], { day: "numeric", month: "short" })}, ${when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    const about = el("div", "take-about"), title = el("b", "");
    if (take.id === voiceFresh) title.append(el("span", "take-tag fresh", "New"));
    if (all) title.append(el("span", "take-tag", `From: ${take.from}`));
    title.append(`${take.cloned ? "Cloned" : "Designed"} · ${made}`);
    about.append(title, el("span", "faint small", `${fmAI?.engines?.[take.engine]?.label || take.engine} · ${take.language}`),
      el("p", "faint small", take.cloned ? (take.text ? `Recording: "${take.text}"` : "From a recording") : take.description || ""));
    const audio = el("audio"); audio.controls = true; audio.preload = "none";
    takeSound(take).then(url => { audio.src = url; if (play === take.id) audio.play().catch(() => {}); }).catch(() => {});
    // One at a time.
    audio.addEventListener("play", () => { for (const other of $("voice-takes").querySelectorAll("audio")) if (other !== audio) other.pause(); });
    const actions = el("div", "row-actions");
    const save = button(saveAs, () => voiceSaveTake(take)); save.classList.add("primary");
    actions.append(button("Say it", async () => {
      const text = $("voice-line").value.trim();
      if (!text) { $("voice-line").focus(); throw new Error("Type a line for it to say first."); }
      const response = await fetch(`/backend/v1/admin/fm/voices/${take.id}/say`, { method: "POST", body: JSON.stringify({ text }), headers: { Authorization: authorization(), "Content-Type": "application/json" } });
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || "That couldn't be said.");
      audio.src = URL.createObjectURL(await response.blob()); await audio.play().catch(() => {});
      audio.addEventListener("ended", async () => { audio.src = await takeSound(take); }, { once: true });  // back to the take itself
    }), save, button("Delete", async () => {
      await api(`/backend/v1/admin/fm/voices/takes/${take.id}`, { method: "DELETE" });
      takeSounds.delete(take.id); voiceTakes();
    }));
    li.append(about, actions, audio);
    return li;
  }));
}
$("voice-takes-which").addEventListener("click", event => { const tab = event.target.closest("[data-which]"); if (tab) { voiceAll = tab.dataset.which === "all"; voiceTakes(); } });
// The default voice model is saved as soon as it is picked; and every voice can be moved to it.
$("ai-comfy-engine").addEventListener("change", async () => {
  const engine = $("ai-comfy-engine").value;
  setHidden("ai-comfy-engine-all", !["voxcpm", "qwen", "chatterbox", "chatterbox_turbo"].includes(engine));
  try { fmAI = { ...fmAI, ...(await api("/backend/v1/admin/fm/ai", { method: "PUT", body: JSON.stringify({ comfyui: { url: fmAI.comfyui.url, keep_loaded: fmAI.comfyui.keep_loaded !== false, engine } }) })) }; notice(`New voices are made with ${fmAI.engines[engine].label}.`); }
  catch (error) { notice(error.message, true); }
});
$("ai-comfy-engine-all").addEventListener("click", event => action(event.currentTarget, async () => {
  const engine = $("ai-comfy-engine").value;
  const { changed } = await api("/backend/v1/admin/fm/voices/engine", { method: "POST", body: JSON.stringify({ engine }) });
  notice(changed ? `${changed} voice${changed === 1 ? "" : "s"} now speak${changed === 1 ? "s" : ""} with ${fmAI.engines[engine].label}.` : "Every voice already uses it.");
  loadAI();
}));
function voiceShopClose() { $("voice-shop").hidden = true; voiceEdit = null; for (const audio of $("voice-takes").querySelectorAll("audio")) audio.pause(); }
$("voice-new").addEventListener("click", () => voiceShop(null));
$("voice-cancel").addEventListener("click", voiceShopClose);
$("voice-generate").addEventListener("click", event => action(event.currentTarget, async () => {
  if (voiceHow === "clone") return voiceClone();
  const description = $("voice-description").value.trim(), text = $("voice-text").value.trim();
  if (description.length < 10) { $("voice-description").focus(); throw new Error("Describe the voice first."); }
  const started = Date.now();
  const tick = setInterval(() => { $("voice-state").textContent = `Designing the voice… ${Math.round((Date.now() - started) / 1000)} s`; }, 500);
  try {
    const take = await api("/backend/v1/admin/fm/voices/take", { method: "POST", body: JSON.stringify({ description, engine: $("voice-engine").value, language: $("voice-language").value, of: voiceOf(), ...(text ? { text } : {}) }) });
    $("voice-generate").textContent = "Generate again";
    $("voice-state").textContent = "It is the first take below. Change the description and generate again until you like one, then save it.";
    voiceFresh = take.id; voiceAll = false; await voiceTakes(take.id);
  } catch (error) { $("voice-state").textContent = "That didn't work."; throw error; }
  finally { clearInterval(tick); }
}));
$("voice-save-name").addEventListener("click", event => action(event.currentTarget, async () => {
  const name = $("voice-name").value.trim();
  if (!name) throw new Error("Give the voice a name.");
  await api(`/backend/v1/admin/fm/voices/${voiceEdit.id}`, { method: "PATCH", body: JSON.stringify({ name }) });
  voiceShopClose(); await loadAI(); notice("Renamed.");
}));

// ------------------------------------------------------------ RJs (made on their own)
// A name, a personality and a voice, heard before saving; stations pick from them.
let rjEdit = null;
function rjList() {
  const ai = fmAI, rjs = ai.rjs || [];
  setHidden($("rjw-none"), rjs.length > 0);
  listDraw($("fm-rjs"), ["rjw-shop"], rjs.map(rj => {
    const voice = ai.voices.find(v => v.id === rj.voice_id);
    const li = el("li", "fm-voice"); li.dataset.key = rj.id;
    const info = el("div");
    info.append(el("b", "", rj.name), el("p", "faint small", [ai.styles[rj.style] || rj.style, voice ? `voice: ${voice.name}` : "no voice yet", rj.language].join(" · ")));
    if (rj.persona) info.append(el("p", "small dim", rj.persona));
    const actions = el("div", "row-actions");
    if (voice?.ready) actions.append(button("Play", () => hear(`/backend/v1/admin/fm/voices/${voice.id}/audio`, rj.name, "RJ's voice")));
    actions.append(button("Edit", () => rjShop(rj)));
    actions.append(button("Duplicate", async () => {
      const copy = await api("/backend/v1/admin/fm/rjs", { method: "POST", body: JSON.stringify({ ...rjBody(rj), name: `${rj.name} copy`.slice(0, 60) }) });
      await loadAI(); notice(`${copy.name} made. Press Edit to change them.`);
    }));
    actions.append(button("Delete", async () => {
      if (!confirm(`Delete ${rj.name}? Stations that already use them keep what they have.`)) return;
      await api(`/backend/v1/admin/fm/rjs/${rj.id}`, { method: "DELETE" }); await loadAI();
    }));
    li.append(info, actions);
    return li;
  }));
  if (!$("rjw-shop").hidden) rjVoices($("rjw-voice").value);
}
function rjBody(rj) { return { name: rj.name, voice_id: rj.voice_id || "", persona: rj.persona || "", style: rj.style || "classic", language: rj.language || "English" }; }
function rjForm() {
  return { name: $("rjw-name").value.trim(), voice_id: $("rjw-voice").value, persona: $("rjw-persona").value.trim(), style: $("rjw-style").value || "classic", language: $("rjw-language").value || "English" };
}
function rjVoices(value) {
  const ready = (fmAI?.voices || []).filter(v => v.ready);
  fillSelect($("rjw-voice"), ready.length ? ready.map(v => [v.id, v.name]) : [["", "No voices yet: make one first"]], value || ready[0]?.id || "");
  if ($("rjw-voice").selectedIndex < 0) $("rjw-voice").selectedIndex = 0;
  rjVoiceAbout();
}
function rjVoiceAbout() {
  const voice = (fmAI?.voices || []).find(v => v.id === $("rjw-voice").value);
  setText("rjw-voice-about", voice ? voice.description : "A voice is made once from a description. Press Make a new voice, save it, and it appears here.");
  $("rjw-voice-play").disabled = !voice;
}
function rjShop(rj) {
  shopPlace($("rjw-shop"), $("fm-rjs"), rj?.id || "");
  rjEdit = rj || null;
  const ai = fmAI;
  $("rjw-shop").hidden = false;
  setText("rjw-title", rj ? `Edit ${rj.name}` : "New RJ");
  fillSelect($("rjw-style"), Object.entries(ai.styles), rj?.style || "classic");
  fillSelect($("rjw-language"), ai.languages.map(l => [l, l]), rj?.language || "English");
  $("rjw-name").value = rj?.name || ""; $("rjw-persona").value = rj?.persona || ""; $("rjw-text").value = "";
  rjVoices(rj?.voice_id);
  $("rjw-take").hidden = true; $("rjw-audio").removeAttribute("src");
  setText("rjw-state", "Takes from a few seconds to two minutes.");
  setText($("rjw-save"), rj ? "Save changes" : "Save RJ");
  $("rjw-shop").scrollIntoView({ behavior: "smooth", block: "nearest" });
  $("rjw-name").focus();
}
function rjShopClose() { $("rjw-shop").hidden = true; rjEdit = null; $("rjw-audio").removeAttribute("src"); }
function rjReady(needVoice = true) {
  const body = rjForm();
  if (!body.name) { $("rjw-name").focus(); throw new Error("Give them a name first."); }
  if (needVoice && !body.voice_id) { $("rjw-voice").focus(); throw new Error("Pick a voice for them, or make a new one."); }
  return body;
}
$("rjw-new").addEventListener("click", () => rjShop(null));
$("rjw-cancel").addEventListener("click", rjShopClose);
$("rjw-voice").addEventListener("change", rjVoiceAbout);
$("rjw-voice-play").addEventListener("click", event => action(event.currentTarget, async () => {
  const voice = fmAI.voices.find(v => v.id === $("rjw-voice").value);
  if (voice) await hear(`/backend/v1/admin/fm/voices/${voice.id}/audio`, voice.name, "Voice sample");
}));
$("rjw-voice-new").addEventListener("click", () => voiceShop(null));
$("rjw-hear").addEventListener("click", event => action(event.currentTarget, async () => {
  const body = { ...rjReady(), text: $("rjw-text").value.trim() };
  const started = Date.now();
  const tick = setInterval(() => setText("rjw-state", `Writing and speaking… ${Math.round((Date.now() - started) / 1000)} s`), 500);
  try {
    const response = await fetch("/backend/v1/admin/fm/rjs/hear", { method: "POST", body: JSON.stringify(body), headers: { Authorization: authorization(), "Content-Type": "application/json" } });
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || "They couldn't be heard just now.");
    const audio = $("rjw-audio");
    if (audio.src) URL.revokeObjectURL(audio.src);
    audio.src = URL.createObjectURL(await response.blob());
    setText("rjw-said", `“${decodeURIComponent(response.headers.get("X-Line") || "")}”`);
    $("rjw-take").hidden = false;
    setText("rjw-state", `Done in ${Math.round((Date.now() - started) / 1000)} s. Change anything and hear them again, or save.`);
    await audio.play().catch(() => {});
  } catch (error) {
    setText("rjw-state", "That didn't work. Try again.");
    throw error;
  } finally { clearInterval(tick); }
}));
$("rjw-save").addEventListener("click", event => action(event.currentTarget, async () => {
  const body = rjReady();
  const saved = rjEdit
    ? await api(`/backend/v1/admin/fm/rjs/${rjEdit.id}`, { method: "PUT", body: JSON.stringify(body) })
    : await api("/backend/v1/admin/fm/rjs", { method: "POST", body: JSON.stringify(body) });
  rjShopClose(); await loadAI(); notice(`${saved.name} saved. Pick them in a station's Radio jockey settings.`);
}));
// In a station's form: picking an RJ fills in the fields under it (which can still be changed).
function rjPickers() {
  const rjs = fmAI?.rjs || [];
  // Your RJs, then every voice: a voice is a host too, by its own name.
  const voices = (fmAI?.voices || []).filter(v => v.ready && !rjs.some(r => r.name === v.name));
  const options = [["", rjs.length || voices.length ? "Choose…" : "No voices made yet"], ...rjs.map(r => [r.id, r.name]), ...voices.map(v => [`voice:${v.id}`, rjs.length ? `${v.name} (voice)` : v.name])];
  for (const id of ["rj-pick", "co1-pick", "co2-pick"]) fillSelect($(id), options, "");
}
function rjPicked(id) {
  if (!id.startsWith("voice:")) return (fmAI?.rjs || []).find(r => r.id === id);
  const voice = (fmAI?.voices || []).find(v => v.id === id.slice(6));
  return voice && { name: voice.name, voice_id: voice.id, persona: "", style: $("rj-style").value, language: voice.language || $("rj-language").value };
}
$("rj-pick").addEventListener("change", () => {
  const rj = rjPicked($("rj-pick").value); if (!rj) return;
  $("rj-name").value = rj.name; $("rj-persona").value = rj.persona || "";
  $("rj-style").value = rj.style; $("rj-language").value = rj.language; $("rj-voice").value = rj.voice_id || "";
  $("rj-on").checked = true; $("rj-on").dispatchEvent(new Event("change", { bubbles: true }));
});
[1, 2].forEach(n => $(`co${n}-remove`).addEventListener("click", () => {
  for (const part of ["pick", "name", "voice", "persona"]) $(`co${n}-${part}`).value = "";
  notice("Removed. Press Save to put the change on air.");
}));
[1, 2].forEach(n => $(`co${n}-pick`).addEventListener("change", () => {
  const rj = rjPicked($(`co${n}-pick`).value); if (!rj) return;
  $(`co${n}-name`).value = rj.name; $(`co${n}-persona`).value = rj.persona || ""; $(`co${n}-voice`).value = rj.voice_id || "";
}));

// The station form's radio jockey and ad breaks.
function fmBreaksForm(station) {
  const ai = fmAI || { styles: {}, link_kinds: {}, languages: ["English"], voices: [] };
  const rj = station?.rj || {}, ads = station?.ads || {};
  $("rj-on").checked = Boolean(rj.enabled); $("rj-name").value = rj.name || "";
  fillSelect($("rj-style"), Object.entries(ai.styles), rj.style || "classic");
  fillSelect($("rj-voice"), voiceOptions("The first voice"), rj.voice_id || "");
  rjPickers();
  fillSelect($("rj-language"), ai.languages.map(l => [l, l]), rj.language || "English");
  $("rj-every").value = String(rj.every || 2); $("rj-seconds").value = String(rj.seconds || 15);
  if ($("rj-seconds").selectedIndex < 0) $("rj-seconds").value = "15";
  $("rj-persona").value = rj.persona || ""; $("rj-prompt").value = rj.prompt || "";
  [1, 2].forEach(n => {
    const host = (rj.cohosts || [])[n - 1] || {};
    $(`co${n}-name`).value = host.name || ""; $(`co${n}-persona`).value = host.persona || "";
    fillSelect($(`co${n}-voice`), voiceOptions("No one"), host.voice_id || "");
  });
  $("rj-music-style").value = rj.music_style || "";
  fillSelect($("rj-ident-voice"), voiceOptions("The RJ's voice"), rj.ident_voice_id || "");
  fillSelect($("rj-bed-mood"), [...bedOptions("The mood for the show's style"), ["generated", "Generated for this station (ACE-Step)"]], rj.music === false ? "none" : rj.bed_mood || "");
  if ($("rj-bed-mood").selectedIndex < 0) $("rj-bed-mood").value = "";
  bedStyleRow();
  fillSelect($("jingle-music"), bedOptions("The station's music"), "");
  // Lines to start a jingle from: the station's name and where it is on the dial.
  const said = [station?.frequency ? `${station.frequency}! ${station.name}!` : "", station?.name ? `You're listening to ${station.name}!` : "", station?.name ? `${station.name}! More music, less talk!` : ""].filter(Boolean);
  $("jingle-ideas").replaceChildren(el("span", "faint small", "Start from:"), ...said.map(line => { const chip = el("button", "chip", line); chip.type = "button"; chip.addEventListener("click", () => { $("jingle-text").value = line; $("jingle-text").focus(); }); return chip; }));
  $("jingle-ideas").hidden = !said.length;
  stationMusic(station);
  // What the RJ does, one row each: whether they do it, the music under it, how the song
  // before fades under its start, and how its end goes over the song after.
  const kinds = new Set(rj.kinds || ["link", "that_was", "coming_up", "station_id", "time_check"]);
  const mix = rj.mix || {};
  // A slider, set by dragging or by the scroll wheel; its lowest stop is "auto" (as the station has it).
  const number = (cls, max, value, label, min = 0, step = 1, unit = "s") => {
    const wrap = el("div", "does-slide"), box = el("input"), out = el("output", "");
    box.type = "range"; box.min = min - step; box.max = max; box.step = step; box.className = cls; box.dataset.min = min;
    box.value = value ?? min - step; box.setAttribute("aria-label", label);
    const show = () => { const auto = Number(box.value) < min; out.textContent = auto ? "auto" : `${box.value}${unit === "%" ? "%" : " s"}`; out.classList.toggle("faint", auto); };
    box.addEventListener("input", show);
    box.addEventListener("wheel", event => {
      if (box.closest(".does-row")?.classList.contains("off")) return;
      event.preventDefault();
      box.value = Math.max(min - step, Math.min(max, Number(box.value) + (event.deltaY < 0 ? step : -step))); show();
    }, { passive: false });
    show(); wrap.append(box, out); return wrap;
  };
  $("rj-kinds").replaceChildren(...Object.entries(ai.link_kinds).map(([k, label]) => {
    const row = el("div", "does-row"); row.dataset.kind = k;
    const name = el("label", "does-name"), box = el("input"); box.type = "checkbox"; box.value = k; box.checked = kinds.has(k);
    name.append(box, el("b", "", label));
    const music = el("select"); music.className = "mix-music"; music.setAttribute("aria-label", `${label}: the music under it`);
    fillSelect(music, bedOptions("Same as all"), mix[k]?.music || ""); if (music.selectedIndex < 0) music.value = "";
    const cell = (text, ...nodes) => { const c = el("div", "does-cell"); c.append(el("span", "does-label faint small", text), ...nodes); return c; };
    row.append(name, cell("Music under it", music),
      cell("Song before fades under it", number("mix-fade", 12, mix[k]?.fade, `${label}: seconds the song before fades under its start`)),
      cell("Talks over the next song", number("mix-over", 15, mix[k]?.over, `${label}: seconds its end goes over the next song`)),
      cell("Song's level meanwhile", number("mix-under", 100, mix[k]?.under, `${label}: the song's level under the talk, percent`, 5, 5, "%")));
    const dim = () => row.classList.toggle("off", !box.checked); box.addEventListener("change", dim); dim();
    return row;
  }));
  // The default for every row left on "auto": the station's own mix (the same settings as
  // on Songs & station, which also crossfade a song into a song).
  $("fm-talk-fade").value = station?.talk_fade ?? -1;
  const whole = (place, id, max, min, step, unit, off) => {
    const wrap = el("div", "does-slide"), box = el("input"), out = el("output", ""), field = $(id);
    box.type = "range"; box.min = min; box.max = max; box.step = step; box.value = field.value || min;
    box.setAttribute("aria-label", place.dataset.label || "");
    const show = () => { out.textContent = Number(box.value) < 0 ? "as songs" : Number(box.value) === 0 ? off : `${box.value}${unit}`; };
    const set = () => {
      if (field.tagName === "SELECT" && ![...field.options].some(o => o.value === box.value)) field.append(new Option(`${box.value} seconds`, box.value));
      field.value = box.value; field.dispatchEvent(new Event("input")); show();
    };
    box.addEventListener("input", set);
    box.addEventListener("wheel", event => { event.preventDefault(); box.value = Math.max(min, Math.min(max, Number(box.value) + (event.deltaY < 0 ? step : -step))); set(); }, { passive: false });
    show(); wrap.append(box, out); place.replaceChildren(wrap);
  };
  whole($("all-fade"), "fm-talk-fade", 12, -1, 1, " s", "off");
  whole($("all-songs"), "fm-crossfade", 12, 0, 1, " s", "off");
  whole($("all-over"), "fm-talk-over", 15, 0, 1, " s", "off");
  whole($("all-under"), "fm-talk-under", 100, 5, 5, "%", "");
  $("brk-on").checked = Boolean(ads.enabled); $("brk-every").value = String(ads.every || 4); $("brk-per").value = String(ads.per_break || 2);
  if ($("brk-every").selectedIndex < 0) $("brk-every").value = "4";
  fillSelect($("brk-voice"), voiceOptions("The RJ's voice"), ads.voice_id || "");
  $("brk-style").value = ads.style || ""; fmAdIds = ads.ids || [];
  breakFields();
}
// The talk-over music to choose from: the station's own choice, none, a mood (a different
// track each time) or one track.
function bedOptions(first, none = true) {
  const moods = Object.entries(fmBeds);
  return [["", first], ...(none ? [["none", "No music"]] : []),
    ...moods.map(([mood, tracks]) => [mood, `Any ${mood} track (${tracks.length})`]),
    ...moods.flatMap(([mood, tracks]) => tracks.map(t => [`track:${mood}/${t.name}`, `${mood}: ${t.name.replace(/\.[a-z0-9]+$/i, "")}`]))];
}
function bedStyleRow() { $("rj-music-style-row").hidden = $("rj-bed-mood").value !== "generated"; }
$("rj-bed-mood").addEventListener("change", bedStyleRow);
const jinglePath = () => `/backend/v1/admin/fm/${fmEditing.id}/music`;
$("jingle-make").addEventListener("click", event => action(event.currentTarget, async () => {
  if (!fmEditing?.id) throw new Error("Save the station first.");
  const text = $("jingle-text").value.trim();
  if (text.length < 2) { $("jingle-text").focus(); throw new Error("Type what the jingle says."); }
  const station = fmEditing;
  $("music-state").textContent = "Making the jingle…";
  try {
    const music = await api(`${jinglePath()}/jingle`, { method: "POST", body: JSON.stringify({ text, voice_id: $("rj-ident-voice").value, music: $("jingle-music").value }) });
    musicSig = ""; musicShow(station, music); notice("The jingle is made and on air. Play it below.");
  } catch (error) { musicSig = ""; stationMusic(station).catch(() => {}); throw error; }
}));
$("jingle-three").addEventListener("click", event => action(event.currentTarget, async () => {
  if (!fmEditing?.id) throw new Error("Save the station first.");
  await api(jinglePath(), { method: "POST" }); notice("Making three jingles…"); musicSig = ""; stationMusic(fmEditing);
}));
$("jingle-file").addEventListener("change", async () => {
  const file = $("jingle-file").files[0]; $("jingle-file").value = "";
  if (!file || !fmEditing?.id) return;
  const station = fmEditing;
  try {
    notice("Uploading the jingle…");
    const music = await api(`${jinglePath()}/jingle/upload?text=${encodeURIComponent($("jingle-text").value.trim() || file.name.replace(/\.[a-z0-9]+$/i, ""))}`, { method: "POST", body: file, headers: { "Content-Type": file.type || "application/octet-stream" } });
    musicSig = ""; musicShow(station, music); notice("The jingle is on air. Play it below.");
  } catch (error) { notice(error.message, true); }
});
// A station's own music: beds under the hosts, and jingles.
let musicTimer;
async function stationMusic(station) {
  clearTimeout(musicTimer);
  if (!station?.id) { $("music-state").textContent = "Save the station first, then make its jingles here."; $("music-actions").replaceChildren(); return; }
  const music = await api(`/backend/v1/admin/fm/${station.id}/music`);
  musicShow(station, music);
  if (music.making && fmEditing?.id === station.id && stSocket?.readyState !== 1) musicTimer = setTimeout(() => stationMusic(station).catch(() => {}), 2000);
}
let musicSig = "";
function musicShow(station, music) {
  if (!station || fmEditing?.id !== station.id) return;
  const sig = station.id + JSON.stringify({ ...music, progress: music.progress?.stage });
  if (sig === musicSig) return; musicSig = sig;
  const file = path => `/backend/v1/admin/fm/${station.id}/music/${path.split("/").pop()}`;
  $("music-state").textContent = music.making || music.status === "making" ? "Making the jingles…"
    : music.status === "ready" ? `${music.beds.length ? `${music.beds.length} generated bed, ` : ""}${music.jingles.length} jingles${music.error ? ` · last try: ${music.error}` : ""}`
    : music.status === "failed" ? `Couldn't make them: ${music.error}` : "No jingles yet.";
  const items = [];
  (music.beds || []).forEach((bed, i) => items.push(button(`Bed ${i + 1}`, () => hear(file(bed), station.name, `Music bed ${i + 1}`))));
  $("music-actions").replaceChildren(...items);
  // Its jingles one by one: on air, and the ones kept from before (the last 30).
  let takes = $("music-takes");
  if (!takes) { takes = el("ul", "takes"); takes.id = "music-takes"; $("music-actions").after(takes); }
  const choose = (action, j) => async () => { musicSig = ""; musicShow(station, await api(`/backend/v1/admin/fm/${station.id}/music/jingles`, { method: "POST", body: JSON.stringify({ action, name: j.path.split("/").pop() }) })); };
  const jingle = (j, old) => {
    const li = el("li", ""), about = el("div", "take-about"), title = el("b", "");
    title.append(el("span", `take-tag${old ? "" : " fresh"}`, old ? "Kept" : "On air"), `"${j.text}"`);
    about.append(title);
    if (j.voice || j.music) about.append(el("p", "faint small", [j.voice, j.music].filter(Boolean).join(" · ")));
    if (old && j.made) about.append(el("p", "faint small", `Made ${new Date(j.made * 1000).toLocaleDateString([], { day: "numeric", month: "short" })}`));
    const actions = el("div", "row-actions");
    actions.append(button("Play", () => hear(file(j.path), station.name, j.text)));
    if (old) actions.append(button("Put on air", choose("use", j)), button("Delete", choose("delete", j)));
    else actions.append(button("Take off air", choose("retire", j)));
    li.append(about, actions); return li;
  };
  takes.replaceChildren(...(music.jingles || []).map(j => jingle(j, false)), ...[...(music.old_jingles || [])].reverse().map(j => jingle(j, true)));
  $("music-state").parentElement.querySelector(".progress-line")?.remove();
  if (music.making) $("music-state").after(progressLine(music.progress, "Making the jingles"));
}
function breakFields() { $("rj-fields").hidden = !$("rj-on").checked; $("brk-fields").hidden = !$("brk-on").checked; }
$("rj-on").addEventListener("change", breakFields); $("brk-on").addEventListener("change", breakFields);
let fmAdIds = [];
function fmBreaksBody() {
  const kinds = [...$("rj-kinds").querySelectorAll("input[type=checkbox]:checked")].map(b => b.value);
  return {
    rj: { enabled: $("rj-on").checked, name: $("rj-name").value.trim(), style: $("rj-style").value || "classic",
      voice_id: $("rj-voice").value, language: $("rj-language").value || "English", every: Number($("rj-every").value),
      seconds: Number($("rj-seconds").value), persona: $("rj-persona").value.trim(), prompt: $("rj-prompt").value.trim(), kinds: kinds.length ? kinds : ["link"],
      cohosts: [1, 2].map(n => ({ name: $(`co${n}-name`).value.trim(), voice_id: $(`co${n}-voice`).value, persona: $(`co${n}-persona`).value.trim() })).filter(h => h.name && h.voice_id),
      music: $("rj-bed-mood").value !== "none", music_style: $("rj-music-style").value.trim(), ident_voice_id: $("rj-ident-voice").value, bed_mood: $("rj-bed-mood").value === "none" ? "" : $("rj-bed-mood").value,
      mix: Object.fromEntries([...$("rj-kinds").querySelectorAll(".does-row")].map(r => {
        const set = cls => { const box = r.querySelector(cls); return Number(box.value) < Number(box.dataset.min) ? "" : box.value; };
        const over = set(".mix-over"), under = set(".mix-under"), music = r.querySelector(".mix-music").value, fade = set(".mix-fade");
        return [r.dataset.kind, { ...(fade !== "" ? { fade: Math.max(0, Math.min(12, Math.round(Number(fade) || 0))) } : {}), ...(over !== "" ? { over: Math.max(0, Math.min(15, Math.round(Number(over) || 0))) } : {}), ...(under !== "" ? { under: Math.max(5, Math.min(100, Math.round(Number(under) || 35))) } : {}), ...(music ? { music } : {}) }];
      }).filter(([, m]) => Object.keys(m).length)) },
    ads: { enabled: $("brk-on").checked, every: Number($("brk-every").value), per_break: Number($("brk-per").value),
      ids: fmAdIds, voice_id: $("brk-voice").value, style: $("brk-style").value.trim() } };
}

// The ad library.
let adEditing = null;
function adKindFields() {
  const kind = $("spot-kind").value;
  for (const node of document.querySelectorAll(".spot-search")) node.hidden = kind !== "search";
  for (const node of document.querySelectorAll(".spot-ai")) node.hidden = kind !== "ai";
  for (const node of document.querySelectorAll(".spot-search.spot-ai")) node.hidden = !["ai", "search"].includes(kind);
  for (const node of document.querySelectorAll(".spot-web")) node.hidden = kind !== "ai" || !$("spot-web").checked;
  for (const node of document.querySelectorAll(".spot-script")) node.hidden = kind !== "script";
  for (const node of document.querySelectorAll(".spot-audio")) node.hidden = kind !== "audio";
  for (const node of document.querySelectorAll(".spot-voice")) node.hidden = kind === "audio";
}
$("spot-kind").addEventListener("change", adKindFields); $("spot-web").addEventListener("change", adKindFields); adKindFields();
function adClose() { adEditing = null; $("fm-spot-form").hidden = true; }
function adForm(ad = null) {
  adEditing = ad; $("fm-spot-form").hidden = false;
  $("spot-form-title").textContent = ad ? `Change ${ad.name}` : "New ad or news spot";
  $("spot-save").textContent = ad ? "Save" : "Make it"; $("spot-cancel").hidden = false;
  $("spot-type").value = ad?.spot || "ad"; $("spot-keywords").value = (ad?.keywords || []).join(", ");
  $("spot-every").value = String(ad?.every_hours ?? 24); if ($("spot-every").selectedIndex < 0) $("spot-every").value = "24";
  $("spot-keep").value = String(ad?.keep || 1); if ($("spot-keep").selectedIndex < 0) $("spot-keep").value = "1";
  $("spot-name").value = ad?.name || ""; $("spot-kind").value = ad?.kind || "ai";
  $("spot-prompt").value = ad?.prompt || ""; $("spot-web").checked = Boolean(ad?.web);
  $("spot-query").value = ad?.query || ""; $("spot-brief").value = ad?.brief || ""; $("spot-text").value = ad?.text || "";
  $("spot-rewrite").checked = Boolean(ad?.rewrite); $("spot-voice").value = ad?.voice_id || "";
  $("spot-language").value = ad?.language || ""; $("spot-seconds").value = String(ad?.seconds || 20);
  fillSelect($("spot-music"), bedOptions("Automatic"), ad?.music || ""); if ($("spot-music").selectedIndex < 0) $("spot-music").value = "";
  $("spot-level").value = String(ad?.music_level || 0); spotLevel();
  $("spot-file").value = "";
  adKindFields(); adFormPlace();
}
// The form sits inside the ad being changed; for a new one, above the list.
function adFormPlace() {
  const form = $("fm-spot-form"), list = $("fm-spot-list"), at = document.activeElement;
  const host = adEditing && [...list.children].find(li => li.dataset.key === adEditing.id);
  if (host) host.append(form); else list.before(form);
  form.classList.add("inline");
  if (at && form.contains(at) && document.activeElement !== at) at.focus();
}
$("spot-cancel").addEventListener("click", adClose);
$("spot-new").addEventListener("click", () => { if (!$("fm-spot-form").hidden && !adEditing) adClose(); else { adForm(); $("spot-name").focus(); } });
$("fm-spot-form").addEventListener("submit", event => {
  event.preventDefault();
  action($("spot-save"), async () => {
    const kind = $("spot-kind").value;
    const body = { name: $("spot-name").value.trim(), kind, spot: $("spot-type").value, query: kind === "search" ? $("spot-query").value.trim() : "",
      prompt: $("spot-prompt").value.trim(), web: $("spot-web").checked,
      keywords: $("spot-keywords").value.split(",").map(k => k.trim()).filter(Boolean),
      every_hours: Number($("spot-every").value), keep: Number($("spot-keep").value),
      brief: $("spot-brief").value.trim(), text: $("spot-text").value.trim(), rewrite: $("spot-rewrite").checked,
      voice_id: $("spot-voice").value, language: $("spot-language").value || "English",
      seconds: Number($("spot-seconds").value), music: $("spot-music").value, music_level: Number($("spot-level").value), enabled: adEditing ? adEditing.enabled : true };
    const file = $("spot-file").files[0];
    if (body.kind === "audio" && !file && !adEditing) throw new Error("Choose the ad's audio file.");
    let saved = await api(adEditing ? adPath(adEditing) : AD_BASE,
      { method: adEditing ? "PUT" : "POST", body: JSON.stringify(body) });
    if (file) saved = await api(adPath(saved, "/audio"), { method: "POST", body: file, headers: { "Content-Type": file.type || "application/octet-stream" } });
    notice(body.kind === "audio" ? `${saved.name} is ready.` : `Making ${saved.name}: ${body.web || body.kind === "search" ? "searching the web, writing and speaking it" : body.kind === "ai" ? "writing and speaking it" : "speaking it"}…`);
    adClose(); await loadStationAds();
  });
});
// What a job on the server is doing right now, with a clock that runs: "Speaking it · 0:14".
function progressLine(progress, fallback = "Starting") {
  const node = el("div", "progress-line");
  const time = el("span", "progress-time");
  time.dataset.started = String(progress ? Date.now() - (progress.now - progress.started) : Date.now());
  node.append(el("span", "progress-dot"), el("span", "progress-stage", progress?.stage || fallback), time, el("span", "progress-bar"));
  progressTick();
  return node;
}
function progressTick() {
  for (const time of document.querySelectorAll(".progress-time")) time.textContent = clock((Date.now() - Number(time.dataset.started)) / 1000);
}
setInterval(progressTick, 1000);
let adTimer;
function adPoll() {
  clearTimeout(adTimer);
  if (stSocket?.readyState === 1) return;  // the socket brings the news
  if (adStation && !$("fm-spots").hidden && fmAdList.some(ad => ad.making)) adTimer = setTimeout(() => loadStationAds().catch(() => {}), 1500);
}
// The list is redrawn only when something in it changed.
let adsSig = "";
function adsRefresh() {
  const sig = JSON.stringify(fmAdList.map(ad => ({ ...ad, progress: ad.progress?.stage, next_refresh: null })));
  if (sig === adsSig && $("fm-spot-list").children.length) return;
  adsSig = sig; renderAds();
}
// An ad's takes: the ones on air, and the ones kept from before (the last 30), each to
// hear, put back on air, take off or delete.
const adTakesOpen = new Set();
function adTakes(ad) {
  const kept = ad.history || [], live = ad.takes || [];
  if (live.length + kept.length < 2) return null;
  const box = el("details", "spot-takes"); box.open = adTakesOpen.has(ad.id);
  box.addEventListener("toggle", () => { if (box.open) adTakesOpen.add(ad.id); else adTakesOpen.delete(ad.id); });
  box.append(el("summary", "small", `Takes: ${live.length} on air${kept.length ? `, ${kept.length} kept from before` : ""}`));
  const list = el("ul", "takes");
  const choose = body => async () => { await api(adPath(ad, "/takes"), { method: "POST", body: JSON.stringify(body) }); await loadStationAds(); };
  const row = (take, n, old) => {
    const li = el("li", ""), about = el("div", "take-about"), title = el("b", ""), when = new Date(take.made);
    title.append(el("span", `take-tag${old ? "" : " fresh"}`, old ? "Kept" : "On air"),
      `${when.toLocaleDateString([], { day: "numeric", month: "short" })}, ${when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ${Math.round(take.seconds)}s${take.keyword ? ` · ${take.keyword}` : ""}`);
    about.append(title); if (take.text) about.append(el("p", "faint small", `"${take.text}"`));
    const actions = el("div", "row-actions");
    actions.append(button("Play", () => hear(adPath(ad, `/audio?take=${n}${old ? "&old=true" : ""}`), ad.name, old ? "A kept take" : "On air")));
    if (old) actions.append(button("Put on air", choose({ action: "use", made: take.made, old: true })), button("Delete", choose({ action: "delete", made: take.made, old: true })));
    else if (live.length > 1) actions.append(button("Take off air", choose({ action: "retire", made: take.made })));
    li.append(about, actions); return li;
  };
  list.append(...live.map((t, n) => row(t, n, false)), ...kept.map((t, n) => row(t, n, true)));
  box.append(list);
  return box;
}
function renderAds() {
  const typing = document.activeElement;
  $("fm-spot-list").before($("fm-spot-form"));  // out of the rows about to go
  if (adEditing && !fmAdList.some(ad => ad.id === adEditing.id)) adClose();
  $("fm-spot-list").replaceChildren(...fmAdList.map(ad => {
    const li = el("li", "fm-voice fm-spot"); li.dataset.key = ad.id;
    const info = el("div");
    const kind = (ad.spot === "news" ? "News · " : "Ad · ") + { ai: ad.web ? `AI from the web${ad.keywords?.length ? `: ${ad.keywords.join(", ")}` : ""}` : "AI, from a prompt", search: `From a web search: "${ad.query}"`, script: "Written", audio: "Uploaded" }[ad.kind];
    const status = ad.making ? (ad.status === "ready" ? "a new one is being made" : "being made") : ad.status === "ready" ? `${Math.round(ad.length)}s` : ad.status === "failed" ? "failed" : "not made yet";
    const takes = ad.takes?.length > 1 ? ` · ${ad.takes.length} in rotation` : "";
    info.append(el("b", "", `${ad.name}${ad.enabled ? "" : " (off)"}`), el("p", "faint small", `${kind} · ${status}${takes}${ad.next_refresh ? ` · a new one in ${fmSpan(ad.next_refresh - Date.now())}` : ""}`));
    if (ad.making) info.append(progressLine(ad.progress));
    if (ad.script) info.append(el("p", "small spot-script-text", `"${ad.script}"`));
    if (ad.sources?.length) {
      const p = el("p", "faint small", "From: ");
      ad.sources.slice(0, 4).forEach((url, i) => { const a = el("a", "", new URL(url).hostname); a.href = url; a.target = "_blank"; a.rel = "noreferrer"; if (i) p.append(", "); p.append(a); });
      info.append(p);
    }
    if (ad.error) info.append(el("p", "small refresh-failed", ad.error));
    const actions = el("div", "row-actions");
    if (ad.status === "ready") actions.append(button("Play", () => hear(adPath(ad, "/audio"), ad.name, ad.spot === "news" ? "News" : "Ad")));
    if (ad.kind === "ai") info.append(el("p", "faint small", `Prompt: ${ad.prompt}`));
    if (ad.kind !== "audio") actions.append(button(ad.kind === "search" || ad.web ? "Search & make a new one" : "Make a new one", async () => {
      await api(adPath(ad, "/make"), { method: "POST" }); notice(`Making a new ${ad.name}…`); await loadStationAds();
    }));
    actions.append(button(ad.enabled ? "Turn off" : "Turn on", async () => {
      const { id, station_id, status, script, sources, length, error, made, next_refresh, making, upload, takes, history, progress, ...settings } = ad;
      await api(adPath(ad), { method: "PUT", body: JSON.stringify({ ...settings, enabled: !ad.enabled }) }); await loadStationAds();
    }));
    actions.append(button("Change", async () => { if (adEditing?.id === ad.id) adClose(); else adForm(ad); if (adEditing) $("fm-spot-form").scrollIntoView({ block: "nearest", behavior: "smooth" }); }));
    actions.append(button("Delete", async () => {
      if (!confirm(`Delete the ad ${ad.name}? Breaks already planned with it still play it.`)) return;
      await api(adPath(ad), { method: "DELETE" }); await loadStationAds();
    }));
    li.append(info, actions);
    const takeList = adTakes(ad); if (takeList) li.append(takeList);
    return li;
  }));
  if (!fmAdList.length) $("fm-spot-list").append(el("li", "faint small", "No ads or news yet. Press New ad or news."));
  adFormPlace(); if (typing && $("fm-spot-form").contains(typing)) typing.focus();
}

// The desk is built once when a station's page opens and never redrawn: only what changed
// is updated (what is on air, the clock, the schedule's rows), fed by the station's socket.
let desk = null;  // {station, plan, shift, sig, tab, els}
function deskBuild(station) {
  const box = $("st-live");
  const hosts = [station.rj?.name, ...(station.rj?.cohosts || []).map(c => c.name)].filter(Boolean);
  desk = { station, plan: null, shift: 0, sig: "", tab: "talk", els: {} };
  const e = desk.els;
  const card = (cls, title, hint) => { const c = el("section", `desk-card ${cls}`); if (title) c.append(el("h3", "", title)); if (hint) c.append(el("p", "faint small", hint)); return c; };
  const choice = (label, caption, work, extra = "") => {
    const b = el("button", `desk-choice ${extra}`); b.type = "button";
    b.append(el("b", "", label), el("span", "", caption));
    b.addEventListener("click", () => action(b, work)); return b;
  };

  // On air now.
  const now = card("desk-now");
  e.title = el("b", "desk-title", "…"); e.artist = el("span", "dim desk-artist");
  e.bar = el("div", "desk-bar"); e.fill = el("span"); e.bar.append(e.fill);
  e.at = el("span", ""); e.left = el("span", ""); const times = el("div", "desk-times"); times.append(e.at, e.left);
  e.listeners = el("span", "desk-listeners");
  const head = el("div", "desk-head"); head.append(el("span", "studio-live", "On air"), e.listeners);
  e.next = el("p", "faint small desk-next");
  // Just in case: what is on air ends in the seconds given, and the next item starts.
  const skip = el("div", "desk-skip"), secs = el("input"); secs.type = "number"; secs.min = 3; secs.max = 60; secs.value = localStorage.getItem("fm-skip-seconds") || 5;
  secs.setAttribute("aria-label", "Seconds until the next one plays");
  const skipGo = el("button", "", "Play the next one"); skipGo.type = "button"; skipGo.title = "Ends what is on air and starts the next item, on every device tuned in";
  skipGo.addEventListener("click", () => action(skipGo, async () => {
    const after = Math.max(3, Math.min(60, Math.round(Number(secs.value) || 5))); secs.value = after; localStorage.setItem("fm-skip-seconds", after);
    await deskAct({ action: "skip", after }); notice(`The next one plays in ${after} seconds.`);
  }));
  skip.append(skipGo, el("span", "faint small", "in"), secs, el("span", "faint small", "seconds"));
  now.append(head, e.title, e.artist, e.bar, times, e.next, skip);

  // Over what is on air: how far the station comes down under it, and what is over it now.
  const over = card("desk-over", "Play over the station", "Nothing on the schedule changes within the next minute. To be heard right away, play it over what is on air: it starts in 5 seconds on every device, and the station carries on underneath.");
  desk.duck = Math.max(0, Math.min(100, Number(localStorage.getItem("fm-duck") ?? 30) || 0));
  const level = el("label", "desk-level"); e.duck = el("input"); e.duck.type = "range"; e.duck.min = 0; e.duck.max = 100; e.duck.step = 5; e.duck.value = desk.duck;
  e.duckSays = el("b", "");
  const duckShow = () => { desk.duck = Number(e.duck.value); localStorage.setItem("fm-duck", desk.duck); e.duckSays.textContent = desk.duck === 0 ? "Silent" : desk.duck === 100 ? "Full volume" : `${desk.duck}%`; };
  e.duck.addEventListener("input", duckShow); duckShow();
  level.append(el("span", "", "The station's volume underneath"), e.duckSays, e.duck);
  e.overNow = el("p", "desk-over-now"); e.overNow.hidden = true;
  over.append(level, e.overNow);

  // Put something on air.
  const play = card("desk-play", "Put on air");
  const tabs = el("div", "desk-tabs");
  for (const [key, label] of [["talk", "RJ talk"], ["spots", "Ads & news"], ["jingles", "Jingles"], ["song", "A song"]]) {
    const t = el("button", "", label); t.type = "button"; t.dataset.tab = key;
    t.addEventListener("click", () => { desk.tab = key; desk.playSig = ""; deskPlay(); });
    tabs.append(t);
  }
  e.tabs = tabs; e.list = el("div", "desk-list");
  // RJ talk: who speaks, what they say, and then hear it, play it over the station or put
  // it on the schedule. Everything said is kept below, to hear and air again.
  e.talk = el("div", "desk-talk");
  e.text = el("textarea"); e.text.rows = 3; e.text.maxLength = 2000;
  // A tap types a name: a line that starts with one ("Zara: …") is spoken by them.
  const names = [...new Set([...hosts, ...(fmAI?.rjs || []).map(r => r.name), ...(fmAI?.voices || []).filter(v => v.ready).map(v => v.name)])];
  e.text.placeholder = names.length > 1 ? `${names[0]}: Big news, everyone!\n${names[1]}: Wait, what?` : "Big news, everyone! Tonight at nine…";
  e.who = el("div", "desk-hosts"); e.who.append(el("span", "faint small", "Who says it:"));
  for (const name of names) {
    const chip = el("button", "chip", name); chip.type = "button";
    chip.addEventListener("click", () => { const t = e.text; t.value += `${t.value && !t.value.endsWith("\n") ? "\n" : ""}${name}: `; t.focus(); });
    e.who.append(chip);
  }
  e.who.hidden = !names.length;
  e.micState = el("div", "");
  // Generating takes a while: it carries on by itself, the box is free to type the next
  // one, and what is said lands in the list below, to hear and put on air from there.
  desk.saying = [];
  const say = (label, tip, then, extra = "") => {
    const b = el("button", extra, label); b.type = "button"; b.title = tip;
    b.addEventListener("click", () => {
      const text = e.text.value.trim();
      if (!text) { e.text.focus(); notice("Type what to say first.", true); return; }
      const job = { text, label }; desk.saying.push(job); e.text.value = ""; e.text.focus(); deskSaying();
      api(`/backend/v1/admin/fm/${station.id}/talks`, { method: "POST", body: JSON.stringify({ text }) })
        .then(talk => { if (desk?.station.id === station.id) return then(talk); })
        .catch(error => { notice(error.message, true); if (!e.text.value) e.text.value = text; })
        .finally(() => { if (desk?.saying) desk.saying = desk.saying.filter(j => j !== job); deskSaying(); deskTalks(); });
    });
    return b;
  };
  const talkRow = el("div", "desk-talk-go");
  talkRow.append(say("Hear", "Generates it and plays it to you; nothing goes on air. Put it on air from the list below.", talk => talkHear(talk)),
    say("Over", "Generates it, then plays it over the station right away, without hearing it first", talk => talkAir(talk, "over"), "primary"),
    say("Next", "Generates it, then puts it on the schedule after the next minute, without hearing it first", talk => talkAir(talk, "next")));
  e.talks = el("ul", "takes");
  e.talk.append(e.who, e.text, talkRow, e.micState, el("p", "small desk-said", "Generated"), e.talks);
  deskTalks();
  e.search = el("input"); e.search.type = "search"; e.search.placeholder = "Find a song: title or artist"; e.search.setAttribute("aria-label", "Find a song"); e.search.hidden = true;
  let timer;
  e.search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(deskSongs, 300); });
  play.append(tabs, e.search, e.talk, e.list);

  const left = el("div", "desk"); left.append(now, over, play);
  e.summary = el("p", "small dim"); e.rundown = el("ol", "rundown"); deskDrag(e.rundown);
  const right = el("div", "desk-schedule"); right.append(e.summary, e.rundown);
  box.replaceChildren(left, right);
  deskPlay();
}
// The schedule is put in order by dragging: a row is dropped before or after another. What
// is on air, and what starts within the minute (settled), can't be moved or moved in front of.
function deskDrag(list) {
  let from = null, mark = null, after = false;
  const rowOf = target => target.closest?.("[data-n]");
  const fixed = row => row.classList.contains("locked") || row.classList.contains("now") || row.classList.contains("done");
  const clear = () => { mark?.classList.remove("drop-before", "drop-after"); mark = null; };
  list.addEventListener("dragstart", event => {
    const row = rowOf(event.target);
    if (!row || fixed(row)) { event.preventDefault(); if (row) notice("That plays within the next minute: it can't be moved any more."); return; }
    from = row; row.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move"; event.dataTransfer.setData("text/plain", row.dataset.id);
  });
  list.addEventListener("dragover", event => {
    const row = from && rowOf(event.target);
    if (!row || row === from || fixed(row)) { clear(); return; }
    event.preventDefault(); event.dataTransfer.dropEffect = "move";
    const box = row.getBoundingClientRect(), below = event.clientY > box.top + box.height / 2;
    if (row !== mark || below !== after) { clear(); mark = row; after = below; row.classList.add(below ? "drop-after" : "drop-before"); }
  });
  list.addEventListener("dragleave", event => { if (!list.contains(event.relatedTarget)) clear(); });
  list.addEventListener("dragend", () => { from?.classList.remove("dragging"); from = null; clear(); });
  list.addEventListener("drop", async event => {
    event.preventDefault();
    const row = mark, moved = from;
    clear(); if (!row || !moved) return;
    const n = Number(moved.dataset.n);
    let to = Number(row.dataset.n) + (after ? 1 : 0);
    if (n < to) to -= 1;
    const by = Math.max(-50, Math.min(50, to - n));
    if (!by) return;
    try { await deskAct({ action: "move", item: moved.dataset.id, start: Number(moved.dataset.start), by }); }
    catch (error) { notice(error.message, true); }
  });
}
// What has been said on this station (the last 30): each to hear, play over the station,
// put on the schedule, or delete.
const talkPath = (talk, more = "") => `/backend/v1/admin/fm/${desk.station.id}/talks/${talk.id}${more}`;
const talkHear = talk => hear(talkPath(talk, "/audio"), talk.name || "RJ talk", desk.station.name);
async function talkAir(talk, how) {
  await deskAct(how === "over" ? { action: "over", what: "talk", ref: talk.id, duck: desk.duck } : { action: "play", what: "talk", ref: talk.id });
  notice(how === "over" ? "On air over the station in 5 seconds." : "It is on the schedule, after the next minute.");
}
function deskSaying() {
  if (!desk?.els.micState) return;
  desk.els.micState.replaceChildren(...desk.saying.map(job => { const line = progressLine(null, `Generating (${job.label}): "${job.text.length > 60 ? `${job.text.slice(0, 60)}…` : job.text}"`); return line; }));
}
async function deskTalks() {
  const station = desk.station;
  const { talks } = await api(`/backend/v1/admin/fm/${station.id}/talks`).catch(() => ({ talks: [] }));
  if (!desk || desk.station.id !== station.id) return;
  desk.els.talks.replaceChildren(...talks.map(talk => {
    const li = el("li", ""), about = el("div", "take-about"), title = el("b", ""), when = new Date(talk.made);
    title.append(el("span", "take-tag", talk.name || "RJ"), `${when.toLocaleDateString([], { day: "numeric", month: "short" })}, ${when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ${Math.round(talk.seconds)}s`);
    about.append(title, el("p", "faint small", `"${talk.text}"`));
    const actions = el("div", "row-actions");
    actions.append(button("Hear", () => talkHear(talk)), button("Over", () => talkAir(talk, "over")), button("Next", () => talkAir(talk, "next")),
      button("Delete", async () => { await api(talkPath(talk), { method: "DELETE" }); deskTalks(); }));
    li.append(about, actions); return li;
  }));
  if (!talks.length) desk.els.talks.append(el("li", "faint small", "Nothing yet. Type something above and press Generate."));
}
async function deskAct(body) {
  deskUpdate(await api(`/backend/v1/admin/fm/${desk.station.id}/studio`, { method: "POST", body: JSON.stringify(body) }));
}
const deskTitle = e => e.type === "song" ? e.title : e.type === "link" ? `${desk.station.rj?.name || "RJ"} · ${e.label || "On air"}` : e.title;
// The rows to put on air, each with Next and Now.
function deskRow(title, note, hearIt, ref) {
  const row = el("div", "studio-pick");
  row.append(el("span", "", title), el("span", "faint small", note || ""));
  row.append(hearIt ? button("Hear", hearIt) : el("span", ""));
  const next = button("Next", async () => { await deskAct({ action: "play", ...ref }); notice("It is on the schedule, after the next minute."); });
  // A song is part of the schedule: only an ad, news, a jingle or words go over the station.
  row.append(ref.what === "song" ? el("span", "") : button("Over", async () => { await deskAct({ action: "over", ...ref, duck: desk.duck }); notice("On air over the station in 5 seconds."); }), next);
  return row;
}
function deskPlay() {
  if (!desk) return;
  const e = desk.els, station = desk.station;
  for (const t of e.tabs.children) t.setAttribute("aria-selected", String(t.dataset.tab === desk.tab));
  e.search.hidden = desk.tab !== "song"; e.talk.hidden = desk.tab !== "talk"; e.list.hidden = desk.tab === "talk";
  if (desk.tab === "talk") return;
  if (desk.tab === "song") { if (desk.playSig !== "song") { desk.playSig = "song"; e.list.replaceChildren(el("p", "faint small", "Search your library, then put a song on the schedule.")); deskSongs(); } return; }
  if (desk.tab === "spots") {
    const ready = fmAdList.filter(a => a.takes?.length);
    const sig = "spots" + JSON.stringify(ready.map(a => [a.id, a.name, a.length]));
    if (sig === desk.playSig) return; desk.playSig = sig;
    e.list.replaceChildren(...ready.map(ad => deskRow(ad.name, `${ad.spot === "news" ? "news" : "ad"} · ${clock(ad.length || 0)}`,
      () => hear(adPath(ad, "/audio"), ad.name, station.name), { what: "ad", ref: ad.id })));
    if (!ready.length) e.list.append(el("p", "faint small", "Nothing ready yet. Make ads and news on the Ads & news page."));
    return;
  }
  const jingles = desk.music?.jingles || [];
  const sig = "jingles" + JSON.stringify(jingles);
  if (sig === desk.playSig) return; desk.playSig = sig;
  e.list.replaceChildren(...jingles.map((j, n) => deskRow(`"${j.text}"`, "", () => hear(`/backend/v1/admin/fm/${station.id}/music/${j.path.split("/").pop()}`, "Jingle", station.name), { what: "jingle", ref: String(n) })));
  if (!jingles.length) e.list.append(el("p", "faint small", "No jingles yet. Make them on the Music & jingles tab."));
}
async function deskSongs() {
  const e = desk.els, term = e.search.value.trim();
  if (term.length < 2) return;
  const page = await request(fmSearchPath("song", term), {}).catch(() => ({ Items: [] }));
  if (!desk || desk.tab !== "song" || e.search.value.trim() !== term) return;
  e.list.replaceChildren(...(page.Items || []).map(song => deskRow(song.Name, `${(song.Artists || []).join(", ")} · ${clock((song.RunTimeTicks || 0) / 1e7)}`, null, { what: "song", ref: song.Id })));
  if (!e.list.children.length) e.list.append(el("p", "faint small", "No song found."));
}
// New facts from the server: the schedule's rows are redrawn only if they changed.
function deskUpdate(plan) {
  if (!desk || (desk.plan && plan.read < desk.plan.read)) return;  // an older reading that arrived late
  desk.plan = plan; desk.shift = Date.now() - plan.server_time;
  const sig = JSON.stringify(plan.entries.map(e => [e.id, Math.round(e.start / 1000), e.seconds, e.status, e.text, e.error, e.progress?.stage, e.title, e.fade]));
  if (sig !== desk.sig) { desk.sig = sig; deskSchedule(); }
  deskTick();
}
function deskSchedule() {
  const { plan, station, els } = desk, entries = plan.entries;
  const at = ms => new Date(ms + desk.shift).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const songs = entries.filter(e => e.type === "song").length, links = entries.filter(e => e.type === "link").length, ads = entries.filter(e => e.type === "ad").length;
  const end = entries.length ? entries.at(-1).start + entries.at(-1).seconds * 1000 : plan.server_time;
  els.summary.textContent = `Planned until ${at(end)}: ${songs} songs, ${links} RJ links, ${ads} ads and jingles. Links are written and spoken about 20 minutes before they air, while someone is listening. Drag a row to move it. What plays within the next minute is settled and can't be changed.`;
  const controls = (entry, n) => {
    const box = el("span", "rd-ctl");
    const ref = { item: entry.id, start: entry.start };
    const up = act("chevron-right", "Earlier", () => deskAct({ action: "move", ...ref, by: -1 }), "rd-up");
    const down = act("chevron-right", "Later", () => deskAct({ action: "move", ...ref, by: 1 }), "rd-down");
    up.disabled = n <= 1; down.disabled = n === entries.length - 1 || n === 0;
    const off = act("x", "Take off", () => deskAct({ action: "remove", ...ref })); off.disabled = n === 0;
    box.append(up, down, off);
    return box;
  };
  // Where an entry starts under the end of the one before: a tab that joins the two, and the
  // two drawn overlapping, by more the longer they are heard together.
  const join = entry => {
    if (!entry.fade) return null;
    const s = Math.round(entry.fade * 10) / 10;
    const tab = el("span", `rd-join from-${entry.fade_from}`, entry.fade_from === "talk" ? `the hosts talk ${s} s over its start` : entry.type === "song" ? `${s} s crossfade` : `the song fades ${s} s under its start`);
    tab.title = entry.fade_from === "talk" ? "The end of the hosts' link is heard over the start of this song" : "The end of the song before is heard under the start of this";
    return tab;
  };
  const lap = (node, entry) => { if (entry.fade) { node.classList.add("rd-lap"); node.style.setProperty("--lap", `${Math.round(Math.min(26, 8 + entry.fade * 1.5))}px`); } };
  const top = els.rundown.scrollTop;
  let group = null, kind = "";
  const nodes = [];
  entries.forEach((entry, n) => {
    if (entry.type === "link") {
      group = null;
      const link = el("li", `rd-link ${entry.status}`); link.dataset.start = entry.start; link.dataset.end = entry.start + entry.seconds * 1000;
      link.dataset.n = n; link.dataset.id = entry.id; link.draggable = n > 0;
      const status = { planned: "to be written", making: "being made", ready: "ready", failed: "failed: music instead" }[entry.status] || entry.status;
      const tab = join(entry); if (tab) { link.append(tab); lap(link, entry); }
      const head = el("div", "rd-row");
      head.append(el("span", "rd-time", at(entry.start)), el("b", "", deskTitle(entry)), el("span", "faint small", `${clock(entry.seconds)} · ${status}`));
      head.append(entry.status === "ready" ? button("Hear", () => hear(`/Audio/${entry.id}/stream`, deskTitle(entry), station.name)) : el("span", ""), controls(entry, n));
      link.append(head);
      if (entry.status === "making") link.append(progressLine(entry.progress, "Being written and spoken"));
      if (entry.text) link.append(el("p", "small rd-text", `"${entry.text}"`));
      if (entry.error) link.append(el("p", "small refresh-failed", entry.error));
      nodes.push(link); return;
    }
    if (!group || kind !== entry.type) {
      kind = entry.type;
      group = el("li", entry.type === "ad" ? "rd-brk" : "rd-run");
      const tab = join(entry); if (tab) { group.append(tab); lap(group, entry); }
      group.append(el("p", "rd-head", entry.type === "ad" ? `Break · ${at(entry.start)}` : "Songs"));
      nodes.push(group);
    } else { const tab = join(entry); if (tab) { tab.classList.add("inside"); group.append(tab); } }
    const row = el("div", "rd-row"); row.dataset.start = entry.start; row.dataset.end = entry.start + entry.seconds * 1000;
    row.dataset.n = n; row.dataset.id = entry.id; row.draggable = n > 0;
    const title = el("span", "rd-title", entry.type === "song" ? `${entry.title}${entry.artist ? ` · ${entry.artist}` : ""}` : entry.title);
    if (entry.resumed) title.append(el("span", "faint small", "  carries on"));
    row.append(el("span", "rd-time", at(entry.start)), title, el("span", "faint small", clock(entry.seconds)));
    row.append(entry.type === "ad" ? button("Hear", () => hear(`/Audio/${entry.id}/stream`, entry.title, station.name)) : el("span", ""), controls(entry, n));
    group.append(row);
  });
  // The one before leaves room at its foot for what comes in over it.
  nodes.forEach((node, n) => { if (n && node.classList.contains("rd-lap")) nodes[n - 1].style.paddingBottom = `calc(10px + ${node.style.getPropertyValue("--lap")})`; });
  els.rundown.replaceChildren(...nodes);
  els.rundown.scrollTop = top;
}
// Every second: the clock of what is on air, by this computer's clock since the last news.
function deskTick() {
  if (!desk?.plan) return;
  const { plan, els } = desk, now = Date.now() - desk.shift, entries = plan.entries;
  let i = entries.findIndex(e => now < e.start + e.seconds * 1000);
  if (i < 0) i = entries.length - 1;
  const current = entries[i], next = entries[i + 1];
  if (!current) return;
  const into = Math.max(0, (now - current.start) / 1000), left = Math.max(0, current.seconds - into);
  const title = deskTitle(current);
  if (els.title.textContent !== title) els.title.textContent = title;
  els.artist.textContent = current.type === "song" ? current.artist || "" : current.type === "ad" ? "Ad break" : "The hosts are talking";
  // A new item starts its bar from the left at once, without sliding back.
  els.fill.style.transition = desk.onAir === current.id ? "" : "none"; desk.onAir = current.id;
  els.fill.style.width = `${Math.min(100, 100 * into / Math.max(1, current.seconds))}%`;
  els.at.textContent = clock(into); els.left.textContent = `-${clock(left)}`;
  els.listeners.textContent = plan.listeners === 1 ? "1 device listening" : `${plan.listeners || 0} devices listening`;
  $("st-now").textContent = title; $("st-now-more").textContent = els.artist.textContent;
  els.next.textContent = next ? `Next: ${deskTitle(next)}${next.type === "song" && next.artist ? ` · ${next.artist}` : ""}` : "";
  for (const row of els.rundown.querySelectorAll("[data-start]")) {
    const on = now >= Number(row.dataset.start) && now < Number(row.dataset.end);
    row.classList.toggle("now", on); row.classList.toggle("done", now >= Number(row.dataset.end));
    // Settled: it starts within the minute.
    row.classList.toggle("locked", !on && Number(row.dataset.start) < now + (plan.lock_seconds || 60) * 1000 && now < Number(row.dataset.end));
  }
  // What is playing over the station, or about to.
  const playing = (plan.over || []).find(o => now < o.start + o.seconds * 1000);
  els.overNow.hidden = !playing;
  if (playing) els.overNow.textContent = now < playing.start ? `${playing.name} goes over the station in ${Math.ceil((playing.start - now) / 1000)} s, the station at ${Math.round(playing.duck * 100)}%.`
    : `${playing.name} is playing over the station (${clock((playing.start + playing.seconds * 1000 - now) / 1000)} left), the station at ${Math.round(playing.duck * 100)}%.`;
}
setInterval(deskTick, 1000);

// The station's socket: the schedule, its ads and its music, sent whenever they change.
let stSocket = null, stSocketFor = "";
function stationSocket() {
  const id = stPage?.id || "";
  if (stSocketFor === id && stSocket && stSocket.readyState <= 1) return;
  if (stSocket) { stSocket.onclose = null; stSocket.close(); stSocket = null; }
  stSocketFor = id;
  if (!id) return;
  const ws = stSocket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/backend/v1/admin/fm/${id}/socket?ApiKey=${encodeURIComponent(token)}`);
  ws.onopen = () => { if (desk?.plan) desk.plan.read = 0; };  // a restarted server counts afresh
  ws.onmessage = event => {
    if (stPage?.id !== id) return;
    const message = JSON.parse(event.data);
    if (message.type === "rundown") deskUpdate(message.data);
    if (message.type === "ads") { fmAdList = message.data.ads; adsRefresh(); deskPlay(); stationPicks(); }
    if (message.type === "music") { if (desk) desk.music = message.data; deskPlay(); musicShow(stPage.station, message.data); }
  };
  ws.onclose = () => { if (stSocket === ws) { stSocket = null; setTimeout(() => { if (stPage?.id === id) stationSocket(); }, 2000); } };
}

// ------------------------------------------------------------ The dashboard's socket
// One socket for the whole dashboard. The page says which topics the view it shows needs
// ({"type": "subscribe", "topics": [...], "activity_days": n}); the server sends each at
// once, then again only when it changed, as {"type": topic, "data": ...}. A view is drawn
// again only when its data changed, and then only where. While the socket is down, the
// views read over HTTP as they used to, until it is back (it retries every 2 s).
function dashLive() { return dash?.readyState === 1; }
function dashView() { return document.querySelector(".view:not([hidden])")?.dataset.view || ""; }
function dashTopics() {
  const topics = ["devices"];
  if (!user?.administrator) return topics;
  // Status always: the sidebar's badge says when the server is busy, whatever the page.
  topics.push("status");
  const view = dashView();
  if (view === "status") topics.push("activity", "failures");
  if (view === "fm" && !stPage) topics.push("stations");
  if (view === "settings") topics.push("requests");
  if (((view === "fm" && stPage) || view === "music") && bedsStation && !$("fm-beds").hidden) topics.push("beds");
  return topics;
}
function dashSubscribe() {
  if (!dashLive()) return;
  const message = JSON.stringify({ type: "subscribe", topics: dashTopics(), activity_days: activityDays });
  if (message === dashSent) return;
  // Dropped topics are sent afresh when asked for again; what was drawn stays (dashSeen).
  dashSent = message; dash.send(message);
}
function dashConnect() {
  if (!token || (dash && dash.readyState <= 1)) return;
  const ws = dash = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/backend/v1/dashboard/socket?ApiKey=${encodeURIComponent(token)}`);
  // A socket that doesn't open soon is as good as down.
  clearTimeout(dashFallback);
  dashFallback = setTimeout(() => { if (dash === ws && !dashLive()) dashPoll(); }, 4000);
  ws.onopen = () => {
    if (dash !== ws) return;
    clearTimeout(dashFallback); dashSent = ""; dashPolling = false;
    clearTimeout(polling); clearTimeout(devicePolling); clearTimeout(fmTimer); clearTimeout(bedsPolling);
    dashSubscribe(); tickUpdated();
  };
  ws.onmessage = event => { if (dash === ws) dashReceive(JSON.parse(event.data)); };
  ws.onclose = () => {
    if (dash !== ws) return;
    dash = null; dashSent = "";
    if (!token) return;
    dashPoll();
    setTimeout(dashConnect, 2000);
  };
}
function dashClose() {
  clearTimeout(dashFallback);
  if (dash) { const ws = dash; dash = null; ws.onclose = null; ws.close(); }
  dashSent = ""; dashSeen = {}; dashPolling = false;
}
// The socket is down: read what the page shows over HTTP (each keeps polling while it is).
function dashPoll() {
  if (!token || dashPolling) return;  // once per outage: the polls go on by themselves
  dashPolling = true;
  pollDevices();
  if (!user?.administrator) return;
  poll();
  if (dashView() === "fm" && !stPage) loadStations();
  if (dashView() === "settings") loadRequests();
  if (bedsStation && !$("fm-beds").hidden) loadBeds().catch(() => {});
}
function dashReceive(message) {
  const { type, data } = message;
  if (!data) return;
  const sig = JSON.stringify(data);
  if (dashSeen[type] === sig) return;  // the same as what is on the page
  dashSeen[type] = sig;
  if (type === "devices") renderDevices(data.devices || []);
  else if (type === "status") statusPushed(data);
  else if (type === "activity") { activityData = data; activityAt = Date.now(); activityShown(); }
  else if (type === "failures") { lastFailures = data.failures || []; failuresAt = Date.now(); renderFailures(); renderActivity(); }
  else if (type === "stations" && !stPage) stationsShow(data.settings, data.live);
  else if (type === "requests") requestsShow(data);
  else if (type === "beds" && bedsStation) loadBeds(data).catch(() => {});
}

// ------------------------------------------------------------ Request history (Settings)
// Every request made to ComfyUI, the language model and the web search. Sent over the
// dashboard socket when there is a new one; a row is only made once, new ones go on top.
let requestsData = null, requestsService = "";
const requestRows = new Map();
async function loadRequests() {
  try { requestsShow(await api("/backend/v1/admin/fm/ai/requests")); } catch { /* shown again on the next change */ }
}
function requestRow(r) {
  const failed = r.error || (r.status || 0) >= 400;
  const tr = el("tr", failed ? "req-bad" : "");
  const at = new Date(r.at * 1000);
  const time = el("td", "req-when", at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }));
  time.title = at.toLocaleString();
  const what = el("td", "", r.action); what.title = r.target;
  const detail = el("td", "req-detail", r.detail || ""); detail.title = r.detail || "";
  const result = el("td", "req-result", r.error ? r.error : r.status ? (r.status < 400 ? "OK" : `Refused (${r.status})`) : "");
  result.title = r.error || (r.status ? `HTTP ${r.status}` : "");
  const took = r.ms >= 60000 ? `${Math.floor(r.ms / 60000)} min ${Math.round(r.ms % 60000 / 1000)} s` : r.ms >= 1000 ? `${(r.ms / 1000).toFixed(1)} s` : `${r.ms} ms`;
  tr.append(time, el("td", "req-service", r.service), what, detail, result, el("td", "num", took));
  return tr;
}
function requestsShow(data) {
  requestsData = data;
  const total = data.services.reduce((n, s) => n + s.requests, 0);
  const tabs = [{ service: "", requests: total, failed: data.services.reduce((n, s) => n + s.failed, 0) }, ...data.services];
  if (requestsService && !data.services.some(s => s.service === requestsService)) requestsService = "";
  place($("req-services"), tabs.map(s => {
    const id = `req-tab-${s.service}`;
    let b = [...$("req-services").children].find(c => c.dataset.key === id);
    if (!b) {
      b = el("button", "tab"); b.type = "button"; b.dataset.key = id;
      b.addEventListener("click", () => { requestsService = s.service; requestsShow(requestsData); });
    }
    setText(b, `${s.service || "All"} · ${s.requests}${s.failed ? ` (${s.failed} failed)` : ""}`);
    b.setAttribute("aria-selected", String(requestsService === s.service));
    return b;
  }));
  const shown = data.requests.filter(r => !requestsService || r.service === requestsService);
  for (const id of [...requestRows.keys()]) if (!data.requests.some(r => r.id === id)) requestRows.delete(id);
  place($("req-rows"), shown.map(r => {
    if (!requestRows.has(r.id)) requestRows.set(r.id, requestRow(r));
    return requestRows.get(r.id);
  }));
  setHidden($("req-table"), !shown.length);
  setHidden($("req-empty"), shown.length > 0);
  setHidden($("req-clear"), !total);
  setHidden($("req-more"), total <= data.requests.length);
  setText("req-more", `Showing the latest ${data.requests.length} of ${total}. The newest ${data.kept} are kept.`);
}
$("req-clear").addEventListener("click", async () => {
  if (!confirm("Clear the whole request history?")) return;
  await api("/backend/v1/admin/fm/ai/requests", { method: "DELETE" });
  requestRows.clear(); loadRequests();
});

// ------------------------------------------------------------ Talk-over music (bed library)
// The music hosts and ads talk over, by mood: brought in from Jellyfin, or uploaded.
let bedsPolling = null;
async function loadBeds(data = null) {
  data ||= await api("/backend/v1/admin/fm/beds");
  fmBeds = data.moods;
  const moods = Object.keys(data.moods);
  fill("beds-moods", moods, () => moods.map(m => new Option(m)));
  const total = moods.reduce((n, m) => n + data.moods[m].length, 0);
  const mine = bedsStation && !bedsStation.library ? bedsMoodOf(bedsStation) : "";
  const generated = bedsStation?.rj?.bed_mood === "generated";
  setText("beds-summary", generated ? `${bedsStation.name} uses music generated for it, not these tracks. Change that above, under Music from.`
    : mine ? `${bedsStation.name} talks over the "${mine}" tracks (${(data.moods[mine] || []).length} of them): each link and ad plays over a different one. Pick another mood above, under Music from, and save. Moods are shared by all your stations.`
    : `${total} tracks in ${moods.length} moods.`);
  // The list is made again only when the tracks changed, not with each step of an import.
  const open = new Set([...$("beds-list").querySelectorAll("details[open]")].map(d => d.dataset.mood));
  fill("beds-list", [data.moods, mine, generated], () => moods.map(mood => {
    const tracks = data.moods[mood];
    const d = el("details", "beds-mood"); d.dataset.mood = mood; d.open = open.has(mood);
    const sum = el("summary", ""); sum.append(el("b", "", mood), ...(mood === mine && !generated ? [el("span", "studio-live beds-mine", "This station")] : []), el("span", "dim small", ` ${tracks.length} ${tracks.length === 1 ? "track" : "tracks"} · ${clock(tracks.reduce((n, t) => n + t.seconds, 0))}`));
    d.append(sum);
    const path = name => `/backend/v1/admin/fm/beds/${mood}/${encodeURIComponent(name)}`;
    for (const track of tracks) {
      const row = el("div", "studio-pick");
      row.append(el("span", "", track.name.replace(/\.[a-z0-9]+$/i, "")), el("span", "faint small", clock(track.seconds)));
      row.append(button("Play", () => hear(path(track.name), track.name.replace(/\.[a-z0-9]+$/i, ""), `Talk-over music · ${mood}`)));
      if (track.name.endsWith(".mp3")) {
        const move = document.createElement("select"); move.className = "beds-move"; move.setAttribute("aria-label", "Move to another mood");
        move.replaceChildren(new Option("Move to…", ""), ...moods.filter(m => m !== mood).map(m => new Option(m, m)), new Option("A new mood…", "+"));
        move.addEventListener("change", async () => {
          let to = move.value; move.value = "";
          if (to === "+") to = (prompt("The new mood's name (letters, digits, -):") || "").trim().toLowerCase().replace(/\s+/g, "-");
          if (!to) return;
          try { await api(path(track.name), { method: "PUT", body: JSON.stringify({ to }) }); await loadBeds(); } catch (error) { notice(error.message, true); }
        });
        row.append(move, button("Remove", async () => { await api(path(track.name), { method: "DELETE" }); await loadBeds(); }));
      }
      d.append(row);
    }
    const all = button("Remove this mood", async () => {
      if (!confirm(`Remove "${mood}" and its ${tracks.length} tracks from the server? Your Jellyfin library is not touched.`)) return;
      await api(`/backend/v1/admin/fm/beds/${mood}`, { method: "DELETE" }); await loadBeds();
    });
    all.classList.add("danger"); d.append(all);
    return d;
  }));
  const job = data.job;
  setHidden("beds-job", !job);
  if (job) {
    const parts = [`${job.added} added`];
    if (job.skipped) parts.push(`${job.skipped} already there`);
    if (job.failed) parts.push(`${job.failed} failed`);
    setText("beds-job-text", job.running ? `Bringing music into "${job.mood}": ${job.done} of ${job.total} (${parts.join(", ")})…` : `Brought into "${job.mood}": ${parts.join(", ")}${job.error ? ` · ${job.error}` : ""}.`);
    setWidth($("beds-job-bar").firstElementChild, `${job.total ? Math.round(100 * job.done / job.total) : 0}%`);
    setHidden("beds-stop", !job.running);
  }
  clearTimeout(bedsPolling);  // the socket brings the import's progress; this, while it's down
  if (job?.running && !$("fm-beds").hidden && !dashLive()) bedsPolling = setTimeout(() => loadBeds().catch(() => {}), 2000);
}
let bedsPicked = new Map();
function bedsShowPicked() {
  $("beds-picked").replaceChildren(...[...bedsPicked].map(([id, name]) => {
    const chip = el("button", "chip", `${name} ×`); chip.type = "button"; chip.setAttribute("aria-label", `Remove ${name}`);
    chip.addEventListener("click", () => { bedsPicked.delete(id); bedsShowPicked(); });
    return chip;
  }));
}
async function bedsSource() {
  const kind = $("beds-type").value, options = $("beds-options"), search = $("beds-search");
  bedsPicked = new Map(); bedsShowPicked(); options.replaceChildren(); search.value = "";
  const listed = kind === "playlist" || kind === "genre" || kind === "library";
  search.hidden = listed;
  search.placeholder = `Find ${kind === "artist" || kind === "album" ? "an" : "a"} ${kind}`;
  if (!listed) return;
  const entries = kind === "library" ? [...$("library").options].filter(o => o.value).map(o => ({ id: o.value, name: o.text }))
    : await fmLoadOptions(kind) || [];
  bedsOffer(entries.map(e => ({ id: e.id, name: e.name, note: e.count ? `${e.count} songs` : "" })));
}
function bedsOffer(entries) {
  $("beds-options").replaceChildren(...entries.map(e => {
    const label = el("label", "check"), box = document.createElement("input");
    box.type = "checkbox"; box.checked = bedsPicked.has(e.id);
    box.addEventListener("change", () => { if (box.checked) bedsPicked.set(e.id, e.name); else bedsPicked.delete(e.id); bedsShowPicked(); });
    label.append(box, ` ${e.name} `, el("span", "faint small", e.note || ""));
    return label;
  }));
  if (!entries.length) $("beds-options").append(el("p", "faint small", "Nothing found."));
}
let bedsTimer;
$("beds-search").addEventListener("input", () => {
  clearTimeout(bedsTimer);
  bedsTimer = setTimeout(async () => {
    const kind = $("beds-type").value, term = $("beds-search").value.trim();
    if (term.length < 2) { $("beds-options").replaceChildren(); return; }
    const page = await request(fmSearchPath(kind, term), {}).catch(() => ({ Items: [] }));
    if ($("beds-search").value.trim() !== term) return;
    bedsOffer((page.Items || []).map(i => ({ id: i.Id, name: i.Name, note: kind === "artist" ? "" : (i.Artists || [i.AlbumArtist]).filter(Boolean).join(", ") })));
  }, 300);
});
$("beds-type").addEventListener("change", () => bedsSource().catch(e => notice(e.message, true)));
// Opens under a station's card, on that station's mood.
let bedsStation = null;
const bedsMoodOf = station => station.rj?.bed_mood && station.rj.bed_mood !== "generated" ? station.rj.bed_mood : ({ late_night: "chill", minimal: "chill" }[station.rj?.style] || "upbeat");
async function openStationBeds(li, station) {
  const panel = $("fm-beds");
  bedsStation = station; li.append(panel); panel.hidden = false;
  $("beds-close").hidden = Boolean(station.library);
  const mood = station.library ? "" : bedsMoodOf(station);
  $("fm-beds-title").textContent = "Talk-over music";
  $("beds-mood").value = mood;
  await loadBeds();
  for (const d of $("beds-list").querySelectorAll("details")) d.open = d.dataset.mood === mood;
  dashSubscribe();
  await bedsSource();
}
$("beds-close").addEventListener("click", () => { $("fm-beds").hidden = true; bedsStation = null; dashSubscribe(); });
const bedsMood = () => $("beds-mood").value.trim().toLowerCase().replace(/\s+/g, "-");
$("beds-import").addEventListener("click", () => action($("beds-import"), async () => {
  if (!bedsMood()) throw new Error("Name the mood these tracks are for: upbeat, chill, or your own.");
  if (!bedsPicked.size) throw new Error("Pick what to bring in first.");
  const job = await api("/backend/v1/admin/fm/beds/import", { method: "POST", body: JSON.stringify({ mood: bedsMood(), type: $("beds-type").value, ids: [...bedsPicked.keys()].slice(0, 50), limit: Math.max(1, Math.min(300, +$("beds-limit").value || 100)) }) });
  notice(`Bringing ${job.total} tracks into "${job.mood}"…`);
  await loadBeds();
}));
$("beds-stop").addEventListener("click", () => action($("beds-stop"), async () => { await api("/backend/v1/admin/fm/beds/import", { method: "DELETE" }); await loadBeds(); }));
$("beds-upload").addEventListener("click", () => action($("beds-upload"), async () => {
  const files = [...$("beds-files").files];
  if (!bedsMood()) throw new Error("Name the mood these tracks are for.");
  if (!files.length) throw new Error("Choose audio files first.");
  let data = null;
  for (const [n, file] of files.entries()) {
    notice(`Uploading ${n + 1} of ${files.length}: ${file.name}`);
    data = await api(`/backend/v1/admin/fm/beds/${encodeURIComponent(bedsMood())}?name=${encodeURIComponent(file.name)}`, { method: "POST", body: file, headers: { "Content-Type": "application/octet-stream" } });
  }
  $("beds-files").value = ""; notice(`${files.length} ${files.length === 1 ? "track" : "tracks"} added.`);
  await loadBeds(data);
}));

// ------------------------------------------------------------ Play a song on a device
// From Discover: any of your devices that is online, to play the song now, next or last, or
// to start a radio from it there.
let openMenu = null;
function closeDeviceMenu() {
  if (!openMenu) return;
  openMenu.row.classList.remove("menu-open"); openMenu.menu.remove(); openMenu = null;
}
document.addEventListener("click", event => { if (openMenu && !openMenu.menu.contains(event.target) && !event.target.closest(".act")) closeDeviceMenu(); });
document.addEventListener("keydown", event => { if (event.key === "Escape") closeDeviceMenu(); });
async function sendToDevice(device, item, how) {
  let ids = [item.Id], action = how, said = { play: "Playing", play_next: "Playing next", play_last: "Added to the queue" }[how];
  if (how === "radio") {
    const session = await api("/backend/v1/radio/sessions", { method: "POST", body: JSON.stringify({ seed_id: item.Id, ...scope() }) });
    const batch = await api(`/backend/v1/radio/sessions/${encodeURIComponent(session.session_id)}/next?limit=40`, { method: "POST" });
    ids = [item.Id, ...(batch.items || []).map(i => i.Id).filter(id => id !== item.Id)];
    action = "play"; said = `Radio from ${item.Name} started`;
  }
  await api("/backend/v1/devices/command", { method: "POST", body: JSON.stringify({ device_id: device.device_id, action, item_ids: ids }) });
  notice(`${said} on ${device.name || "the device"}.`);
  closeDeviceMenu(); setTimeout(pollDevices, 800);
}
async function deviceMenu(row, actions, item) {
  const again = openMenu?.row === row;
  closeDeviceMenu();
  if (again) return;
  // Fresh, so a device that just came online (or went away) is right.
  try { lastDevices = (await api("/backend/v1/devices")).devices; } catch {}
  const devices = (lastDevices || []).filter(d => d.online && d.controllable);
  const menu = el("div", "device-menu"); menu.setAttribute("role", "menu");
  menu.append(el("p", "label", devices.length ? `Play "${item.Name || "this song"}" on` : "No device is online"));
  if (!devices.length) menu.append(el("p", "dim small", "Open MĒDU on a computer or phone, then try again."));
  for (const device of devices) {
    const line = el("div", "device-line");
    const name = el("span", "device-name"); name.append(icon(kindIcon(device)), el("b", "", device.name || "Device"));
    if (device.now_playing && !device.now_playing.paused) name.append(el("span", "faint small", "playing"));
    const ways = el("div", "device-ways");
    for (const [how, label] of [["play", "Play"], ["play_next", "Play next"], ["play_last", "Add to queue"], ["radio", "Start radio"]]) {
      ways.append(button(label, () => sendToDevice(device, item, how)));
    }
    line.append(name, ways); menu.append(line);
  }
  actions.append(menu); row.classList.add("menu-open");
  // Near the bottom of the window, or behind the player bar or a phone's tab bar, it opens
  // upwards instead.
  const bars = [$("playerbar"), document.querySelector(".side")].filter(bar => !bar.hidden && getComputedStyle(bar).position === "fixed");
  const floor = Math.min(innerHeight, ...bars.map(bar => bar.getBoundingClientRect().top));
  const box = menu.getBoundingClientRect();
  if (box.bottom > floor - 8 && actions.getBoundingClientRect().top - box.height > 8) menu.classList.add("up");
  openMenu = { row, menu };
}

// An ad's music under the voice: a slider, set by dragging or the scroll wheel; 0 is automatic.
function spotLevel() { const v = Number($("spot-level").value); $("spot-level-out").textContent = v ? `${v}%` : "automatic (very quiet)"; }
$("spot-level").addEventListener("input", spotLevel);
$("spot-level").addEventListener("wheel", event => { event.preventDefault(); const box = $("spot-level"); box.value = Math.max(0, Math.min(100, Number(box.value) + (event.deltaY < 0 ? 5 : -5))); spotLevel(); }, { passive: false });
