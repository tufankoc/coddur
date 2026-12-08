let activeTaskId = null;
let activeProjectId = "";
let activeSocket = null;
let currentPipeline = [];
let projectsCache = [];
let availableModels = [];
let providerCatalog = { lmstudio: [], nvidia: [], openai_compatible: [] };
let providerStatusCache = {};
let presetsCache = [];
let activePresetId = "";
let editingProjectId = "";
let lastLocalModelHash = "";
let warRoomMessagesCache = [];
let selectedAgentRole = "all";

async function fetchJSON(url, opts = {}, timeoutMs = 8000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      signal: ctrl.signal,
      ...opts,
    });
    if (!res.ok) throw new Error(await res.text());
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

function on(id, evt, fn) {
  const el = document.getElementById(id);
  if (el) el.addEventListener(evt, fn);
}

function showToast(message, kind = "info") {
  const bar = document.getElementById("toast-bar");
  if (!bar) return;
  bar.textContent = message;
  bar.className =
    kind === "err"
      ? "rounded-xl px-4 py-2.5 text-xs font-medium bg-red-500/15 border border-red-500/40 text-red-200"
      : kind === "ok"
      ? "rounded-xl px-4 py-2.5 text-xs font-medium bg-emerald-500/15 border border-emerald-500/40 text-emerald-200"
      : "rounded-xl px-4 py-2.5 text-xs font-medium bg-sky-500/15 border border-sky-500/40 text-sky-200";
  setTimeout(() => bar.classList.add("hidden"), 6000);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// --- Sağlayıcılar (LM Studio yerel + NVIDIA NIM ücretsiz bulut) ---
const PROVIDER_LABELS = {
  lmstudio: "LM Studio (Yerel)",
  nvidia: "NVIDIA NIM (Bulut)",
  openai_compatible: "Harici OpenAI API",
};

function modelOptionsFor(provider, selected) {
  const list = providerCatalog[provider] || [];
  const ids = new Set(list.map((m) => m.id));
  if (selected) ids.add(selected);
  return Array.from(ids)
    .map((id) => {
      const meta = list.find((m) => m.id === id);
      const note = meta && meta.note ? ` — ${meta.note}` : "";
      return `<option value="${escapeHtml(id)}" ${id === selected ? "selected" : ""}>${escapeHtml(id)}${escapeHtml(note)}</option>`;
    })
    .join("");
}

function updateCloudBadge() {
  const badge = document.getElementById("nav-cloud-badge");
  if (!badge) return;
  const nv = providerStatusCache["nvidia"] || {};
  const models = nv.models || [];
  if (!nv.key_set) {
    badge.textContent = "KEY YOK";
    badge.className = "text-[10px] font-mono px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300";
  } else if (nv.online) {
    badge.textContent = `${models.length} model`;
    badge.className = "text-[10px] font-mono px-1.5 py-0.5 rounded bg-lime-500/15 text-lime-300";
  } else {
    badge.textContent = "HATA";
    badge.className = "text-[10px] font-mono px-1.5 py-0.5 rounded bg-red-500/15 text-red-300";
  }
}

function providerCardHtml(p) {
  const isLocal = p.kind === "local";
  const statusText = p.online ? "ÇEVRİMİÇİ" : p.key_set ? "BAĞLANTI YOK" : "ANAHTAR YOK";
  const statusCls = p.online
    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
    : p.key_set
    ? "bg-amber-500/15 text-amber-300 border-amber-500/30"
    : "bg-zinc-800 text-zinc-400 border-white/10";
  const models = p.models || [];
  const rows = models
    .map(
      (m) => `
      <tr class="border-t border-white/5">
        <td class="px-3 py-2 font-mono text-[11px] text-zinc-200">${escapeHtml(m.id)}</td>
        <td class="px-2 py-2 text-[11px] text-zinc-400">${escapeHtml(m.kind || "chat")}</td>
        <td class="px-2 py-2 text-[11px] font-mono text-zinc-400">${m.context ? Math.round(m.context / 1024) + "k" : "—"}</td>
        <td class="px-3 py-2 text-[11px] text-zinc-500">${escapeHtml(m.note || "")}</td>
      </tr>`
    )
    .join("");

  const keyForm = isLocal
    ? `<p class="text-[11px] text-zinc-500">Anahtar config/profiles.yaml içinde tanımlı. Model yükleme/boşaltma için LM Studio sekmesini kullanın.</p>`
    : `
      <div class="space-y-2">
        <label class="block text-[11px] text-zinc-400">API Anahtarı ${p.key_set ? `<span class="font-mono text-zinc-500">(${escapeHtml(p.key_hint)} • ${escapeHtml(p.key_source)})</span>` : ""}</label>
        <div class="flex gap-2">
          <input id="provider-key-${escapeHtml(p.name)}" type="password" autocomplete="off" placeholder="nvapi-..." class="flex-1 rounded-lg bg-zinc-950 border border-white/10 px-3 py-1.5 text-[11px] font-mono text-white focus:outline-none focus:border-lime-500" />
          <button data-save-key="${escapeHtml(p.name)}" class="px-3 py-1.5 rounded-lg text-[11px] font-semibold bg-lime-500 hover:bg-lime-400 text-zinc-950 transition">Kaydet & Test Et</button>
          ${p.key_set ? `<button data-clear-key="${escapeHtml(p.name)}" class="px-2.5 py-1.5 rounded-lg text-[11px] bg-red-500/15 hover:bg-red-500/25 border border-red-500/30 text-red-300 transition">Sil</button>` : ""}
        </div>
        ${p.error ? `<p class="text-[11px] text-amber-300">${escapeHtml(p.error)}</p>` : ""}
      </div>`;

  return `
    <div class="rounded-2xl bg-zinc-900/80 border border-white/10 p-4 space-y-3">
      <div class="flex items-start justify-between gap-2">
        <div>
          <div class="flex items-center gap-2">
            <h3 class="text-sm font-semibold text-white">${escapeHtml(p.label || p.name)}</h3>
            ${p.free ? '<span class="text-[10px] px-1.5 py-0.5 rounded bg-lime-500/15 text-lime-300 border border-lime-500/30">ÜCRETSİZ</span>' : ""}
          </div>
          <p class="text-[11px] font-mono text-zinc-500 mt-0.5 truncate">${escapeHtml(p.base_url || "—")}</p>
        </div>
        <span class="shrink-0 text-[10px] font-mono px-2 py-0.5 rounded-full border ${statusCls}">${statusText}</span>
      </div>
      ${keyForm}
      <div class="flex items-center justify-between text-[11px] text-zinc-400">
        <span>${models.length} sohbet modeli</span>
        <span class="font-mono">${p.max_rpm ? `limit ~${p.max_rpm} istek/dk` : "yerel • limitsiz"}</span>
      </div>
      <div class="max-h-72 overflow-y-auto rounded-xl border border-white/5">
        <table class="w-full text-left">
          <thead class="bg-zinc-950/60 text-zinc-500 uppercase text-[10px] sticky top-0">
            <tr><th class="px-3 py-2">Model</th><th class="px-2 py-2">Tür</th><th class="px-2 py-2">Bağlam</th><th class="px-3 py-2">Not</th></tr>
          </thead>
          <tbody>${rows || '<tr><td colspan="4" class="px-3 py-5 text-center text-[11px] text-zinc-500">Model listesi yok.</td></tr>'}</tbody>
        </table>
      </div>
    </div>`;
}

function renderProviders(providers) {
  const host = document.getElementById("providers-grid");
  if (!host) return;
  host.innerHTML = providers.map(providerCardHtml).join("");
  host.querySelectorAll("[data-save-key]").forEach((btn) =>
    btn.addEventListener("click", () => saveProviderKey(btn.dataset.saveKey, btn))
  );
  host.querySelectorAll("[data-clear-key]").forEach((btn) =>
    btn.addEventListener("click", () => clearProviderKey(btn.dataset.clearKey))
  );
}

async function loadProviders(rerender = true) {
  try {
    const { providers } = await fetchJSON("/api/providers", {}, 30000);
    providerStatusCache = {};
    providerCatalog = { lmstudio: [], nvidia: [], openai_compatible: [] };
    providers.forEach((p) => {
      providerStatusCache[p.name] = p;
      providerCatalog[p.name] = (p.models || []).map((m) => ({ ...m, id: m.id }));
    });
    // LM Studio canlı envanterinden gelen modelleri de kataloğa ekle
    const local = new Set(providerCatalog.lmstudio.map((m) => m.id));
    availableModels.forEach((id) => {
      if (!local.has(id)) providerCatalog.lmstudio.push({ id, label: id, kind: "chat", context: 32768, note: "" });
    });
    renderProviders(providers);
    updateCloudBadge();
    if (rerender && currentPipeline.length) {
      renderPipelineEditor(currentPipeline);
      syncQuickModelSelectors();
    }
  } catch (e) {
    console.error("providers err:", e);
  }
}

async function saveProviderKey(name, btn) {
  const input = document.getElementById(`provider-key-${name}`);
  const key = (input && input.value.trim()) || "";
  if (!key) return showToast("Önce API anahtarını girin.", "err");
  btn.disabled = true;
  btn.textContent = "Test ediliyor...";
  try {
    const res = await fetchJSON(`/api/providers/${name}/key`, { method: "PUT", body: JSON.stringify({ api_key: key }) }, 40000);
    if (res.ok) showToast(`${name.toUpperCase()} bağlandı — ${res.status.models.length} model hazır.`, "ok");
    else showToast(`Anahtar kaydedildi ancak bağlantı kurulamadı: ${res.status.error || "bilinmeyen hata"}`, "err");
    if (input) input.value = "";
    await loadProviders();
  } catch (e) {
    showToast("Anahtar kaydedilemedi: " + e.message, "err");
    btn.disabled = false;
    btn.textContent = "Kaydet & Test Et";
  }
}

async function clearProviderKey(name) {
  if (!confirm(`${name} API anahtarı silinsin mi?`)) return;
  await fetchJSON(`/api/providers/${name}/key`, { method: "DELETE" });
  showToast(`${name} anahtarı silindi.`, "info");
  await loadProviders();
}

// --- Motor Profilleri (Yerel / NVIDIA / Hibrit) ---
async function loadPresets() {
  try {
    const { presets } = await fetchJSON("/api/pipeline/presets");
    presetsCache = presets;
    const sel = document.getElementById("preset-select");
    if (!sel) return;
    sel.innerHTML = presets.map((p) => `<option value="${p.id}">${escapeHtml(p.label)}</option>`).join("");
    if (!activePresetId && presets.length) activePresetId = presets[0].id;
    sel.value = activePresetId;
    sel.onchange = () => applyPreset(sel.value);
    updatePresetDesc();
  } catch (e) {
    console.error("presets err:", e);
  }
}

function updatePresetDesc() {
  const el = document.getElementById("preset-desc");
  const preset = presetsCache.find((p) => p.id === activePresetId);
  if (!el || !preset) return;
  const host = preset.target_host === "local" ? "bu makine" : "5060 PC";
  el.textContent = `${preset.description} (çalıştırma: ${host})`;
}

function applyPreset(id) {
  const preset = presetsCache.find((p) => p.id === id);
  if (!preset) return;
  activePresetId = id;
  const byRole = {};
  preset.stages.forEach((s) => (byRole[s.role] = s));
  currentPipeline = currentPipeline.map((st) => {
    const ps = byRole[st.role];
    if (!ps) return st;
    return {
      ...st,
      provider: ps.provider,
      model: ps.model,
      editor_model: ps.editor_model || null,
      max_tokens: ps.max_tokens ?? null,
      disable_thinking: Boolean(ps.disable_thinking),
      coder_engine: ps.coder_engine || "auto",
      fallback_provider: ps.fallback_provider || null,
      fallback_model: ps.fallback_model || null,
    };
  });
  renderPipelineEditor(currentPipeline);
  syncQuickModelSelectors();
  const hostSel = document.getElementById("target-host");
  if (hostSel) hostSel.value = preset.target_host || "local";
  updatePresetDesc();

  const needsNvidia = currentPipeline.some((s) => s.enabled && s.provider === "nvidia");
  const nv = providerStatusCache["nvidia"];
  if (needsNvidia && nv && !nv.key_set) {
    showToast("Bu profil NVIDIA anahtarı istiyor — 'Bulut Motorlar' sekmesinden anahtarı girin.", "err");
  } else {
    showToast(`Motor profili uygulandı: ${preset.label}`, "ok");
  }
}

// --- Ana Görünüm Geçişleri ---
document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const view = btn.dataset.view;
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.remove("bg-white/10", "text-white");
      b.classList.add("text-zinc-400");
    });
    btn.classList.add("bg-white/10", "text-white");
    btn.classList.remove("text-zinc-400");
    document.querySelectorAll(".view-pane").forEach((p) => p.classList.add("hidden"));
    document.getElementById(`view-${view}`).classList.remove("hidden");
    if (view === "lmstudio") loadLMInventory();
    if (view === "providers") loadProviders();
    if (view === "images") loadImageStatus();
  });
});

