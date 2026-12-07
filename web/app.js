let activeTaskId = null;
let activeSocket = null;
let currentPipeline = [];
let projectsCache = [];

async function fetchJSON(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

async function loadHealth() {
  const pill = document.getElementById("health-pill");
  const ver = document.getElementById("version-meta");
  try {
    const h = await fetchJSON("/api/health");
    const lm = h.lmstudio.online ? `LM Studio OK (${h.lmstudio.models_count})` : "LM Studio Kapalı";
    const ai = h.aider_bin ? "Aider OK" : "Aider Yok";
    pill.textContent = `${lm} • ${ai}`;
    pill.className = "pill " + (h.lmstudio.online && h.aider_bin ? "ok" : "warn");
    if (h.version) {
      ver.textContent = `commit ${h.version.commit} (${h.version.branch})`;
    }
  } catch {
    pill.textContent = "Sunucu Kapalı";
    pill.className = "pill err";
  }
}

async function loadWindowsStatus() {
  const pill = document.getElementById("win-pill");
  try {
    const w = await fetchJSON("/api/remote/windows/status");
    if (!w.reachable) {
      pill.textContent = "5060: Erişilemiyor";
      pill.className = "pill err";
      return;
    }
    const lm = w.lmstudio_online ? "LMS OK" : "LMS Kapalı";
    const cd = w.coddur_online ? "Coddur OK" : "Coddur Kapalı";
    pill.textContent = `5060 Açık • ${lm} • ${cd}`;
    pill.className = "pill " + (w.lmstudio_online && w.coddur_online ? "ok" : "warn");
  } catch {
    pill.textContent = "5060: Kontrol Hatası";
    pill.className = "pill err";
  }
}

function renderPipelineEditor(stages) {
  currentPipeline = stages;
  const host = document.getElementById("pipeline-editor");
  host.innerHTML = "";
  stages.forEach((st, idx) => {
    const box = document.createElement("div");
    box.className = "stage-box";
    const tierBadge =
      st.budget_tier === "expensive_escalation"
        ? '<span class="badge expensive">Yüksek Maliyet / Kilitlenme</span>'
        : '<span class="badge">Yerel Ücretsiz</span>';
    box.innerHTML = `
      <div class="stage-head">
        <label style="margin:0;display:flex;align-items:center;gap:6px;color:var(--text);">
          <input type="checkbox" style="width:auto;" data-p-en="${idx}" ${st.enabled ? "checked" : ""} />
          <strong>${idx + 1}. ${st.label}</strong>
          <span class="meta">(${st.role})</span>
        </label>
        ${tierBadge}
      </div>
      <div class="row" style="margin-top:8px;">
        <div>
          <label style="margin-top:0;">Model</label>
          <input data-p-model="${idx}" value="${st.model || ""}" placeholder="LM Studio model ID" />
        </div>
        <div>
          <label style="margin-top:0;">Max Çağrı / Tur</label>
          <input type="number" min="1" max="50" data-p-max="${idx}" value="${st.max_calls_per_run || 5}" />
        </div>
      </div>
      <label>Sistem Promptu (projeye özel değiştirilebilir)</label>
      <textarea style="min-height:54px;" data-p-prompt="${idx}">${st.system_prompt || ""}</textarea>
    `;
    host.appendChild(box);
  });
}

function readPipelineFromEditor() {
  return currentPipeline.map((st, idx) => ({
    ...st,
    enabled: document.querySelector(`[data-p-en="${idx}"]`).checked,
    model: document.querySelector(`[data-p-model="${idx}"]`).value.trim(),
    max_calls_per_run: parseInt(document.querySelector(`[data-p-max="${idx}"]`).value, 10) || st.max_calls_per_run,
    system_prompt: document.querySelector(`[data-p-prompt="${idx}"]`).value,
  }));
}

async function loadPipelineDefaults() {
  const { pipeline } = await fetchJSON("/api/pipeline/defaults");
  renderPipelineEditor(pipeline);
}

async function loadProjects() {
  const sel = document.getElementById("project-select");
  const { projects } = await fetchJSON("/api/projects");
  projectsCache = projects;
  sel.innerHTML = '<option value="">— Proje seç veya direkt gir —</option>';
  projects.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = `${p.name} (${p.target_host})`;
    sel.appendChild(opt);
  });
}

document.getElementById("project-select").addEventListener("change", (ev) => {
  const proj = projectsCache.find((p) => p.id === ev.target.value);
  if (!proj) return;
  document.getElementById("repo-url").value = proj.repo_url || "";
  document.getElementById("test-cmd").value = proj.test_cmd || "";
  document.getElementById("workspace").value = proj.workspace || "";
  document.getElementById("target-host").value = proj.target_host || "local";
  if (proj.pipeline && proj.pipeline.length) {
    renderPipelineEditor(proj.pipeline);
  }
});

