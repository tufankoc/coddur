let activeTaskId = null;
let activeProjectId = "";
let activeSocket = null;
let currentPipeline = [];
let projectsCache = [];
let pollTimer = null;

async function fetchJSON(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// Sekme geçişleri
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.tab;
    ["warroom", "todos", "logs"].forEach((name) => {
      document.getElementById(`pane-${name}`).style.display = name === target ? "block" : "none";
    });
  });
});

async function loadHealth() {
  const pill = document.getElementById("health-pill");
  const ver = document.getElementById("version-meta");
  try {
    const h = await fetchJSON("/api/health");
    const lm = h.lmstudio.online ? `LM Studio OK (${h.lmstudio.models_count})` : "LM Studio Kapalı";
    const ai = h.aider_bin ? "Aider OK" : "Aider Yok";
    pill.textContent = `${lm} • ${ai}`;
    pill.className = "pill " + (h.lmstudio.online && h.aider_bin ? "ok" : "warn");
    if (h.version) ver.textContent = `commit ${h.version.commit} • ${h.version.branch}`;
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
    box.className = "stage-item";
    const tierNote = st.budget_tier === "expensive_escalation" ? " • Yüksek Maliyet" : "";
    box.innerHTML = `
      <label style="margin:0;display:flex;align-items:center;gap:6px;color:var(--text);">
        <input type="checkbox" style="width:auto;" data-p-en="${idx}" ${st.enabled ? "checked" : ""} />
        <strong>${st.label}</strong>
        <span class="meta">(${st.role}${tierNote})</span>
      </label>
      <input style="margin-top:6px;" data-p-model="${idx}" value="${escapeHtml(st.model || "")}" placeholder="Model ID" />
      <details>
        <summary>Sistem Promptu & Limit (max ${st.max_calls_per_run || 5})</summary>
        <textarea style="margin-top:6px;min-height:60px;" data-p-prompt="${idx}">${escapeHtml(st.system_prompt || "")}</textarea>
      </details>
    `;
    host.appendChild(box);
  });
}

function readPipelineFromEditor() {
  return currentPipeline.map((st, idx) => ({
    ...st,
    enabled: document.querySelector(`[data-p-en="${idx}"]`).checked,
    model: document.querySelector(`[data-p-model="${idx}"]`).value.trim(),
    system_prompt: document.querySelector(`[data-p-prompt="${idx}"]`).value,
  }));
}

async function loadProjects() {
  const host = document.getElementById("projects-list");
  const { projects } = await fetchJSON("/api/projects");
  projectsCache = projects;
  if (!projects.length) {
    host.innerHTML = '<div class="meta">Henüz kayıtlı proje yok. "+ Ekle" ile GitHub reposu ekleyin.</div>';
    return;
  }
  host.innerHTML = "";
  projects.forEach((p) => {
    const el = document.createElement("div");
    el.className = "list-item" + (p.id === activeProjectId ? " active" : "");
    el.innerHTML = `
      <div><strong>${escapeHtml(p.name)}</strong></div>
      <div class="meta">${escapeHtml(p.repo_url || p.workspace)}</div>
    `;
    el.addEventListener("click", () => {
      activeProjectId = p.id;
      document.getElementById("repo-url").value = p.repo_url || "";
      document.getElementById("test-cmd").value = p.test_cmd || "";
      document.getElementById("workspace").value = p.workspace || "";
      document.getElementById("target-host").value = p.target_host || "local";
      if (p.pipeline && p.pipeline.length) renderPipelineEditor(p.pipeline);
      loadProjects();
      loadWarRoomMessages();
    });
    host.appendChild(el);
  });
}

async function loadTasks() {
  const list = document.getElementById("tasks-list");
  const { tasks } = await fetchJSON("/api/tasks");
  document.getElementById("tasks-count").textContent = String(tasks.length);
  if (!tasks.length) {
    list.innerHTML = '<div class="meta">Henüz görev yok.</div>';
    return;
  }
  list.innerHTML = "";
  tasks.forEach((t) => {
    const el = document.createElement("div");
    el.className = "list-item" + (t.id === activeTaskId ? " active" : "");
    const st = t.current_stage ? ` • ${t.current_stage}` : "";
    el.innerHTML = `
      <div><strong>${escapeHtml(t.goal.slice(0, 72))}</strong></div>
      <div class="meta">${t.id} • ${t.status}${escapeHtml(st)}</div>
    `;
    el.addEventListener("click", () => watchTask(t.id));
    list.appendChild(el);
  });
}

