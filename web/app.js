let activeTaskId = null;
let activeSocket = null;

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
  try {
    const h = await fetchJSON("/api/health");
    const lm = h.lmstudio.online ? `LM Studio OK (${h.lmstudio.models_count})` : "LM Studio Kapalı";
    const ai = h.aider_bin ? "Aider OK" : "Aider Yok";
    pill.textContent = `${lm} • ${ai}`;
    pill.className = "pill " + (h.lmstudio.online && h.aider_bin ? "ok" : "err");
  } catch {
    pill.textContent = "Sunucu Erişilemiyor";
    pill.className = "pill err";
  }
}

async function loadProfiles() {
  const sel = document.getElementById("profile");
  const data = await fetchJSON("/api/profiles");
  sel.innerHTML = "";
  Object.entries(data.profiles).forEach(([key, p]) => {
    const opt = document.createElement("option");
    opt.value = key;
    opt.textContent = `${p.label}`;
    if (key === data.default) opt.selected = true;
    sel.appendChild(opt);
  });
}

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
    el.innerHTML = `
      <div>
        <div><strong>${t.goal}</strong></div>
        <div class="meta">${t.id} • ${t.profile} • ${t.status}</div>
      </div>
      <div class="actions" style="margin:0;">
        <button data-watch="${t.id}">İzle</button>
        ${t.status === "queued" ? `<button data-start="${t.id}">Başlat</button>` : ""}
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

async function watchTask(taskId) {
  activeTaskId = taskId;
  const card = document.getElementById("log-card");
  const out = document.getElementById("log-output");
  const title = document.getElementById("log-title");
  card.style.display = "block";
  title.textContent = `Görev: ${taskId}`;

  const task = await fetchJSON(`/api/tasks/${taskId}`);
  out.textContent = task.logs.map((l) => l.msg).join("\n");

  if (activeSocket) activeSocket.close();
  const proto = location.protocol === "https:" ? "wss" : "ws";
  activeSocket = new WebSocket(`${proto}://${location.host}/ws/tasks/${taskId}`);
  activeSocket.onmessage = (ev) => {
    const data = JSON.parse(ev.data);
    out.textContent += (out.textContent ? "\n" : "") + data.msg;
    out.scrollTop = out.scrollHeight;
  };
}

async function submitTask(startImmediately) {
  const goal = document.getElementById("goal").value.trim();
  if (!goal) return;
  const payload = {
    goal,
    profile: document.getElementById("profile").value,
    workspace: document.getElementById("workspace").value.trim() || null,
    test_cmd: document.getElementById("test_cmd").value.trim(),
    start_immediately: startImmediately,
  };
  const task = await fetchJSON("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
  document.getElementById("goal").value = "";
  await loadTasks();
  watchTask(task.id);
}

document.getElementById("btn-queue").addEventListener("click", () => submitTask(false));
document.getElementById("btn-run").addEventListener("click", () => submitTask(true));
document.getElementById("btn-refresh").addEventListener("click", () => {
  loadHealth();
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
loadProfiles();
loadTasks();