// --- Alt Sekmeler (War Room / Canlı Log) ---
document.querySelectorAll(".subtab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const sub = btn.dataset.subtab;
    document.querySelectorAll(".subtab-btn").forEach((b) => {
      b.classList.remove("bg-white/10", "text-white");
      b.classList.add("text-zinc-400");
    });
    btn.classList.add("bg-white/10", "text-white");
    btn.classList.remove("text-zinc-400");
    document.getElementById("subpane-warroom").classList.toggle("hidden", sub !== "warroom");
    document.getElementById("subpane-logs").classList.toggle("hidden", sub !== "logs");
    document.getElementById("subpane-files").classList.toggle("hidden", sub !== "files");
    if (sub === "files") loadFileTree();
  });
});

// --- Modal & Sidebar Yönetimi ---
function openProjModal(project = null) {
  editingProjectId = project ? project.id : "";
  document.getElementById("m-proj-repo").value = project?.repo_url || "";
  document.getElementById("m-proj-name").value = project?.name || "";
  document.getElementById("m-proj-desc").value = project?.description || "";
  document.getElementById("m-proj-brief").value = project?.brief || "";
  document.getElementById("m-proj-max-cycles").value = project?.max_fix_cycles ?? 4;
  document.getElementById("m-proj-auto-repeat").value = project?.auto_repeat ?? 0;
  document.getElementById("m-proj-test-notes").value = project?.test_notes || "";
  renderBriefChips();
  document.getElementById("m-proj-name").dataset.edited = project ? "1" : "";
  document.getElementById("m-proj-autostart").checked = !project;
  const title = document.querySelector("#proj-modal h3");
  if (title) title.textContent = project ? "Projeyi Düzenle" : "Yeni Proje Oluştur";
  const submitBtn = document.querySelector("#proj-form button[type=submit]");
  if (submitBtn) submitBtn.textContent = project ? "Değişiklikleri Kaydet" : "Projeyi Ekle";
  document.getElementById("proj-modal").classList.remove("hidden");
  document.getElementById("m-proj-repo").focus();
}
function closeProjModal() {
  document.getElementById("proj-modal").classList.add("hidden");
}

// --- Proje Gereklilikleri: satır satır ekleme / silme ---
function parseBriefLines(text) {
  return String(text || "")
    .split(/\r?\n/)
    .map((line) => line.replace(/^\s*[-*•]\s*/, "").trim())
    .filter(Boolean);
}

function renderBriefChips() {
  const host = document.getElementById("brief-chips");
  const ta = document.getElementById("m-proj-brief");
  if (!host || !ta) return;
  const items = parseBriefLines(ta.value);
  host.innerHTML =
    items
      .map(
        (item, i) => `
      <span class="inline-flex items-center gap-1.5 text-[11px] px-2 py-1 rounded-lg bg-indigo-500/10 border border-indigo-500/30 text-indigo-200 max-w-full">
        <span class="truncate">${escapeHtml(item)}</span>
        <button type="button" data-remove-brief="${i}" title="Kaldır" class="shrink-0 text-indigo-300/70 hover:text-white">✕</button>
      </span>`
      )
      .join("") || '<span class="text-[11px] text-zinc-500">Henüz gereklilik yok.</span>';
  host.querySelectorAll("[data-remove-brief]").forEach((btn) =>
    btn.addEventListener("click", () => {
      const lines = parseBriefLines(ta.value);
      lines.splice(Number(btn.dataset.removeBrief), 1);
      ta.value = lines.map((l) => `- ${l}`).join("\n");
      renderBriefChips();
    })
  );
}

function addBriefItem() {
  const input = document.getElementById("m-proj-brief-input");
  const ta = document.getElementById("m-proj-brief");
  const value = (input?.value || "").trim();
  if (!value || !ta) return;
  const lines = parseBriefLines(ta.value);
  if (!lines.includes(value)) lines.push(value);
  ta.value = lines.map((l) => `- ${l}`).join("\n");
  input.value = "";
  renderBriefChips();
  input.focus();
}

