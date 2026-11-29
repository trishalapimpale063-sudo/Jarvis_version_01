"use strict";

const $ = id => document.getElementById(id);
const statuses = {online: "Online", offline: "Offline", busy: "Busy", locked: "Locked",
  unavailable: "Desktop unavailable", revoked: "Revoked", queued: "Queued", running: "Running",
  awaiting_confirmation: "Needs approval", completed: "Completed", failed: "Failed",
  cancelled: "Cancelled", expired: "Expired", uncertain: "Outcome uncertain"};
const finished = new Set(["completed", "failed", "cancelled", "expired", "uncertain"]);
const state = {token: "", email: "", devices: [], selected: "", generation: 0, busy: false,
  draft: null, done: new Map(), notifications: false, fingerprint: "", submitting: false, pairing: false};
const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
let config, installation, recognition;

function notice(text = "") {
  const node = $("settings").open ? $("dialog-status") : $("notice");
  node.textContent = text;
  node.hidden = !text;
}

async function api(path, data) {
  const token = state.token;
  const headers = token ? {Authorization: "Bearer " + token} : {};
  const options = {headers, cache: "no-store", signal: AbortSignal.timeout(12000)};
  if (data !== undefined) Object.assign(options, {method: "POST", body: JSON.stringify(data)});
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, options);
  if (response.status === 401) {
    if (state.token === token) logout();
    if (config && config.tailnet && path !== "/api/session") {
      tailnetSession();
      throw Error("Reconnecting through Tailscale…");
    }
    throw Error(config && config.tailnet ? "Open this page with Tailscale connected on your phone."
                                         : "Your session has ended. Sign in again.");
  }
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw Error(error.message || "The relay could not complete this request.");
  }
  return response.json();
}

function renderSession() {
  if ($("login")) $("login").hidden = !!state.token;        // removed in Tailscale mode
  $("settings-button").hidden = !state.token;
  $("account").textContent = state.email
    || (config && config.tailnet ? "Connecting through Tailscale…" : "Your laptop, within reach");
  $("pairing").hidden = !state.token || (state.devices.length > 0 && !$("pair-link").value && !state.pairing);
  $("workspace").hidden = !state.token || !state.selected;
}

function logout() {
  ++state.generation;
  state.token = state.email = "";
  state.devices = [];
  state.done.clear();
  selectDevice("");
  state.pairing = false;
  if (recognition) recognition.abort();
  $("command").value = "";
  $("settings").close();
  renderSession();
}

function devicePath() { return "/api/devices/" + encodeURIComponent(state.selected); }

function selectDevice(id) {
  state.selected = id;
  $("context-label").hidden = true;
  $("question-context").replaceChildren(new Option("New question", ""));
  state.draft = null;
  state.fingerprint = "";
  $("tasks").replaceChildren();
  $("empty").hidden = false;
}

function updateDevices(devices) {
  const previous = state.selected;
  state.devices = devices;
  if (!devices.some(device => device.id === previous)) selectDevice(devices[0]?.id || "");
  const select = $("device");
  if (JSON.stringify(devices.map(d => [d.id, d.name])) !== select.dataset.entries) {
    select.dataset.entries = JSON.stringify(devices.map(d => [d.id, d.name]));
    select.replaceChildren(...devices.map(device => new Option(device.name, device.id)));
  }
  select.value = state.selected;
  const device = devices.find(d => d.id === state.selected);
  $("availability").textContent = statuses[device?.status] || "Offline";
  $("ask").disabled = $("send").disabled = state.submitting || !device || device.status === "revoked";
  $("revoke-device").disabled = !device || device.status === "revoked";
  renderSession();
}

async function notify(task) {
  if (!state.notifications || !document.hidden || Notification.permission !== "granted") return;
  const registration = await navigator.serviceWorker.getRegistration();
  if (registration) await registration.showNotification("JARVIS Anywhere", {
    body: "Task " + statuses[task.status].toLowerCase() + ".", tag: task.id, icon: "/assets/icon-192.png"
  });
}

