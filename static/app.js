const STORAGE_KEY = "cordiclip_gemini_api_key";

const els = {
  capabilitiesPills: document.getElementById("capabilitiesPills"),
  openSettingsBtn: document.getElementById("openSettingsBtn"),
  closeSettingsBtn: document.getElementById("closeSettingsBtn"),
  settingsModal: document.getElementById("settingsModal"),
  geminiKeyInput: document.getElementById("geminiKeyInput"),
  saveKeyBtn: document.getElementById("saveKeyBtn"),
  clearKeyBtn: document.getElementById("clearKeyBtn"),

  submitForm: document.getElementById("submitForm"),
  videoUrlInput: document.getElementById("videoUrlInput"),
  pasteUrlBtn: document.getElementById("pasteUrlBtn"),
  clipCountSelect: document.getElementById("clipCountSelect"),
  durationPresetSelect: document.getElementById("durationPresetSelect"),
  analysisModeSelect: document.getElementById("analysisModeSelect"),
  aspectRatioSelect: document.getElementById("aspectRatioSelect"),
  submitBtn: document.getElementById("submitBtn"),
  formError: document.getElementById("formError"),

  progressSection: document.getElementById("progressSection"),
  progressStageBadge: document.getElementById("progressStageBadge"),
  progressTitle: document.getElementById("progressTitle"),
  progressDetail: document.getElementById("progressDetail"),
  progressPct: document.getElementById("progressPct"),
  progressBar: document.getElementById("progressBar"),
  pipelineStepper: document.getElementById("pipelineStepper"),

  resultsSection: document.getElementById("resultsSection"),
  resExtractorBadge: document.getElementById("resExtractorBadge"),
  resEngineBadge: document.getElementById("resEngineBadge"),
  resSpecsBadge: document.getElementById("resSpecsBadge"),
  resVideoTitle: document.getElementById("resVideoTitle"),
  resVideoSummary: document.getElementById("resVideoSummary"),
  resFallbackNote: document.getElementById("resFallbackNote"),
  downloadAllBtn: document.getElementById("downloadAllBtn"),
  toggleSourceDrawerBtn: document.getElementById("toggleSourceDrawerBtn"),
  timelineDurationLabel: document.getElementById("timelineDurationLabel"),
  timelineBar: document.getElementById("timelineBar"),

  sourceDrawer: document.getElementById("sourceDrawer"),
  sourceVideoPlayer: document.getElementById("sourceVideoPlayer"),
  customTitleInput: document.getElementById("customTitleInput"),
  customAspectSelect: document.getElementById("customAspectSelect"),
  customStartInput: document.getElementById("customStartInput"),
  customEndInput: document.getElementById("customEndInput"),
  markCustomStartBtn: document.getElementById("markCustomStartBtn"),
  markCustomEndBtn: document.getElementById("markCustomEndBtn"),
  createCustomClipBtn: document.getElementById("createCustomClipBtn"),
  customClipMsg: document.getElementById("customClipMsg"),

  clipsCountLabel: document.getElementById("clipsCountLabel"),
  clipsGrid: document.getElementById("clipsGrid"),
  historyList: document.getElementById("historyList"),
  refreshHistoryBtn: document.getElementById("refreshHistoryBtn"),
};

let activeEventSource = null;
let pollTimer = null;
let currentJobData = null;

