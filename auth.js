// Ship By accounts: sign up / sign in / password reset with email, captcha, and cloud-synced shipments.
// Backend: Supabase (auth + Postgres with row-level security). Captcha: Cloudflare Turnstile,
// verified by Supabase on the server, so it can't be skipped by editing this page.
(() => {
const C = window.SHIPBY_CONFIG || {};
const app = window.ShipBy;
const bar = document.getElementById("acct");
if (!app || !bar) return;
if (!(C.supabaseUrl && C.supabaseAnonKey && window.supabase)) {
  console.info("[Ship By] Accounts are off: fill in config.js to enable sign-in. Plans are saved in this browser only.");
  return;
}
const sb = window.supabase.createClient(C.supabaseUrl, C.supabaseAnonKey, {
  auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true }
});
const HERE = location.origin + location.pathname;

// ---------- tiny DOM helper ----------
function h(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e[k] = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  e.append(...kids.filter(x => x != null && x !== false));
  return e;
}

// ---------- state ----------
let user = null;         // signed-in user
let list = [];           // [{id,title,updated_at}]
let current = null;      // id of the shipment on screen
let loading = false;     // true while we replace the plan, so it isn't echoed back as an edit
let syncTimer = 0, syncState = "", dirty = false;

const lastKey = () => "shipby.last:" + user.id;
const cacheKey = id => "shipby.v1:" + user.id + ":" + id;
const msg = e => (e && (e.message || e.error_description)) || "Something went wrong. Try again.";

// ---------- captcha (Cloudflare Turnstile) ----------
let tsLoad = null;
function loadTurnstile() {
  if (!C.turnstileSiteKey) return Promise.resolve(null);
  return tsLoad ||= new Promise((res, rej) => {
    const s = h("script", { src: "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit", async: true });
    s.onload = () => res(window.turnstile);
    s.onerror = () => { tsLoad = null; rej(new Error("The captcha couldn't load. Check your connection and try again.")); };
    document.head.append(s);
  });
}
function captcha(box) {
  const c = { token: null, id: null, need: !!C.turnstileSiteKey };
  if (!c.need) { box.remove(); return c; }
  loadTurnstile().then(ts => {
    if (!box.isConnected) return;
    c.id = ts.render(box, {
      sitekey: C.turnstileSiteKey, theme: "dark",
      callback: t => { c.token = t; },
      "expired-callback": () => { c.token = null; },
      "error-callback": () => { c.token = null; }
    });
  }).catch(e => { box.textContent = e.message; box.className = "err"; });
  c.reset = () => { c.token = null; try { window.turnstile?.reset(c.id); } catch {} };
  c.remove = () => { try { window.turnstile?.remove(c.id); } catch {} };
  return c;
}

// ---------- password rules ----------
function pwProblem(p, email) {
  if (p.length < 10) return "Use at least 10 characters.";
  if (p.length > 72) return "Use 72 characters or fewer.";
  if (!/[a-z]/i.test(p) || !/\d/.test(p)) return "Use at least one letter and one number.";
  if (email && p.toLowerCase().includes(email.split("@")[0].toLowerCase())) return "Don't put your email name in the password.";
  if (/^(.)\1+$/.test(p) || /password|qwerty|123456|shipby/i.test(p)) return "That password is too easy to guess.";
  return "";
}
function pwScore(p) {
  let s = 0;
  if (p.length >= 10) s++; if (p.length >= 14) s++;
  if (/[a-z]/.test(p) && /[A-Z]/.test(p)) s++;
  if (/\d/.test(p)) s++; if (/[^\w\s]/.test(p)) s++;
  return Math.min(4, s);
}
function pwField(id, label, autocomplete, withMeter) {
  const input = h("input", { id, type: "password", autocomplete, required: true, maxlength: 72 });
  const show = h("button", { type: "button", text: "Show", "aria-label": "Show password" });
  show.onclick = () => { const t = input.type === "password"; input.type = t ? "text" : "password"; show.textContent = t ? "Hide" : "Show"; };
  const field = h("div", { class: "field" }, h("label", { for: id, text: label }), h("div", { class: "pw" }, input, show));
  if (withMeter) {
    const fill = h("i"); field.append(h("div", { class: "meter", "aria-hidden": "true" }, fill));
    const colors = ["#ff6b5b", "#ff6b5b", "#ffb627", "#5fd39a", "#5fd39a"];
    input.addEventListener("input", () => { const s = pwScore(input.value); fill.style.width = (input.value ? 10 + s * 22.5 : 0) + "%"; fill.style.background = colors[s]; });
  }
  return { field, input };
}

// ---------- brute-force slowdown (the server also rate-limits) ----------
const fails = { n: 0, until: 0 };
function lockedFor() { return Math.max(0, Math.ceil((fails.until - Date.now()) / 1000)); }
function noteFail() { fails.n++; if (fails.n >= 5) fails.until = Date.now() + Math.min(300, 15 * 2 ** (fails.n - 5)) * 1000; }

// ---------- auth dialog ----------
let openSheet = null;
function closeAuth() { openSheet?.(); openSheet = null; }

function authDialog(mode) {
  closeAuth();
  const titles = { signin: "Sign in", signup: "Create your account", forgot: "Reset your password", recovery: "Set a new password", change: "Change password" };
  const back = h("div", { class: "sheet", role: "dialog", "aria-modal": "true", "aria-labelledby": "authTitle" });
  const panel = h("form", { class: "panel auth", novalidate: true });
  back.append(panel);
  panel.append(h("h3", { id: "authTitle", text: titles[mode] }));

  if (mode === "signin" || mode === "signup") {
    const tabs = h("div", { class: "tabs", role: "group", "aria-label": "Account" });
    for (const [m, t] of [["signin", "Sign in"], ["signup", "Create account"]])
      tabs.append(h("button", { type: "button", text: t, "aria-pressed": String(m === mode), onclick: () => authDialog(m) }));
    panel.append(tabs);
  }
  const blurb = {
    signin: "Your shipments sync to every device you sign in on.",
    signup: "We'll email you a link to confirm the address before you can sign in.",
    forgot: "Enter the email you signed up with and we'll send a reset link.",
    recovery: "Choose a new password for your account.",
    change: "Choose a new password for " + (user?.email || "your account") + "."
  }[mode];
  panel.append(h("p", { class: "note", text: blurb }));

  let email = null, pw = null, pw2 = null;
  if (mode === "signin" || mode === "signup" || mode === "forgot") {
    email = h("input", { id: "aEmail", type: "email", autocomplete: "email", required: true, maxlength: 254, inputmode: "email", spellcheck: "false" });
    panel.append(h("div", { class: "field" }, h("label", { for: "aEmail", text: "Email" }), email));
  }
  if (mode !== "forgot") {
    const newPw = mode !== "signin";
    const f = pwField("aPw", newPw ? "New password" : "Password", newPw ? "new-password" : "current-password", newPw);
    pw = f.input; panel.append(f.field);
    if (newPw) {
      panel.append(h("p", { class: "note", text: "At least 10 characters, with a letter and a number." }));
      const g = pwField("aPw2", "Type it again", "new-password", false);
      pw2 = g.input; panel.append(g.field);
    }
  }
  // honeypot: invisible to people, bots tend to fill every field
  const trap = h("input", { type: "text", name: "website", tabindex: "-1", autocomplete: "off" });
  panel.append(h("div", { class: "hp", "aria-hidden": "true" }, trap));

  const needsCaptcha = mode === "signin" || mode === "signup" || mode === "forgot";
  const capBox = h("div", { class: "captcha" });
  if (needsCaptcha) panel.append(capBox);
  const cap = needsCaptcha ? captcha(capBox) : { need: false };

  const err = h("p", { class: "err", role: "alert" });
  const ok = h("p", { class: "ok", role: "status" });
  const go = h("button", { class: "btn primary", type: "submit", text: { signin: "Sign in", signup: "Create account", forgot: "Send reset link", recovery: "Save new password", change: "Save new password" }[mode] });
  panel.append(err, ok, go);

  const links = h("div", { class: "links" });
  if (mode === "signin") links.append(h("button", { type: "button", text: "Forgot password?", onclick: () => authDialog("forgot") }));
  if (mode === "forgot") links.append(h("button", { type: "button", text: "Back to sign in", onclick: () => authDialog("signin") }));
  if (mode === "signup") links.append(h("button", { type: "button", text: "Resend confirmation email", onclick: () => resend() }));
  links.append(h("button", { type: "button", text: "Close", onclick: closeAuth }));
  panel.append(links);

  async function resend() {
    err.textContent = ""; ok.textContent = "";
    const e = email.value.trim();
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e)) { err.textContent = "Enter your email first."; return; }
    if (cap.need && !cap.token) { err.textContent = "Complete the captcha first."; return; }
    const { error } = await sb.auth.resend({ type: "signup", email: e, options: { captchaToken: cap.token || undefined, emailRedirectTo: HERE } });
    cap.need && cap.reset();
    if (error) err.textContent = msg(error); else ok.textContent = "If that address is waiting for confirmation, a new link is on its way.";
  }

  panel.onsubmit = async ev => {
    ev.preventDefault();
    err.textContent = ""; ok.textContent = "";
    if (trap.value) { ok.textContent = "Check your inbox."; return; }   // bot: pretend it worked
    const e = email ? email.value.trim().toLowerCase() : "";
    if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e)) { err.textContent = "Enter a valid email address."; email.focus(); return; }
    if (pw && !pw.value) { err.textContent = "Enter your password."; pw.focus(); return; }
    if (pw2) {
      const p = pwProblem(pw.value, e || user?.email);
      if (p) { err.textContent = p; pw.focus(); return; }
      if (pw.value !== pw2.value) { err.textContent = "The two passwords don't match."; pw2.focus(); return; }
    }
    if (mode === "signin" && lockedFor()) { err.textContent = `Too many attempts. Try again in ${lockedFor()}s.`; return; }
    if (cap.need && !cap.token) { err.textContent = "Complete the captcha first."; return; }

    go.disabled = true; const label = go.textContent; go.textContent = "Working…";
    const captchaToken = cap.token || undefined;
    let error = null;
    try {
      if (mode === "signin") {
        ({ error } = await sb.auth.signInWithPassword({ email: e, password: pw.value, options: { captchaToken } }));
        if (error) { noteFail(); if (/confirm/i.test(error.message)) error = { message: "Confirm your email first: open the link we sent you, or create the account again to resend it." }; else if (/invalid/i.test(error.message)) error = { message: "That email and password don't match." }; }
        else { fails.n = 0; closeAuth(); app.toast("Signed in"); }
      } else if (mode === "signup") {
        const r = await sb.auth.signUp({ email: e, password: pw.value, options: { captchaToken, emailRedirectTo: HERE } });
        error = r.error;
        if (!error) {
          if (r.data.session) { closeAuth(); app.toast("Account created"); }
          else { panel.querySelectorAll(".field,.note,.captcha,.tabs").forEach(n => n.remove()); go.remove(); links.firstChild?.remove();
                 ok.textContent = `Almost done. We sent a confirmation link to ${e}. Open it on this device to finish creating your account.`; }
        }
      } else if (mode === "forgot") {
        ({ error } = await sb.auth.resetPasswordForEmail(e, { captchaToken, redirectTo: HERE }));
        if (!error) { ok.textContent = "If an account uses that email, a reset link is on its way. It expires in an hour."; go.remove(); }
      } else {
        ({ error } = await sb.auth.updateUser({ password: pw.value }));
        if (!error) { closeAuth(); app.toast("Password updated"); }
      }
    } catch (x) { error = x; }
    if (error) err.textContent = msg(error);
    if (go.isConnected) { go.disabled = false; go.textContent = label; }
    if (cap.need) cap.reset();
  };

  const onKey = e => { if (e.key === "Escape" && mode !== "recovery") closeAuth(); };
  back.onclick = e => { if (e.target === back && mode !== "recovery") closeAuth(); };
  document.addEventListener("keydown", onKey);
  document.body.append(back);
  openSheet = () => { cap.remove?.(); document.removeEventListener("keydown", onKey); back.remove(); };
  (email || pw)?.focus();
}