function renderTasks(tasks) {
  const fingerprint = JSON.stringify(tasks);
  if (fingerprint === state.fingerprint) return;
  state.fingerprint = fingerprint;
  const context = $("question-context");
  const selected = context.value;
  const answers = tasks.filter(task => task.mode === "question" && task.status === "completed");
  context.replaceChildren(new Option("New question", ""), ...answers.map(task => new Option(task.text, task.id)));
  if (answers.some(task => task.id === selected)) context.value = selected;
  $("context-label").hidden = !answers.length;
  const known = state.done.has(state.selected);
  const previous = state.done.get(state.selected) || new Map();
  state.done.set(state.selected, new Map(tasks.map(task => [task.id, task.status])));
  const list = $("tasks");
  list.replaceChildren();
  $("empty").hidden = tasks.length > 0;
  $("clear-history").hidden = !tasks.some(task => finished.has(task.status));
  for (const task of tasks) {
    if (known && previous.has(task.id) && previous.get(task.id) !== task.status && finished.has(task.status)) {
      notify(task).catch(() => {});
    }
    const card = document.createElement("li");
    card.className = "task";
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = statuses[task.status] || task.status;
    const stamp = document.createElement("time");
    const date = new Date(task.created * 1000);
    stamp.dateTime = date.toISOString();
    stamp.textContent = date.toLocaleString();
    const title = document.createElement("h3");
    title.textContent = task.text;
    card.append(badge, stamp, title);
    const result = task.status === "awaiting_confirmation" ? task.preview : task.result;
    if (result) {
      const paragraph = document.createElement("p");
      paragraph.textContent = result;
      card.append(paragraph);
    }
    if (["queued", "awaiting_confirmation"].includes(task.status)) {
      const actions = document.createElement("div");
      actions.className = "task-actions";
      const addDecision = (label, approve) => {
        const button = document.createElement("button");
        button.textContent = label;
        if (!approve) button.className = "secondary";
        const selected = state.selected;
        button.onclick = async () => {
          if (state.selected !== selected) return;
          for (const sibling of actions.children) sibling.disabled = true;
          try {
            await api(devicePath() + "/tasks/" + encodeURIComponent(task.id), {approve});
            await refresh();
          } catch (error) { notice(error.message); }
          finally { for (const sibling of actions.children) sibling.disabled = false; }
        };
        actions.append(button);
      };
      if (task.status === "awaiting_confirmation") addDecision("Approve action", true);
      addDecision("Cancel", false);
      card.append(actions);
    }
    list.append(card);
  }
}

$("clear-history").onclick = async () => {
  const selected = state.selected;
  if (!selected || !confirm("Remove finished tasks from this laptop's history? Queued and running tasks stay.")) return;
  $("clear-history").disabled = true;
  try {
    const answer = await api(devicePath() + "/history/clear", {});
    if (state.selected === selected) {
      state.fingerprint = "";
      notice(answer.removed === 1 ? "Removed 1 finished task." : `Removed ${answer.removed} finished tasks.`);
      await refresh();
    }
  } catch (error) { notice(error.message); }
  finally { $("clear-history").disabled = false; }
};

async function refresh() {
  if (!state.token || state.busy) return;
  state.busy = true;
  const generation = state.generation;
  try {
    const devices = await api("/api/devices");
    if (generation !== state.generation) return;
    updateDevices(devices);
    const selected = state.selected;
    if (selected) {
      const tasks = await api(devicePath() + "/tasks");
      if (generation === state.generation && state.selected === selected) renderTasks(tasks);
    }
  } catch (error) { notice(error.message); }
  finally { state.busy = false; }
}

$("login-form").onsubmit = async event => {
  event.preventDefault();
  const submit = event.submitter;
  submit.disabled = true;
  try {
    const password = $("password").value;
    $("password").value = "";
    if (config.local) {
      state.token = password;
      state.email = "Local demo";
    } else {
      const email = $("email").value.trim();
      const response = await fetch("https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key="
        + encodeURIComponent(config.firebase.apiKey), {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({email, password, returnSecureToken: true})});
      if (!response.ok) throw Error("Sign-in failed. Check your email and password.");
      const session = await response.json();
      state.token = session.idToken;
      state.email = session.email;
    }
    ++state.generation;
    notice();
    renderSession();
    await refresh();
  } catch (error) { notice(error.message); }
  finally { submit.disabled = false; }
};

$("pair-form").onsubmit = async event => {
  event.preventDefault();
  const submit = event.submitter;
  submit.disabled = true;
  try {
    const link = new URL($("pair-link").value);
    const values = new URLSearchParams(link.hash.slice(1));
    const pair = values.get("pair"), code = values.get("code");
    if (link.origin !== location.origin || !/^[a-f0-9]{32}$/.test(pair || "") || !code) {
      throw Error("Use the pairing link generated for this relay.");
    }
    await api("/api/devices/" + pair + "/pair", {code});
    $("pair-link").value = "";
    state.pairing = false;
    notice("Pairing requested. Approve this account on your laptop.");
    await refresh();
  } catch (error) { notice(error.message); }
  finally { submit.disabled = false; }
};

