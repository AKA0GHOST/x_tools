(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const running = {}; // tool -> job_id currently streaming

  function setBadge(el, ok, textOk, textBad) {
    el.textContent = ok ? textOk : textBad;
    el.classList.remove("ok", "bad", "muted");
    el.classList.add(ok ? "ok" : "bad");
  }

  async function refreshStatus() {
    const res = await fetch("/api/status");
    const data = await res.json();

    setBadge($("#badge-cookies"), data.cookies_saved, "saved", "not set");
    setBadge($("#badge-deps"), data.deps_installed, "installed", "missing");

    for (const [tool, count] of Object.entries(data.progress)) {
      const el = document.getElementById(`progress-${tool}`);
      if (el) el.textContent = `${count} already processed`;
    }
  }

  function appendLog(el, line) {
    el.textContent += (el.textContent ? "\n" : "") + line;
    el.scrollTop = el.scrollHeight;
  }

  function streamJob(jobId, logEl, onDone) {
    const es = new EventSource(`/api/stream/${jobId}`);
    es.onmessage = (ev) => appendLog(logEl, ev.data);
    es.addEventListener("done", (ev) => {
      appendLog(logEl, `--- finished (exit code ${ev.data}) ---`);
      es.close();
      onDone && onDone();
    });
    es.onerror = () => {
      es.close();
      onDone && onDone();
    };
    return es;
  }

  // ---------- Cookies ----------
  $("#toggle-cookie-visibility").addEventListener("click", () => {
    const fields = [$("#auth_token"), $("#ct0")];
    const showing = fields[0].type === "text";
    fields.forEach((f) => (f.type = showing ? "password" : "text"));
    $("#toggle-cookie-visibility").textContent = showing ? "show" : "hide";
  });

  $("#save-cookies").addEventListener("click", async () => {
    const auth_token = $("#auth_token").value.trim();
    const ct0 = $("#ct0").value.trim();
    const msg = $("#cookies-msg");
    if (!auth_token || !ct0) {
      msg.textContent = "Both fields are required.";
      msg.className = "bad";
      return;
    }
    const res = await fetch("/api/cookies", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auth_token, ct0 }),
    });
    const data = await res.json();
    if (res.ok) {
      msg.textContent = "Saved.";
      msg.className = "ok";
      $("#auth_token").value = "";
      $("#ct0").value = "";
      refreshStatus();
    } else {
      msg.textContent = data.error || "Failed to save.";
      msg.className = "bad";
    }
  });

  $("#auto-cookies").addEventListener("click", async () => {
    const msg = $("#cookies-msg");
    msg.textContent = "Log in to X in the window that opened...";
    msg.className = "";
    const res = await fetch("/api/cookies/auto", { method: "POST" });
    const data = await res.json();
    msg.textContent = res.ok ? "Saved." : data.error;
    msg.className = res.ok ? "ok" : "bad";
    refreshStatus();
  });

  // ---------- Dependencies ----------
  $("#install-deps").addEventListener("click", async () => {
    const btn = $("#install-deps");
    const logEl = $("#log-install");
    logEl.hidden = false;
    logEl.textContent = "";
    btn.disabled = true;
    const res = await fetch("/api/install", { method: "POST" });
    const data = await res.json();
    streamJob(data.job_id, logEl, () => {
      btn.disabled = false;
      refreshStatus();
    });
  });

  // ---------- Tool cards ----------
  $$(".tool-card").forEach((card) => {
    const tool = card.dataset.tool;
    const warning = card.dataset.warning;
    const logEl = document.getElementById(`log-${tool}`);
    const dryBtn = card.querySelector('[data-action="dry"]');
    const liveBtn = card.querySelector('[data-action="live"]');
    const stopBtn = card.querySelector('[data-action="stop"]');
    const resetBtn = card.querySelector('[data-action="reset"]');

    function setRunning(isRunning) {
      dryBtn.disabled = isRunning;
      liveBtn.disabled = isRunning;
      resetBtn.disabled = isRunning;
      stopBtn.disabled = !isRunning;
    }

    function gatherOptions() {
      return {
        tool,
        delay_min: parseFloat(document.getElementById(`delay_min-${tool}`).value) || 3,
        delay_max: parseFloat(document.getElementById(`delay_max-${tool}`).value) || 7,
        limit: document.getElementById(`limit-${tool}`).value || null,
        exclude: document.getElementById(`exclude-${tool}`)?.value || "",
        include_replies: document.getElementById(`include_replies-${tool}`)?.checked || false,
        state_file: document.getElementById(`state_file-${tool}`).value || undefined,
      };
    }

    async function run(dryRun) {
      const payload = { ...gatherOptions(), dry_run: dryRun };
      if (!dryRun) {
        const replies = payload.include_replies ? "\n\nYour REPLIES will be deleted too." : "";
        const ok = confirm(
          `${warning}${replies}\n\nType OK to confirm you want to run this for real.`
        );
        if (!ok) return;
      }
      const res = await fetch("/api/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        appendLog(logEl, `Error: ${data.error || "could not start"}`);
        return;
      }
      logEl.textContent = "";
      appendLog(logEl, `$ ${data.command}`);
      running[tool] = data.job_id;
      setRunning(true);
      streamJob(data.job_id, logEl, () => {
        setRunning(false);
        running[tool] = null;
        refreshStatus();
      });
    }

    dryBtn.addEventListener("click", () => run(true));
    liveBtn.addEventListener("click", () => run(false));

    stopBtn.addEventListener("click", async () => {
      const jobId = running[tool];
      if (!jobId) return;
      await fetch(`/api/stop/${jobId}`, { method: "POST" });
      appendLog(logEl, "Stop requested — progress so far is saved, safe to re-run later.");
    });

    resetBtn.addEventListener("click", async () => {
      if (!confirm(`Reset saved progress for "${tool}"? This just makes the next run re-scan from scratch — already-deleted items simply won't be found again.`)) return;
      await fetch(`/api/reset/${tool}`, { method: "POST" });
      refreshStatus();
    });
  });

  refreshStatus();
  setInterval(refreshStatus, 15000);
})();