on("btn-add-brief-item", "click", addBriefItem);
on("m-proj-brief-input", "keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    addBriefItem();
  }
});
on("m-proj-brief", "input", renderBriefChips);
on("btn-toggle-sidebar", "click", () => {
  const sb = document.getElementById("sidebar");
  sb.classList.toggle("hidden");
  sb.classList.toggle("flex");
});
on("m-proj-repo", "input", (ev) => {
  const nameInput = document.getElementById("m-proj-name");
  if (nameInput.dataset.edited === "1") return;
  const raw = ev.target.value.trim().replace(/\/+$/, "");
  const last = raw.split("/").pop() || "";
  nameInput.value = last.replace(/\.git$/i, "");
});
on("m-proj-name", "input", (ev) => {
  ev.target.dataset.edited = ev.target.value.trim() ? "1" : "";
});
on("btn-open-proj-modal", "click", () => openProjModal());
on("btn-open-proj-modal-top", "click", () => openProjModal());
on("btn-edit-project", "click", () => {
  const proj = projectsCache.find((p) => p.id === activeProjectId);
  if (!proj) return showToast("Önce bir proje seçin.", "err");
  openProjModal(proj);
});
on("btn-close-proj-modal", "click", closeProjModal);
on("btn-cancel-proj-modal", "click", closeProjModal);
on("proj-modal-backdrop", "click", closeProjModal);

on("proj-form", "submit", async (ev) => {
  ev.preventDefault();
  const payload = {
    repo_url: document.getElementById("m-proj-repo").value.trim(),
    name: document.getElementById("m-proj-name").value.trim(),
    description: document.getElementById("m-proj-desc").value.trim(),
    brief: document.getElementById("m-proj-brief").value.trim(),
    test_cmd: "auto",
    target_host: document.getElementById("target-host")?.value || "windows_5060",
    max_fix_cycles: parseInt(document.getElementById("m-proj-max-cycles").value, 10) || 4,
    auto_repeat: parseInt(document.getElementById("m-proj-auto-repeat").value, 10) || 0,
    test_notes: document.getElementById("m-proj-test-notes").value.trim(),
    pipeline: readPipelineFromEditor(),
  };
  const autostart = document.getElementById("m-proj-autostart").checked;
  const created = editingProjectId
    ? await fetchJSON(`/api/projects/${editingProjectId}`, { method: "PUT", body: JSON.stringify(payload) })
    : await fetchJSON("/api/projects", { method: "POST", body: JSON.stringify(payload) });
  editingProjectId = "";
  document.getElementById("proj-form").reset();
  document.getElementById("m-proj-name").dataset.edited = "";
  closeProjModal();
  await loadProjects();
  selectProject(created.id);
  if (autostart && payload.brief) {
    await runActiveProject();
  }
});

async function runActiveProject() {
  const proj = projectsCache.find((p) => p.id === activeProjectId);
  if (!proj) return showToast("Önce bir proje seçin.", "err");
  const brief = (proj.brief || "").trim();
  if (!brief) {
    showToast("Proje gereklilikleri boş. Proje kartından 'Gereklilikler' alanını doldurun.", "err");
    return;
  }
  const hostSel = document.getElementById("target-host");
  try {
    const res = await fetchJSON(
      `/api/projects/${proj.id}/run`,
      {
        method: "POST",
        body: JSON.stringify({
          goal: brief,
          target_host: hostSel ? hostSel.value : proj.target_host,
          start_immediately: true,
          pipeline: readPipelineFromEditor(),
        }),
      },
      20000
    );
    const task = res.task && res.task.id ? res.task : res.task?.task;
    if (task && task.id) {
      showToast(`Proje zinciri başlatıldı (${task.id}). Ajanlar gereklilikler bitene kadar çalışacak.`, "ok");
      await loadTasks();
      watchTask(task.id);
      document.querySelector('[data-view="warroom"]')?.click();
    } else {
      showToast("Proje görevi oluşturuldu ancak kimlik dönmedi.", "err");
    }
  } catch (e) {
    showToast(`Proje başlatılamadı: ${e.message}`, "err");
  }
}

on("btn-run-project", "click", runActiveProject);
on("btn-run-project-banner", "click", runActiveProject);

// --- Sağlık, Windows 5060 & LM Studio Canlı Envanter ---
async function loadHealth() {
  try {
    const h = await fetchJSON("/api/health");
    if (h.version) {
      document.getElementById("version-meta").textContent = `${h.version.commit} • ${h.version.branch}`;
    }
  } catch {
    document.getElementById("version-meta").textContent = "bağlantı yok";
  }
}

async function loadWindowsStatus() {
  const pill = document.getElementById("win-pill");
  try {
    const w = await fetchJSON("/api/remote/windows/status");
    if (!w.reachable) {
      pill.textContent = "5060: Kapalı / Erişilemiyor";
      pill.className = "hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-red-500/10 border border-red-500/30 text-red-300";
      return;
    }
    const ok = w.lmstudio_online && w.coddur_online;
    pill.textContent = `5060 Açık • LMS ${w.lmstudio_online ? "OK" : "Kapalı"} • Coddur ${w.coddur_online ? "OK" : "Kapalı"}`;
    pill.className = ok
      ? "hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-500/10 border border-emerald-500/30 text-emerald-300"
      : "hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium bg-amber-500/10 border border-amber-500/30 text-amber-300";
  } catch {
    pill.textContent = "5060: Hata";
  }
}

