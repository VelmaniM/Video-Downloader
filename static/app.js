(() => {
  const $ = (id) => document.getElementById(id);

  const state = {
    inspected: null,
    activeTab: "video",
    selectedQuality: null,
    jobs: new Map(),
    autoHandled: new Set(),
    eventSource: null,
    cookiesFileId: localStorage.getItem("omnidl_cookies_id") || null,
    cookiesName: localStorage.getItem("omnidl_cookies_name") || null,
    serverCookiesConfigured: false,
    cloudMode: false,
  };

  function syncCookiesUI() {
    const headerActions = document.querySelector(".header-actions");
    const btn = $("cookiesBtn");
    const label = $("cookiesBtnLabel");
    const clearBtn = $("clearCookiesBtn");
    const openFolderBtn = $("openFolderBtn");

    if (openFolderBtn) {
      openFolderBtn.classList.toggle("hidden", state.cloudMode);
    }

    if (!btn || !label || !clearBtn) return;

    // In cloud mode with server cookies configured, keep the header spotless for public visitors
    if (state.cloudMode && state.serverCookiesConfigured && !state.cookiesFileId) {
      headerActions?.classList.add("hidden");
      return;
    }
    headerActions?.classList.remove("hidden");

    if (state.cookiesFileId) {
      btn.classList.add("active");
      label.textContent = state.cookiesName ? `Cookies: ${state.cookiesName}` : "Cookies Active";
      clearBtn.classList.remove("hidden");
    } else if (state.serverCookiesConfigured) {
      btn.classList.add("active");
      label.textContent = "Server Cookies Active";
      clearBtn.classList.add("hidden");
    } else {
      btn.classList.remove("active");
      label.textContent = "Sign-in Cookies";
      clearBtn.classList.add("hidden");
    }
  }

  async function uploadCookiesFile(file) {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    try {
      const res = await fetch("/api/cookies/upload", { method: "POST", body: form });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Could not upload cookies.txt.");
      state.cookiesFileId = data.cookies_file_id;
      state.cookiesName = data.name || "cookies.txt";
      localStorage.setItem("omnidl_cookies_id", state.cookiesFileId);
      localStorage.setItem("omnidl_cookies_name", state.cookiesName);
      syncCookiesUI();
      toast("Cookies uploaded — retry Analyze Link!", "ok");
    } catch (err) {
      toast(err.message || "Cookies upload failed.", "err");
    }
  }

  $("cookiesBtn")?.addEventListener("click", () => $("cookiesFileInput")?.click());
  $("errorUploadCookiesBtn")?.addEventListener("click", () => $("cookiesFileInput")?.click());
  $("cookiesFileInput")?.addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (file) await uploadCookiesFile(file);
    e.target.value = "";
  });
  $("clearCookiesBtn")?.addEventListener("click", async () => {
    const id = state.cookiesFileId;
    state.cookiesFileId = null;
    state.cookiesName = null;
    localStorage.removeItem("omnidl_cookies_id");
    localStorage.removeItem("omnidl_cookies_name");
    syncCookiesUI();
    if (id) {
      fetch(`/api/cookies/${encodeURIComponent(id)}`, { method: "DELETE" }).catch(() => {});
    }
    toast("Cookies removed", "info");
  });

  const healthReady = fetch("/api/health")
    .then((r) => (r.ok ? r.json() : null))
    .then((d) => {
      if (d) {
        state.serverCookiesConfigured = Boolean(d.cookies_configured);
        state.cloudMode = Boolean(d.cloud_mode);
        syncCookiesUI();
        renderJobs();
      }
    })
    .catch(() => {});
  syncCookiesUI();

  function toast(msg, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("toastStack").appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3200);
  }

  function detectPlatform(raw) {
    const s = (raw || "").toLowerCase();
    if (!s.includes(".")) return null;
    if (s.includes("youtube.com") || s.includes("youtu.be")) return "YouTube";
    if (s.includes("instagram.com") || s.includes("instagr.am")) return "Instagram";
    if (s.includes("tiktok.com")) return "TikTok";
    if (s.includes("twitter.com") || s.includes("x.com")) return "X / Twitter";
    if (s.includes("facebook.com") || s.includes("fb.watch")) return "Facebook";
    if (s.includes("reddit.com") || s.includes("redd.it")) return "Reddit";
    if (s.includes("twitch.tv")) return "Twitch";
    if (s.includes("vimeo.com")) return "Vimeo";
    if (s.includes("linkedin.com")) return "LinkedIn";
    if (s.includes("pinterest.")) return "Pinterest";
    if (s.includes("soundcloud.com")) return "SoundCloud";
    if (s.includes("dailymotion.com")) return "Dailymotion";
    return null;
  }

  function thumbProxy(url) {
    if (!url) return "";
    return `/api/thumbnail?url=${encodeURIComponent(url)}`;
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showError(msg) {
    $("errorText").textContent = msg;
    const isAuthError = /cookies|sign-in|sign in|login|verification/i.test(String(msg || ""));
    $("errorCookieAction")?.classList.toggle("hidden", !isAuthError || state.serverCookiesConfigured);
    $("errorBox").classList.remove("hidden");
  }
  function hideError() {
    $("errorBox").classList.add("hidden");
  }

  // Trigger browser save + auto-remove from list once completed
  function triggerAutoSaveAndRemove(job) {
    if (!job || !job.id || state.autoHandled.has(job.id)) return;
    state.autoHandled.add(job.id);

    if (job.file_exists) {
      const a = document.createElement("a");
      a.href = `/api/files/${encodeURIComponent(job.id)}`;
      a.setAttribute("download", job.filename || "");
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      setTimeout(() => a.remove(), 1000);
    }

    toast(`Saved: ${job.title}`, "ok");

    // In local mode, auto-remove after saving (keeps file on disk).
    // In cloud mode, keep Save button visible briefly and auto-remove after 30s so large downloads never race!
    const removeDelay = state.cloudMode ? 30000 : 2200;
    setTimeout(async () => {
      try {
        await fetch(`/api/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
      } catch {
        // Ignore transient network errors
      }
      state.jobs.delete(job.id);
      renderJobs();
    }, removeDelay);
  }

  // URL Input helpers
  function syncUrlDecor() {
    const val = $("urlInput").value.trim();
    const plat = detectPlatform(val);
    if (plat) {
      $("platformBadge").textContent = plat;
      $("platformBadge").classList.remove("hidden");
    } else {
      $("platformBadge").classList.add("hidden");
    }
    $("clearUrlBtn").classList.toggle("hidden", !val);
  }
  $("urlInput").addEventListener("input", syncUrlDecor);

  $("clearUrlBtn").addEventListener("click", () => {
    $("urlInput").value = "";
    syncUrlDecor();
    $("urlInput").focus();
  });

  $("pasteBtn").addEventListener("click", async () => {
    try {
      const txt = await navigator.clipboard.readText();
      if (txt && txt.trim()) {
        $("urlInput").value = txt.trim();
        syncUrlDecor();
        toast("Pasted!", "ok");
      } else {
        toast("Clipboard is empty", "err");
      }
    } catch {
      toast("Press Cmd+V to paste", "err");
      $("urlInput").focus();
    }
  });

  $("dismissErrorBtn").addEventListener("click", hideError);

  // Inspect URL
  $("inspectForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("urlInput").value.trim();
    if (!url) return;

    hideError();
    $("previewCard").classList.add("hidden");
    $("playlistCard").classList.add("hidden");
    $("inspectBtn").disabled = true;
    $("inspectSpinner").classList.remove("hidden");
    $("inspectBtn").querySelector(".btn-label").textContent = "Analyzing…";

    try {
      const res = await fetch("/api/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url,
          cookies_file_id: state.cookiesFileId || null,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Could not analyze this link.");

      state.inspected = data;
      if (data.is_playlist) {
        renderPlaylist(data);
      } else {
        renderVideoPreview(data);
      }
    } catch (err) {
      showError(err.message || "Could not analyze this link.");
    } finally {
      $("inspectBtn").disabled = false;
      $("inspectSpinner").classList.add("hidden");
      $("inspectBtn").querySelector(".btn-label").textContent = "Analyze Link";
    }
  });

  function renderVideoPreview(data) {
    $("previewTitle").textContent = data.title || "Untitled Video";
    $("previewUploader").textContent = data.uploader || "";
    $("previewPlatform").textContent = data.extractor || "Video";
    $("previewDuration").textContent = data.duration_human || "—";

    const thumbEl = $("previewThumb");
    if (data.thumbnail) {
      thumbEl.src = thumbProxy(data.thumbnail);
      thumbEl.style.visibility = "visible";
    } else {
      thumbEl.removeAttribute("src");
      thumbEl.style.visibility = "hidden";
    }

    $("previewLive").classList.toggle("hidden", !data.is_live);

    const stats = [];
    if (data.duration_human && data.duration_human !== "—") stats.push(`Duration: ${data.duration_human}`);
    if (data.view_count) stats.push(`Views: ${Number(data.view_count).toLocaleString()}`);
    $("previewStats").innerHTML = stats.map((s) => `<span>${escapeHtml(s)}</span>`).join("");

    state.activeTab = "video";
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === "video");
    });

    // Always auto-select 4K 60fps Enhanced by default!
    state.selectedQuality = data.auto_option;
    renderFormatOptions();
    $("previewCard").classList.remove("hidden");
    $("previewCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderFormatOptions() {
    const data = state.inspected;
    if (!data || data.is_playlist) return;

    const options =
      state.activeTab === "video"
        ? [data.auto_option, ...(data.video_options || [])]
        : data.audio_options || [];

    const grid = $("formatGrid");
    grid.innerHTML = "";

    options.forEach((opt) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `format-option ${state.selectedQuality?.id === opt.id ? "selected" : ""}`;
      btn.innerHTML = `
        <div class="fmt-top">
          <span class="fmt-label">${escapeHtml(opt.label)}</span>
          <span class="fmt-ext">${escapeHtml(opt.ext || "mp4")}</span>
        </div>
        <div class="fmt-meta">
          <span>${escapeHtml([opt.codec, opt.fps ? opt.fps + "fps" : null].filter(Boolean).join(" · ") || "Audio")}</span>
          <span class="fmt-size">${escapeHtml(opt.size_human || "Auto")}</span>
        </div>
      `;
      btn.addEventListener("click", () => {
        state.selectedQuality = opt;
        renderFormatOptions();
      });
      grid.appendChild(btn);
    });

    const opt = state.selectedQuality;
    $("selectedSummary").innerHTML = opt
      ? `Selected: <strong>${escapeHtml(opt.label)}</strong> · Est. <strong>${escapeHtml(opt.size_human || "Auto")}</strong>`
      : "Select a quality above";
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeTab = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      const data = state.inspected;
      if (data && !data.is_playlist) {
        state.selectedQuality =
          state.activeTab === "video" ? data.auto_option : data.audio_options?.[0];
        renderFormatOptions();
      }
    });
  });

  // Start Download
  $("startDownloadBtn").addEventListener("click", async () => {
    const data = state.inspected;
    if (!data || data.is_playlist) return;

    const btn = $("startDownloadBtn");
    btn.disabled = true;
    try {
      const res = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: data.webpage_url || $("urlInput").value.trim(),
          quality_id: state.selectedQuality?.id || "best_4k60",
          title: data.title,
          thumbnail: data.thumbnail,
          uploader: data.uploader,
          extractor: data.extractor,
          duration: data.duration,
          speed_profile: $("speedProfile")?.value || "turbo",
          cookies_file_id: state.cookiesFileId || null,
        }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.detail || "Could not start download.");
      upsertJob(payload.job);
      toast("Download started!", "ok");
      $("queueSection").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // Playlist rendering
  function renderPlaylist(data) {
    $("playlistPlatform").textContent = data.extractor || "Playlist";
    $("playlistTitle").textContent = data.title || "Playlist";
    $("playlistMeta").textContent = `${data.uploader || ""} · ${data.entry_count} videos`;

    const list = $("playlistList");
    list.innerHTML = "";
    (data.entries || []).forEach((entry, idx) => {
      const row = document.createElement("label");
      row.className = "pl-item";
      row.innerHTML = `
        <input type="checkbox" class="pl-check" data-idx="${idx}" ${idx < 5 ? "checked" : ""} />
        <span class="pl-idx">${entry.index}</span>
        <span class="pl-title">${escapeHtml(entry.title)}</span>
        <span class="pl-dur">${escapeHtml(entry.duration_human || "—")}</span>
      `;
      list.appendChild(row);
    });
    $("playlistCard").classList.remove("hidden");
  }

  $("toggleSelectAllBtn").addEventListener("click", () => {
    const checks = Array.from(document.querySelectorAll(".pl-check"));
    const allChecked = checks.every((c) => c.checked);
    checks.forEach((c) => (c.checked = !allChecked));
    $("toggleSelectAllBtn").textContent = allChecked ? "Select All" : "Deselect All";
  });

  $("downloadSelectedBtn").addEventListener("click", async () => {
    const data = state.inspected;
    if (!data || !data.is_playlist) return;

    const qualityId = $("playlistQuality").value;
    const selected = Array.from(document.querySelectorAll(".pl-check:checked"))
      .map((c) => data.entries[Number(c.dataset.idx)])
      .filter((e) => e && e.url)
      .slice(0, 25);

    if (!selected.length) {
      toast("Select at least one video.", "err");
      return;
    }

    try {
      const res = await fetch("/api/download/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          items: selected.map((e) => ({
            url: e.url,
            quality_id: qualityId,
            title: e.title,
            thumbnail: e.thumbnail,
            uploader: data.uploader,
            extractor: data.extractor,
            duration: e.duration,
            speed_profile: $("speedProfile")?.value || "turbo",
            cookies_file_id: state.cookiesFileId || null,
          })),
        }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.detail || "Batch download failed.");
      (payload.jobs || []).forEach(upsertJob);
      toast(`Started ${payload.jobs.length} download(s)!`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // Jobs management & rendering
  function upsertJob(job) {
    if (!job || !job.id) return;
    state.jobs.set(job.id, job);
    renderJobs();
  }

  function statusLabel(st) {
    const map = {
      queued: "Queued",
      starting: "Starting",
      downloading: "Downloading",
      processing: "Enhancing",
      completed: "Saved ✓",
      failed: "Failed",
      cancelled: "Cancelled",
      interrupted: "Paused",
    };
    return map[st] || st;
  }

  function renderJobs() {
    const list = $("jobsList");
    const items = Array.from(state.jobs.values()).sort(
      (a, b) => (b.created_at || 0) - (a.created_at || 0)
    );
    $("jobCountBadge").textContent = String(items.length);

    if (!items.length) {
      list.innerHTML = `
        <div class="empty-state" id="emptyState">
          <div class="empty-icon" aria-hidden="true">↓</div>
          <p class="empty-title">No active downloads</p>
          <p class="empty-desc">Paste a video link above — completed downloads save and clear automatically.</p>
        </div>
      `;
      return;
    }

    list.innerHTML = items
      .map((j) => {
        const pct = Math.max(0, Math.min(100, Number(j.progress || 0)));
        const isActive = ["queued", "starting", "downloading", "processing"].includes(j.status);
        const canRetry = ["failed", "cancelled", "interrupted"].includes(j.status);
        const isDone = j.status === "completed";

        const thumbHtml = j.thumbnail
          ? `<img src="${escapeHtml(thumbProxy(j.thumbnail))}" alt="" loading="lazy" />`
          : `<span>▶</span>`;

        const metrics = [];
        metrics.push(`${pct.toFixed(pct === 100 || pct === 0 ? 0 : 1)}%`);
        if (j.downloaded_human && j.downloaded_human !== "0 B") {
          metrics.push(`${j.downloaded_human}${j.total_human && j.total_human !== "—" ? " / " + j.total_human : ""}`);
        }
        if (j.status === "downloading" && j.speed_human && j.speed_human !== "—") {
          metrics.push(j.speed_human);
        }
        if ((j.status === "downloading" || j.status === "processing") && j.eta_human && j.eta_human !== "—") {
          metrics.push(`ETA ${j.eta_human}`);
        }

        return `
          <article class="job-card" data-job-id="${escapeHtml(j.id)}">
            <div class="job-thumb">${thumbHtml}</div>
            <div class="job-body">
              <div class="job-top">
                <h4 class="job-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}</h4>
                <span class="status-chip st-${escapeHtml(j.status)}">${escapeHtml(statusLabel(j.status))}</span>
              </div>
              <div class="job-phase">${escapeHtml(j.phase || "")}</div>
              ${j.error ? `<div class="job-error">${escapeHtml(j.error)}</div>` : ""}
              <div class="progress-track">
                <div class="progress-fill ${escapeHtml(j.status)}" style="width:${pct}%"></div>
              </div>
              <div class="job-bottom">
                <div class="job-metrics">${metrics.map((m) => `<span>${escapeHtml(m)}</span>`).join("")}</div>
                <div class="job-btns">
                  ${isDone && j.file_exists ? `<a class="secondary-btn sm success" href="/api/files/${encodeURIComponent(j.id)}" download>Save</a>` : ""}
                  ${isDone && j.file_exists && !state.cloudMode ? `<button type="button" class="secondary-btn sm" data-action="reveal" data-id="${escapeHtml(j.id)}">Open</button>` : ""}
                  ${isActive ? `<button type="button" class="secondary-btn sm danger" data-action="cancel" data-id="${escapeHtml(j.id)}">Cancel</button>` : ""}
                  ${canRetry ? `<button type="button" class="secondary-btn sm" data-action="retry" data-id="${escapeHtml(j.id)}">Resume</button>` : ""}
                  ${!isActive ? `<button type="button" class="secondary-btn sm danger" data-action="delete" data-id="${escapeHtml(j.id)}">Remove</button>` : ""}
                </div>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  // Event delegation for job card actions
  $("jobsList").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const id = btn.dataset.id;

    try {
      if (action === "cancel") {
        const res = await fetch(`/api/jobs/${encodeURIComponent(id)}/cancel`, { method: "POST" });
        const d = await res.json();
        if (d.job) upsertJob(d.job);
      } else if (action === "retry") {
        const res = await fetch(`/api/jobs/${encodeURIComponent(id)}/retry`, { method: "POST" });
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || "Could not resume.");
        if (d.job) upsertJob(d.job);
        toast("Resuming…", "ok");
      } else if (action === "reveal") {
        const res = await fetch(`/api/files/${encodeURIComponent(id)}/reveal`, { method: "POST" });
        if (!res.ok) throw new Error("File not found.");
      } else if (action === "delete") {
        await fetch(`/api/jobs/${encodeURIComponent(id)}`, { method: "DELETE" });
        state.jobs.delete(id);
        renderJobs();
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("openFolderBtn").addEventListener("click", async () => {
    try {
      await fetch("/api/open-downloads", { method: "POST" });
    } catch {
      toast("Could not open folder", "err");
    }
  });

  // Real-time SSE connection with auto-reconnect
  function connectSSE() {
    if (state.eventSource) {
      state.eventSource.close();
    }
    const es = new EventSource("/api/events");
    state.eventSource = es;

    es.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "init") {
          state.jobs.clear();
          // Keep active/interrupted/failed jobs visible; auto-clear already-completed items from list
          (msg.jobs || []).forEach((j) => {
            if (j.status === "completed") {
              fetch(`/api/jobs/${encodeURIComponent(j.id)}`, { method: "DELETE" }).catch(() => {});
            } else {
              state.jobs.set(j.id, j);
            }
          });
          renderJobs();
        } else if (msg.type === "job" && msg.job) {
          const prev = state.jobs.get(msg.job.id);
          upsertJob(msg.job);
          if (msg.job.status === "completed" && (!prev || prev.status !== "completed")) {
            triggerAutoSaveAndRemove(msg.job);
          } else if (prev && prev.status !== "failed" && msg.job.status === "failed") {
            toast(`Failed: ${msg.job.title}`, "err");
          }
        }
      } catch {
        // Ignore heartbeats
      }
    };
  }

  // Wait for /api/health first so session cookie is guaranteed before opening EventSource
  healthReady.finally(() => connectSSE());
})();
