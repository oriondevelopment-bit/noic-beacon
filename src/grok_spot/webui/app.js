const PERSONAS = ["snarky", "helpful", "jarvis", "concise", "pirate", "friendly"];
const VOICES = ["Ara", "Rex", "Eve", "Leo", "Sal"];
const LANGUAGES = ["English", "Spanish", "French", "German", "Italian", "Portuguese", "Japanese"];
const PERSON_CATEGORIES = ["likes", "dislikes", "schedules", "favorites", "birthdays_holidays", "personal_details"];

const $ = (id) => document.getElementById(id);

function fillSelect(el, items, current) {
  el.innerHTML = "";
  items.forEach((item) => {
    const opt = document.createElement("option");
    opt.value = item;
    opt.textContent = item;
    if (String(item).toLowerCase() === String(current || "").toLowerCase()) opt.selected = true;
    el.appendChild(opt);
  });
}

function setToggle(el, on, onLabel, offLabel) {
  el.classList.toggle("on", !!on);
  el.classList.toggle("off", !on);
  el.textContent = on ? onLabel : offLabel;
  el.dataset.on = on ? "1" : "0";
}

async function getJSON(path) {
  const res = await fetch(path, { headers: { Accept: "application/json" } });
  return res.json();
}

async function sendJSON(path, body, method, timeoutMs) {
  const ctrl = timeoutMs ? new AbortController() : null;
  const timer = timeoutMs ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
  try {
    const res = await fetch(path, {
      method: method || "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
      signal: ctrl ? ctrl.signal : undefined,
    });
    return res.json();
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function applyStatus(snap) {
  const companion = snap.companion || {};
  $("companion-state").textContent = companion.busy ? (companion.active && companion.active.title) || "busy" : snap.mode || "idle";
  $("wifi").textContent = snap.wifi || "offline";
  const fw = snap.firewall || {};
  const badge = fw.badge || snap.privacy_badge || "";
  const badgeEl = $("badge");
  if (badge) {
    badgeEl.textContent = badge;
    badgeEl.classList.remove("hidden");
    badgeEl.classList.toggle("mesh", badge === "OFFLINE MESH");
  } else {
    badgeEl.classList.add("hidden");
  }
  const localOnly = fw.local_only === true || fw.amazon_blocked === true;
  $("privacy").textContent = badge || (localOnly ? "LOCAL ONLY" : "open");
  if (fw.badge_subtitle) {
    $("privacy").textContent = `${$("privacy").textContent} · ${fw.badge_subtitle}`;
  }
  fillSelect($("persona"), PERSONAS, snap.persona);
  fillSelect($("voice"), VOICES, snap.voice);
  fillSelect($("language"), LANGUAGES, snap.language);
  const vol = Number(snap.volume_pct || 0);
  $("volume").value = String(vol);
  $("vol-n").textContent = `${vol}%`;
  const bright = Number(snap.brightness_pct != null ? snap.brightness_pct : 78);
  $("brightness").value = String(bright);
  $("bright-n").textContent = `${bright}%`;
  setToggle($("mute"), !snap.muted, "Mic live", "Muted");
  const sm = (snap.smarthome && snap.smarthome.enabled) !== false;
  setToggle($("smarthome"), sm, "Smart home on", "Smart home off");
  setToggle($("mesh"), !!snap.mesh_mode || !!(snap.offline && snap.offline.force_offline), "Mesh on", "Mesh off");
  setToggle($("firewall"), fw.enabled !== false && localOnly, "Local only", "Cloud on");
  const inter = snap.intercom || {};
  setToggle($("intercom"), inter.enabled !== false, "Intercom on", "Intercom off");
  applyTv(snap.tv || {});
  applySmartHome(snap.smart_home || {});
  applyOta(snap.ota || {});
  applyCheckin(snap.checkin || {});
  const usage = snap.usage || {};
  const remain = usage.remaining_minutes;
  $("usage-label").textContent = remain == null ? "—" : `${Math.round(remain)} min left`;
  const frac = Math.max(0, Math.min(1, Number(usage.fraction_used || 0)));
  $("usage-ring").style.setProperty("--pct", `${Math.round(frac * 100)}%`);
  const active = snap.active_speaker || {};
  $("active-speaker").textContent = active.display_name || active.slug || "nobody yet";
  if (snap.people_count != null) $("people-count").textContent = String(snap.people_count);
}

function applyTv(tv) {
  const name = tv.device_name || tv.name || "Samsung TV";
  const ip = tv.ip || "";
  const bits = [];
  if (tv.enabled) bits.push("on");
  else bits.push("off");
  if (ip) bits.push(ip);
  if (tv.reachable === true) bits.push("awake");
  else if (tv.reachable === false && ip) bits.push("sleeping");
  $("tv-state").textContent = ip ? `${name} · ${bits.join(" · ")}` : "not configured";
  $("tv-pair").textContent = tv.token_present ? "paired" : (tv.use_tls === false ? "no token needed" : "not paired");
  if (document.activeElement !== $("tv-ip")) $("tv-ip").value = ip;
  if (document.activeElement !== $("tv-mac")) $("tv-mac").value = tv.mac || "";
}

function applySmartHome(home) {
  const lightsWrap = home.lights || {};
  const lights = lightsWrap.lights || [];
  $("sh-lights-state").textContent = lights.length ? `${lights.length} configured` : "none configured";
  const ul = $("sh-lights");
  ul.innerHTML = "";
  if (!lights.length) {
    ul.innerHTML = '<li class="muted">No SmartLife lights yet — tap Scan Wi-Fi</li>';
  } else {
    lights.forEach((light) => {
      const li = document.createElement("li");
      li.className = "sh-light";
      const on = light.on === true;
      const keyHint = light.local_key_present ? "" : '<span class="tag">needs key import</span>';
      li.innerHTML = `
        <div class="row">
          <span>${light.name || light.id}</span>
          <span class="tag">${light.room || ""}</span>
          ${keyHint}
        </div>
        <div class="toggles">
          <button type="button" class="toggle ${on ? "on" : "off"}" data-sh-id="${light.id}" data-sh-act="toggle">${on ? "On" : "Off"}</button>
          <button type="button" data-sh-id="${light.id}" data-sh-act="remove">Remove</button>
        </div>
        <label>Brightness <span>${light.brightness != null ? light.brightness + "%" : "—"}</span>
          <input type="range" min="1" max="100" value="${light.brightness || 50}" data-sh-bright="${light.id}">
        </label>`;
      ul.appendChild(li);
    });
  }
  const therm = home.thermostat || {};
  const unit = therm.unit || "F";
  $("sh-therm-current").textContent = therm.current != null ? `${therm.current}°${unit}` : "—";
  $("sh-therm-target").textContent = therm.target != null ? `${therm.target}°${unit}` : "—";
  $("sh-therm-mode").textContent = therm.mode || (therm.configured ? "unknown" : "not paired");
  const mode = String(therm.mode || "").toLowerCase();
  setToggle($("sh-mode-heat"), mode === "heat", "Heat", "Heat");
  setToggle($("sh-mode-cool"), mode === "cool", "Cool", "Cool");
  setToggle($("sh-mode-auto"), mode === "heat_cool" || mode === "auto", "Auto", "Auto");
  setToggle($("sh-mode-off"), mode === "off", "Off", "Off");
  window._shTarget = therm.target != null ? Number(therm.target) : 72;
  window._shUnit = unit;
  const msg = therm.status_message || therm.message || therm.error || "";
  if (msg && document.activeElement !== $("sh-pair-code")) {
    $("sh-therm-msg").textContent = msg;
  }
}

function applyOta(ota) {
  if (!$("ota-version")) return;
  $("ota-version").textContent = ota.current_version || "—";
  $("ota-last").textContent = ota.last_check || "not yet";
  const avail = ota.available;
  const rollback = ota.rollback;
  if (avail && avail.version) $("ota-state").textContent = `update ${avail.version} ready`;
  else if (ota.pending && ota.pending.version) $("ota-state").textContent = `installed ${ota.pending.version}, confirming`;
  else if (rollback && rollback.rolled_back_to) $("ota-state").textContent = `rolled back to ${rollback.rolled_back_to}`;
  else $("ota-state").textContent = ota.last_result || (ota.enabled === false ? "off" : "up to date");
  setToggle($("ota-auto"), ota.auto_update !== false, "Auto-update on", "Auto-update off");
  if (ota.last_error) $("ota-msg").textContent = ota.last_error;
}

function applyReminders(data) {
  const ul = $("reminder-list");
  if (!ul) return;
  const items = (data && data.reminders) || [];
  ul.innerHTML = "";
  if (!items.length) {
    ul.innerHTML = '<li class="muted">No reminders yet — try Pills, Blood pressure, or Call family</li>';
  } else {
    items.forEach((item) => {
      const li = document.createElement("li");
      const when = item.next_fire_at ? String(item.next_fire_at).replace("T", " ").slice(0, 16) : "";
      const firing = item.status === "firing";
      li.innerHTML = `
        <div class="row">
          <span>${escapeHtml(item.title || item.text)}</span>
          <span class="tag">${firing ? "now" : escapeHtml(item.schedule_kind || "")}</span>
        </div>
        <div class="muted">${escapeHtml(item.text || "")}${when ? " · next " + escapeHtml(when) : ""}</div>
        <div class="toggles">
          ${firing ? `<button type="button" data-rem="${item.id}" data-rem-act="complete">I took them / Done</button>
          <button type="button" data-rem="${item.id}" data-rem-act="snooze">Snooze 12 min</button>` : ""}
          <button type="button" data-rem="${item.id}" data-rem-act="toggle">${item.enabled === false ? "Enable" : "Pause"}</button>
          <button type="button" data-rem="${item.id}" data-rem-act="delete">Delete</button>
        </div>`;
      ul.appendChild(li);
    });
  }
  const hw = data && (data.hardware_refresh_enabled || (data.hardware_refresh && data.hardware_refresh.enabled));
  if ($("hw-refresh")) setToggle($("hw-refresh"), hw !== false, "Monthly hardware refresh on", "Monthly hardware refresh off");
}

function applyFind(data) {
  const ul = $("find-list");
  if (!ul) return;
  const devices = (data && data.devices) || [];
  ul.innerHTML = "";
  if (!devices.length) {
    ul.innerHTML = '<li class="muted">No phones or tablets yet</li>';
    return;
  }
  devices.forEach((dev) => {
    const li = document.createElement("li");
    li.innerHTML = `
      <div class="row">
        <span>${escapeHtml(dev.name)}</span>
        <span class="tag">${escapeHtml(dev.kind)} · ${escapeHtml(dev.method)}</span>
      </div>
      <div class="toggles">
        <button type="button" class="primary" data-find="${dev.id}" data-find-act="ping">Ring / Ping Now</button>
        <button type="button" data-find="${dev.id}" data-find-act="delete">Remove</button>
      </div>`;
    ul.appendChild(li);
  });
}

function applyCheckin(data) {
  if (!$("checkin-cam")) return;
  const cam = data.beacon_camera_available === true;
  $("checkin-cam").textContent = cam ? "available" : "not on this OS";
  $("checkin-cam-note").textContent = data.camera_note || "";
  setToggle($("checkin-dnd"), !!data.dnd, "Do Not Disturb on", "Do Not Disturb off");
  setToggle($("checkin-auto"), !!data.auto_answer, "Family auto-answer", "Ask before answering");
  const session = data.session;
  $("checkin-state").textContent = session ? `${session.caller_name || "Family"} · ${session.state}` : "idle";
  const ul = $("checkin-callers");
  ul.innerHTML = "";
  const callers = data.callers || [];
  if (!callers.length) ul.innerHTML = '<li class="muted">No approved family yet</li>';
  callers.forEach((c) => {
    const li = document.createElement("li");
    li.innerHTML = `<div class="row"><span>${escapeHtml(c.name)}</span><button type="button" data-caller="${c.id}">Remove</button></div>`;
    ul.appendChild(li);
  });
}

function escapeHtml(value) {
  return String(value || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderLightScanCards(found) {
  const wrap = $("sh-scan-cards");
  wrap.innerHTML = "";
  window._shScan = found || [];
  if (!found || !found.length) return;
  found.forEach((item, i) => {
    const card = document.createElement("div");
    card.className = "scan-card";
    const label = escapeHtml(item.name || "SmartLife bulb");
    const version = escapeHtml(item.version || "");
    card.innerHTML = `
      <div class="row">
        <strong>${label}</strong>
        <span class="tag">${version ? "v" + version : "found on Wi-Fi"}</span>
      </div>
      <label>Room / name
        <input type="text" data-scan-name="${i}" value="${label}" autocomplete="off">
      </label>
      <button type="button" class="primary" data-scan-add="${i}">Add</button>`;
    wrap.appendChild(card);
  });
}

function renderTvScanCards(tvs) {
  const wrap = $("tv-scan-cards");
  wrap.innerHTML = "";
  window._tvScan = tvs || [];
  if (!tvs || !tvs.length) return;
  tvs.forEach((tv, i) => {
    const card = document.createElement("div");
    card.className = "scan-card";
    const name = escapeHtml(tv.name || "Samsung TV");
    const model = escapeHtml(tv.model || "");
    card.innerHTML = `
      <div class="row">
        <strong>${name}</strong>
        <span class="tag">${model || "Samsung"}</span>
      </div>
      <button type="button" class="primary" data-tv-use="${i}">Use this TV</button>`;
    wrap.appendChild(card);
  });
}

function renderPeers(inter) {
  const peers = (inter && inter.peers) || [];
  const ul = $("peers");
  ul.innerHTML = "";
  if (!peers.length) {
    ul.innerHTML = '<li class="muted">No peers on the LAN yet</li>';
    return;
  }
  peers.forEach((peer) => {
    const li = document.createElement("li");
    li.textContent = `${peer.hostname} · ${peer.ip} · energy ${Number(peer.audio_energy || 0).toFixed(2)}`;
    ul.appendChild(li);
  });
}

let selectedSlug = null;

function bullets(items) {
  return (items || []).join("\n");
}

function lines(text) {
  return String(text || "")
    .split("\n")
    .map((line) => line.replace(/^\s*[-*+]\s+/, "").trim())
    .filter(Boolean);
}

function renderPeople(list, activeSlug) {
  const ul = $("people-list");
  ul.innerHTML = "";
  if (!list || !list.length) {
    ul.innerHTML = '<li class="muted">No people folders yet</li>';
    return;
  }
  list.forEach((person) => {
    const li = document.createElement("li");
    li.className = "people-item" + (person.slug === activeSlug ? " active" : "");
    li.dataset.slug = person.slug;
    const enrolled = person.voice_enrolled || person.voiceprint ? "voice enrolled" : "no voiceprint";
    li.innerHTML = `<span>${person.display_name}</span><span class="tag">${enrolled}</span>`;
    li.addEventListener("click", () => openPerson(person.slug));
    ul.appendChild(li);
  });
}

async function loadPeople() {
  const data = await getJSON("/api/people");
  const active = (data.active_speaker && data.active_speaker.slug) || null;
  renderPeople(data.people, active);
  $("people-count").textContent = String(data.people_count || (data.people || []).length);
  $("active-speaker").textContent = (data.active_speaker && (data.active_speaker.display_name || data.active_speaker.slug)) || "nobody yet";
  if (selectedSlug) {
    const still = (data.people || []).some((p) => p.slug === selectedSlug);
    if (still) await openPerson(selectedSlug);
    else closePerson();
  }
}

async function openPerson(slug) {
  selectedSlug = slug;
  const data = await getJSON(`/api/people/${encodeURIComponent(slug)}`);
  $("person-detail").classList.remove("hidden");
  $("person-detail-name").textContent = data.display_name || slug;
  $("person-detail").dataset.slug = data.slug;
  setToggle($("person-friend"), data.friend_mode !== false, "Friend mode on", "Friend mode off");
  PERSON_CATEGORIES.forEach((key) => {
    const el = $(`cat-${key}`);
    if (el) el.value = bullets((data.categories || {})[key]);
  });
  const enrolled = data.voiceprint ? "Voiceprint saved (embeddings only)." : "No voiceprint yet.";
  $("person-enroll-status").textContent = enrolled;
}

function closePerson() {
  selectedSlug = null;
  $("person-detail").classList.add("hidden");
}

async function savePersonFolder() {
  const slug = $("person-detail").dataset.slug;
  if (!slug) return;
  const current = await getJSON(`/api/people/${encodeURIComponent(slug)}`);
  const cats = current.categories || {};
  for (const key of PERSON_CATEGORIES) {
    const next = lines($(`cat-${key}`).value);
    const prev = cats[key] || [];
    for (const item of prev) {
      if (!next.includes(item)) {
        await sendJSON(`/api/people/${encodeURIComponent(slug)}/category`, { category: key, action: "remove", item });
      }
    }
    for (const item of next) {
      if (!prev.includes(item)) {
        await sendJSON(`/api/people/${encodeURIComponent(slug)}/category`, { category: key, action: "add", item });
      }
    }
  }
  await loadPeople();
}

async function refresh() {
  const snap = await getJSON("/api/status");
  applyStatus(snap);
  renderPeers(snap.intercom);
}

async function loadMemory() {
  const data = await getJSON("/api/memory");
  $("memory").value = data.markdown || "";
}

async function patch(fields) {
  await sendJSON("/api/settings", fields);
  await refresh();
}

function bind() {
  $("persona").addEventListener("change", (e) => patch({ persona: e.target.value }));
  $("voice").addEventListener("change", (e) => patch({ voice: e.target.value }));
  $("language").addEventListener("change", (e) => patch({ language: e.target.value }));
  $("volume").addEventListener("change", (e) => patch({ volume_pct: Number(e.target.value) }));
  $("volume").addEventListener("input", (e) => { $("vol-n").textContent = `${e.target.value}%`; });
  $("brightness").addEventListener("input", (e) => { $("bright-n").textContent = `${e.target.value}%`; });
  $("brightness").addEventListener("change", async (e) => {
    await sendJSON("/api/brightness", { brightness_pct: Number(e.target.value) });
    await refresh();
  });
  $("mute").addEventListener("click", () => patch({ muted: $("mute").dataset.on === "1" }));
  $("smarthome").addEventListener("click", () => patch({ smarthome_enabled: $("smarthome").dataset.on !== "1" }));
  $("mesh").addEventListener("click", () => patch({ mesh_enabled: $("mesh").dataset.on !== "1" }));
  $("firewall").addEventListener("click", () => patch({ firewall_enabled: $("firewall").dataset.on !== "1" }));
  $("intercom").addEventListener("click", () => patch({ intercom_enabled: $("intercom").dataset.on !== "1" }));
  $("memory-reload").addEventListener("click", loadMemory);
  $("memory-save").addEventListener("click", async () => {
    await sendJSON("/api/memory", { markdown: $("memory").value }, "PUT");
    await loadMemory();
  });
  $("export").addEventListener("click", async () => {
    const bundle = await getJSON("/api/config/export");
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "noic-beacon-settings.json";
    a.click();
  });
  $("import").addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const text = await file.text();
    const result = await sendJSON("/api/config/import", JSON.parse(text));
    $("import-result").textContent = result.ok ? "Imported. Settings applied." : (result.error || "import failed");
    await refresh();
    await loadMemory();
  });
  $("drop-in").addEventListener("click", async () => {
    await sendJSON("/api/intercom", { type: "invite" });
    await refresh();
  });
  $("tv-discover").addEventListener("click", async () => {
    $("tv-discover-out").textContent = "Looking for your TV on Wi-Fi…";
    $("tv-scan-cards").innerHTML = "";
    const data = await sendJSON("/api/tv/discover", {});
    const tvs = data.tvs || [];
    renderTvScanCards(tvs);
    $("tv-discover-out").textContent = tvs.length
      ? "Tap your TV, then tap Pair and press Allow on the TV remote."
      : (data.error || "No Samsung TVs found on this Wi-Fi");
    if (tvs[0]) {
      if (!$("tv-ip").value) $("tv-ip").value = tvs[0].ip || "";
      if (!$("tv-mac").value) $("tv-mac").value = tvs[0].mac || "";
    }
    await refresh();
  });
  $("tv-scan-cards").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-tv-use]");
    if (!btn) return;
    const item = (window._tvScan || [])[Number(btn.getAttribute("data-tv-use"))];
    if (!item) return;
    $("tv-ip").value = item.ip || "";
    $("tv-mac").value = item.mac || "";
    await sendJSON("/api/tv/config", {
      ip: item.ip || "",
      mac: item.mac || "",
      enabled: true,
      device_name: item.name || "",
      model: item.model || "",
    });
    $("tv-discover-out").textContent = "TV saved. Tap Pair, then press Allow on the TV remote.";
    await refresh();
  });
  $("tv-save").addEventListener("click", async () => {
    await sendJSON("/api/tv/config", {
      ip: $("tv-ip").value,
      mac: $("tv-mac").value,
      enabled: true,
    });
    await refresh();
  });
  $("tv-pair-btn").addEventListener("click", async () => {
    $("tv-discover-out").textContent = "Look at the TV and tap Allow…";
    // 35s so the UI outlasts PAIR_WAIT_SECONDS (30s) plus TCP/TLS open_timeout.
    const data = await sendJSON("/api/tv/pair", {}, "POST", 35000);
    $("tv-discover-out").textContent = data.ok ? (data.message || "Paired.") : (data.error || "pair failed");
    await refresh();
  });
  $("tv-on").addEventListener("click", () => sendJSON("/api/tv/power", { action: "on" }));
  $("tv-off").addEventListener("click", () => sendJSON("/api/tv/power", { action: "off" }));
  $("tv-voldown").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_VOLDOWN" }));
  $("tv-mute").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_MUTE" }));
  $("tv-volup").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_VOLUP" }));
  $("tv-play").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_PLAY" }));
  $("tv-pause").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_PAUSE" }));
  $("tv-up").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_UP" }));
  $("tv-down").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_DOWN" }));
  $("tv-left").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_LEFT" }));
  $("tv-right").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_RIGHT" }));
  $("tv-enter").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_ENTER" }));
  $("tv-home").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_HOME" }));
  $("tv-back").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_RETURN" }));
  $("tv-source").addEventListener("click", () => sendJSON("/api/tv/key", { key: "KEY_SOURCE" }));
  document.querySelectorAll("[data-tv-app]").forEach((btn) => {
    btn.addEventListener("click", () => sendJSON("/api/tv/app", { app: btn.getAttribute("data-tv-app") }));
  });
  $("sh-lights").addEventListener("click", async (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const id = btn.getAttribute("data-sh-id");
    const act = btn.getAttribute("data-sh-act");
    if (!id || !act) return;
    if (act === "remove") {
      await sendJSON(`/api/smarthome/lights/${encodeURIComponent(id)}`, {}, "DELETE");
    } else {
      await sendJSON("/api/smarthome/lights/control", { action: act === "toggle" ? "toggle" : act, target: id });
    }
    await refresh();
    await loadSmartHome();
  });
  $("sh-lights").addEventListener("change", async (e) => {
    const el = e.target;
    if (!el.getAttribute || !el.getAttribute("data-sh-bright")) return;
    await sendJSON("/api/smarthome/lights/control", {
      action: "brightness",
      target: el.getAttribute("data-sh-bright"),
      value: Number(el.value),
    });
    await loadSmartHome();
  });
  $("sh-light-add").addEventListener("click", async () => {
    const name = $("sh-light-name").value.trim();
    if (!name) return;
    await sendJSON("/api/smarthome/lights", {
      name,
      room: $("sh-light-room").value.trim(),
      ip: $("sh-light-ip").value.trim(),
      device_id: $("sh-light-device").value.trim(),
      local_key: $("sh-light-key").value,
      version: "3.3",
    });
    $("sh-light-key").value = "";
    await loadSmartHome();
  });
  $("sh-light-scan").addEventListener("click", async () => {
    $("sh-scan-out").textContent = "Looking for SmartLife bulbs on Wi-Fi…";
    $("sh-scan-cards").innerHTML = "";
    const data = await sendJSON("/api/smarthome/lights/scan", {});
    const found = data.lights || [];
    renderLightScanCards(found);
    $("sh-scan-out").textContent = found.length
      ? "Tap Add on a bulb. No IP address needed — we fill that in for you."
      : (data.hint || data.error || "No SmartLife bulbs found on this Wi-Fi");
    if (found[0] && !$("sh-light-ip").value) {
      $("sh-light-ip").value = found[0].ip || "";
      $("sh-light-device").value = found[0].device_id || "";
    }
  });
  $("sh-scan-cards").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-scan-add]");
    if (!btn) return;
    const idx = Number(btn.getAttribute("data-scan-add"));
    const item = (window._shScan || [])[idx];
    if (!item) return;
    const card = btn.closest(".scan-card");
    const nameEl = card && card.querySelector("[data-scan-name]");
    const name = (nameEl && nameEl.value.trim()) || item.name || "SmartLife Light";
    await sendJSON("/api/smarthome/lights", {
      name,
      room: name,
      ip: item.ip || "",
      device_id: item.device_id || "",
      version: item.version || "3.3",
    });
    $("sh-scan-out").textContent = "Saved. Import keys once (devices.json or SmartLife login) if the bulb still needs a local key.";
    await loadSmartHome();
  });
  async function importDevicesJsonText(text) {
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (err) {
      $("sh-import-msg").textContent = "That file is not valid JSON.";
      return;
    }
    const data = await sendJSON("/api/smarthome/lights/import-json", Array.isArray(parsed) ? { devices: parsed } : parsed);
    $("sh-import-msg").textContent = data.message || data.error || "";
    await loadSmartHome();
  }
  $("sh-devices-json").addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    await importDevicesJsonText(await file.text());
    e.target.value = "";
  });
  const drop = $("sh-json-drop");
  ["dragenter", "dragover"].forEach((evt) => {
    drop.addEventListener(evt, (e) => {
      e.preventDefault();
      drop.classList.add("drag");
    });
  });
  ["dragleave", "drop"].forEach((evt) => {
    drop.addEventListener(evt, (e) => {
      e.preventDefault();
      drop.classList.remove("drag");
    });
  });
  drop.addEventListener("drop", async (e) => {
    const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (!file) return;
    await importDevicesJsonText(await file.text());
  });
  $("sh-open-cloud").addEventListener("click", () => {
    $("sh-cloud-panel").classList.remove("hidden");
  });
  $("sh-cloud-cancel").addEventListener("click", () => {
    $("sh-cloud-panel").classList.add("hidden");
    $("sh-cloud-key").value = "";
    $("sh-cloud-secret").value = "";
  });
  $("sh-cloud-fetch").addEventListener("click", async () => {
    $("sh-cloud-msg").textContent = "Fetching local keys once…";
    const data = await sendJSON("/api/smarthome/lights/cloud-import", {
      api_key: $("sh-cloud-key").value.trim(),
      api_secret: $("sh-cloud-secret").value,
      api_region: $("sh-cloud-region").value,
    });
    $("sh-cloud-msg").textContent = data.message || data.error || "";
    $("sh-import-msg").textContent = data.message || data.error || "";
    $("sh-cloud-key").value = "";
    $("sh-cloud-secret").value = "";
    if (data.ok) $("sh-cloud-panel").classList.add("hidden");
    await loadSmartHome();
  });
  async function thermControl(action, extra) {
    const data = await sendJSON("/api/smarthome/thermostat/control", { action, ...(extra || {}) });
    $("sh-therm-msg").textContent = data.message || data.error || "";
    await loadSmartHome();
  }
  $("sh-temp-down").addEventListener("click", () => thermControl("set_temp", { temperature: (window._shTarget || 72) - 1, unit: window._shUnit }));
  $("sh-temp-up").addEventListener("click", () => thermControl("set_temp", { temperature: (window._shTarget || 72) + 1, unit: window._shUnit }));
  $("sh-mode-heat").addEventListener("click", () => thermControl("set_mode", { mode: "heat" }));
  $("sh-mode-cool").addEventListener("click", () => thermControl("set_mode", { mode: "cool" }));
  $("sh-mode-auto").addEventListener("click", () => thermControl("set_mode", { mode: "heat_cool" }));
  $("sh-mode-off").addEventListener("click", () => thermControl("set_mode", { mode: "off" }));
  $("sh-therm-pair").addEventListener("click", async () => {
    const code = $("sh-pair-code").value.trim();
    $("sh-therm-msg").textContent = "Pairing over Matter… no IP address needed.";
    const data = await sendJSON("/api/smarthome/thermostat/pair", { pairing_code: code });
    $("sh-therm-msg").textContent = data.message || data.error || "";
    if (data.ok) $("sh-pair-code").value = "";
    await loadSmartHome();
  });
  $("sh-therm-bridge").addEventListener("click", async () => {
    $("sh-therm-msg").textContent = "Starting the local Matter bridge…";
    const data = await sendJSON("/api/smarthome/thermostat/start-bridge", {});
    $("sh-therm-msg").textContent = data.message || data.error || "";
    await loadSmartHome();
  });
  $("sh-therm-refresh").addEventListener("click", loadSmartHome);
  $("person-add").addEventListener("click", async () => {
    const name = $("person-name").value.trim();
    if (!name) return;
    await sendJSON("/api/people", { name });
    $("person-name").value = "";
    await loadPeople();
  });
  $("person-activate").addEventListener("click", async () => {
    const slug = $("person-detail").dataset.slug;
    if (!slug) return;
    await sendJSON(`/api/people/${encodeURIComponent(slug)}/activate`, {});
    await loadPeople();
    await refresh();
  });
  $("person-friend").addEventListener("click", async () => {
    const slug = $("person-detail").dataset.slug;
    if (!slug) return;
    const on = $("person-friend").dataset.on !== "1";
    await sendJSON(`/api/people/${encodeURIComponent(slug)}/category`, {
      action: "set_friend_mode",
      friend_mode: on,
    });
    await openPerson(slug);
  });
  $("person-enroll").addEventListener("click", async () => {
    const slug = $("person-detail").dataset.slug;
    if (!slug) return;
    const result = await sendJSON(`/api/people/${encodeURIComponent(slug)}/enroll`, { trigger: "mic" });
    $("person-enroll-status").textContent = result.message || (result.ok ? "Listening for enrollment samples…" : (result.error || "enroll failed"));
    await loadPeople();
  });
  $("person-forget-voice").addEventListener("click", async () => {
    const slug = $("person-detail").dataset.slug;
    if (!slug) return;
    await sendJSON(`/api/people/${encodeURIComponent(slug)}/voiceprint`, {}, "DELETE");
    await openPerson(slug);
    await loadPeople();
  });
  $("person-save").addEventListener("click", savePersonFolder);
  $("person-delete").addEventListener("click", async () => {
    const slug = $("person-detail").dataset.slug;
    if (!slug) return;
    await sendJSON(`/api/people/${encodeURIComponent(slug)}`, {}, "DELETE");
    closePerson();
    await loadPeople();
  });
  $("ota-auto").addEventListener("click", async () => {
    const on = $("ota-auto").dataset.on !== "1";
    await sendJSON("/api/ota/config", { auto_update: on });
    await loadOta();
  });
  $("ota-check").addEventListener("click", async () => {
    $("ota-msg").textContent = "Checking for a signed update…";
    const data = await sendJSON("/api/ota/check", {});
    $("ota-msg").textContent = data.update_available
      ? `Update ${data.manifest && data.manifest.version} is ready.`
      : (data.error || data.last_result || "Already up to date.");
    applyOta(data);
  });
  $("ota-apply").addEventListener("click", async () => {
    $("ota-msg").textContent = "Installing signed update…";
    const data = await sendJSON("/api/ota/apply", {});
    $("ota-msg").textContent = data.message || data.error || "";
    applyOta(data);
  });
  $("hw-refresh").addEventListener("click", async () => {
    const on = $("hw-refresh").dataset.on !== "1";
    await sendJSON("/api/reminders/hardware-refresh", { enabled: on });
    await loadReminders();
  });
  $("reminder-presets").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-preset]");
    if (!btn) return;
    await sendJSON("/api/reminders", { preset: btn.getAttribute("data-preset") });
    await loadReminders();
  });
  $("reminder-add").addEventListener("click", async () => {
    const text = $("reminder-text").value.trim();
    if (!text) return;
    await sendJSON("/api/reminders", {
      text,
      schedule: {
        kind: $("reminder-kind").value,
        hour: Number($("reminder-hour").value || 8),
        minute: Number($("reminder-minute").value || 0),
      },
    });
    $("reminder-text").value = "";
    await loadReminders();
  });
  $("reminder-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-rem]");
    if (!btn) return;
    const id = btn.getAttribute("data-rem");
    const act = btn.getAttribute("data-rem-act");
    if (act === "complete") await sendJSON(`/api/reminders/${encodeURIComponent(id)}/complete`, {});
    if (act === "snooze") await sendJSON(`/api/reminders/${encodeURIComponent(id)}/snooze`, { minutes: 12 });
    if (act === "toggle") {
      const pause = btn.textContent === "Pause";
      await sendJSON(`/api/reminders/${encodeURIComponent(id)}`, { enabled: !pause });
    }
    if (act === "delete") await sendJSON(`/api/reminders/${encodeURIComponent(id)}`, {}, "DELETE");
    await loadReminders();
  });
  $("find-save").addEventListener("click", async () => {
    const name = $("find-name").value.trim() || "Phone";
    const method = $("find-method").value;
    const urlOrTopic = $("find-url").value.trim();
    const payload = { name, kind: $("find-kind").value, method };
    if (method === "ntfy") payload.topic = urlOrTopic;
    else payload.url = urlOrTopic;
    const data = await sendJSON("/api/find-device", payload);
    $("find-msg").textContent = data.ok ? "Saved. Tap Ring / Ping Now to test." : (data.error || "save failed");
    await loadFind();
  });
  $("find-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-find]");
    if (!btn) return;
    const id = btn.getAttribute("data-find");
    const act = btn.getAttribute("data-find-act");
    if (act === "ping") {
      const data = await sendJSON(`/api/find-device/${encodeURIComponent(id)}/ping`, {});
      $("find-msg").textContent = data.message || data.error || "";
    }
    if (act === "delete") await sendJSON(`/api/find-device/${encodeURIComponent(id)}`, {}, "DELETE");
    await loadFind();
  });
  $("checkin-dnd").addEventListener("click", async () => {
    const on = $("checkin-dnd").dataset.on !== "1";
    await sendJSON("/api/checkin/dnd", { dnd: on });
    await loadCheckin();
  });
  $("checkin-auto").addEventListener("click", async () => {
    const auto = $("checkin-auto").dataset.on !== "1";
    await sendJSON("/api/checkin/config", { auto_answer: auto, require_answer: !auto });
    await loadCheckin();
  });
  $("checkin-answer").addEventListener("click", () => sendJSON("/api/checkin/answer", {}).then(loadCheckin));
  $("checkin-end").addEventListener("click", () => sendJSON("/api/checkin/end", {}).then(loadCheckin));
  $("checkin-add-caller").addEventListener("click", async () => {
    const name = $("checkin-caller-name").value.trim();
    if (!name) return;
    const data = await sendJSON("/api/checkin/callers", { name });
    $("checkin-caller-name").value = "";
    $("checkin-msg").textContent = data.token ? `Saved. Token: ${data.token}` : (data.error || "saved");
    await loadCheckin();
  });
  $("checkin-callers").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-caller]");
    if (!btn) return;
    await sendJSON(`/api/checkin/callers/${encodeURIComponent(btn.getAttribute("data-caller"))}`, {}, "DELETE");
    await loadCheckin();
  });
}

async function loadOta() {
  const data = await getJSON("/api/ota/status");
  applyOta(data);
}

async function loadReminders() {
  const data = await getJSON("/api/reminders");
  applyReminders(data);
}

async function loadFind() {
  const data = await getJSON("/api/find-device");
  applyFind(data);
}

async function loadCheckin() {
  const data = await getJSON("/api/checkin");
  applyCheckin(data);
}

async function loadSmartHome() {
  const data = await getJSON("/api/smarthome/status");
  applySmartHome(data);
  const therm = await getJSON("/api/smarthome/thermostat");
  applySmartHome({ ...(data || {}), thermostat: therm });
}

bind();
refresh();
loadMemory();
loadPeople();
loadSmartHome();
loadOta();
loadReminders();
loadFind();
loadCheckin();
setInterval(refresh, 4000);
setInterval(loadPeople, 8000);
setInterval(loadSmartHome, 8000);
setInterval(loadReminders, 8000);
setInterval(loadOta, 30000);
setInterval(loadFind, 15000);
setInterval(loadCheckin, 4000);