async function loadLMInventory() {
  try {
    const inv = await fetchJSON("/api/lmstudio/inventory");
    availableModels = (inv.models || []).map((m) => m.id);
    const localCatalog = new Set((providerCatalog.lmstudio || []).map((m) => m.id));
    availableModels.forEach((id) => {
      if (!localCatalog.has(id)) providerCatalog.lmstudio.push({ id, label: id, kind: "chat", context: 32768, note: "" });
    });

    const badge = document.getElementById("nav-lms-badge");
    badge.textContent = inv.online ? `${inv.loaded_count}/${inv.models.length}` : "OFF";
    badge.className = inv.online
      ? "text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300"
      : "text-[10px] font-mono px-1.5 py-0.5 rounded bg-red-500/15 text-red-300";

    const gpu = inv.gpu || {};
    const dot = document.getElementById("gpu-dot");
    if (gpu.available) {
      dot.className = "h-2 w-2 rounded-full bg-emerald-400";
      document.getElementById("sidebar-vram-text").textContent = `${gpu.vram_used_mib} / ${gpu.vram_total_mib} MiB`;
      document.getElementById("sidebar-vram-bar").style.width = `${gpu.vram_pct}%`;
      document.getElementById("kpi-gpu-name").textContent = gpu.name;
      document.getElementById("kpi-vram").textContent = `${gpu.vram_used_mib} / ${gpu.vram_total_mib} MiB (${gpu.vram_pct}%)`;
      document.getElementById("kpi-vram-bar").style.width = `${gpu.vram_pct}%`;
      document.getElementById("kpi-util").textContent = `%${gpu.gpu_util_pct}`;
      document.getElementById("kpi-temp").textContent = `${gpu.temp_c}°C`;
    } else {
      dot.className = "h-2 w-2 rounded-full bg-zinc-600";
      document.getElementById("sidebar-vram-text").textContent = inv.online ? "GPU bilgisi yok" : "Kapalı";
      document.getElementById("kpi-gpu-name").textContent = "GPU algılanamadı";
    }

    document.getElementById("lms-source-meta").textContent = `Kaynak: ${inv.source === "windows_5060" ? "Windows 5060 PC (Canlı Proxy)" : "Yerel Makine"} • ${inv.base_url}`;
    document.getElementById("kpi-lms-status").textContent = inv.online ? "LM Studio API Çevrimiçi" : `Kapalı (${inv.error || "erişilemedi"})`;
    document.getElementById("kpi-models-count").textContent = `${inv.loaded_count} yüklü / ${inv.models.length} disk`;
    document.getElementById("kpi-lms-url").textContent = inv.base_url;
    document.getElementById("toggle-autoswap").checked = Boolean(inv.auto_vram_swap);

    const tbody = document.getElementById("lms-models-tbody");
    if (!inv.models.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-zinc-500">Model listesi alınamadı (LM Studio kapalı olabilir).</td></tr>';
    } else {
      tbody.innerHTML = inv.models
        .map(
          (m) => `
          <tr class="hover:bg-white/[0.02] transition">
            <td class="px-5 py-3 font-mono text-zinc-200">${escapeHtml(m.id)}</td>
            <td class="px-4 py-3 text-zinc-400">${escapeHtml(m.architecture || "—")} ${m.params ? `• ${escapeHtml(m.params)}` : ""}</td>
            <td class="px-4 py-3 font-mono text-zinc-300">${m.size_gb ? `${m.size_gb} GB` : "—"}</td>
            <td class="px-4 py-3">
              ${
                m.loaded
                  ? '<span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">● VRAM\'DE YÜKLÜ</span>'
                  : '<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] bg-zinc-800 text-zinc-400">Diskte</span>'
              }
            </td>
            <td class="px-5 py-3 text-right">
              ${
                m.loaded
                  ? `<button data-unload="${escapeHtml(m.id)}" class="px-2.5 py-1 rounded-lg text-[11px] bg-amber-500/15 hover:bg-amber-500/25 text-amber-300 border border-amber-500/30 transition">Boşalt</button>`
                  : `<button data-load="${escapeHtml(m.id)}" class="px-2.5 py-1 rounded-lg text-[11px] bg-indigo-600 hover:bg-indigo-500 text-white transition">VRAM'e Yükle</button>`
              }
            </td>
          </tr>`
        )
        .join("");

      tbody.querySelectorAll("[data-load]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = "Yükleniyor...";
          try {
            const res = await fetchJSON("/api/lmstudio/load", {
              method: "POST",
              body: JSON.stringify({ model: btn.dataset.load }),
            });
            alert(res.message);
          } catch (e) {
            alert("Hata: " + e.message);
          }
          await loadLMInventory();
        })
      );
      tbody.querySelectorAll("[data-unload]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = "Boşaltılıyor...";
          try {
            const res = await fetchJSON("/api/lmstudio/unload", {
              method: "POST",
              body: JSON.stringify({ model: btn.dataset.unload }),
            });
            alert(res.message);
          } catch (e) {
            alert("Hata: " + e.message);
          }
          await loadLMInventory();
        })
      );
    }

    // Pipeline editor ve ana ekran hızlı model dropdown'larını yalnızca model listesi
    // gerçekten değiştiğinde tazele (8 sn'lik yoklama kullanıcı düzenlemesini silmesin).
    const modelHash = availableModels.join("|");
    if (currentPipeline.length && modelHash !== lastLocalModelHash) {
      lastLocalModelHash = modelHash;
      renderPipelineEditor(currentPipeline);
      syncQuickModelSelectors();
    }
  } catch (e) {
    console.error("LM inventory err:", e);
  }
}

// --- Ajan Zinciri Düzenleyici (Sağlayıcı + Canlı Model Dropdown + Sistem Promptu) ---
function renderPipelineEditor(stages) {
  currentPipeline = stages;
  const host = document.getElementById("pipeline-editor");
  if (!host) return;
  host.innerHTML = "";
  stages.forEach((st, idx) => {
    const provider = st.provider || "lmstudio";
    const optionsHtml = modelOptionsFor(provider, st.model);
    const providerOptions = Object.keys(PROVIDER_LABELS)
      .map((key) => `<option value="${key}" ${key === provider ? "selected" : ""}>${escapeHtml(PROVIDER_LABELS[key])}</option>`)
      .join("");

    const tierBadge =
      st.budget_tier === "expensive_escalation"
        ? '<span class="text-[10px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/30">Yüksek Maliyet • Kilitlenme</span>'
        : provider === "nvidia"
        ? '<span class="text-[10px] px-2 py-0.5 rounded-full bg-lime-500/10 text-lime-300 border border-lime-500/20">Bulut • Ücretsiz Katman</span>'
        : '<span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/20">Yerel • Ücretsiz</span>';

    const fallbackNote =
      st.fallback_provider && st.fallback_model
        ? `<p class="text-[10px] font-mono text-zinc-500">Yedek: ${escapeHtml(st.fallback_provider)} / ${escapeHtml(st.fallback_model)}</p>`
        : "";

    const card = document.createElement("div");
    card.className = "rounded-2xl bg-zinc-900/80 border border-white/10 p-4 space-y-3";
    card.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <label class="flex items-center gap-2.5 text-sm font-semibold text-white cursor-pointer">
          <input type="checkbox" data-p-en="${idx}" ${st.enabled ? "checked" : ""} class="rounded bg-zinc-800 border-white/20 text-indigo-500" />
          <span>${idx + 1}. ${escapeHtml(st.label)}</span>
          <span class="text-xs font-mono font-normal text-zinc-500">(${escapeHtml(st.role)})</span>
        </label>
        ${tierBadge}
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
        <div>
          <label class="block text-[11px] text-zinc-400 mb-1">Sağlayıcı</label>
          <select data-p-provider="${idx}" class="w-full rounded-xl bg-zinc-950 border border-white/10 px-3 py-2 text-xs text-white focus:outline-none focus:border-indigo-500">
            ${providerOptions}
          </select>
        </div>
        <div class="sm:col-span-2">
          <label class="block text-[11px] text-zinc-400 mb-1">Model</label>
          <select data-p-model="${idx}" class="w-full rounded-xl bg-zinc-950 border border-white/10 px-3 py-2 text-xs font-mono text-white focus:outline-none focus:border-indigo-500">
            <option value="">— Model seçin —</option>
            ${optionsHtml}
          </select>
        </div>
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5 items-end">
        <div>
          <label class="block text-[11px] text-zinc-400 mb-1">Max Çağrı / Tur</label>
          <input type="number" min="1" max="50" data-p-max="${idx}" value="${st.max_calls_per_run || 5}" class="w-full rounded-xl bg-zinc-950 border border-white/10 px-3 py-2 text-xs font-mono text-white" />
        </div>
        <div>
          <label class="block text-[11px] text-zinc-400 mb-1">Düzenleme Motoru</label>
          <select data-p-engine="${idx}" class="w-full rounded-xl bg-zinc-950 border border-white/10 px-3 py-2 text-xs text-white focus:outline-none focus:border-indigo-500">
            <option value="auto" ${(st.coder_engine || "auto") === "auto" ? "selected" : ""}>Otomatik (bulut=API, yerel=Aider)</option>
            <option value="direct" ${st.coder_engine === "direct" ? "selected" : ""}>Doğrudan API (Aider'sız)</option>
            <option value="aider" ${st.coder_engine === "aider" ? "selected" : ""}>Aider (yalnızca Aider)</option>
          </select>
        </div>
        <div>
          <label class="flex items-center gap-2 px-3 py-2 rounded-xl bg-zinc-950 border border-white/10 text-[11px] text-zinc-300 cursor-pointer">
            <input type="checkbox" data-p-nothink="${idx}" ${st.disable_thinking ? "checked" : ""} class="rounded bg-zinc-800 border-white/20 text-lime-500" />
            Hızlı mod (akıl yürütmeyi kapat)
          </label>
        </div>
      </div>
      ${fallbackNote}
      <div>
        <label class="block text-[11px] text-zinc-400 mb-1">Sistem Promptu (boş bırakılırsa varsayılan çalışır)</label>
        <textarea rows="3" data-p-prompt="${idx}" class="w-full rounded-xl bg-zinc-950 border border-white/10 px-3 py-2 text-xs text-zinc-200 focus:outline-none focus:border-indigo-500">${escapeHtml(st.system_prompt || "")}</textarea>
      </div>
    `;
    host.appendChild(card);

    const providerSel = card.querySelector(`[data-p-provider="${idx}"]`);
    const modelSel = card.querySelector(`[data-p-model="${idx}"]`);
    providerSel.addEventListener("change", () => {
      const nextProvider = providerSel.value;
      st.provider = nextProvider;
      const ids = (providerCatalog[nextProvider] || []).map((m) => m.id);
      if (!ids.includes(st.model) && ids.length) st.model = ids[0];
      modelSel.innerHTML = `<option value="">— Model seçin —</option>` + modelOptionsFor(nextProvider, st.model);
      if (st.model) modelSel.value = st.model;
    });
    modelSel.addEventListener("change", () => {
      st.model = modelSel.value;
    });
  });
}

function readPipelineFromEditor() {
  return currentPipeline.map((st, idx) => {
    const enEl = document.querySelector(`[data-p-en="${idx}"]`);
    if (!enEl) return st;
    const provEl = document.querySelector(`[data-p-provider="${idx}"]`);
    const nothinkEl = document.querySelector(`[data-p-nothink="${idx}"]`);
    const engineEl = document.querySelector(`[data-p-engine="${idx}"]`);
    return {
      ...st,
      enabled: enEl.checked,
      provider: provEl ? provEl.value : st.provider,
      model: document.querySelector(`[data-p-model="${idx}"]`).value.trim(),
      max_calls_per_run: parseInt(document.querySelector(`[data-p-max="${idx}"]`).value, 10) || st.max_calls_per_run,
      disable_thinking: nothinkEl ? nothinkEl.checked : Boolean(st.disable_thinking),
      coder_engine: engineEl ? engineEl.value : st.coder_engine || "auto",
      system_prompt: document.querySelector(`[data-p-prompt="${idx}"]`).value,
    };
  });
}