// ---------- cloud shipments ----------
function setSync(s) { syncState = s; const el = document.getElementById("syncTxt"); if (el) { el.textContent = s; el.className = "sync" + (s === "Not saved" ? " err" : ""); } }

async function push() {
  clearTimeout(syncTimer);
  if (!user || !current || !dirty) return;
  dirty = false;
  const data = app.get();
  setSync("Saving…");
  const { error } = await sb.from("shipments").update({ title: data.title, data }).eq("id", current);
  if (error) { dirty = true; setSync("Not saved"); console.warn("[Ship By] sync failed", error); return; }
  const row = list.find(r => r.id === current);
  if (row && row.title !== data.title) { row.title = data.title; renderBar(); }
  setSync("Saved");
}
app.onChange = () => {
  if (loading || !user || !current) return;
  dirty = true; setSync("Editing…");
  clearTimeout(syncTimer); syncTimer = setTimeout(push, 900);
};
document.addEventListener("visibilitychange", () => { if (document.hidden) push(); });
window.addEventListener("online", () => { if (dirty) push(); });

async function refreshList() {
  const { data, error } = await sb.from("shipments").select("id,title,updated_at").order("updated_at", { ascending: false });
  if (error) throw error;
  list = data;
}
async function createShipment(data, quiet) {
  const { data: row, error } = await sb.from("shipments").insert({ title: data.title, data }).select("id,title,updated_at").single();
  if (error) { app.toast(msg(error)); return null; }
  list.unshift(row);
  if (!quiet) app.toast("Shipment created");
  return row.id;
}
async function openShipment(id) {
  await push();
  const { data, error } = await sb.from("shipments").select("data").eq("id", id).single();
  if (error) { app.toast(msg(error)); return; }
  current = id;
  try { localStorage.setItem(lastKey(), id); } catch {}
  loading = true; app.load(data.data, cacheKey(id)); loading = false;
  setSync("Saved"); renderBar();
}
async function deleteShipment() {
  const row = list.find(r => r.id === current); if (!row) return;
  if (!confirm(`Delete "${row.title}"? This can't be undone.`)) return;
  const { error } = await sb.from("shipments").delete().eq("id", current);
  if (error) { app.toast(msg(error)); return; }
  try { localStorage.removeItem(cacheKey(current)); } catch {}
  list = list.filter(r => r.id !== current); current = null; dirty = false;
  const next = list[0]?.id || await createShipment(app.blank(), true);
  if (next) await openShipment(next);
  app.toast("Shipment deleted");
}

