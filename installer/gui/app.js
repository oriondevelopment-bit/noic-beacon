/* NOIC Beacon installer GUI — vanilla JS, no bundler. Never logs secrets. */
(function () {
  "use strict";

  const WAIVER_TEXT =
    "I have read and accept the NOIC-Survival LLC DIY, Open-Source, and Hardware Projects Assumption of Risk & Liability Waiver (https://noicsurvival.com/terms)";

  const state = {
    step: 0,
    waiver: false,
    coachAction: null,
    poll: null,
  };

  const $ = (id) => document.getElementById(id);

  async function api(path, opts) {
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({ ok: false, error: "bad-json" }));
    if (res.status === 403) {
      data.ok = false;
      data.error_code = data.error_code || "waiver_required";
    }
    return data;
  }

  function showStep(n) {
    state.step = n;
    document.querySelectorAll(".panel").forEach((el, i) => {
      el.classList.toggle("on", Number(el.id.replace("panel", "")) === n);
    });
    document.querySelectorAll(".step-tab").forEach((btn) => {
      const step = Number(btn.getAttribute("data-step"));
      btn.classList.toggle("on", step === n);
    });
    if (n === 1) startPoll();
    else stopPoll();
    if (n === 1) api("/api/probe", { method: "POST", headers: jsonHdr(), body: "{}" }).then(render);
    if (n === 3) refreshCode();
  }

  function jsonHdr() {
    return { "Content-Type": "application/json" };
  }

  function render(snap) {
    if (!snap) return;
    const dry = snap.dry_run !== false;
    const badge = $("modeBadge");
    badge.textContent = dry ? "SIMULATION" : "LIVE USB";
    badge.className = "badge " + (dry ? "sim" : "live");

    const waived = !!snap.waiver_accepted;
    state.waiver = waived;
    $("tabFlash").disabled = !waived;
    $("toFlash").disabled = !waived;
    $("runPipeline").disabled = !waived;
    $("restoreBtn").disabled = !waived;
    $("toDetect").disabled = !$("waiverBox").checked;

    if (snap.device || snap.device_kind) {
      const kind = snap.device_kind || (snap.device && snap.device.kind) || "none";
      const boot = !!snap.boot_mode || (snap.device && snap.device.boot_mode);
      const card = $("bootCard");
      card.classList.toggle("green", boot);
      card.classList.toggle("warn", kind === "charge_only");
      $("bootKicker").textContent = boot ? "Boot mode detected" : (kind === "charge_only" ? "Charge-only cable?" : "Waiting for USB");
      $("bootTitle").textContent = boot
        ? "Green light — you can let go of the buttons"
        : (snap.hold_boot_hint || "Hold Mute + Volume Down for 5 seconds until the screen goes black");
      $("bootHint").textContent = (snap.device && snap.device.hint) || snap.last_error || "";
      const vid = snap.vid || (snap.device && snap.device.vid) || "—";
      const pid = snap.pid || (snap.device && snap.device.pid) || "—";
      $("bootVid").textContent = "USB: " + kind + "  " + vid + ":" + pid;
    }

    if (Array.isArray(snap.flash_stages) || Array.isArray(snap.pipeline)) {
      const stages = snap.flash_stages || snap.pipeline;
      $("pipeline").innerHTML = stages
        .map(function (s) {
          const st = s.status || "idle";
          return '<li><span class="dot ' + st + '"></span><span>' + escapeHtml(s.title || s.id) + " — " + escapeHtml(st) + "</span></li>";
        })
        .join("");
    }

    if (snap.pairing && snap.pairing.code) {
      $("deviceCode").textContent = snap.pairing.code;
      $("pairStatus").textContent = "Status: " + (snap.pairing.status || "unpaired") + (snap.pairing.stub ? " (stub)" : "");
    }
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  function startPoll() {
    stopPoll();
    state.poll = setInterval(function () {
      api("/api/probe").then(render);
    }, 2000);
  }

  function stopPoll() {
    if (state.poll) clearInterval(state.poll);
    state.poll = null;
  }

  function coachLine(who, text) {
    const log = $("coachLog");
    const p = document.createElement("p");
    p.innerHTML = '<span class="who">' + escapeHtml(who) + "</span><br>" + escapeHtml(text);
    log.appendChild(p);
    log.scrollTop = log.scrollHeight;
  }

  async function askCoach(message) {
    const key = $("coachKey").value || "";
    const body = { message: message || "" };
    if (key) body.coach_key = key;
    const reply = await api("/api/coach", { method: "POST", headers: jsonHdr(), body: JSON.stringify(body) });
    state.coachAction = reply.action_id || null;
    $("autoFix").disabled = !state.coachAction;
    $("autoFix").textContent = state.coachAction ? "Auto-Fix / Retry (" + state.coachAction + ")" : "Auto-Fix / Retry";
    coachLine(reply.source === "grok" ? "Live Grok" : "Offline coach", reply.say || "No advice yet.");
    return reply;
  }

  async function refreshCode() {
    const data = await api("/api/beacon/device-code");
    if (data.code) {
      $("deviceCode").textContent = data.code;
      $("pairStatus").textContent = "Status: " + (data.status || "unpaired") + (data.stub ? " (stub)" : "");
    }
  }

  $("waiverBox").addEventListener("change", async function () {
    const accepted = $("waiverBox").checked;
    $("toDetect").disabled = !accepted;
    await api("/api/waiver", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ accepted: accepted, text: WAIVER_TEXT }),
    }).then(render);
    if (accepted) askCoach("");
  });

  $("toDetect").addEventListener("click", function () {
    if (!$("waiverBox").checked) return;
    api("/api/step", { method: "POST", headers: jsonHdr(), body: JSON.stringify({ step: 1 }) }).then(function (s) {
      render(s);
      showStep(1);
    });
  });

  $("toFlash").addEventListener("click", function () {
    api("/api/step", { method: "POST", headers: jsonHdr(), body: JSON.stringify({ step: 2 }) })
      .then(function (s) {
        render(s);
        showStep(2);
      })
      .catch(function () {
        coachLine("Installer", "Accept the DIY waiver before flash.");
      });
  });

  document.querySelectorAll(".step-tab").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const n = Number(btn.getAttribute("data-step"));
      if (n === 2 && !state.waiver) return;
      api("/api/step", { method: "POST", headers: jsonHdr(), body: JSON.stringify({ step: n }) }).then(function (s) {
        render(s);
        showStep(n);
      });
    });
  });

  $("claimPlug").addEventListener("click", function () {
    api("/api/probe", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ claimed_plugged_in: true }),
    }).then(function (s) {
      render(s);
      askCoach("");
    });
  });

  $("simulateBoot").addEventListener("click", function () {
    api("/api/simulate", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ kind: "brom" }),
    }).then(render);
  });

  $("secretsForm").addEventListener("submit", function (ev) {
    ev.preventDefault();
    const payload = {
      wifi_ssid: $("wifiSsid").value,
      wifi_psk: $("wifiPsk").value,
      api_key: $("apiKey").value,
    };
    api("/api/secrets", { method: "POST", headers: jsonHdr(), body: JSON.stringify(payload) }).then(function (res) {
      coachLine("Installer", res.ok ? "Wi-Fi and key saved locally. Not sent to the coach." : "Could not save.");
      $("wifiPsk").value = "";
      $("apiKey").value = "";
    });
  });

  $("runPipeline").addEventListener("click", function () {
    api("/api/flash", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ pipeline: true }),
    }).then(function (res) {
      render(res.state || res);
      coachLine("Installer", res.ok ? "Safe pipeline finished (dry-run unless you opted in)." : (res.error || "Pipeline stopped."));
      if (res.ok) showStep(3);
    });
  });

  $("refreshCode").addEventListener("click", function () {
    api("/api/beacon/device-code", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ refresh: true }),
    }).then(function (data) {
      $("deviceCode").textContent = data.code || "••••••";
      $("pairStatus").textContent = "Status: " + (data.status || "unpaired");
    });
  });

  document.querySelectorAll("[data-rescue]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      api("/api/rescue", {
        method: "POST",
        headers: jsonHdr(),
        body: JSON.stringify({ check: btn.getAttribute("data-rescue") }),
      }).then(function (rep) {
        const out = $("rescueOut");
        out.hidden = false;
        out.textContent = (rep.title || "") + "\n" + (rep.detail || rep.error || JSON.stringify(rep));
        if (rep.action_id) {
          state.coachAction = rep.action_id;
          $("autoFix").disabled = false;
        }
      });
    });
  });

  $("autoFix").addEventListener("click", function () {
    if (!state.coachAction) return;
    api("/api/coach/action", {
      method: "POST",
      headers: jsonHdr(),
      body: JSON.stringify({ action_id: state.coachAction }),
    }).then(function (res) {
      render(res.state || res);
      coachLine("Auto-Fix", res.ok ? "Ran safe action " + state.coachAction + "." : (res.error_code || "blocked"));
      askCoach("");
    });
  });

  $("coachForm").addEventListener("submit", function (ev) {
    ev.preventDefault();
    const msg = $("coachMsg").value;
    $("coachMsg").value = "";
    askCoach(msg);
  });

  api("/api/state").then(function (snap) {
    render(snap);
    showStep(snap.step || 0);
    askCoach("");
  });
})();