// --- Projeler ---
function selectProject(projectId) {
  const proj = projectsCache.find((p) => p.id === projectId);
  if (!proj) return;
  activeProjectId = proj.id;
  document.getElementById("active-proj-name").textContent = proj.name;
  const repoEl = document.getElementById("active-proj-repo");
  if (proj.repo_url) {
    repoEl.textContent = proj.repo_url.replace(/^https?:\/\/github\.com\//, "");
    repoEl.href = proj.repo_url;
    repoEl.classList.remove("hidden");
  } else {
    repoEl.classList.add("hidden");
  }
  document.getElementById("active-proj-desc").textContent =
    (proj.brief || "").split("\n")[0] || proj.description || proj.workspace;
  document.getElementById("test-cmd").value = proj.test_cmd || "auto";
  const hostSel = document.getElementById("target-host");
  if (hostSel && proj.target_host) hostSel.value = proj.target_host;

  // Açık proje kartı
  const banner = document.getElementById("project-banner");
  if (banner) {
    banner.classList.remove("hidden");
    document.getElementById("project-banner-name").textContent = proj.name;
    const hostLabel = proj.target_host === "local" ? "bu makine" : "5060 PC";
    document.getElementById("project-banner-host").textContent = `${hostLabel} • ${proj.test_cmd || "auto"}`;
    document.getElementById("project-banner-brief").textContent =
      (proj.brief || "").trim() || "Gereklilik girilmemiş. ✎ ile düzenleyin.";
  }

  if (proj.pipeline && proj.pipeline.length) renderPipelineEditor(proj.pipeline);
  renderProjectsList();
  loadWarRoomMessages();

  // Projeyi "aç": savaş odasına geç ve mobil menüyü kapat
  const warRoomBtn = document.querySelector('[data-view="warroom"]');
  if (warRoomBtn) warRoomBtn.click();
  const sidebar = document.getElementById("sidebar");
  if (sidebar && window.innerWidth < 768) {
    sidebar.classList.add("hidden");
    sidebar.classList.remove("flex");
  }
}

function renderProjectsList() {
  const host = document.getElementById("projects-list");
  if (!projectsCache.length) {
    host.innerHTML = '<div class="text-xs text-zinc-500 py-2">Henüz proje yok. "+ Yeni Proje" ile GitHub reposu ekleyin.</div>';
    return;
  }
  host.innerHTML = "";
  projectsCache.forEach((p) => {
    const active = p.id === activeProjectId;
    const btn = document.createElement("button");
    btn.className = active
      ? "w-full text-left px-3 py-2.5 rounded-xl bg-indigo-500/15 border border-indigo-500/40 transition"
      : "w-full text-left px-3 py-2.5 rounded-xl bg-zinc-950/60 hover:bg-white/5 border border-white/5 transition";
    btn.innerHTML = `
      <div class="text-xs font-semibold text-white truncate">${escapeHtml(p.name)}</div>
      <div class="text-[11px] font-mono text-zinc-400 truncate mt-0.5">${escapeHtml((p.repo_url || "").replace(/^https?:\/\/github\.com\//, "") || p.workspace)}</div>
      ${p.description ? `<div class="text-[11px] text-zinc-500 truncate mt-0.5">${escapeHtml(p.description)}</div>` : ""}
    `;
    btn.addEventListener("click", () => selectProject(p.id));
    host.appendChild(btn);
  });
}

async function loadProjects() {
  const { projects } = await fetchJSON("/api/projects");
  projectsCache = projects;
  renderProjectsList();
  if (!activeProjectId && projects.length) selectProject(projects[0].id);
}

function syncQuickModelSelectors() {
  ["lead", "researcher", "coder", "uncensored"].forEach((role) => {
    const sel = document.getElementById(`quick-model-${role}`);
    if (!sel) return;
    const stage = currentPipeline.find((s) => s.role === role);
    const groups = Object.keys(PROVIDER_LABELS)
      .filter((p) => (providerCatalog[p] || []).length)
      .map((p) => {
        const opts = providerCatalog[p]
          .map(
            (m) =>
              `<option value="${p}::${escapeHtml(m.id)}" ${
                stage && stage.provider === p && stage.model === m.id ? "selected" : ""
              }>${escapeHtml(m.id)}</option>`
          )
          .join("");
        return `<optgroup label="${escapeHtml(PROVIDER_LABELS[p])}">${opts}</optgroup>`;
      })
      .join("");
    sel.innerHTML = groups || '<option value="">— model yok —</option>';

    // Mevcut seçim listede yoksa (ör. eski profil modeli) görünür kalsın
    if (stage && stage.model) {
      const value = `${stage.provider || "lmstudio"}::${stage.model}`;
      if (!sel.querySelector(`option[value="${CSS.escape(value)}"]`)) {
        const opt = document.createElement("option");
        opt.value = value;
        opt.textContent = stage.model;
        sel.appendChild(opt);
      }
      sel.value = value;
    }

    sel.onchange = () => {
      const [prov, ...rest] = sel.value.split("::");
      const model = rest.join("::");
      if (!stage || !model) return;
      stage.provider = prov;
      stage.model = model;
      if (role === "coder") stage.editor_model = model;
      renderPipelineEditor(currentPipeline);
      syncQuickModelSelectors();
    };
  });
}

// --- Aktif Görev, Sıradakiler, TODO Tahtası ve War Room ---
async function loadTasks() {
  const activeBox = document.getElementById("active-task-box");
  const queueSec = document.getElementById("queue-section");
  const queueList = document.getElementById("tasks-queue-list");
  const { tasks } = await fetchJSON("/api/tasks");

  const running = tasks.find((t) => t.status === "running");
  const queued = tasks.filter((t) => t.status === "queued");
  const latest = running || queued[0] || tasks[0] || null;
  document.getElementById("tasks-count").textContent = running ? "1 aktif" : `${queued.length} sırada`;

  if (running) {
    activeBox.innerHTML = `
      <div class="p-3 rounded-xl bg-sky-500/10 border border-sky-500/30 space-y-2">
        <div class="flex items-center justify-between gap-2">
          <span class="text-[10px] font-semibold uppercase tracking-wider text-sky-300">● ÇALIŞIYOR (${escapeHtml(running.current_stage || "aktif")})</span>
          <span class="text-[10px] font-mono text-zinc-400">${running.id}</span>
        </div>
        <div class="text-xs font-medium text-white">${escapeHtml(running.goal)}</div>
        <div class="flex gap-2 pt-1">
          <button id="btn-focus-running" class="flex-1 py-1 px-2.5 rounded-lg text-[11px] bg-white/10 hover:bg-white/15 text-white">Canlı İzle</button>
          <button id="btn-kill-running" class="py-1 px-2.5 rounded-lg text-[11px] bg-red-500/20 hover:bg-red-500/30 text-red-200 border border-red-500/30">Sonlandır</button>
        </div>
      </div>`;
    on("btn-focus-running", "click", () => watchTask(running.id));
    on("btn-kill-running", "click", async () => {
      await fetchJSON(`/api/tasks/${running.id}/stop`, { method: "POST" });
      showToast(`Görev sonlandırıldı (${running.id}).`, "info");
      await loadTasks();
    });
  } else if (latest) {
    activeBox.innerHTML = `
      <div class="p-3 rounded-xl bg-zinc-950/70 border border-white/10 space-y-1.5">
        <div class="flex items-center justify-between">
          <span class="text-[10px] font-mono text-zinc-400">Son: ${escapeHtml(latest.status)}</span>
          <span class="text-[10px] font-mono text-zinc-500">${latest.id}</span>
        </div>
        <div class="text-xs text-zinc-200 line-clamp-2">${escapeHtml(latest.goal)}</div>
        <button id="btn-focus-latest" class="mt-1 py-1 px-2.5 rounded-lg text-[11px] bg-zinc-800 hover:bg-zinc-700 text-zinc-200">Konuşmaları Göster</button>
      </div>`;
    on("btn-focus-latest", "click", () => watchTask(latest.id));
  } else {
    activeBox.innerHTML = '<div class="text-xs text-zinc-500">Şu an çalışan görev yok. Yukarıdan hedef gönderin.</div>';
  }

  if (queued.length) {
    queueSec.classList.remove("hidden");
    queueList.innerHTML = queued
      .map(
        (q, i) => `
        <div class="p-2 rounded-lg bg-zinc-950/60 border border-white/5 flex items-center justify-between gap-2">
          <span class="text-[11px] text-zinc-300 truncate">${i + 1}. ${escapeHtml(q.goal)}</span>
          <button data-start-q="${q.id}" class="shrink-0 px-2 py-0.5 rounded bg-indigo-600/80 hover:bg-indigo-500 text-[10px] text-white">Başlat</button>
        </div>`
      )
      .join("");
    queueList.querySelectorAll("[data-start-q]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        await fetchJSON(`/api/tasks/${btn.dataset.startQ}/start`, { method: "POST" });
        watchTask(btn.dataset.startQ);
        loadTasks();
      })
    );
  } else {
    queueSec.classList.add("hidden");
  }

  if (!activeTaskId && latest) {
    watchTask(latest.id);
  }
}