$("device").onchange = () => { selectDevice($("device").value); refresh(); };
$("composer").onsubmit = async event => {
  event.preventDefault();
  const text = $("command").value.trim();
  const selected = state.selected;
  if (!text || !selected || state.submitting) return;
  const mode = event.submitter === $("send") ? "command" : "question";
  const replyTo = mode === "question" ? $("question-context").value || undefined : undefined;
  if (!state.draft || state.draft.text !== text || state.draft.device !== selected ||
      state.draft.body.mode !== mode || state.draft.body.reply_to !== replyTo) {
    state.draft = {text, device: selected, body: {text, mode, reply_to: replyTo, request_id: crypto.randomUUID(), issued: Math.floor(Date.now() / 1000)}};
  }
  state.submitting = true;
  $("ask").disabled = $("send").disabled = true;
  try {
    await api(devicePath() + "/tasks", state.draft.body);
    if (state.selected === selected && $("command").value.trim() === text) {
      $("command").value = "";
      if (replyTo && $("question-context").value === replyTo) $("question-context").value = "";
    }
    state.draft = null;
    notice();
    await refresh();
  } catch (error) { notice(error.message); }
  finally {
    state.submitting = false;
    const device = state.devices.find(item => item.id === state.selected);
    $("ask").disabled = $("send").disabled = !device || device.status === "revoked";
  }
};

if (Speech && window.isSecureContext) {
  $("mic").hidden = false;
  $("mic").onclick = () => {
    if (recognition) { recognition.stop(); return; }
    const speech = new Speech();
    recognition = speech;
    speech.lang = navigator.language || "en-US";
    speech.continuous = false;
    speech.interimResults = false;
    $("mic").textContent = "Stop listening";
    speech.onresult = event => {
      if (state.token) $("command").value = event.results[0][0].transcript.slice(0, 800);
    };
    speech.onerror = () => notice("Speech input was unavailable. Check microphone access or type your command.");
    speech.onend = () => { recognition = null; $("mic").textContent = "Speak"; };
    try { speech.start(); } catch {
      speech.onend();
      notice("Speech input could not start.");
    }
  };
  document.addEventListener("visibilitychange", () => { if (document.hidden && recognition) recognition.abort(); });
}

$("settings-button").onclick = () => {
  $("dialog-status").hidden = true;
  $("settings").showModal();
};
$("logout").onclick = () => { logout(); notice(config && config.tailnet ? "Signed out. Reopen the app to reconnect through Tailscale." : "Signed out."); };
$("pair-another").onclick = () => { $("settings").close(); state.pairing = true; renderSession(); $("pair-link").focus(); };
$("revoke-device").onclick = async () => {
  if (!state.selected || !confirm("Revoke this laptop? Pair it again to restore access.")) return;
  try { await api(devicePath() + "/revoke", {}); await refresh(); }
  catch (error) { notice(error.message); }
};
$("revoke-sessions").onclick = async () => {
  if (!confirm("Sign out every phone for this Firebase account?")) return;
  try { await api("/api/sessions/revoke", {}); logout(); notice("Phone sessions revoked."); }
  catch (error) { notice(error.message); }
};

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
  if ("Notification" in window) {
    $("enable-notify").hidden = false;
    $("enable-notify").onclick = async () => {
      state.notifications = (await Notification.requestPermission()) === "granted";
      notice(state.notifications ? "Notifications are enabled while this app is open." : "Notifications were not enabled.");
    };
  }
}
window.addEventListener("beforeinstallprompt", event => {
  event.preventDefault();
  installation = event;
  $("install").hidden = false;
});
$("install").onclick = async () => {
  if (installation) await installation.prompt();
  installation = undefined;
  $("install").hidden = true;
};

// Private Tailscale mode: the laptop's relay identifies you from your Tailscale sign-in; no password.
let sessionPending = null;
function tailnetSession() {
  if (sessionPending) return sessionPending;
  $("retry-connection").hidden = true;
  sessionPending = (async () => {
    try {
      const session = await api("/api/session", {});
      state.token = session.token;
      state.email = session.email;
      ++state.generation;
      notice();
      renderSession();
      await refresh();
    } catch (error) { notice(error.message); }
    finally {
      sessionPending = null;
      $("retry-connection").hidden = !!state.token;
    }
  })();
  return sessionPending;
}

$("retry-connection").onclick = () => {
  if (config?.tailnet) return tailnetSession();
  location.reload();
};

(async () => {
  try {
    config = await api("/api/config");
    // Tailscale mode: cut off a lost phone by removing it from your tailnet (and revoking the laptop here).
    $("revoke-sessions").hidden = config.local || config.tailnet;
    if (config.tailnet) {
      $("login").remove();
      if (location.hash.startsWith("#pair=")) {
        $("pair-link").value = location.href;
        history.replaceState(null, "", location.pathname);
      }
      await tailnetSession();
      setInterval(refresh, 4000);
      return;
    }
    if (config.local) {
      $("email-label").hidden = true;
      $("key-label").textContent = "Local demo token";
    } else { $("email").required = true; }
    if (location.hash.startsWith("#pair=")) {
      $("pair-link").value = location.href;
      history.replaceState(null, "", location.pathname);
    }
    renderSession();
    setInterval(refresh, 4000);
  } catch (error) {
    notice(error.message);
    $("retry-connection").hidden = false;
  }
})();