let sessionUser = undefined;
async function onSession(session) {
  const u = session?.user || null;
  if ((u?.id || null) === (sessionUser?.id ?? null) && sessionUser !== undefined) { user = u; renderBar(); return; }
  sessionUser = u;
  user = u; current = null; list = []; dirty = false;
  if (!user) { loading = true; app.useGuest(); loading = false; renderBar(); return; }
  renderBar(true);
  try {
    await refreshList();
    if (!list.length) {
      // first sign-in: move the plan they were working on as a guest into their account
      const id = await createShipment(app.get(), true);
      if (id) app.toast("Your plan is now saved to your account");
    }
    let last = null; try { last = localStorage.getItem(lastKey()); } catch {}
    const pick = list.find(r => r.id === last)?.id || list[0]?.id;
    if (pick) await openShipment(pick);
  } catch (e) { app.toast(msg(e)); setSync("Not saved"); }
  renderBar();
}

// ---------- header bar ----------
let openMenu = null;
document.addEventListener("click", e => { if (openMenu && !openMenu.contains(e.target)) openMenu.removeAttribute("open"); });
function renderBar(busy) {
  bar.replaceChildren();
  if (!user) {
    bar.append(
      h("button", { class: "btn sm", type: "button", text: "Sign in", onclick: () => authDialog("signin") }),
      h("button", { class: "btn sm primary", type: "button", text: "Create account", onclick: () => authDialog("signup") })
    );
    return;
  }
  if (busy) { bar.append(h("span", { class: "sync", text: "Loading your shipments…" })); return; }
  const sel = h("select", { "aria-label": "Shipment" });
  list.forEach(r => sel.append(h("option", { value: r.id, text: r.title || "Untitled", selected: r.id === current })));
  sel.onchange = () => openShipment(sel.value);
  const add = h("button", { class: "btn sm", type: "button", text: "+ New", title: "Track a new shipment" });
  add.onclick = async () => { await push(); const id = await createShipment(app.blank()); if (id) await openShipment(id); };
  const menu = h("details", { class: "menu" });
  const close = () => menu.removeAttribute("open");
  menu.append(
    h("summary", { class: "btn sm", "aria-label": "Account menu", text: "Account ▾" }),
    h("div", { class: "pop" },
      h("div", { class: "who", text: "Signed in as " + user.email }),
      h("button", { type: "button", text: "Change password", onclick: () => { close(); authDialog("change"); } }),
      h("button", { type: "button", class: "danger", text: "Delete this shipment", onclick: () => { close(); deleteShipment(); } }),
      h("button", { type: "button", text: "Sign out", onclick: async () => { close(); await push(); await sb.auth.signOut(); app.toast("Signed out"); } })
    )
  );
  openMenu = menu;
  bar.append(sel, add, h("span", { class: "sync", id: "syncTxt", text: syncState }), menu);
}

// ---------- start ----------
// links in emails come back with errors in the URL hash (e.g. an expired reset link)
const hp = new URLSearchParams(location.hash.slice(1));
if (hp.get("error_description")) {
  const t = hp.get("error_description").replace(/\+/g, " ");
  setTimeout(() => app.sheet("That link didn't work", t + ". Ask for a new one from the sign-in box."), 300);
  history.replaceState(null, "", location.pathname + location.search);
}
sb.auth.onAuthStateChange((event, session) => {
  // run outside the callback: calling Supabase from inside it can deadlock
  setTimeout(() => {
    if (event === "PASSWORD_RECOVERY") authDialog("recovery");
    onSession(session);
  }, 0);
});
renderBar();
})();