function renderTodos(steps) {
  const host = document.getElementById("pane-todos");
  const badge = document.getElementById("active-stage-badge");
  if (!steps || !steps.length) {
    if (badge) badge.textContent = "0/0";
    host.innerHTML = '<div class="text-xs text-zinc-500">Baş Komutan henüz TODO oluşturmadı.</div>';
    return;
  }
  const doneCount = steps.filter((s) => s.status === "done" || s.done).length;
  if (badge) badge.textContent = `${doneCount}/${steps.length} Yapıldı`;

  host.innerHTML = steps
    .map((s) => {
      const isDone = s.status === "done" || s.done;
      const isRun = s.status === "running";
      const isFail = s.status === "failed";
      const icon = isDone ? "✓" : isRun ? "●" : isFail ? "✕" : "○";
      const iconCls = isDone
        ? "text-emerald-400"
        : isRun
        ? "text-sky-400"
        : isFail
        ? "text-red-400"
        : "text-zinc-500";
      const statusText = isDone ? "Yapıldı" : isRun ? "Çalışıyor" : isFail ? "Kaldı" : "Yapılmadı";
      const stCls = isDone
        ? "bg-emerald-500/15 text-emerald-300"
        : isRun
        ? "bg-sky-500/15 text-sky-300"
        : isFail
        ? "bg-red-500/15 text-red-300"
        : "bg-zinc-800 text-zinc-400";
      const customPromptHtml = s.custom_prompt
        ? `<details class="mt-1.5"><summary class="text-[10px] text-zinc-500 hover:text-zinc-300 cursor-pointer">Ana Coddur Özel Promptu</summary><pre class="mt-1 p-2 rounded bg-zinc-900 text-[10px] font-mono text-zinc-300">${escapeHtml(s.custom_prompt)}</pre></details>`
        : "";
      return `
        <div class="p-2.5 rounded-xl bg-zinc-950/70 border ${isDone ? "border-emerald-500/20" : "border-white/5"}">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0 flex items-start gap-2">
              <span class="font-bold text-xs ${iconCls} mt-0.5">${icon}</span>
              <div class="min-w-0">
                <span class="inline-block text-[10px] font-mono px-1.5 py-0.5 rounded bg-indigo-500/15 text-indigo-300 mr-1">${escapeHtml(s.assigned_to || "coder")}</span>
                ${s.cycle ? `<span class="text-[10px] font-mono text-zinc-500 mr-1">T${s.cycle}</span>` : ""}
                <span class="text-xs ${isDone ? "text-zinc-400 line-through" : "text-zinc-100"}">${s.index}. ${escapeHtml(s.title)}</span>
              </div>
            </div>
            <span class="shrink-0 text-[10px] font-mono px-2 py-0.5 rounded-full ${stCls}">${statusText}</span>
          </div>
          ${customPromptHtml}
        </div>`;
    })
    .join("");
}

function renderWarRoomFilters(messages) {
  const host = document.getElementById("warroom-filters");
  if (!host) return;
  const counts = {};
  const labels = {};
  messages.forEach((m) => {
    counts[m.role] = (counts[m.role] || 0) + 1;
    labels[m.role] = m.label || m.role;
  });
  const roles = Object.keys(counts);
  const pills = [
    { role: "all", text: `Tümü (${messages.length})` },
    ...roles.map((r) => ({ role: r, text: `${labels[r]} (${counts[r]})` })),
  ];
  host.innerHTML = pills
    .map((p) => {
      const active = selectedAgentRole === p.role;
      return `<button data-filter-role="${escapeHtml(p.role)}" class="px-2.5 py-1 rounded-full text-[11px] font-medium transition ${
        active
          ? "bg-indigo-500/25 text-indigo-200 border border-indigo-400/50"
          : "bg-zinc-950/80 text-zinc-400 hover:text-white border border-white/10"
      }">${escapeHtml(p.text)}</button>`;
    })
    .join("");
  host.querySelectorAll("[data-filter-role]").forEach((btn) =>
    btn.addEventListener("click", () => {
      selectedAgentRole = btn.dataset.filterRole;
      renderMessages(warRoomMessagesCache);
    })
  );
}

function renderMessages(messages) {
  warRoomMessagesCache = messages || [];
  renderWarRoomFilters(warRoomMessagesCache);
  const host = document.getElementById("subpane-warroom");
  const filtered =
    selectedAgentRole === "all"
      ? warRoomMessagesCache
      : warRoomMessagesCache.filter((m) => m.role === selectedAgentRole);
  if (!filtered.length) {
    host.innerHTML = '<div class="rounded-xl bg-zinc-950/60 border border-white/5 p-5 text-center text-xs text-zinc-500">Bu filtrede henüz yapay zeka konuşması yok.</div>';
    return;
  }
  host.innerHTML = filtered
    .map((m) => {
      const borderCls = m.status === "refused" ? "border-amber-500/50" : "border-white/10";
      const tagCls =
        m.status === "refused"
          ? "bg-amber-500/20 text-amber-300"
          : m.role === "uncensored"
          ? "bg-violet-500/20 text-violet-300"
          : "bg-sky-500/15 text-sky-300";
      const noteHtml = m.note ? `<div class="text-xs text-amber-300 bg-amber-500/10 border border-amber-500/20 rounded-lg px-3 py-1.5 mt-2">⚡ ${escapeHtml(m.note)}</div>` : "";
      return `
        <div class="rounded-xl bg-zinc-950/80 border ${borderCls} p-3.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-[11px] font-semibold px-2 py-0.5 rounded-md ${tagCls}">${escapeHtml(m.label)}</span>
              <span class="text-xs font-mono text-zinc-400">${escapeHtml(m.model)}</span>
            </div>
            <span class="text-[11px] font-mono text-zinc-500">${m.duration_ms || 0} ms • ${escapeHtml(m.status)}</span>
          </div>
          ${noteHtml}
          <details class="mt-2.5">
            <summary class="text-xs text-zinc-400 hover:text-zinc-200 cursor-pointer select-none">Ne soruldu? (Gönderilen Prompt'u Göster)</summary>
            <pre class="mt-2 rounded-lg bg-zinc-900 border border-white/5 p-3 text-[11px] font-mono text-zinc-300 max-h-60 overflow-y-auto">${escapeHtml(m.prompt)}</pre>
          </details>
          <div class="mt-2.5">
            <div class="text-[11px] font-medium text-zinc-400 mb-1">Model Yanıtı:</div>
            <pre class="rounded-lg bg-zinc-900/80 border border-white/5 p-3 text-xs font-mono text-zinc-100 max-h-72 overflow-y-auto">${escapeHtml(m.response)}</pre>
          </div>
        </div>`;
    })
    .join("");
}

async function loadWarRoomMessages() {
  let url = "/api/messages";
  if (activeTaskId) url = `/api/tasks/${activeTaskId}/messages`;
  else if (activeProjectId) url = `/api/projects/${activeProjectId}/messages`;
  const { messages } = await fetchJSON(url);
  renderMessages(messages);
}

async function watchTask(taskId) {
  activeTaskId = taskId;
  const task = await fetchJSON(`/api/tasks/${taskId}`);
  document.getElementById("active-stage-badge").textContent = task.current_stage || task.status;
  renderTodos(task.steps);
  document.getElementById("log-output").textContent = task.logs.map((l) => l.msg).join("\n");
  await loadWarRoomMessages();
  loadTasks();
  loadAppStatus();
  if (!document.getElementById("subpane-files")?.classList.contains("hidden")) loadFileTree();

  if (activeSocket) activeSocket.close();
  const proto = location.protocol === "https:" ? "wss" : "ws";
  activeSocket = new WebSocket(`${proto}://${location.host}/ws/tasks/${taskId}`);
  activeSocket.onmessage = async (ev) => {
    const data = JSON.parse(ev.data);
    const out = document.getElementById("log-output");
    out.textContent += (out.textContent ? "\n" : "") + data.msg;
    out.scrollTop = out.scrollHeight;
    const fresh = await fetchJSON(`/api/tasks/${taskId}`);
    document.getElementById("active-stage-badge").textContent = fresh.current_stage || fresh.status;
    renderTodos(fresh.steps);
    await loadWarRoomMessages();
  };
}

// --- Uygulama başlat/durdur (web sitesi, API, statik site) ---
async function loadAppStatus() {
  const el = document.getElementById("app-status");
  if (!el || !activeTaskId) return;
  try {
    const st = await fetchJSON(`/api/tasks/${activeTaskId}/app/status`, {}, 20000);
    if (st.running && st.url) {
      el.textContent = `● ${st.url}`;
      el.dataset.url = st.url;
      el.title = (st.command || []).join(" ") || "Uygulama çalışıyor";
      el.classList.remove("hidden");
    } else {
      el.classList.add("hidden");
      el.dataset.url = "";
    }
  } catch {
    el.classList.add("hidden");
  }
}