function fmtTime(sec) {
  const total = Math.max(0, Math.round(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 MB";
  const mb = bytes / (1024 * 1024);
  return mb >= 1 ? `${mb.toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function getSavedGeminiKey() {
  return (localStorage.getItem(STORAGE_KEY) || "").trim();
}

function showFormError(msg) {
  if (!msg) {
    els.formError.classList.add("hidden");
    els.formError.textContent = "";
    return;
  }
  els.formError.textContent = msg;
  els.formError.classList.remove("hidden");
}

async function loadCapabilities() {
  try {
    const res = await fetch("/api/capabilities");
    if (!res.ok) return;
    const cap = await res.json();
    const hasLocalKey = Boolean(getSavedGeminiKey());
    const geminiOk = cap.server_gemini_key_configured || hasLocalKey;

    const pills = [
      { label: cap.ffmpeg_ready ? "FFmpeg Ready" : "FFmpeg Missing", ok: cap.ffmpeg_ready },
      { label: cap.ytdlp_ready ? "yt-dlp Ready" : "Direct URLs Only", ok: cap.ytdlp_ready },
      { label: cap.deno_ready ? "Deno JS Ready" : "No JS Runtime", ok: cap.deno_ready },
      { label: geminiOk ? `Gemini AI Ready` : "Local Analyzer Active", ok: geminiOk },
    ];

    els.capabilitiesPills.innerHTML = "";
    pills.forEach((p) => {
      const span = document.createElement("span");
      span.className = `cap-pill ${p.ok ? "ok" : "warn"}`;
      span.textContent = p.label;
      els.capabilitiesPills.appendChild(span);
    });
  } catch (_) {
    // Non-fatal
  }
}

function stopLiveTracking() {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function updateStepper(status) {
  const order = ["downloading", "analyzing", "clipping", "completed"];
  const idx = status === "queued" ? -1 : order.indexOf(status);
  const steps = els.pipelineStepper.querySelectorAll(".step");
  steps.forEach((stepEl, i) => {
    stepEl.classList.remove("active", "done");
    if (status === "completed") {
      stepEl.classList.add("done");
    } else if (i < idx) {
      stepEl.classList.add("done");
    } else if (i === idx) {
      stepEl.classList.add("active");
    }
  });
}

function renderJobState(job) {
  currentJobData = job;

  if (job.status === "failed") {
    stopLiveTracking();
    els.submitBtn.disabled = false;
    els.progressSection.classList.add("hidden");
    showFormError(job.error || "Video processing failed.");
    loadHistory();
    return;
  }

  if (job.status !== "completed") {
    els.resultsSection.classList.add("hidden");
    els.progressSection.classList.remove("hidden");
    els.progressStageBadge.textContent = job.stage_label || job.status;
    els.progressTitle.textContent = job.metadata?.title || job.url;
    els.progressDetail.textContent = job.detail || "";
    els.progressPct.textContent = `${job.progress}%`;
    els.progressBar.style.width = `${job.progress}%`;
    updateStepper(job.status);
    return;
  }

  // Completed
  stopLiveTracking();
  els.submitBtn.disabled = false;
  els.progressSection.classList.add("hidden");
  renderCompletedJob(job);
  loadHistory();
}

function renderCompletedJob(job) {
  const meta = job.metadata;
  els.resultsSection.classList.remove("hidden");
  els.sourceDrawer.classList.add("hidden");

  els.resExtractorBadge.textContent = (meta?.extractor || "video").toUpperCase();
  const formatLabel = job.aspect_ratio === "portrait_9_16" ? "9:16 Portrait" : "Original Ratio";
  els.resEngineBadge.textContent = `${job.engine_used || "Highlight Analyzer"} · ${formatLabel}`;
  els.resSpecsBadge.textContent = meta
    ? `${meta.width}×${meta.height} · ${meta.fps}fps · ${fmtTime(meta.duration_sec)}`
    : "";
  if (els.customAspectSelect) {
    els.customAspectSelect.value = job.aspect_ratio || "original";
  }
  els.resVideoTitle.textContent = meta?.title || job.url;
  els.resVideoSummary.textContent = job.video_summary || "";

  if (job.fallback_note) {
    els.resFallbackNote.textContent = job.fallback_note;
    els.resFallbackNote.classList.remove("hidden");
  } else {
    els.resFallbackNote.classList.add("hidden");
  }

  els.downloadAllBtn.href = `/api/jobs/${job.job_id}/download-all`;
  els.sourceVideoPlayer.src = `/api/jobs/${job.job_id}/source`;

  if (meta) {
    els.customEndInput.max = String(meta.duration_sec);
    els.customStartInput.max = String(meta.duration_sec);
    els.customEndInput.value = String(Math.min(15, Math.floor(meta.duration_sec)));
  }

  renderTimeline(job);
  renderClipsGrid(job);
}

function renderTimeline(job) {
  const total = job.metadata?.duration_sec || 1;
  els.timelineDurationLabel.textContent = `Total: ${fmtTime(total)}`;
  els.timelineBar.innerHTML = "";

  (job.clips || []).forEach((clip) => {
    const leftPct = Math.max(0, Math.min(99, (clip.start_sec / total) * 100));
    const widthPct = Math.max(2, Math.min(100 - leftPct, (clip.duration_sec / total) * 100));
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "timeline-segment";
    btn.style.left = `${leftPct}%`;
    btn.style.width = `${widthPct}%`;
    btn.title = `#${clip.index} ${clip.title} (${fmtTime(clip.start_sec)} - ${fmtTime(clip.end_sec)})`;
    btn.textContent = `#${clip.index}`;
    btn.addEventListener("click", () => {
      const card = document.getElementById(`card-${clip.id}`);
      if (card) {
        card.scrollIntoView({ behavior: "smooth", block: "center" });
        card.classList.add("flash");
        setTimeout(() => card.classList.remove("flash"), 1200);
        const vid = card.querySelector("video");
        if (vid) vid.play().catch(() => {});
      }
    });
    els.timelineBar.appendChild(btn);
  });
}

