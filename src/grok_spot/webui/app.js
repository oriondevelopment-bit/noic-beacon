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
    ul.innerHTML = '<li class="muted">No SmartLife lights yet</li>';
  } else {
    lights.forEach((light) => {
      const li = document.createElement("li");
      li.className = "sh-light";
      const on = light.on === true;
      li.innerHTML = `
        <div class="row">
          <span>${light.name || light.id}</span>
          <span class="tag">${light.room || ""}</span>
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
    $("tv-discover-out").textContent = "Scanning LAN…";
    const data = await sendJSON("/api/tv/discover", {});
    const tvs = data.tvs || [];
    $("tv-discover-out").textContent = tvs.length
      ? tvs.map((t) => `${t.name || "Samsung"} · ${t.ip} · ${t.model || ""}`).join("\n")
      : (data.error || "No Samsung TVs found");
    if (tvs[0]) {
      if (!$("tv-ip").value) $("tv-ip").value = tvs[0].ip || "";
      if (!$("tv-mac").value) $("tv-mac").value = tvs[0].mac || "";
    }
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
    $("sh-scan-out").textContent = "Scanning LAN…";
    const data = await sendJSON("/api/smarthome/lights/scan", {});
    const found = data.lights || [];
    $("sh-scan-out").textContent = found.length
      ? found.map((item) => `${item.name || "Light"} · ${item.ip} · ${item.device_id || ""}`).join("\n")
      : (data.hint || data.error || "No SmartLife bulbs found");
    if (found[0] && !$("sh-light-ip").value) {
      $("sh-light-ip").value = found[0].ip || "";
      $("sh-light-device").value = found[0].device_id || "";
    }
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
    $("sh-therm-msg").textContent = "Pairing over Matter…";
    const data = await sendJSON("/api/smarthome/thermostat/pair", { pairing_code: code });
    $("sh-therm-msg").textContent = data.message || data.error || "";
    if (data.ok) $("sh-pair-code").value = "";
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
setInterval(refresh, 4000);
setInterval(loadPeople, 8000);
setInterval(loadSmartHome, 8000);