async function startActiveApp() {
  if (!activeTaskId) return showToast("Önce bir görev seçin.", "err");
  const btn = document.getElementById("btn-app-start");
  btn.disabled = true;
  btn.textContent = "Başlatılıyor...";
  try {
    const res = await fetchJSON(`/api/tasks/${activeTaskId}/app/start`, { method: "POST" }, 900000);
    showToast(`Uygulama başladı: ${res.url || res.label || ""}`, "ok");
    await loadAppStatus();
  } catch (e) {
    showToast("Uygulama başlatılamadı: " + e.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "Uygulamayı Başlat";
  }
}

async function stopActiveApp() {
  if (!activeTaskId) return showToast("Önce bir görev seçin.", "err");
  try {
    const res = await fetchJSON(`/api/tasks/${activeTaskId}/app/stop`, { method: "POST" }, 60000);
    showToast(res.stopped ? "Uygulama durduruldu." : "Çalışan uygulama bulunamadı.", "info");
    await loadAppStatus();
  } catch (e) {
    showToast("Durdurulamadı: " + e.message, "err");
  }
}

// --- Klasör yapısı & dosya önizleme ---
let fileEntriesCache = [];

function fmtBytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

async function loadFileTree() {
  if (!activeTaskId) return;
  const host = document.getElementById("file-tree");
  try {
    const res = await fetchJSON(`/api/tasks/${activeTaskId}/files`, {}, 30000);
    fileEntriesCache = res.entries || [];
    renderFileTree();
  } catch (e) {
    if (host) host.innerHTML = `<div class="p-2 text-[11px] text-amber-300">Klasör yapısı alınamadı: ${escapeHtml(e.message)}</div>`;
  }
}

function renderFileTree() {
  const host = document.getElementById("file-tree");
  if (!host) return;
  const filter = (document.getElementById("file-filter")?.value || "").toLowerCase().trim();
  const items = fileEntriesCache.filter((e) => !filter || e.path.toLowerCase().includes(filter));
  if (!items.length) {
    host.innerHTML = '<div class="p-2 text-[11px] text-zinc-500">Dosya yok.</div>';
    return;
  }
  host.innerHTML = items
    .map((e) => {
      const indent = Math.max(0, (e.depth || 1) - 1) * 14;
      const icon = e.type === "dir" ? "📁" : "📄";
      const size = e.type === "file" ? `<span class="ml-auto text-[10px] text-zinc-500">${fmtBytes(e.size)}</span>` : "";
      return `<button data-file-path="${escapeHtml(e.path)}" data-file-type="${e.type}" style="padding-left:${indent + 8}px" class="w-full flex items-center gap-1.5 px-2 py-1 rounded hover:bg-white/5 text-left text-[11px] font-mono ${
        e.type === "dir" ? "text-sky-300" : "text-zinc-300"
      }"><span>${icon}</span><span class="truncate">${escapeHtml(e.name)}</span>${size}</button>`;
    })
    .join("");
  host.querySelectorAll("[data-file-path]").forEach((btn) =>
    btn.addEventListener("click", () => {
      const path = btn.dataset.filePath;
      if (btn.dataset.fileType === "dir") {
        const filterEl = document.getElementById("file-filter");
        if (filterEl) {
          filterEl.value = path + "/";
          renderFileTree();
        }
      } else {
        previewWorkspaceFile(path);
      }
    })
  );
}

async function previewWorkspaceFile(path) {
  const pre = document.getElementById("file-preview");
  if (!pre) return;
  pre.textContent = "Yükleniyor...";
  try {
    const res = await fetchJSON(`/api/tasks/${activeTaskId}/files?path=${encodeURIComponent(path)}`, {}, 30000);
    pre.textContent = res.binary
      ? `(ikili dosya: ${path} • ${fmtBytes(res.size)})`
      : res.content || "(boş dosya)";
  } catch (e) {
    pre.textContent = "Okunamadı: " + e.message;
  }
}

async function rememberGoalInProject(proj, goal) {
  if (!proj || !goal) return;
  const normalized = goal.toLowerCase().trim();
  if (!normalized) return;
  if ((proj.brief || "").toLowerCase().includes(normalized)) return;
  const lines = parseBriefLines(proj.brief);
  if (lines.some((l) => l.toLowerCase().trim() === normalized)) return;
  lines.push(goal.trim());
  const brief = lines.map((l) => `- ${l}`).join("\n");
  try {
    const updated = await fetchJSON(`/api/projects/${proj.id}`, {
      method: "PUT",
      body: JSON.stringify({ brief }),
    });
    Object.assign(proj, updated);
    renderProjectsList();
    if (activeProjectId === proj.id) {
      const bannerBrief = document.getElementById("project-banner-brief");
      if (bannerBrief) bannerBrief.textContent = brief;
      document.getElementById("active-proj-desc").textContent = brief.split("\n")[0];
    }
    showToast("Hedef proje gerekliliklerine eklendi — sonraki turlarda hatırlanacak.", "info");
  } catch (e) {
    console.warn("brief update failed", e);
  }
}

async function submitTask(startImmediately) {
  const mode = document.getElementById("task-mode").value || "pipeline";
  const proj = projectsCache.find((p) => p.id === activeProjectId);
  let goal = document.getElementById("goal").value.trim();
  // Hedef boşsa proje gereklilikleri (brief) doğrudan görev hedefi olur.
  if (!goal && proj && mode !== "research") goal = (proj.brief || "").trim();
  if (!goal) {
    showToast(
      proj ? "Hedef boş. Proje gerekliliklerini doldurun veya bir hedef yazın." : "Önce bir hedef yazın.",
      "err"
    );
    return;
  }
  if (!proj && mode !== "research") {
    showToast("Yazılım görevi için önce bir proje seçin veya '+ Yeni Proje' ile ekleyin.", "err");
    openProjModal();
    return;
  }
  // Verilen prompt sonraki turlarda hatırlansın: proje gerekliliklerine ekle
  if (proj && mode !== "research") {
    await rememberGoalInProject(proj, goal);
  }
  const payload = {
    goal,
    project_id: proj ? proj.id : "",
    repo_url: proj ? proj.repo_url : "",
    test_cmd: document.getElementById("test-cmd").value.trim() || "auto",
    target_host: document.getElementById("target-host")?.value || "windows_5060",
    mode,
    pipeline: readPipelineFromEditor(),
    start_immediately: startImmediately,
  };
  try {
    const res = await fetchJSON("/api/tasks", { method: "POST", body: JSON.stringify(payload) }, 15000);
    document.getElementById("goal").value = "";
    if (res.forwarded_to) {
      showToast(`Görev Windows 5060 PC'ye iletildi (ID: ${res.task.id}).`, "ok");
      return;
    }
    showToast(startImmediately ? `Görev başlatıldı (${res.id}).` : `Sıraya alındı — aktif görev bitince başlayacak (${res.id}).`, "ok");
    await loadTasks();
    watchTask(res.id);
  } catch (err) {
    showToast(`Gönderilemedi: ${err.message}`, "err");
  }
}

on("btn-open-pipeline-tab", "click", () => {
  const btn = document.querySelector('[data-view="pipeline"]');
  if (btn) btn.click();
});

// --- Buton Bağlantıları ---
document.getElementById("btn-send").addEventListener("click", () => submitTask(true));
document.getElementById("btn-queue").addEventListener("click", () => submitTask(false));
document.getElementById("btn-save-pipeline").addEventListener("click", async () => {
  if (!activeProjectId) return alert("Önce sol menüden bir proje seçin.");
  await fetchJSON(`/api/projects/${activeProjectId}/pipeline`, {
    method: "PUT",
    body: JSON.stringify({ pipeline: readPipelineFromEditor() }),
  });
  await loadProjects();
  alert("Ajan zinciri ve sistem promptları projeye kaydedildi.");
});

document.getElementById("btn-wake-win").addEventListener("click", async () => {
  const res = await fetchJSON("/api/remote/windows/wake", { method: "POST" });
  alert(res.ok ? res.actions.join("\n") : res.message);
  await Promise.all([loadWindowsStatus(), loadLMInventory()]);
});

document.getElementById("btn-update").addEventListener("click", async () => {
  const res = await fetchJSON("/api/system/update", { method: "POST" });
  alert(res.message);
  loadHealth();
});

document.getElementById("btn-refresh").addEventListener("click", () => {
  loadHealth();
  loadWindowsStatus();
  loadLMInventory();
  loadProjects();
  loadTasks();
  loadWarRoomMessages();
});

document.getElementById("btn-refresh-lms").addEventListener("click", loadLMInventory);
document.getElementById("btn-unload-all").addEventListener("click", async () => {
  const res = await fetchJSON("/api/lmstudio/unload", { method: "POST", body: JSON.stringify({}) });
  alert(res.message);
  loadLMInventory();
});

document.getElementById("toggle-autoswap").addEventListener("change", async (ev) => {
  await fetchJSON("/api/lmstudio/settings", {
    method: "PATCH",
    body: JSON.stringify({ auto_vram_swap: ev.target.checked }),
  });
});

document.getElementById("btn-stop").addEventListener("click", async () => {
  if (!activeTaskId) return;
  await fetchJSON(`/api/tasks/${activeTaskId}/stop`, { method: "POST" });
  loadTasks();
});

on("btn-app-start", "click", startActiveApp);
on("btn-app-stop", "click", stopActiveApp);
on("app-status", "click", () => {
  const el = document.getElementById("app-status");
  const url = el && el.dataset.url;
  if (url) window.open(url, "_blank");
});
on("btn-refresh-files", "click", loadFileTree);
on("file-filter", "input", renderFileTree);

document.getElementById("btn-advisor").addEventListener("click", async () => {
  if (!activeTaskId) return;
  const { packet } = await fetchJSON(`/api/tasks/${activeTaskId}/advisor-packet`);
  await navigator.clipboard.writeText(packet);
  alert("Dış danışman paketi panoya kopyalandı.");
});

async function sendExtraPrompt() {
  const input = document.getElementById("extra-prompt-input");
  const btn = document.getElementById("btn-send-extra-prompt");
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;

  if (!activeTaskId) {
    if (activeProjectId) {
      btn.disabled = true;
      try {
        const res = await fetchJSON(
          `/api/projects/${activeProjectId}/run`,
          { method: "POST", body: JSON.stringify({ goal: text, start_immediately: true }) },
          20000
        );
        input.value = "";
        showToast("Proje için yeni ek görev başlatıldı.", "ok");
        await loadTasks();
        const tid = (res.task && res.task.task && res.task.task.id) || (res.task && res.task.id);
        if (tid) watchTask(tid);
      } catch (e) {
        showToast("Gönderilemedi: " + e.message, "err");
      } finally {
        btn.disabled = false;
      }
      return;
    }
    showToast("Önce bir görev veya proje seçin.", "err");
    return;
  }

  btn.disabled = true;
  try {
    const res = await fetchJSON(
      `/api/tasks/${activeTaskId}/prompt`,
      { method: "POST", body: JSON.stringify({ prompt: text, resume_if_finished: true }) },
      20000
    );
    input.value = "";
    showToast(res.message || "Ek prompt gönderildi.", "ok");
    await loadTasks();
    if (res.mode === "started_followup" && res.task_id) {
      watchTask(res.task_id);
    } else {
      await loadWarRoomMessages();
    }
  } catch (e) {
    showToast("Ek prompt gönderilemedi: " + e.message, "err");
  } finally {
    btn.disabled = false;
  }
}

on("btn-send-extra-prompt", "click", sendExtraPrompt);
on("extra-prompt-input", "keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    sendExtraPrompt();
  }
});