function renderClipsGrid(job) {
  const clips = job.clips || [];
  const totalDur = job.metadata?.duration_sec || 100;
  els.clipsCountLabel.textContent = String(clips.length);
  els.clipsGrid.innerHTML = "";

  clips.forEach((clip) => {
    const card = document.createElement("article");
    card.className = "clip-card";
    card.id = `card-${clip.id}`;

    const videoWrap = document.createElement("div");
    videoWrap.className = "clip-video-wrap";

    const video = document.createElement("video");
    const isPortrait = clip.aspect_ratio === "portrait_9_16";
    video.className = isPortrait ? "clip-video portrait" : "clip-video";
    video.controls = true;
    video.playsInline = true;
    video.preload = "metadata";
    video.poster = `/api/jobs/${job.job_id}/clips/${clip.id}/thumb?v=${clip.version}`;
    video.src = `/api/jobs/${job.job_id}/clips/${clip.id}/stream?v=${clip.version}`;
    videoWrap.appendChild(video);
    card.appendChild(videoWrap);

    const body = document.createElement("div");
    body.className = "clip-body";

    const badges = document.createElement("div");
    badges.className = "clip-badges";

    const leftBadges = document.createElement("div");
    leftBadges.className = "badge-row";
    leftBadges.style.marginBottom = "0";

    const idxBadge = document.createElement("span");
    idxBadge.className = "badge badge-accent";
    idxBadge.textContent = `#${clip.index} · ${clip.category}`;
    leftBadges.appendChild(idxBadge);

    const scoreBadge = document.createElement("span");
    scoreBadge.className = "badge badge-score";
    scoreBadge.textContent = `Score ${clip.score}/100`;
    leftBadges.appendChild(scoreBadge);

    const ratioBadge = document.createElement("span");
    ratioBadge.className = "badge";
    ratioBadge.textContent = isPortrait ? "9:16 Portrait" : "Original";
    leftBadges.appendChild(ratioBadge);

    const timeBadge = document.createElement("span");
    timeBadge.className = "badge badge-subtle mono";
    timeBadge.textContent = `${fmtTime(clip.start_sec)} – ${fmtTime(clip.end_sec)} (${clip.duration_sec.toFixed(1)}s)`;

    badges.appendChild(leftBadges);
    badges.appendChild(timeBadge);
    body.appendChild(badges);

    const titleEl = document.createElement("h3");
    titleEl.className = "clip-title";
    titleEl.textContent = clip.title;
    body.appendChild(titleEl);

    const reasonEl = document.createElement("p");
    reasonEl.className = "clip-reason";
    reasonEl.textContent = clip.reason;
    body.appendChild(reasonEl);

    if (clip.hook_quote) {
      const quoteEl = document.createElement("p");
      quoteEl.className = "clip-quote";
      quoteEl.textContent = `"${clip.hook_quote}"`;
      body.appendChild(quoteEl);
    }

    // Trim Controls
    const trimBox = document.createElement("div");
    trimBox.className = "trim-box";

    const trimHead = document.createElement("div");
    trimHead.className = "trim-head";
    const trimLabel = document.createElement("span");
    trimLabel.textContent = "Fine-tune Trim (sec)";
    const trimSpanOut = document.createElement("span");
    trimSpanOut.className = "mono";
    trimSpanOut.textContent = `Length: ${clip.duration_sec.toFixed(1)}s`;
    trimHead.appendChild(trimLabel);
    trimHead.appendChild(trimSpanOut);
    trimBox.appendChild(trimHead);

    const startRow = document.createElement("div");
    startRow.className = "slider-row";
    const startLbl = document.createElement("span");
    startLbl.textContent = "Start";
    const startRange = document.createElement("input");
    startRange.type = "range";
    startRange.min = "0";
    startRange.max = String(totalDur);
    startRange.step = "0.5";
    startRange.value = String(clip.start_sec);
    const startNum = document.createElement("input");
    startNum.type = "number";
    startNum.min = "0";
    startNum.max = String(totalDur);
    startNum.step = "0.5";
    startNum.value = String(clip.start_sec);
    startRow.append(startLbl, startRange, startNum);

    const endRow = document.createElement("div");
    endRow.className = "slider-row";
    const endLbl = document.createElement("span");
    endLbl.textContent = "End";
    const endRange = document.createElement("input");
    endRange.type = "range";
    endRange.min = "0";
    endRange.max = String(totalDur);
    endRange.step = "0.5";
    endRange.value = String(clip.end_sec);
    const endNum = document.createElement("input");
    endNum.type = "number";
    endNum.min = "0";
    endNum.max = String(totalDur);
    endNum.step = "0.5";
    endNum.value = String(clip.end_sec);
    endRow.append(endLbl, endRange, endNum);

    const formatRow = document.createElement("div");
    formatRow.className = "trim-format-row";
    const formatLbl = document.createElement("span");
    formatLbl.textContent = "Format";
    const formatSelect = document.createElement("select");
    const optOrig = document.createElement("option");
    optOrig.value = "original";
    optOrig.textContent = "Original";
    const optPort = document.createElement("option");
    optPort.value = "portrait_9_16";
    optPort.textContent = "Portrait 9:16";
    formatSelect.append(optOrig, optPort);
    formatSelect.value = clip.aspect_ratio || "original";
    formatRow.append(formatLbl, formatSelect);

    const applyTrimBtn = document.createElement("button");
    applyTrimBtn.type = "button";
    applyTrimBtn.className = "btn btn-secondary btn-xs";
    applyTrimBtn.textContent = "✂ Apply Trim & Re-cut MP4";
    applyTrimBtn.disabled = true;

    function syncTrimUI(sVal, eVal) {
      const s = Math.max(0, Math.min(totalDur - 1, Number(sVal) || 0));
      const e = Math.max(s + 1, Math.min(totalDur, Number(eVal) || s + 1));
      startRange.value = String(s);
      startNum.value = String(s);
      endRange.value = String(e);
      endNum.value = String(e);
      trimSpanOut.textContent = `Length: ${(e - s).toFixed(1)}s`;
      const timeChanged = Math.abs(s - clip.start_sec) > 0.05 || Math.abs(e - clip.end_sec) > 0.05;
      const formatChanged = formatSelect.value !== (clip.aspect_ratio || "original");
      applyTrimBtn.disabled = !(timeChanged || formatChanged);
    }

    startRange.addEventListener("input", () => syncTrimUI(startRange.value, endNum.value));
    startNum.addEventListener("change", () => syncTrimUI(startNum.value, endNum.value));
    endRange.addEventListener("input", () => syncTrimUI(startNum.value, endRange.value));
    endNum.addEventListener("change", () => syncTrimUI(startNum.value, endNum.value));
    formatSelect.addEventListener("change", () => syncTrimUI(startNum.value, endNum.value));

    applyTrimBtn.addEventListener("click", async () => {
      applyTrimBtn.disabled = true;
      const origText = applyTrimBtn.textContent;
      applyTrimBtn.textContent = "Rendering MP4...";
      try {
        const res = await fetch(`/api/jobs/${job.job_id}/clips/${clip.id}/trim`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            start_sec: Number(startNum.value),
            end_sec: Number(endNum.value),
            aspect_ratio: formatSelect.value,
          }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || "Failed to trim clip.");
        }
        const refreshedJobRes = await fetch(`/api/jobs/${job.job_id}`);
        if (refreshedJobRes.ok) {
          const refreshedJob = await refreshedJobRes.json();
          renderCompletedJob(refreshedJob);
        }
      } catch (err) {
        alert(err.message);
        applyTrimBtn.textContent = origText;
        applyTrimBtn.disabled = false;
      }
    });

    trimBox.append(startRow, endRow, formatRow, applyTrimBtn);
    body.appendChild(trimBox);

    // Download Footer
    const footer = document.createElement("div");
    footer.className = "clip-footer";

    const dlBtn = document.createElement("a");
    dlBtn.className = "btn btn-primary download-btn";
    dlBtn.href = `/api/jobs/${job.job_id}/clips/${clip.id}/download?v=${clip.version}`;
    dlBtn.setAttribute("download", clip.filename);
    dlBtn.textContent = `⬇ Download MP4 (${fmtBytes(clip.file_size_bytes)})`;

    footer.appendChild(dlBtn);
    body.appendChild(footer);

    card.appendChild(body);
    els.clipsGrid.appendChild(card);
  });
}