function renderMessages(messages) {
  const host = document.getElementById("pane-warroom");
  if (!messages.length) {
    host.innerHTML = '<div class="card meta">Henüz yapay zeka konuşması yok. Görev başladığında hangi modele ne sorulduğu ve cevabı burada canlı görünecek.</div>';
    return;
  }
  host.innerHTML = messages
    .map((m) => {
      const cls = m.status === "refused" ? "msg-card refused" : "msg-card";
      const tagCls =
        m.status === "refused"
          ? "role-tag refused"
          : m.role === "uncensored"
          ? "role-tag uncensored"
          : "role-tag";
      const noteHtml = m.note ? `<div class="meta" style="color:var(--warn);margin-bottom:6px;">⚡ ${escapeHtml(m.note)}</div>` : "";
      return `
        <div class="${cls}">
          <div class="msg-head">
            <div>
              <span class="${tagCls}">${escapeHtml(m.label)}</span>
              <span class="meta" style="margin-left:6px;">${escapeHtml(m.model)}</span>
            </div>
            <span class="meta">${m.duration_ms || 0} ms • ${escapeHtml(m.status)}</span>
          </div>
          ${noteHtml}
          <details>
            <summary>Ne soruldu? (Prompt'u aç)</summary>
            <pre>${escapeHtml(m.prompt)}</pre>
          </details>
          <div style="margin-top:8px;">
            <div class="meta">Cevap:</div>
            <pre>${escapeHtml(m.response)}</pre>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderTodos(steps) {
  const host = document.getElementById("pane-todos");
  if (!steps || !steps.length) {
    host.innerHTML = '<div class="card meta">Baş Komutan henüz TODO listesi oluşturmadı.</div>';
    return;
  }
  host.innerHTML = steps
    .map(
      (s) => `
      <div class="todo-row">
        <div>
          <span class="role-tag" style="margin-right:6px;">${escapeHtml(s.assigned_to || "coder")}</span>
          <span>${s.index}. ${escapeHtml(s.title)}</span>
        </div>
        <span class="meta">${escapeHtml(s.status)} • deneme ${s.attempts || 0}</span>
      </div>`
    )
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
  document.getElementById("active-title").textContent = task.goal;
  document.getElementById("active-sub").textContent = `Görev ${task.id} • ${task.status} • ${task.current_stage || "hazır"}`;
  renderTodos(task.steps);
  document.getElementById("log-output").textContent = task.logs.map((l) => l.msg).join("\n");
  await loadWarRoomMessages();
  loadTasks();

  if (activeSocket) activeSocket.close();
  const proto = location.protocol === "https:" ? "wss" : "ws";
  activeSocket = new WebSocket(`${proto}://${location.host}/ws/tasks/${taskId}`);
  activeSocket.onmessage = async (ev) => {
    const data = JSON.parse(ev.data);
    const out = document.getElementById("log-output");
    out.textContent += (out.textContent ? "\n" : "") + data.msg;
    out.scrollTop = out.scrollHeight;
    const fresh = await fetchJSON(`/api/tasks/${taskId}`);
    document.getElementById("active-sub").textContent = `Görev ${fresh.id} • ${fresh.status} • ${fresh.current_stage || ""}`;
    renderTodos(fresh.steps);
    await loadWarRoomMessages();
  };
}

async function submitTask(startImmediately) {
  const goal = document.getElementById("goal").value.trim();
  if (!goal) return;
  const payload = {
    goal,
    project_id: activeProjectId || "",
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
document.getElementById("btn-new-proj").addEventListener("click", async () => {
  const name = prompt("Proje adı (örn. Coddur):");
  if (!name) return;
  const repo = prompt("GitHub Repo Linki:", document.getElementById("repo-url").value || "https://github.com/tufankoc/coddur") || "";
  const created = await fetchJSON("/api/projects", {
    method: "POST",
    body: JSON.stringify({
      name,
      repo_url: repo.trim(),
      test_cmd: document.getElementById("test-cmd").value.trim() || "pytest -q",
      target_host: document.getElementById("target-host").value,
      pipeline: readPipelineFromEditor(),
    }),
  });
  activeProjectId = created.id;
  await loadProjects();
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
  loadProjects();
  loadTasks();
  loadWarRoomMessages();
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

async function init() {
  const { pipeline } = await fetchJSON("/api/pipeline/defaults");
  renderPipelineEditor(pipeline);
  await Promise.all([loadHealth(), loadWindowsStatus(), loadProjects(), loadTasks(), loadWarRoomMessages()]);
  pollTimer = setInterval(() => {
    if (document.visibilityState === "visible") {
      loadTasks();
      if (activeTaskId) loadWarRoomMessages();
    }
  }, 5000);
}

init();