async function loadImageStatus() {
  try {
    const st = await fetchJSON("/api/images/status");
    const norm = st.models.normal;
    const unc = st.models.uncensored;
    const available = st.models.available || [];
    const readyCount = available.length;

    const navBadge = document.getElementById("nav-img-badge");
    if (navBadge) {
      navBadge.textContent = `${readyCount} model`;
      navBadge.className = readyCount
        ? "text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300"
        : "text-[10px] font-mono px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300";
    }

    const setBadge = (id, m) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = m.ready
        ? `● HAZIR (${m.size_gb} GB)${m.fallback ? " • yedek" : ""}`
        : st.install_running
        ? "İndiriliyor..."
        : "Model yok";
      el.title = m.name || "";
      el.className = m.ready
        ? "text-xs font-mono px-2.5 py-1 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
        : "text-xs font-mono px-2.5 py-1 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/30";
    };
    setBadge("img-normal-badge", norm);
    setBadge("img-uncensored-badge", unc);

    const modelSel = document.getElementById("img-model");
    if (modelSel) {
      const prev = modelSel.value;
      modelSel.innerHTML =
        '<option value="">Otomatik (moda göre)</option>' +
        available
          .map(
            (m) =>
              `<option value="${escapeHtml(m.id)}" ${m.id === prev ? "selected" : ""}>${escapeHtml(m.name)}${m.uncensored ? " • sansürsüz" : ""} (${m.size_gb} GB)</option>`
          )
          .join("");
    }

    const logEl = document.getElementById("img-install-log");
    if (logEl) logEl.textContent = (st.install_log || []).join("\n") || "Kurulum logu bekleniyor...";

    const gal = document.getElementById("img-gallery");
    if (gal) {
      if (!st.images || !st.images.length) {
        gal.innerHTML = '<div class="col-span-full text-xs text-zinc-500">Henüz üretilmiş görsel yok.</div>';
      } else {
        gal.innerHTML = st.images
          .map(
            (img) => `
            <div class="rounded-2xl overflow-hidden bg-zinc-900 border border-white/10">
              <img src="/api/images/file/${encodeURIComponent(img.filename)}" class="w-full h-56 object-cover bg-zinc-950" loading="lazy" />
              <div class="px-3 py-2 flex items-center justify-between text-[11px] font-mono text-zinc-400">
                <span class="truncate">${escapeHtml(img.filename)}</span>
                <span>${img.size_kb} KB</span>
              </div>
            </div>`
          )
          .join("");
      }
    }

    // İndirme sürüyorsa durum sayfasını otomatik tazele (kullanıcı yenilemek zorunda kalmasın).
    if (st.install_running) {
      clearTimeout(window._imgPollTimer);
      window._imgPollTimer = setTimeout(() => {
        window._imgPollTimer = null;
        loadImageStatus();
      }, 8000);
    }
  } catch (e) {
    console.error("image status err:", e);
  }
}
on("btn-refresh-img", "click", loadImageStatus);
on("btn-install-img", "click", async () => {
  if (!confirm("Görsel modelleri (FLUX + sansürsüz checkpoint) indirilsin mi? Bu işlem uzun sürebilir ve arka planda devam eder.")) return;
  try {
    const res = await fetchJSON("/api/images/install", { method: "POST" }, 30000);
    showToast(res.message || "Kurulum başlatıldı.", "ok");
    await loadImageStatus();
  } catch (e) {
    showToast("Kurulum başlatılamadı: " + e.message, "err");
  }
});
on("btn-refresh-providers", "click", async () => {
  showToast("Sağlayıcılar test ediliyor...", "info");
  await loadProviders();
  showToast("Sağlayıcı durumları güncellendi.", "ok");
});
on("btn-gen-img", "click", async () => {
  const prompt = document.getElementById("img-prompt").value.trim();
  if (!prompt) return;
  const mode = document.getElementById("img-mode").value;
  const model = document.getElementById("img-model").value;
  const negative_prompt = document.getElementById("img-negative").value.trim();
  const [w, h] = document.getElementById("img-size").value.split("x").map(Number);
  const btn = document.getElementById("btn-gen-img");
  btn.disabled = true;
  btn.textContent = "5060 üretiyor (VRAM boşaltılıp çiziliyor)...";
  try {
    const res = await fetchJSON(
      "/api/images/generate",
      { method: "POST", body: JSON.stringify({ prompt, mode, model, negative_prompt, width: w, height: h }) },
      620000
    );
    alert(`Görsel üretildi (${Math.round(res.duration_ms / 1000)} sn • ${res.model}): ${res.filename}`);
    await loadImageStatus();
  } catch (e) {
    await loadImageStatus();
    alert("Görsel üretim hatası: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "5060'ta Görsel Üret";
  }
});

async function init() {
  try {
    const { pipeline } = await fetchJSON("/api/pipeline/defaults");
    currentPipeline = pipeline;
  } catch (e) {
    console.error("defaults err:", e);
  }
  await Promise.allSettled([
    loadHealth(),
    loadProjects(),
    loadTasks(),
    loadWarRoomMessages(),
    loadWindowsStatus(),
    loadLMInventory(),
    loadImageStatus(),
    loadProviders(),
    loadPresets(),
  ]);
  if (currentPipeline.length) {
    renderPipelineEditor(currentPipeline);
    syncQuickModelSelectors();
  }
  setInterval(() => {
    if (document.visibilityState === "visible") {
      Promise.allSettled([
        loadTasks(),
        loadLMInventory(),
        loadProviders(false),
        activeTaskId ? loadWarRoomMessages() : Promise.resolve(),
      ]);
    }
  }, 8000);
}

init();