function trackJob(jobId) {
  stopLiveTracking();

  const startPollingFallback = () => {
    if (pollTimer) return;
    pollTimer = setInterval(async () => {
      try {
        const res = await fetch(`/api/jobs/${jobId}`);
        if (!res.ok) return;
        const data = await res.json();
        renderJobState(data);
      } catch (_) {
        // Ignore transient poll error
      }
    }, 1000);
  };

  if (typeof EventSource !== "undefined") {
    activeEventSource = new EventSource(`/api/jobs/${jobId}/events`);
    activeEventSource.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        renderJobState(data);
      } catch (_) {
        // Ignore malformed SSE event
      }
    };
    activeEventSource.onerror = () => {
      if (activeEventSource) {
        activeEventSource.close();
        activeEventSource = null;
      }
      startPollingFallback();
    };
  } else {
    startPollingFallback();
  }
}

async function loadHistory() {
  try {
    const res = await fetch("/api/jobs");
    if (!res.ok) return;
    const jobs = await res.json();
    els.historyList.innerHTML = "";
    if (!jobs.length) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "No processed videos yet.";
      els.historyList.appendChild(p);
      return;
    }

    jobs.slice(0, 12).forEach((job) => {
      const row = document.createElement("div");
      row.className = "history-item";

      const info = document.createElement("div");
      const title = document.createElement("div");
      title.className = "history-item-title";
      title.textContent = job.metadata?.title || job.url;

      const meta = document.createElement("div");
      meta.className = "history-item-meta";
      const clipSummary = job.status === "completed" ? `${job.clips.length} MP4 clips` : job.status;
      meta.textContent = `${clipSummary} · ${job.engine_used || job.analysis_mode}`;
      info.append(title, meta);

      const actions = document.createElement("div");
      actions.className = "history-item-actions";

      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn btn-ghost btn-xs";
      openBtn.textContent = job.status === "completed" ? "Open Clips" : "View Status";
      openBtn.addEventListener("click", async () => {
        showFormError("");
        const r = await fetch(`/api/jobs/${job.job_id}`);
        if (!r.ok) return;
        const fresh = await r.json();
        if (fresh.status === "completed") {
          renderCompletedJob(fresh);
          els.resultsSection.scrollIntoView({ behavior: "smooth" });
        } else if (fresh.status === "failed") {
          showFormError(fresh.error || "Job failed.");
        } else {
          renderJobState(fresh);
          trackJob(fresh.job_id);
        }
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-ghost btn-xs";
      delBtn.textContent = "Delete";
      delBtn.addEventListener("click", async () => {
        const resDel = await fetch(`/api/jobs/${job.job_id}`, { method: "DELETE" });
        if (resDel.ok) {
          if (currentJobData && currentJobData.job_id === job.job_id) {
            els.resultsSection.classList.add("hidden");
            currentJobData = null;
          }
          loadHistory();
        }
      });

      actions.append(openBtn, delBtn);
      row.append(info, actions);
      els.historyList.appendChild(row);
    });
  } catch (_) {
    // History refresh failed silently
  }
}

// Event Listeners
els.pasteUrlBtn.addEventListener("click", async () => {
  try {
    if (navigator.clipboard && navigator.clipboard.readText) {
      const text = await navigator.clipboard.readText();
      if (text && text.trim()) {
        els.videoUrlInput.value = text.trim();
        els.videoUrlInput.focus();
        showFormError("");
        return;
      }
    }
  } catch (_) {
    // Clipboard read blocked by browser permissions
  }
  els.videoUrlInput.focus();
  els.videoUrlInput.select();
});

els.submitForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  showFormError("");

  const url = els.videoUrlInput.value.trim();
  const clipCount = Number(els.clipCountSelect.value);
  const [minSec, maxSec] = els.durationPresetSelect.value.split(",").map(Number);
  const analysisMode = els.analysisModeSelect.value;
  const aspectRatio = els.aspectRatioSelect.value;
  const geminiKey = getSavedGeminiKey();

  els.submitBtn.disabled = true;
  try {
    const res = await fetch("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        clip_count: clipCount,
        min_clip_sec: minSec,
        max_clip_sec: maxSec,
        analysis_mode: analysisMode,
        aspect_ratio: aspectRatio,
        gemini_api_key: geminiKey || null,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || "Could not start video clipping job.");
    }
    renderJobState(data);
    trackJob(data.job_id);
  } catch (err) {
    els.submitBtn.disabled = false;
    showFormError(err.message);
  }
});

