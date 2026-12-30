(() => {
  const $ = (id) => document.getElementById(id);

  const REMOTE_API_BASE = String(window.OMNIDL_API_BASE || "").trim().replace(/\/+$/, "");
  const LOCAL_BRIDGE_BASE = "http://127.0.0.1:8765";
  const CAN_PROBE_LOCAL = !["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname || "");
  let activeApiBase = REMOTE_API_BASE;

  function getOrCreateClientId() {
    const key = "omnidl_uid";
    try {
      const existing = (localStorage.getItem(key) || "").trim();
      if (/^[a-zA-Z0-9]{8,64}$/.test(existing)) return existing;
    } catch {
      // Ignore storage restrictions
    }
    let generated = "";
    try {
      const bytes = new Uint8Array(16);
      crypto.getRandomValues(bytes);
      generated = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    } catch {
      generated = (Date.now().toString(16) + Math.random().toString(16).slice(2) + "00000000").slice(0, 24);
    }
    try {
      localStorage.setItem(key, generated);
    } catch {
      // Ignore storage restrictions
    }
    return generated;
  }

  function apiUrl(path, params) {
    const base = `${activeApiBase}${path}`;
    if (!params) return base;
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
    });
    const str = qs.toString();
    return str ? `${base}?${str}` : base;
  }

  function fileDownloadUrl(jobId) {
    return apiUrl(`/api/files/${encodeURIComponent(jobId)}`, state.cloudMode || activeApiBase ? { uid: state.clientId } : null);
  }

  function apiFetch(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.clientId) headers.set("X-OmniDL-Client-Id", state.clientId);
    return fetch(apiUrl(path), {
      ...options,
      headers,
      credentials: activeApiBase ? "omit" : "same-origin",
    });
  }

  const state = {
    inspected: null,
    activeTab: "video",
    selectedQuality: null,
    jobs: new Map(),
    autoHandled: new Set(),
    eventSource: null,
    cloudMode: Boolean(REMOTE_API_BASE),
    clientId: getOrCreateClientId(),
    backendOnline: false,
    inspectAbort: null,
  };

  function setBackendBanner(show, title, text) {
    const box = $("backendStatusBox");
    if (!box) return;
    if (!show) {
      box.classList.add("hidden");
      return;
    }
    if (title) $("backendStatusTitle").textContent = title;
    if (text) $("backendStatusText").textContent = text;
    box.classList.remove("hidden");
  }

  function syncModeUI() {
    const openFolderBtn = $("openFolderBtn");
    if (openFolderBtn) {
      openFolderBtn.classList.toggle("hidden", state.cloudMode);
    }
    const badge = $("engineBadge");
    if (badge && state.backendOnline) {
      if (state.cloudMode) {
        badge.textContent = "☁️ Cloud";
        badge.className = "engine-badge cloud";
      } else {
        badge.textContent = "🟢 Fast Local";
        badge.className = "engine-badge local";
      }
      badge.classList.remove("hidden");
    }
  }

  async function probeLocalBridge(timeoutMs = 3000) {
    if (!CAN_PROBE_LOCAL) return null;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const res = await fetch(`${LOCAL_BRIDGE_BASE}/api/health`, {
        mode: "cors",
        credentials: "omit",
        cache: "no-store",
        signal: ctrl.signal,
      });
      if (!res.ok) return null;
      const d = await res.json();
      if (d && d.ok) return d;
      return null;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async function ensureLocalIfAvailable() {
    if (!CAN_PROBE_LOCAL || activeApiBase === LOCAL_BRIDGE_BASE) return false;
    const localHealth = await probeLocalBridge(2500);
    if (localHealth) {
      activeApiBase = LOCAL_BRIDGE_BASE;
      state.backendOnline = true;
      state.cloudMode = Boolean(localHealth.cloud_mode);
      setBackendBanner(false);
      syncModeUI();
      connectSSE();
      renderJobs();
      return true;
    }
    return false;
  }

  async function checkBackendHealth(retries = 4) {
    // 1. On Vercel, auto-connect to user's local OmniDL engine if running (zero bot blocks + 4K60 speed!)
    if (CAN_PROBE_LOCAL) {
      const localHealth = await probeLocalBridge();
      if (localHealth) {
        activeApiBase = LOCAL_BRIDGE_BASE;
        state.backendOnline = true;
        state.cloudMode = Boolean(localHealth.cloud_mode);
        setBackendBanner(false);
        syncModeUI();
        renderJobs();
        return true;
      }
    }

    let slowTimer = null;
    if (activeApiBase) {
      slowTimer = setTimeout(() => {
        if (!state.backendOnline) {
          setBackendBanner(
            true,
            "Waking up backend server…",
            "The Render backend is starting from sleep (usually 20–50 seconds on the first visit). It will connect automatically."
          );
        }
      }, 2800);
    }

    try {
      for (let attempt = 0; attempt <= retries; attempt++) {
        try {
          const res = await apiFetch("/api/health");
          if (res.ok) {
            const d = await res.json();
            state.backendOnline = true;
            state.cloudMode = Boolean(d.cloud_mode);
            setBackendBanner(false);
            syncModeUI();
            renderJobs();
            return true;
          }
          if (res.status < 500 && res.status !== 404) {
            break;
          }
        } catch {
          // Backend may still be waking up or offline
        }
        if (attempt < retries) {
          setBackendBanner(
            true,
            "Connecting to backend…",
            `Waiting for the backend service to come online (retry ${attempt + 1}/${retries})…`
          );
          await new Promise((r) => setTimeout(r, Math.min(2000 * (attempt + 1), 8000)));
        }
      }
      if (activeApiBase) {
        setBackendBanner(
          true,
          "Backend server is currently offline",
          "Could not reach the backend API right now. Please make sure the Render backend service is deployed and running, then refresh."
        );
      }
      return false;
    } finally {
      if (slowTimer) clearTimeout(slowTimer);
    }
  }

  const healthReady = checkBackendHealth();
  syncModeUI();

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
    if (/^https?:\/\/(i\.ytimg\.com|i9\.ytimg\.com|img\.youtube\.com)\//i.test(url)) {
      return url;
    }
    return apiUrl("/api/thumbnail", { url });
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
    $("errorBox").classList.remove("hidden");
  }
  function hideError() {
    $("errorBox").classList.add("hidden");
  }

  async function readJsonSafe(res, fallbackMsg) {
    const text = await res.text();
    if (!text || !text.trim()) {
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        throw new Error("Server is waking up or restarting. Please try again in a few seconds.");
      }
      throw new Error(fallbackMsg || `Server returned an empty response (HTTP ${res.status}).`);
    }
    try {
      return JSON.parse(text);
    } catch {
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        throw new Error("Server is waking up or restarting. Please try again in a few seconds.");
      }
      throw new Error(fallbackMsg || `Unexpected server response (HTTP ${res.status}). Please retry.`);
    }
  }

  // Trigger browser save + auto-remove from list once completed
  function triggerAutoSaveAndRemove(job) {
    if (!job || !job.id || state.autoHandled.has(job.id)) return;
    state.autoHandled.add(job.id);

    if (job.file_exists) {
      const a = document.createElement("a");
      a.href = fileDownloadUrl(job.id);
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
        await apiFetch(`/api/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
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
  function extractYouTubeId(raw) {
    const m = String(raw || "").match(/(?:youtube\.com\/(?:watch\?.*?v=|live\/|shorts\/|embed\/|v\/)|youtu\.be\/)([A-Za-z0-9_-]{11})/);
    return m ? m[1] : null;
  }

  function looksLikeVideoUrl(raw) {
    try {
      const u = new URL(String(raw || "").trim());
      return (u.protocol === "http:" || u.protocol === "https:") && u.hostname.includes(".");
    } catch {
      return false;
    }
  }

  $("urlInput").addEventListener("input", syncUrlDecor);

  $("urlInput").addEventListener("paste", () => {
    setTimeout(() => {
      syncUrlDecor();
      const val = $("urlInput").value.trim();
      if (looksLikeVideoUrl(val)) {
        runInspect(val);
      }
    }, 30);
  });

  $("clearUrlBtn").addEventListener("click", () => {
    if (state.inspectAbort) {
      state.inspectAbort.abort();
      state.inspectAbort = null;
    }
    $("urlInput").value = "";
    syncUrlDecor();
    $("urlInput").focus();
  });

  $("pasteBtn").addEventListener("click", async () => {
    try {
      const txt = await navigator.clipboard.readText();
      if (txt && txt.trim()) {
        const clean = txt.trim();
        $("urlInput").value = clean;
        syncUrlDecor();
        if (looksLikeVideoUrl(clean)) {
          runInspect(clean);
        } else {
          toast("Pasted!", "ok");
        }
      } else {
        toast("Clipboard is empty", "err");
      }
    } catch {
      toast("Press Cmd+V to paste", "err");
      $("urlInput").focus();
    }
  });

  $("dismissErrorBtn").addEventListener("click", hideError);

  function showInstantPreviewSkeleton(url, previewData) {
    const ytId = extractYouTubeId(url);
    const plat = detectPlatform(url) || previewData?.extractor || "Video";
    const thumbUrl = previewData?.thumbnail || (ytId ? `https://i.ytimg.com/vi/${ytId}/hqdefault.jpg` : "");

    $("previewTitle").textContent = previewData?.title || "Fetching video details…";
    $("previewUploader").textContent = previewData?.uploader || (ytId ? "YouTube" : "Connecting…");
    $("previewPlatform").textContent = plat;
    $("previewDuration").textContent = "…";
    $("previewLive").classList.add("hidden");
    $("previewStats").innerHTML = `<span>Loading qualities…</span>`;

    const thumbEl = $("previewThumb");
    if (thumbUrl) {
      // Load direct YouTube CDN image instantly (0ms proxy hop!)
      thumbEl.src = ytId && !previewData?.thumbnail ? thumbUrl : thumbProxy(thumbUrl);
      thumbEl.style.visibility = "visible";
    } else {
      thumbEl.removeAttribute("src");
      thumbEl.style.visibility = "hidden";
    }

    $("formatGrid").innerHTML = Array.from({ length: 4 }, () => `<div class="format-skeleton"></div>`).join("");
    $("selectedSummary").innerHTML = `Fetching available qualities…`;
    $("startDownloadBtn").disabled = true;
    $("previewCard").classList.remove("hidden");
  }

  async function runInspect(rawUrl) {
    const url = (rawUrl || $("urlInput").value).trim();
    if (!url) return;

    if (state.inspectAbort) {
      state.inspectAbort.abort();
    }
    const ctrl = new AbortController();
    state.inspectAbort = ctrl;

    hideError();
    $("playlistCard").classList.add("hidden");
    $("inspectBtn").disabled = true;
    $("inspectSpinner").classList.remove("hidden");
    $("inspectBtn").querySelector(".btn-label").textContent = "Fetching…";

    // 1. Show instant preview immediately (0ms for YouTube thumbnails!)
    if (extractYouTubeId(url)) {
      showInstantPreviewSkeleton(url, null);
      apiFetch("/api/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
        signal: ctrl.signal,
      })
        .then((r) => (r.ok ? r.json() : null))
        .then((p) => {
          if (ctrl.signal.aborted || !p || !p.ok) return;
          if ($("startDownloadBtn").disabled) {
            showInstantPreviewSkeleton(url, p);
          }
        })
        .catch(() => {});
    } else {
      $("previewCard").classList.add("hidden");
    }

    // Always re-check if local Mac engine became reachable before hitting cloud
    if (CAN_PROBE_LOCAL && activeApiBase !== LOCAL_BRIDGE_BASE) {
      await ensureLocalIfAvailable();
    }

    try {
      const res = await apiFetch("/api/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
        signal: ctrl.signal,
      });
      const data = await readJsonSafe(res, "Could not analyze this link.");
      if (ctrl.signal.aborted) return;
      if (!res.ok) {
        const msg = data.detail || "Could not analyze this link.";
        if (state.cloudMode && CAN_PROBE_LOCAL && msg.toLowerCase().includes("platform verification")) {
          throw new Error(`${msg} Allow "Local network" access in Chrome site settings (or open http://127.0.0.1:8765 directly) for instant zero-error YouTube fetching.`);
        }
        throw new Error(msg);
      }

      state.inspected = data;
      if (data.is_playlist) {
        $("previewCard").classList.add("hidden");
        renderPlaylist(data);
      } else {
        renderVideoPreview(data);
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      $("previewCard").classList.add("hidden");
      showError(err.message || "Could not analyze this link.");
    } finally {
      if (state.inspectAbort === ctrl) {
        state.inspectAbort = null;
        $("inspectBtn").disabled = false;
        $("inspectSpinner").classList.add("hidden");
        $("inspectBtn").querySelector(".btn-label").textContent = "Analyze Link";
      }
    }
  }

  // Inspect URL form submit
  $("inspectForm").addEventListener("submit", (e) => {
    e.preventDefault();
    runInspect();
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
    $("startDownloadBtn").disabled = false;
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
      const res = await apiFetch("/api/download", {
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
          client_strategy: data.client_strategy || null,
        }),
      });
      const payload = await readJsonSafe(res, "Could not start download.");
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
      const res = await apiFetch("/api/download/batch", {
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
          })),
        }),
      });
      const payload = await readJsonSafe(res, "Batch download failed.");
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
                  ${isDone && j.file_exists ? `<a class="secondary-btn sm success" href="${escapeHtml(fileDownloadUrl(j.id))}" download>Save</a>` : ""}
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
        const res = await apiFetch(`/api/jobs/${encodeURIComponent(id)}/cancel`, { method: "POST" });
        const d = await readJsonSafe(res, "Could not cancel.");
        if (d.job) upsertJob(d.job);
      } else if (action === "retry") {
        const res = await apiFetch(`/api/jobs/${encodeURIComponent(id)}/retry`, { method: "POST" });
        const d = await readJsonSafe(res, "Could not resume.");
        if (!res.ok) throw new Error(d.detail || "Could not resume.");
        if (d.job) upsertJob(d.job);
        toast("Resuming…", "ok");
      } else if (action === "reveal") {
        const res = await apiFetch(`/api/files/${encodeURIComponent(id)}/reveal`, { method: "POST" });
        if (!res.ok) throw new Error("File not found.");
      } else if (action === "delete") {
        await apiFetch(`/api/jobs/${encodeURIComponent(id)}`, { method: "DELETE" });
        state.jobs.delete(id);
        renderJobs();
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("openFolderBtn").addEventListener("click", async () => {
    try {
      await apiFetch("/api/open-downloads", { method: "POST" });
    } catch {
      toast("Could not open folder", "err");
    }
  });

  // Real-time SSE connection with auto-reconnect
  function connectSSE() {
    if (state.eventSource) {
      state.eventSource.close();
    }
    const es = new EventSource(apiUrl("/api/events", { uid: state.clientId }));
    state.eventSource = es;

    es.onopen = () => {
      if (!state.backendOnline) {
        state.backendOnline = true;
        setBackendBanner(false);
      }
    };

    es.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "init") {
          state.jobs.clear();
          // Keep active/interrupted/failed jobs visible; auto-clear already-completed items from list
          (msg.jobs || []).forEach((j) => {
            if (j.status === "completed") {
              apiFetch(`/api/jobs/${encodeURIComponent(j.id)}`, { method: "DELETE" }).catch(() => {});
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

  // Wait for /api/health first so backend readiness & cloud mode are confirmed before opening EventSource
  healthReady.then((ok) => {
    if (ok || !activeApiBase) connectSSE();
  });
})();