async function loadTasks() {
  const list = document.getElementById("tasks-list");
  const { tasks } = await fetchJSON("/api/tasks");
  if (!tasks.length) {
    list.innerHTML = '<div class="meta">Henüz görev yok.</div>';
    return;
  }
  list.innerHTML = "";
  tasks.forEach((t) => {
    const el = document.createElement("div");
    el.className = "task-item";
    const stage = t.current_stage ? ` • ${t.current_stage}` : "";
    el.innerHTML = `
      <div>
        <div><strong>${t.goal}</strong></div>
        <div class="meta">${t.id} • ${t.status}${stage}</div>
      </div>
      <div class="actions" style="margin:0;">
        <button class="small" data-watch="${t.id}">İzle</button>
        ${t.status === "queued" ? `<button class="small" data-start="${t.id}">Başlat</button>` : ""}
      </div>
    `;
    list.appendChild(el);
  });

  list.querySelectorAll("[data-watch]").forEach((btn) =>
    btn.addEventListener("click", () => watchTask(btn.dataset.watch))
  );
  list.querySelectorAll("[data-start]").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await fetchJSON(`/api/tasks/${btn.dataset.start}/start`, { method: "POST" });
      watchTask(btn.dataset.start);
      loadTasks();
    })
  );
}

function renderSteps(steps) {
  const board = document.getElementById("steps-board");
  if (!steps || !steps.length) {
    board.innerHTML = "";
    return;
  }
  board.innerHTML = steps
    .map(
      (s) => `
      <div class="step-item">
        <span>${s.index}. ${s.title}</span>
        <span class="badge">${s.status} (${s.attempts || 0})</span>
      </div>`
    )
    .join("");
}

async function watchTask(taskId) {
  activeTaskId = taskId;
  const card = document.getElementById("log-card");
  const out = document.getElementById("log-output");
  const title = document.getElementById("log-title");
  card.style.display = "block";
  title.textContent = `Görev: ${taskId}`;

  const task = await fetchJSON(`/api/tasks/${taskId}`);
  renderSteps(task.steps);
  out.textContent = task.logs.map((l) => l.msg).join("\n");

  if (activeSocket) activeSocket.close();
  const proto = location.protocol === "https:" ? "wss" : "ws";
  activeSocket = new WebSocket(`${proto}://${location.host}/ws/tasks/${taskId}`);
  activeSocket.onmessage = async (ev) => {
    const data = JSON.parse(ev.data);
    out.textContent += (out.textContent ? "\n" : "") + data.msg;
    out.scrollTop = out.scrollHeight;
    const fresh = await fetchJSON(`/api/tasks/${taskId}`);
    renderSteps(fresh.steps);
  };
}

async function submitTask(startImmediately) {
  const goal = document.getElementById("goal").value.trim();
  if (!goal) return;
  const payload = {
    goal,
    project_id: document.getElementById("project-select").value || "",
    repo_url: document.getElementById("repo-url").value.trim(),
    workspace: document.getElementById("workspace").value.trim() || null,
    test_cmd: document.getElementById("test-cmd").value.trim(),
    target_host: document.getElementById("target-host").value,
    mode: "pipeline",
    pipeline: readPipelineFromEditor(),
    start_immediately: startImmediately,
  };
  const res = await fetchJSON("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
  document.getElementById("goal").value = "";
  if (res.forwarded_to) {
    alert(`Görev Windows 5060 PC'ye iletildi: ${res.forwarded_to} (ID: ${res.task.id})`);
    return;
  }
  await loadTasks();
  watchTask(res.id);
}

document.getElementById("btn-send").addEventListener("click", () => submitTask(true));
document.getElementById("btn-queue").addEventListener("click", () => submitTask(false));
document.getElementById("btn-save-project").addEventListener("click", async () => {
  const name = prompt("Proje adı:");
  if (!name) return;
  await fetchJSON("/api/projects", {
    method: "POST",
    body: JSON.stringify({
      name,
      repo_url: document.getElementById("repo-url").value.trim(),
      workspace: document.getElementById("workspace").value.trim() || null,
      test_cmd: document.getElementById("test-cmd").value.trim(),
      target_host: document.getElementById("target-host").value,
      pipeline: readPipelineFromEditor(),
    }),
  });
  await loadProjects();
  alert("Proje kaydedildi.");
});

document.getElementById("btn-wake-win").addEventListener("click", async () => {
  const res = await fetchJSON("/api/remote/windows/wake", { method: "POST" });
  alert(res.ok ? res.actions.join("\n") : res.message);
  loadWindowsStatus();
});

document.getElementById("btn-update").addEventListener("click", async () => {
  const res = await fetchJSON("/api/system/update", { method: "POST" });
  alert(res.message);
  loadHealth();
});

document.getElementById("btn-refresh").addEventListener("click", () => {
  loadHealth();
  loadWindowsStatus();
  loadTasks();
});

document.getElementById("btn-stop").addEventListener("click", async () => {
  if (!activeTaskId) return;
  await fetchJSON(`/api/tasks/${activeTaskId}/stop`, { method: "POST" });
  loadTasks();
});

document.getElementById("btn-advisor").addEventListener("click", async () => {
  if (!activeTaskId) return;
  const { packet } = await fetchJSON(`/api/tasks/${activeTaskId}/advisor-packet`);
  await navigator.clipboard.writeText(packet);
  alert("Dış danışman paketi panoya kopyalandı.");
});

loadHealth();
loadWindowsStatus();
loadPipelineDefaults();
loadProjects();
loadTasks();