els.toggleSourceDrawerBtn.addEventListener("click", () => {
  els.sourceDrawer.classList.toggle("hidden");
});

els.markCustomStartBtn.addEventListener("click", () => {
  els.customStartInput.value = (els.sourceVideoPlayer.currentTime || 0).toFixed(1);
});

els.markCustomEndBtn.addEventListener("click", () => {
  els.customEndInput.value = (els.sourceVideoPlayer.currentTime || 5).toFixed(1);
});

els.createCustomClipBtn.addEventListener("click", async () => {
  if (!currentJobData) return;
  els.customClipMsg.textContent = "Rendering custom MP4...";
  els.createCustomClipBtn.disabled = true;
  try {
    const res = await fetch(`/api/jobs/${currentJobData.job_id}/clips/custom`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: els.customTitleInput.value.trim() || "Custom Highlight",
        start_sec: Number(els.customStartInput.value),
        end_sec: Number(els.customEndInput.value),
        aspect_ratio: els.customAspectSelect.value,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to cut custom clip.");

    const jobRes = await fetch(`/api/jobs/${currentJobData.job_id}`);
    if (jobRes.ok) {
      renderCompletedJob(await jobRes.json());
    }
    els.customClipMsg.textContent = "Custom MP4 clip added below!";
  } catch (err) {
    els.customClipMsg.textContent = err.message;
  } finally {
    els.createCustomClipBtn.disabled = false;
  }
});

els.openSettingsBtn.addEventListener("click", () => {
  els.geminiKeyInput.value = getSavedGeminiKey();
  els.settingsModal.classList.remove("hidden");
});

els.closeSettingsBtn.addEventListener("click", () => {
  els.settingsModal.classList.add("hidden");
});

els.saveKeyBtn.addEventListener("click", () => {
  const val = els.geminiKeyInput.value.trim();
  if (val) {
    localStorage.setItem(STORAGE_KEY, val);
  } else {
    localStorage.removeItem(STORAGE_KEY);
  }
  els.settingsModal.classList.add("hidden");
  loadCapabilities();
});

els.clearKeyBtn.addEventListener("click", () => {
  localStorage.removeItem(STORAGE_KEY);
  els.geminiKeyInput.value = "";
  loadCapabilities();
});

els.refreshHistoryBtn.addEventListener("click", loadHistory);

// Init
loadCapabilities();
loadHistory();
