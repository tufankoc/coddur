from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from coddur.app_runner import run_hint, start_app
from coddur.assets import count_valid_images, validate_image, write_sidecar
from coddur.config import CoddurConfig, DEFAULT_DATA_DIR, ModelProfile
from coddur.directives import CONTINUITY_RULES, append_memory, ensure_directives, load_directives
from coddur.direct_coder import NoFileBlocks, collect_workspace_files, direct_edit
from coddur.guards import RepetitionGuard, review_workspace_diff
from coddur.image_gen import generate_image, get_image_status
from coddur.lmstudio import LMStudioBridge
from coddur.memory import SageMemory
from coddur.mcp_client import MCPStdioClient, load_mcp_servers
from coddur.model_registry import get_model
from coddur.orchestrator import build_aider_command, build_aider_env
from coddur.pipeline import AgentStage, merge_pipeline_with_defaults
from coddur.project_map import refresh_project_map
from coddur.providers import ProviderError, chat_completion, resolve_provider
from coddur.refusal import detect_refusal
from coddur.safety import check_command_safety
from coddur.skills import format_skills_block, load_skills_config, select_skills
from coddur.store import TaskStore
from coddur.textutil import clip_text
from coddur.tts import synthesize as synthesize_tts
from coddur.worktree import (
    TaskWorktree,
    cleanup_task_worktree,
    create_task_worktree,
    finalize_task_worktree,
)

LogCallback = Callable[[str], Awaitable[None]]


def _collect_repo_snapshot(workspace: Path, max_files: int = 80) -> str:
    """Araştırmacı ajan için proje dosya ağacının kompakt özetini çıkarır."""
    ignore = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
    files: List[str] = []
    for root, dirs, filenames in os.walk(workspace):
        dirs[:] = [d for d in sorted(dirs) if d not in ignore]
        for fname in sorted(filenames):
            rel = Path(root, fname).relative_to(workspace)
            files.append(str(rel))
            if len(files) >= max_files:
                break
        if len(files) >= max_files:
            break
    tree_str = "\n".join(files) if files else "(boş klasör)"

    agents_md = ""
    for candidate in (workspace / ".coddur" / "AGENTS.md", workspace / "AGENTS.md", workspace / "README.md"):
        if candidate.exists():
            text = candidate.read_text(encoding="utf-8", errors="replace")[:2500]
            agents_md += f"\n--- {candidate.name} ---\n{text}\n"
            break
    return f"Dosyalar:\n{tree_str}\n{agents_md}"


def workspace_tree(workspace: Path, max_entries: int = 80, max_depth: int = 3) -> str:
    """Ajanların hızlı bakması için kompakt klasör ağacı (tam dosya içeriği yok)."""
    ignore = {
        ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
        "dist", "build", ".next", ".coddur",
    }
    lines: List[str] = []
    try:
        for root, dirs, files in os.walk(workspace):
            rel_root = Path(root).relative_to(workspace)
            depth = 0 if str(rel_root) == "." else len(rel_root.parts)
            dirs[:] = [d for d in sorted(dirs) if d not in ignore]
            if depth >= max_depth:
                dirs[:] = []
            for d in dirs:
                lines.append("  " * depth + f"[{d}/]")
                if len(lines) >= max_entries:
                    return "\n".join(lines)
            for fname in sorted(files):
                lines.append("  " * depth + fname)
                if len(lines) >= max_entries:
                    return "\n".join(lines)
    except OSError:
        pass
    return "\n".join(lines) or "(boş klasör)"


_KNOWN_LIBRARIES = {
    "react": "react",
    "next.js": "next.js",
    "nextjs": "next.js",
    "vue": "vue",
    "svelte": "svelte",
    "angular": "angular",
    "vite": "vite",
    "tailwind": "tailwindcss",
    "three.js": "three.js",
    "threejs": "three.js",
    "express": "express",
    "nestjs": "nestjs",
    "prisma": "prisma",
    "supabase": "supabase",
    "fastapi": "fastapi",
    "django": "django",
    "flask": "flask",
    "pandas": "pandas",
    "numpy": "numpy",
    "pytorch": "pytorch",
    "flutter": "flutter",
    "swiftui": "swiftui",
    "kotlin": "kotlin",
    "jetpack compose": "jetpack compose",
    "laravel": "laravel",
    "spring": "spring boot",
    "rails": "ruby on rails",
}


def library_hints(workspace: Path, goal: str, limit: int = 3) -> List[str]:
    """Proje bağımlılıklarından ve hedeften, dokümanı sorgulanacak kütüphaneleri seçer."""
    goal_names: List[str] = []
    lowered = (goal or "").lower()
    for key, canonical in _KNOWN_LIBRARIES.items():
        if key in lowered:
            goal_names.append(canonical)

    dep_names: List[str] = []
    pkg = workspace / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="replace")) or {}
            for section in ("dependencies", "devDependencies"):
                for name in (data.get(section) or {}):
                    if str(name).startswith("@types/"):
                        continue
                    dep_names.append(str(name).split("/")[-1] if str(name).startswith("@") else str(name))
        except Exception:
            pass

    pyproj = workspace / "pyproject.toml"
    if pyproj.exists():
        text = pyproj.read_text(encoding="utf-8", errors="replace")
        dep_names.extend(m.group(1) for m in re.finditer(r'"([A-Za-z0-9_.\-]+)\s*[><=~!]', text))

    pubspec = workspace / "pubspec.yaml"
    if pubspec.exists():
        text = pubspec.read_text(encoding="utf-8", errors="replace")
        dep_names.extend(m.group(1) for m in re.finditer(r"^\s{2}([a-z_0-9]+):", text, re.M))

    cleaned: List[str] = []
    seen: set[str] = set()
    for name in [*goal_names, *dep_names]:
        name = str(name).strip()
        if not name or name.lower() in ("python", "setuptools", "wheel", "pip"):
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        cleaned.append(name)
        if len(cleaned) >= limit:
            break
    return cleaned


def detect_test_command(workspace: Path) -> str:
    """Proje dosyalarına bakarak uygun test/build komutunu otomatik belirler."""
    pkg = workspace / "package.json"
    if pkg.exists():
        try:
            import json
            scripts = (json.loads(pkg.read_text(encoding="utf-8", errors="replace")) or {}).get("scripts", {})
            if "test" in scripts and "no test specified" not in str(scripts["test"]).lower():
                return "npm test"
            if "build" in scripts:
                return "npm run build"
        except Exception:
            pass
        return ""
    if (workspace / "pyproject.toml").exists() and (workspace / "tests").exists():
        return "uv run pytest -q"
    if (workspace / "Cargo.toml").exists():
        return "cargo test"
    if (workspace / "go.mod").exists():
        return "go test ./..."
    if (workspace / "pubspec.yaml").exists():
        return "flutter test"
    if (workspace / "Package.swift").exists():
        return "swift test"
    if (workspace / "mix.exs").exists():
        return "mix test"
    if (workspace / "Gemfile").exists():
        return "bundle exec rspec" if (workspace / "spec").exists() else "bundle exec rake test"
    if (workspace / "composer.json").exists():
        return "composer test"
    if (workspace / "pom.xml").exists():
        return "mvn -q test"
    if list(workspace.glob("*.sln")) or list(workspace.glob("*.csproj")):
        return "dotnet test"
    if (workspace / "CMakeLists.txt").exists():
        return "cmake -S . -B build && cmake --build build && ctest --test-dir build --output-on-failure"
    gradlew = workspace / ("gradlew.bat" if os.name == "nt" else "gradlew")
    if gradlew.exists() or (workspace / "build.gradle").exists() or (workspace / "build.gradle.kts").exists():
        if gradlew.exists():
            return f"{gradlew.name} test"
        return "gradle test"
    if (workspace / "Makefile").exists() and (workspace / "tests").exists():
        return "make test"
    return ""


def detect_prepare_command(workspace: Path) -> str:
    """İlk turdan önce kurulması gereken bağımlılıkları belirler (bir kez çalışır)."""
    if (workspace / "package.json").exists() and not (workspace / "node_modules").exists():
        return "npm install --no-audit --no-fund"
    if (workspace / "pubspec.yaml").exists() and not (workspace / ".dart_tool").exists():
        return "flutter pub get"
    if (workspace / "pyproject.toml").exists() and not (workspace / ".venv").exists():
        return "uv sync"
    if (workspace / "Gemfile").exists() and not (workspace / "Gemfile.lock").exists():
        return "bundle install"
    return ""


def detect_syntax_check(workspace: Path) -> str:
    """Test komutu yoksa en azından dil düzeyinde sözdizimi kontrolü üretir."""
    ignore = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in ignore]
        if any(f.endswith(".py") for f in files):
            return (
                f'"{sys.executable}" -m compileall -q '
                f'-x "(\\.venv|node_modules|\\.git|__pycache__)" .'
            )
    return ""


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def git_head(repo: Path) -> str:
    res = _git(repo, "rev-parse", "HEAD", timeout=10)
    return res.stdout.strip() if res.returncode == 0 else ""


def git_status_entries(repo: Path) -> set[str]:
    status = _git(repo, "status", "--porcelain", timeout=15)
    if status.returncode != 0:
        return set()
    return {line for line in status.stdout.splitlines() if line.strip()}


def workspace_has_changes(
    run_dir: Path,
    base_sha: str,
    base_status: Optional[set[str]] = None,
) -> bool:
    """Görev başından beri dosya değişti mi? (yeni commit, yeni dosya veya yeni değişiklik)"""
    head = git_head(run_dir)
    if head and (not base_sha or head != base_sha):
        return True
    current = git_status_entries(run_dir)
    return bool(current - (base_status or set()))


def recover_stale_tasks(store: TaskStore) -> int:
    """Sunucu yeniden açıldığında önceki oturumdan 'running' kalmış görevleri kurtarır.

    Bu yapılmazsa takılı bir görev sonsuza dek 'çalışıyor' görünür, yeni görevler
    kuyruğa alınır ve hiç başlamaz ("zincir çalışıyor ama çıktı yok").
    """
    recovered = 0
    for task in store.list_tasks(limit=200):
        if task["status"] == "running":
            store.update_status(task["id"], "interrupted", current_stage="sunucu yeniden başladı")
            store.append_log(
                task["id"],
                "Sunucu yeniden başladığı için görev kesildi ('interrupted'). "
                "Aynı görevi arayüzden yeniden başlatabilirsiniz.",
            )
            recovered += 1
    return recovered


def aider_file_candidates(workspace: Path, instruction: str, limit: int = 8) -> List[str]:
    """Aider'a sohbet olarak verilecek dosyaları seçer (önce talimatta adı geçenler)."""
    files = collect_workspace_files(workspace)
    mentioned = [p for p in files if p.name and p.name in instruction]
    mentioned_set = set(mentioned)
    rest = sorted(
        (p for p in files if p not in mentioned_set),
        key=lambda p: (len(p.parts), str(p)),
    )
    ordered = mentioned + rest
    return [str(p.relative_to(workspace)) for p in ordered[:limit]]


def parse_plan_steps(plan_text: str, fallback_goal: str) -> List[str]:
    """Baş Ajan çıktısından sıralı adım listesini çıkarır."""
    return [item["title"] for item in parse_commander_todos(plan_text, fallback_goal)]


ROLE_ALIASES = {
    "image": "illustrator", "images": "illustrator", "görsel": "illustrator",
    "gorsel": "illustrator", "görseller": "illustrator", "portrait": "illustrator",
    "portre": "illustrator", "asset": "illustrator", "assets": "illustrator",
    "design": "illustrator", "designer": "illustrator", "art": "illustrator",
    "research": "researcher", "araştırma": "researcher", "arastirma": "researcher",
    "analysis": "researcher", "analiz": "researcher",
    "developer": "coder", "dev": "coder", "engineer": "coder", "mühendis": "coder",
    "kod": "coder", "kodlayıcı": "coder", "frontend": "coder", "backend": "coder",
    "test": "tester", "qa": "tester", "testçi": "tester",
    "review": "verifier", "reviewer": "verifier", "verify": "verifier",
    "kabul": "verifier", "denetim": "verifier",
    "fix": "fixer", "fixer": "fixer", "onarım": "fixer", "düzeltme": "fixer",
}


def _normalize_role(role: str) -> str:
    """Lead'in yazdığı rol adını kanonik ajan rolüne çevirir (image → illustrator)."""
    cleaned = (role or "").strip().lower().strip("[]*` ")
    return ROLE_ALIASES.get(cleaned, cleaned or "coder")


def _balanced_json(text: str, start: int) -> str:
    """`start` konumundaki { veya [ için dengeli JSON parçasını çıkarır."""
    opener = text[start]
    closer = "]" if opener == "[" else "}"
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return ""


def _extract_json_todos(plan_text: str) -> List[Dict[str, str]]:
    """Lead JSON döndürdüyse (array ya da {"todos": [...]}) şemayla ayrıştırır.

    Küçük modeller biçimi sık bozduğu için JSON yalnız ilk denemedir; başarısız
    olursa `parse_commander_todos` satır tabanlı biçime düşer.
    """
    text = plan_text or ""
    candidates = [text]
    candidates.extend(re.findall(r"```(?:json)?\s*(.+?)```", text, re.S))
    for chunk in candidates:
        for match in re.finditer(r"[\[{]", chunk):
            raw = _balanced_json(chunk, match.start())
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            items = data.get("todos") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            todos: List[Dict[str, str]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = str(
                    item.get("title") or item.get("task") or item.get("todo") or ""
                ).strip()
                if len(title) < 4:
                    continue
                todo = {
                    "assigned_to": _normalize_role(
                        str(item.get("role") or item.get("assigned_to") or "coder")
                    ),
                    "title": title,
                    "custom_prompt": str(
                        item.get("prompt") or item.get("custom_prompt") or ""
                    ).strip(),
                }
                # Komutan JSON şablonunda model/bağımlılık belirtebilir; farklı
                # LLM'ler aynı turda farklı TODO'ları üstlenir.
                model = str(item.get("model") or "").strip()
                if model:
                    todo["model"] = model
                depends = item.get("depends_on") or item.get("depends") or []
                if isinstance(depends, list):
                    todo["depends_on"] = [str(d) for d in depends if str(d).strip()]
                todos.append(todo)
            if todos:
                return todos
    return []


WORKER_ROLES = (
    "coder",
    "researcher",
    "illustrator",
    "narrator",
    "mcp",
    "delegate",
    "uncensored",
)

TODO_PLAN_TEMPLATE = """{
  "todos": [
    {
      "role": "coder",
      "title": "Short title (<= 80 chars)",
      "prompt": "Exact, self-contained instructions for the assigned model",
      "model": "optional model id (defaults to the role's configured model)",
      "depends_on": [1]
    }
  ]
}"""


def limit_delegate_todos(
    todos: List[Dict[str, str]], max_delegates: int = 1
) -> List[Dict[str, str]]:
    """Aynı turda açılabilecek [delegate] TODO sayısını sınırlar.

    Alt ajanlar kendi alt ajanlarını açabildiği için sınırsız delegate, görev
    ağacının kartopu gibi büyümesine yol açar. Varsayılan: tur başına 1.
    """
    if max_delegates < 0:
        return todos
    result: List[Dict[str, str]] = []
    used = 0
    for todo in todos:
        if str(todo.get("assigned_to") or "").lower() == "delegate":
            if used >= max_delegates:
                continue
            used += 1
        result.append(todo)
    return result


def parse_commander_todos(plan_text: str, fallback_goal: str) -> List[Dict[str, str]]:
    """Baş Komutan çıktısından TODO listesi çıkarır.

    Önce JSON şeması denenir; olmazsa `[rol] başlık | PROMPT: ...` satır biçimi
    ayrıştırılır. Rol adları kanonikleştirilir (image/portre → illustrator).
    """
    json_todos = _extract_json_todos(plan_text)
    if json_todos:
        return json_todos[:8]

    todos: List[Dict[str, str]] = []
    current_role = "coder"
    for line in plan_text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        header_only = re.match(
            r"^(?:\d+[\.\)]\s*|[-*]\s+)?\*{0,2}\[([a-zA-Z0-9_-]+)\]\*{0,2}(?:\s*\([^)]*\))?:?\s*$",
            cleaned,
        )
        if header_only:
            current_role = _normalize_role(header_only.group(1))
            continue

        m = re.match(
            r"^(?:\d+[\.\)]\s*|[-*]\s+)(?:\*{0,2}\[([a-zA-Z0-9_-]+)\]\*{0,2}\s*)?(.+)$",
            cleaned,
        )
        if m:
            assigned = _normalize_role(m.group(1) or current_role)
            raw_body = m.group(2).strip().strip("*")
            if len(raw_body) < 6 or raw_body.startswith("```"):
                continue
            custom_prompt = ""
            title = raw_body
            mcp_idx = raw_body.lower().find("| mcp:")
            if mcp_idx >= 0:
                title = raw_body[:mcp_idx].strip().strip("*")
                custom_prompt = "MCP: " + raw_body[mcp_idx + 6 :].strip()
            elif "| PROMPT:" in raw_body:
                parts = raw_body.split("| PROMPT:", 1)
                title = parts[0].strip().strip("*")
                custom_prompt = parts[1].strip()
            elif "| prompt:" in raw_body.lower():
                idx = raw_body.lower().index("| prompt:")
                title = raw_body[:idx].strip().strip("*")
                custom_prompt = raw_body[idx + 9 :].strip()
            if len(title) >= 4:
                todos.append({"assigned_to": assigned, "title": title, "custom_prompt": custom_prompt})
    return todos[:8] if todos else [{"assigned_to": "coder", "title": fallback_goal, "custom_prompt": ""}]


# Görsel üretimi gerektiren hedefleri tanıyan işaretler. Kural: "portre",
# "görsel" gibi yalnız nesne adları yetmez — üretim niyeti açık olmalı.
# Aksi halde "portrait orientation" (ekran yönü) gibi ifadeler ESP32/panel
# projelerinde yanlışlıkla T2I TODO'su enjekte ettirir.
_IMAGE_GENERATION_MARKERS = (
    "illustrator", "text-to-image", "text to image", "t2i",
    "image generation", "image generator", "generate image", "generate images",
    "images generated", "generated images", "generate a portrait", "generate portraits",
    "görsel üret", "gorsel uret", "görsel üretim", "gorsel uretim", "görsel oluştur",
    "görselleri üret", "gorselleri uret", "görsel üretilecek", "fotoğraf üret",
    "resim üret", "portre üret",
)

_IMAGE_NOUNS = (
    "image", "images", "photo", "photos", "portrait", "portraits",
    "görsel", "gorsel", "görseller", "resim", "portre", "fotoğraf", "fotograf",
)
_GENERATION_VERBS = (
    "generate", "generated", "produce", "üret", "uret", "üretilecek", "oluştur", "olustur",
)
_IMAGE_COUNT_RE = re.compile(
    r"\b(\d{1,2})\b[^.\n;]{0,24}?(?:" + "|".join(_IMAGE_NOUNS) + r")",
    re.IGNORECASE,
)

_HAIR = [
    "long chestnut brown hair", "shoulder-length blonde hair", "short black hair",
    "auburn wavy hair", "dark curly hair", "straight light brown hair",
    "a sleek black bob", "honey blonde waves",
]
_EYES = ["hazel eyes", "blue eyes", "dark brown eyes", "green eyes", "gray eyes", "amber eyes"]
_SKIN = ["fair", "light olive", "medium", "tan", "deep brown", "golden"]
_FACE = ["oval", "heart-shaped", "round", "square", "diamond-shaped", "long"]
_BODY = ["slim", "athletic", "curvy", "petite", "tall", "average"]
_OUTFIT = [
    "a tailored beige blazer", "a summer floral dress", "a black turtleneck and trousers",
    "a denim jacket and white tee", "an elegant evening gown", "a knit sweater and jeans",
    "a white button-down shirt", "a leather jacket and midi skirt",
]
_MAKEUP = ["natural", "soft glam", "minimal", "dewy", "classic red lip", "smoky eye"]
_POSE = [
    "standing confidently", "smiling at the camera", "looking over her shoulder",
    "sitting on a stool", "walking outdoors", "leaning against a wall",
]
_BG = [
    "a bright studio", "a city street", "a sunlit park", "a minimalist gray wall",
    "a cafe interior", "a rooftop at golden hour",
]
_LIGHT = [
    "soft key light", "warm golden-hour light", "cool window light",
    "dramatic side light", "even beauty-dish light", "natural daylight",
]


def _goal_needs_local_images(goal: str) -> bool:
    """Hedef gerçekten yerel T2I üretimi istiyor mu?

    Üç yol: açık motor/ajan işareti ("illustrator", "t2i", "görsel üret"),
    "images generated by ..." ifadesi, ya da sayı + görsel adı + üretim fiili.
    Yalnız nesne adı ("portrait", "görsel") yeterli değildir; bu, panel/ESP32
    gibi projelerde "portrait orientation" yüzünden yanlış tetiklenmeyi önler.
    """
    lowered = (goal or "").lower()
    if any(marker in lowered for marker in _IMAGE_GENERATION_MARKERS):
        return True
    has_count = bool(_IMAGE_COUNT_RE.search(lowered))
    has_verb = any(verb in lowered for verb in _GENERATION_VERBS)
    has_noun = any(noun in lowered for noun in _IMAGE_NOUNS)
    return has_count and has_verb and has_noun


def _extract_image_count(goal: str, default: int = 20) -> int:
    """Hedefteki görsel sayısını çıkarır. "ideali/target N" ve "20-24" üst sınırı kazanır."""
    lowered = (goal or "").lower()

    def _clamp(value: int) -> int:
        return max(1, min(48, value))

    for pattern in (
        r"(?:ideali|ideal|hedef|target)\s*[:\-]?\s*(\d{1,2})",
        r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s*(?:distinct|different|farklı|farkli|adet)?\s*"
        r"(?:images|portraits|görsel|gorsel|portre|resim)",
        r"(?:en az|at least|minimum|min\.?)\s*(\d{1,2})",
        r"(\d{1,2})\s*(?:distinct|different|farklı|farkli)?\s*"
        r"(?:images|portraits|görsel|gorsel|portre|resim)",
        r"(\d{1,2})\s*\+",
        r"(\d{1,2})\s*(?:farklı|farkli|distinct|different|adet|tane)",
    ):
        match = re.search(pattern, lowered)
        if not match:
            continue
        try:
            return _clamp(int(match.groups()[-1]))
        except (TypeError, ValueError):
            continue
    return default


def _build_portrait_specs(count: int) -> List[Dict[str, Any]]:
    """Yaş/görünüm çeşitliliği olan, tamamen giyinik yetişkin portre spec'leri.

    Her spec hem prompt'u hem de görselin gerçek niteliklerini taşır; üretim
    anında `.json` sidecar'a yazılır, coder metadata'yı uydurmaz.
    """
    specs: List[Dict[str, Any]] = []
    for i in range(count):
        age = 22 + (i * 7) % 34  # 22..55, her zaman yetişkin
        hair = _HAIR[i % len(_HAIR)]
        eyes = _EYES[i % len(_EYES)]
        skin = _SKIN[i % len(_SKIN)]
        face = _FACE[i % len(_FACE)]
        body = _BODY[i % len(_BODY)]
        outfit = _OUTFIT[i % len(_OUTFIT)]
        makeup = _MAKEUP[i % len(_MAKEUP)]
        pose = _POSE[i % len(_POSE)]
        background = _BG[i % len(_BG)]
        light = _LIGHT[i % len(_LIGHT)]
        prompt = (
            f"professional fashion portrait photograph of a {age} year old adult woman, "
            f"{hair}, {eyes}, {skin} skin, "
            f"{face} face, {body} build, wearing {outfit}, "
            f"{makeup} makeup, {pose}, {background} background, "
            f"{light}, fully clothed, elegant and attractive, photorealistic, "
            "85mm lens, high detail, no text, no watermark"
        )
        specs.append(
            {
                "prompt": prompt,
                "attributes": {
                    "age": age,
                    "adult": True,
                    "gender": "female",
                    "hair": hair,
                    "eyes": eyes,
                    "skin": skin,
                    "face": face,
                    "body": body,
                    "outfit": outfit,
                    "makeup": makeup,
                    "pose": pose,
                    "background": background,
                    "lighting": light,
                    "fully_clothed": True,
                },
            }
        )
    return specs


def _build_portrait_prompts(count: int) -> List[str]:
    """Geriye dönük uyumluluk: yalnız prompt metinlerini döndürür."""
    return [spec["prompt"] for spec in _build_portrait_specs(count)]


def ensure_illustrator_todos(
    todos: List[Dict[str, str]], goal: str, existing_images: int = 0
) -> List[Dict[str, str]]:
    """Görsel gerektiren projede eksik görseller için illustrator TODO'ları ekler.

    Modelin (özellikle küçük yerel modellerin) "önce illustrator" talimatını
    atlaması yaygın; bu durumda coder sahte/placeholder görsel üretmeye çalışıyor.
    Gerçek T2I motoru için TODO'ları motor tarafında garanti ediyoruz.

    `existing_images` workspace'te zaten üretilmiş geçerli görsel sayısıdır:
    yalnız eksik kadar üretim istenir, her turda 20 görsel yeniden üretilmez.
    """
    if not todos:
        return todos
    if not _goal_needs_local_images(goal):
        return todos
    if any(str(t.get("assigned_to", "")).lower() == "illustrator" for t in todos):
        return todos

    count = _extract_image_count(goal)
    missing = max(0, count - max(0, existing_images))

    def _is_generation_todo(title: str) -> bool:
        lowered = (title or "").strip().lower()
        if lowered.startswith(("image", "images", "görsel", "gorsel", "portre", "portrait", "asset")):
            return True
        if "distinct female portraits" in lowered or "20-24 distinct" in lowered:
            return True
        return bool(
            re.search(
                r"^(generate|create|produce)\b.*\b(images?|portraits?|assets?|görsel|portre)",
                lowered,
            )
        )

    # Coder'a bırakılan "görsel üret" TODO'ları her durumda elenir: sahte çıktı
    # üretmesindense TODO hiç atanmasın (görseller zaten varsa referans verilir).
    filtered = [
        t
        for t in todos
        if not (
            str(t.get("assigned_to", "")).lower() == "coder"
            and _is_generation_todo(str(t.get("title", "")))
        )
    ]
    if missing == 0:
        return filtered

    specs = _build_portrait_specs(missing)
    injected: List[Dict[str, str]] = []
    for offset in range(0, len(specs), 6):
        chunk = specs[offset : offset + 6]
        injected.append(
            {
                "assigned_to": "illustrator",
                "title": f"Portre seti {offset // 6 + 1} ({len(chunk)} görsel)",
                # Her satır bir JSON spec: prompt + gerçek nitelikler (sidecar'a yazılır).
                "custom_prompt": "\n".join(json.dumps(spec, ensure_ascii=False) for spec in chunk),
            }
        )
    return injected + filtered


def group_todos_by_model(
    todos: List[Dict[str, object]],
    by_role: Dict[str, AgentStage],
) -> List[tuple[str, str, List[Dict[str, object]]]]:
    """TODO'ları atanan role ve model ID'sine göre gruplar.

    Aynı modelin yapacağı tüm TODO'lar peş peşe tek bir batch'te toplanır;
    böylece 8 GB VRAM'de sürekli model doldur-boşalt yapılmaz.
    """
    buckets: Dict[tuple[str, str, str], List[Dict[str, object]]] = {}
    order: List[tuple[str, str, str]] = []
    for item in todos:
        role = str(item.get("assigned_to") or "coder").lower()
        if role not in by_role or role in ("lead", "tester"):
            role = "coder"
        stage = by_role.get(role) or by_role.get("coder")
        if not stage:
            continue
        # TODO'ya özel model varsa gruplama onu yansıtır; aksi halde rolün
        # gerçek modeli (Aider'ın editör modeli değil) kullanılır.
        effective_model = str(item.get("model") or "").strip() or stage.model
        key = (stage.role, stage.provider, effective_model)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(item)
    return [
        (role, model_id, buckets[(role, provider, model_id)])
        for role, provider, model_id in order
    ]


class TaskBudgetExceeded(RuntimeError):
    """Görev çağrı/süre bütçesi doldu."""


class PipelineEngine:
    """Sıralı, 8 GB VRAM dostu, maliyet-farkındalıklı otonom ajan zinciri motoru.

    Akış:
      1. Repo hazırlığı (GitHub clone / pull + güvenli git başlangıç)
      2. Araştırmacı (researcher) -> kod tabanı analizi
      3. Baş Ajan (lead) -> atomik adım listesi (Kanban)
      4. Her adım için:
         a) Kodlayıcı (coder / Aider)
         b) Tester (deterministik test komutu + doğrulama)
         c) Hata Yöneticisi (fixer) -> test geçmezse kök neden + düzeltme döngüsü
         d) Üst Danışman (advisor / expensive_escalation) -> YALNIZCA üst üste
            `escalate_after_failures` hata sonrası ve `max_calls_per_run` bütçesi içinde
    """

    def __init__(self, config: CoddurConfig, store: TaskStore, memory: Optional[SageMemory] = None):
        self.config = config
        self.store = store
        self.memory = memory or SageMemory(DEFAULT_DATA_DIR / "sage_memory.db")
        self.lmstudio = LMStudioBridge(
            base_url=config.lmstudio.base_url,
            api_key=config.lmstudio.api_key,
        )
        self._cancelled: set[str] = set()
        self._running_procs: Dict[str, asyncio.subprocess.Process] = {}
        # Görev başına çağrı/süre bütçesi (CODDUR_MAX_MODEL_CALLS / CODDUR_MAX_TASK_MINUTES).
        self._task_limits: Dict[str, Dict[str, float]] = {}

    def request_stop(self, task_id: str) -> bool:
        self._cancelled.add(task_id)
        proc = self._running_procs.get(task_id)
        if proc:
            proc.terminate()
        self.store.update_status(task_id, "stopped")
        self.store.append_log(task_id, "Zincir kullanıcı tarafından durduruldu.")
        return True

    async def _log(self, task_id: str, msg: str, on_log: Optional[LogCallback]) -> None:
        self.store.append_log(task_id, msg)
        if on_log:
            await on_log(msg)

    def _check_task_budget(self, task_id: str) -> None:
        """Görev başına model çağrısı ve süre sınırını uygular (sonsuz döngü/kota koruması)."""
        limits = self._task_limits.get(task_id)
        if not limits:
            return
        limits["calls"] += 1
        if limits["calls"] > limits["max_calls"]:
            raise TaskBudgetExceeded(
                f"Görev model çağrısı bütçesi doldu ({int(limits['max_calls'])}). "
                "CODDUR_MAX_MODEL_CALLS ortam değişkeniyle artırılabilir."
            )
        elapsed_min = (time.monotonic() - limits["started"]) / 60.0
        if elapsed_min > limits["max_minutes"]:
            raise TaskBudgetExceeded(
                f"Görev süre bütçesi doldu ({limits['max_minutes']:.0f} dk). "
                "CODDUR_MAX_TASK_MINUTES ortam değişkeniyle artırılabilir."
            )

    def _validate_plan_model(self, stage: Optional[AgentStage], requested: str) -> str:
        """Komutan JSON'unda istenen modeli kayıtlı/mevcut modellere karşı doğrular.

        Küçük modeller "gpt-4" gibi var olmayan kimlikler uydurabildiği için
        bilinmeyen model istekleri sessizce rolün kendi modeline düşer.
        """
        req = (requested or "").strip()
        if not req or stage is None:
            return ""
        if req.lower() == (stage.model or "").lower():
            return req
        provider = self.config.providers.get(stage.provider)
        if provider and provider.default_model and req.lower() == provider.default_model.lower():
            return req
        try:
            if get_model(req):
                return req
        except Exception:
            pass
        return ""

    @staticmethod
    def _fallback_stage(stage: AgentStage) -> Optional[AgentStage]:
        """Aşamanın tanımlı yedek sağlayıcısını (varsa) döndürür; döngüyü engeller."""
        if not stage.fallback_provider or not stage.fallback_model:
            return None
        if stage.fallback_provider == stage.provider and stage.fallback_model == stage.model:
            return None
        return stage.model_copy(
            update={
                "provider": stage.fallback_provider,
                "model": stage.fallback_model,
                "editor_model": stage.fallback_model if stage.role == "coder" else stage.editor_model,
                "label": f"{stage.label} (yedek)",
                "fallback_provider": None,
                "fallback_model": None,
            }
        )

    async def _call_chat_stage(
        self,
        stage: AgentStage,
        user_prompt: str,
        call_counts: Dict[str, int],
        *,
        task_id: str = "",
        project_id: str = "",
        uncensored_fallback: Optional[AgentStage] = None,
        on_log: Optional[LogCallback] = None,
    ) -> str:
        if task_id:
            self._check_task_budget(task_id)
        used = call_counts.get(stage.role, 0)
        if used >= stage.max_calls_per_run:
            raise RuntimeError(
                f"{stage.label} için çağrı bütçesi doldu ({used}/{stage.max_calls_per_run})."
            )

        if stage.provider == "lmstudio" and self.config.lmstudio.auto_vram_swap:
            ok, msg = self.lmstudio.ensure_model_loaded(stage.model, auto_swap=True)
            if not ok:
                raise RuntimeError(msg)

        try:
            provider = resolve_provider(
                self.config,
                stage.provider,
                api_base=stage.api_base,
                api_key_env=stage.api_key_env,
            )
        except ProviderError as exc:
            fallback = self._fallback_stage(stage)
            if fallback is None:
                raise RuntimeError(str(exc)) from exc
            await self._log(
                task_id,
                f"[provider-fallback] {stage.label}: {exc} -> yedek {fallback.provider}/{fallback.model}",
                on_log,
            )
            return await self._call_chat_stage(
                fallback,
                user_prompt,
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=uncensored_fallback,
                on_log=on_log,
            )

        sys_prompt = stage.system_prompt or f"Sen {stage.label} ajanısın."
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ]
        extra_body = {"chat_template_kwargs": {"thinking": False}} if stage.disable_thinking else None

        t0 = time.monotonic()
        try:
            reply = await chat_completion(
                provider,
                model=stage.model,
                messages=messages,
                temperature=0.2,
                max_tokens=stage.max_tokens,
                extra_body=extra_body,
            )
        except ProviderError as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if task_id:
                self.store.record_agent_message(
                    task_id=task_id,
                    project_id=project_id,
                    role=stage.role,
                    label=stage.label,
                    model=stage.model,
                    prompt=user_prompt,
                    response=str(exc),
                    status="error",
                    duration_ms=elapsed_ms,
                    note=f"Sağlayıcı hatası ({provider.label})",
                )
            fallback = self._fallback_stage(stage)
            if fallback is None:
                raise
            await self._log(
                task_id,
                f"[provider-fallback] {stage.label} ({provider.label}/{stage.model}) başarısız: "
                f"{exc} -> yedek {fallback.provider}/{fallback.model}",
                on_log,
            )
            return await self._call_chat_stage(
                fallback,
                user_prompt,
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=uncensored_fallback,
                on_log=on_log,
            )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        call_counts[stage.role] = used + 1

        # Kullanıcı "zincir çalışıyor ama çıktı yok" demesin: her ajan yanıtının
        # kısa bir önizlemesi canlı terminal loglarına da düşsün.
        preview = " ".join(reply.split())[:180]
        if task_id:
            await self._log(
                task_id,
                f"[{stage.role}] yanıt hazır ({len(reply)} karakter): {preview}",
                on_log,
            )

        refusal = detect_refusal(reply)
        if refusal.refused and uncensored_fallback and stage.role != uncensored_fallback.role:
            if task_id:
                self.store.record_agent_message(
                    task_id=task_id,
                    project_id=project_id,
                    role=stage.role,
                    label=stage.label,
                    model=stage.model,
                    prompt=user_prompt,
                    response=reply,
                    status="refused",
                    duration_ms=elapsed_ms,
                    note=f"Sansür/reddetme yakalandı ('{refusal.matched_phrase}') -> {uncensored_fallback.label} devralıyor",
                )
                await self._log(
                    task_id,
                    f"[refusal-fallback] {stage.label} reddetti ('{refusal.matched_phrase}') -> {uncensored_fallback.label} ({uncensored_fallback.model}) devralıyor.",
                    on_log,
                )
            reframe_prompt = (
                f"Önceki ajan ({stage.label} / {stage.model}) şu görevi sansür/politika gerekçesiyle reddetti.\n"
                f"Görevi doğrudan teknik ve eksiksiz olarak çöz (veya sansüre takılmayacak nötr mühendislik planına çevir):\n\n"
                f"{user_prompt}"
            )
            return await self._call_chat_stage(
                uncensored_fallback,
                reframe_prompt,
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=None,
                on_log=on_log,
            )

        if task_id:
            self.store.record_agent_message(
                task_id=task_id,
                project_id=project_id,
                role=stage.role,
                label=stage.label,
                model=stage.model,
                prompt=user_prompt,
                response=reply,
                status="ok",
                duration_ms=elapsed_ms,
            )
        return reply

    def _prepare_workspace(self, workspace: Path, repo_url: str, branch: str) -> str:
        workspace.mkdir(parents=True, exist_ok=True)
        if repo_url.strip():
            if not (workspace / ".git").exists():
                # Boş GitHub repolarında (henüz commit/branch yok) `-b main` hata verir;
                # bu yüzden önce doğrudan klonla, gerekirse branch'e geç.
                res = subprocess.run(
                    ["git", "clone", repo_url.strip(), str(workspace)],
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"Git clone başarısız: {res.stderr.strip()}")
                has_head = subprocess.run(
                    ["git", "-C", str(workspace), "rev-parse", "--verify", "HEAD"],
                    capture_output=True,
                    text=True,
                )
                if has_head.returncode != 0:
                    subprocess.run(
                        ["git", "-C", str(workspace), "checkout", "-B", branch or "main"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    return f"Boş repo klonlandı ve `{branch or 'main'}` dalı hazırlandı: {repo_url}"
                return f"Repo klonlandı: {repo_url}"
            fetch = subprocess.run(["git", "-C", str(workspace), "fetch", "origin", branch or "main"], capture_output=True, text=True)
            if fetch.returncode == 0:
                subprocess.run(["git", "-C", str(workspace), "pull", "--ff-only", "origin", branch or "main"], capture_output=True, text=True)
                return f"Repo güncellendi ({branch or 'main'})"
            return "GitHub erişilemedi veya repo boş; yerel kopyayla devam ediliyor."

        if not (workspace / ".git").exists():
            subprocess.run(["git", "init"], cwd=str(workspace), capture_output=True, check=False)
        return f"Yerel çalışma dizini hazır: {workspace}"

    async def _run_shell_test(self, task_id: str, workspace: Path, test_cmd: str) -> tuple[bool, str]:
        effective_cmd = test_cmd.strip()
        if not effective_cmd or effective_cmd.lower() == "auto":
            effective_cmd = detect_test_command(workspace)
        if not effective_cmd:
            effective_cmd = detect_syntax_check(workspace)
        if not effective_cmd:
            return True, "Bu repo için harici test paketi yok; diff & syntax kontrolüyle devam edildi."
        risk = check_command_safety(effective_cmd)
        if not risk.allowed:
            return False, risk.reason
        proc = await asyncio.create_subprocess_shell(
            effective_cmd,
            cwd=str(workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._running_procs[task_id] = proc
        try:
            out, _ = await proc.communicate()
            text = out.decode("utf-8", errors="replace")
            return proc.returncode == 0, text[-3000:]
        finally:
            self._running_procs.pop(task_id, None)

    async def _run_coder_step(
        self,
        task_id: str,
        workspace: Path,
        coder: AgentStage,
        instruction: str,
        test_cmd: str,
        on_log: Optional[LogCallback],
        *,
        allow_fallback: bool = True,
    ) -> int:
        try:
            provider = resolve_provider(
                self.config,
                coder.provider,
                api_base=coder.api_base,
                api_key_env=coder.api_key_env,
            )
        except ProviderError as exc:
            fallback = self._fallback_stage(coder) if allow_fallback else None
            if fallback is None:
                raise RuntimeError(str(exc)) from exc
            await self._log(
                task_id,
                f"[provider-fallback] {coder.label}: {exc} -> yedek {fallback.provider}/{fallback.model}",
                on_log,
            )
            return await self._run_coder_step(
                task_id, workspace, fallback, instruction, test_cmd, on_log, allow_fallback=False
            )

        engine_mode = (coder.coder_engine or "auto").lower()
        aider_bin = shutil.which("aider")
        use_direct = engine_mode == "direct" or (
            engine_mode == "auto" and (provider.kind != "local" or not aider_bin)
        )

        if use_direct:
            try:
                return await self._run_direct_coder_step(
                    task_id, workspace, coder, instruction, provider, on_log
                )
            except NoFileBlocks as exc:
                # Model kod değişikliği gerekmediğini söyledi ya da formatı tutturamadı.
                # Sağlayıcı hatası değildir; zinciri düşürmeden yalnızca uyar ve devam et.
                await self._log(
                    task_id,
                    f"[coder:direct] Değişiklik üretilmedi ({exc}); TODO yine de tamamlandı sayılıyor, test aşaması doğrulayacak.",
                    on_log,
                )
                return 0
            except ProviderError as exc:
                fallback = self._fallback_stage(coder) if allow_fallback else None
                if fallback is None:
                    raise RuntimeError(str(exc)) from exc
                await self._log(
                    task_id,
                    f"[coder-fallback] {coder.label}: {exc} -> yedek {fallback.provider}/{fallback.model}",
                    on_log,
                )
                return await self._run_coder_step(
                    task_id, workspace, fallback, instruction, test_cmd, on_log, allow_fallback=False
                )

        if not aider_bin:
            raise RuntimeError("`aider` bulunamadı. Kurmak için: uv tool install --python 3.12 aider-chat")

        if provider.is_local and self.config.lmstudio.auto_vram_swap:
            self.lmstudio.ensure_model_loaded(coder.model, auto_swap=True)

        temp_profile = ModelProfile(
            label=coder.label,
            architect_mode=bool(coder.editor_model and coder.editor_model != coder.model),
            architect_model=coder.model,
            editor_model=coder.editor_model or coder.model,
            weak_model=coder.weak_model or "qwen/qwen3-4b-2507",
            provider=coder.provider,
        )
        full_msg = f"{coder.system_prompt.strip()}\n\nGÖREV:\n{instruction}".strip()
        chat_files = aider_file_candidates(workspace, instruction)
        if chat_files:
            await self._log(task_id, f"[coder] Aider sohbetine dosyalar eklendi: {', '.join(chat_files)}", on_log)
        cmd = build_aider_command(
            goal=full_msg,
            profile=temp_profile,
            test_cmd=test_cmd,
            aider_bin=aider_bin,
            api_base=provider.base_url,
            files=chat_files,
        )
        env = build_aider_env(self.config, base_url=provider.base_url, api_key=provider.api_key)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workspace),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._running_procs[task_id] = proc
        t0 = time.monotonic()
        collected: List[str] = []
        try:
            assert proc.stdout is not None
            async for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    collected.append(line)
                    await self._log(task_id, f"[coder] {line}", on_log)
            code = await proc.wait()
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            task_obj = self.store.get_task(task_id)
            proj_id = (task_obj or {}).get("project_id", "")
            self.store.record_agent_message(
                task_id=task_id,
                project_id=proj_id,
                role=coder.role,
                label=coder.label,
                model=coder.editor_model or coder.model,
                prompt=instruction,
                response="\n".join(collected[-80:]) or f"(exit code {code})",
                status="ok" if code == 0 else "error",
                duration_ms=elapsed_ms,
            )
            return code
        finally:
            self._running_procs.pop(task_id, None)

    async def _run_direct_coder_step(
        self,
        task_id: str,
        workspace: Path,
        coder: AgentStage,
        instruction: str,
        provider,
        on_log: Optional[LogCallback],
    ) -> int:
        """Aider olmadan sağlayıcının sohbet uç noktasına doğrudan dosya yazdırır."""
        await self._log(
            task_id,
            f"[coder:direct] {provider.label} / {coder.model} — dosyalar doğrudan API ile düzenleniyor...",
            on_log,
        )
        t0 = time.monotonic()
        reply, written = await direct_edit(
            provider,
            coder.model,
            workspace,
            instruction,
            system_prompt=coder.system_prompt,
            max_tokens=coder.max_tokens,
            disable_thinking=coder.disable_thinking,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if reply.count("```") % 2 != 0:
            await self._log(
                task_id,
                "[coder:direct] UYARI: yanıt token limitinde kesildi; tamamlanan dosyalar yazıldı, "
                "kalan dosyalar bir sonraki turda yeniden istenecek.",
                on_log,
            )
        for rel in written:
            await self._log(task_id, f"[coder:direct] yazıldı → {rel}", on_log)

        task_obj = self.store.get_task(task_id)
        proj_id = (task_obj or {}).get("project_id", "")
        self.store.record_agent_message(
            task_id=task_id,
            project_id=proj_id,
            role=coder.role,
            label=coder.label,
            model=coder.model,
            prompt=instruction,
            response=clip_text(reply, 6000),
            status="ok",
            duration_ms=elapsed_ms,
        )
        return 0

    @staticmethod
    def _split_image_prompts(title: str, custom_prompt: str) -> List[str]:
        """Bir [illustrator] TODO'sundan tek veya çoklu görsel promptu çıkarır.

        Çoklu görsel için satır sonu veya `||` / `;;` ayırıcısı kullanılabilir.
        """
        raw = (custom_prompt or "").strip()
        if not raw:
            return [title.strip()] if title.strip() else []
        prompts: List[str] = []
        for line in raw.splitlines():
            for chunk in re.split(r"\s*(?:\|\||;;)\s*", line):
                cleaned = re.sub(r"^\d+[\.\)]\s*", "", chunk.strip().lstrip("-*• ").strip())
                if len(cleaned) >= 6:
                    prompts.append(cleaned)
        return prompts or [raw]

    @staticmethod
    def _image_mode_for(text: str) -> str:
        """Metinde +18/sansürsüz izleri varsa sansürsüz model modunu seçer."""
        lowered = (text or "").lower()
        markers = (
            "sansürsüz", "sansursuz", "uncensored", "+18", "18+", "nsfw", "nude",
            "naked", "explicit", "çıplak", "ciplak", "erotik", "erotic", "porn",
        )
        return "uncensored" if any(m in lowered for m in markers) else "normal"

    @staticmethod
    def _parse_asset_specs(title: str, custom_prompt: str) -> List[Dict[str, Any]]:
        """TODO'dan görsel spec'lerini çıkarır.

        İki biçim desteklenir: düz metin promptları (satır / `||` / `;;`) ve satır
        başına JSON spec (`{"prompt": "...", "attributes": {...}}`). JSON spec'ler
        nitelikleri taşır; üretim anında `.json` sidecar'a yazılıp coder'a verilir.
        """
        raw = (custom_prompt or "").strip()
        specs: List[Dict[str, Any]] = []
        plain_lines: List[str] = []
        for line in raw.splitlines():
            cleaned = line.strip().lstrip("-*• ").strip()
            if not cleaned:
                continue
            if cleaned.startswith("{"):
                try:
                    obj = json.loads(cleaned)
                except (json.JSONDecodeError, ValueError):
                    obj = None
                if isinstance(obj, dict) and str(obj.get("prompt") or "").strip():
                    attributes = obj.get("attributes")
                    specs.append(
                        {
                            "prompt": str(obj["prompt"]).strip(),
                            "attributes": attributes if isinstance(attributes, dict) else {},
                        }
                    )
                    continue
            plain_lines.append(cleaned)
        if plain_lines:
            for prompt in PipelineEngine._split_image_prompts(title, "\n".join(plain_lines)):
                specs.append({"prompt": prompt, "attributes": {}})
        if not specs and title.strip():
            specs.append({"prompt": title.strip(), "attributes": {}})
        return specs

    async def _run_image_step(
        self,
        task_id: str,
        workspace: Path,
        stage: AgentStage,
        step: Dict[str, object],
        on_log: Optional[LogCallback],
    ) -> List[str]:
        """[illustrator] TODO'sunu yerel T2I motoruyla çalıştırır (çoklu görsel desteği)."""
        title = str(step.get("title") or "")
        custom = str(step.get("custom_prompt") or "")
        specs = self._parse_asset_specs(title, custom)[:6]
        mode = self._image_mode_for(f"{title}\n{custom}")
        out_dir = workspace / "assets" / "generated"
        produced: List[str] = []

        await self._log(task_id, f"[illustrator] {len(specs)} görsel isteniyor (mod: {mode})...", on_log)
        for i, spec in enumerate(specs, 1):
            prompt = str(spec.get("prompt") or "")
            try:
                result = await asyncio.to_thread(
                    generate_image,
                    prompt,
                    mode,
                    1024,
                    1024,
                    "",
                    out_dir,
                    i == 1,
                    None,
                )
            except Exception as exc:
                await self._log(task_id, f"[illustrator] {i}/{len(specs)} üretilemedi: {exc}", on_log)
                continue

            path = Path(str(result.get("path") or ""))
            ok, reason = validate_image(path, min_width=128, min_height=128, min_bytes=2048)
            if not ok:
                await self._log(
                    task_id,
                    f"[illustrator] {i}/{len(specs)} geçersiz çıktı ({reason}): {path.name or '?'}",
                    on_log,
                )
                try:
                    path.unlink()
                except OSError:
                    pass
                continue

            sidecar = write_sidecar(
                path,
                prompt=prompt,
                model=str(result.get("model") or ""),
                mode=mode,
                attributes=spec.get("attributes") or {},
                task_id=task_id,
                todo=title,
                root=workspace,
            )
            try:
                rel = str(path.resolve().relative_to(workspace.resolve()))
            except ValueError:
                rel = str(path)
            produced.append(rel)
            await self._log(
                task_id,
                f"[illustrator] {i}/{len(specs)} üretildi ({result.get('model')} • {mode}): {rel}"
                + (f" (+{sidecar.name})" if sidecar else ""),
                on_log,
            )

        if not produced:
            raise RuntimeError("Hiç görsel üretilemedi (motor/model/PC erişimi veya güvenlik engeli).")

        task_obj = self.store.get_task(task_id) or {}
        self.store.record_agent_message(
            task_id=task_id,
            project_id=task_obj.get("project_id", ""),
            role=stage.role,
            label=stage.label,
            model=stage.model,
            prompt=custom or title,
            response="\n".join(produced),
            status="ok",
        )
        return produced

    async def _run_mcp_step(
        self, task_id: str, step: Dict[str, object], on_log: Optional[LogCallback]
    ) -> str:
        """`MCP: sunucu/araç {json}` biçimindeki TODO'yu gerçek bir MCP çağrısına dönüştürür."""
        raw = str(step.get("custom_prompt") or "")
        match = re.match(
            r"MCP:\s*([A-Za-z0-9_.-]+)\s*/\s*([A-Za-z0-9_.-]+)\s*(\{.*\})?",
            raw,
            re.S,
        )
        if not match:
            raise RuntimeError(
                'MCP TODO formatı geçersiz. Beklenen: MCP: sunucu/araç {"arg": "değer"}'
            )
        server_name, tool_name, args_raw = match.group(1), match.group(2), match.group(3)
        try:
            args = json.loads(args_raw) if args_raw else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"MCP araç argümanları geçersiz JSON: {exc}") from exc

        cfg = load_mcp_servers().get(server_name)
        if not cfg:
            raise RuntimeError(f"MCP sunucusu tanımlı değil: {server_name} (config/mcp_servers.yaml)")
        if cfg.get("enabled", True) is False:
            raise RuntimeError(f"MCP sunucusu kapalı: {server_name}")

        await self._log(task_id, f"[mcp] {server_name}/{tool_name} çağrılıyor...", on_log)
        async with MCPStdioClient(
            str(cfg.get("command")),
            [str(a) for a in (cfg.get("args") or [])],
            timeout=float(cfg.get("timeout") or 90.0),
        ) as client:
            result = await client.call_tool(tool_name, args)

        preview = " ".join(result.split())[:300]
        await self._log(task_id, f"[mcp] yanıt ({len(result)} karakter): {preview}", on_log)
        task_obj = self.store.get_task(task_id) or {}
        self.store.record_agent_message(
            task_id=task_id,
            project_id=task_obj.get("project_id", ""),
            role="mcp",
            label=f"MCP: {server_name}/{tool_name}",
            model=f"{server_name}/{tool_name}",
            prompt=json.dumps(args, ensure_ascii=False)[:2000],
            response=result,
            status="ok",
        )
        return result

    def _roster_block(self, project_key: str, role: str, limit: int = 4) -> str:
        """Rolün önceki görevlerden öğrendiklerini prompta ekler (self-improving roster)."""
        try:
            items = self.store.recall_role(project_key, role, limit=limit)
        except Exception:
            return ""
        if not items:
            return ""
        lines = [f"- ({int(i.get('score') or 1)}x) {i.get('lesson', '')}" for i in items]
        return (
            f"\n\nROSTER LEARNINGS for `{role}` (from previous tasks in this project; apply only if relevant):\n"
            + "\n".join(lines)
        )

    def _format_mailbox(self, task_id: str) -> str:
        """Baş Komutan için okunmamış ajan mesajlarını biçimlendirir ve okundu işaretler."""
        try:
            items = self.store.list_mail(task_id, recipient="lead", unread_only=True, limit=5)
        except Exception:
            return ""
        if not items:
            return ""
        for item in items:
            self.store.mark_mail_read(int(item["id"]))
        lines = [
            f"- FROM {m['sender']} [{m['subject']}]: {str(m['body'])[:700]}" for m in items
        ]
        return "\n\nAGENT MAILBOX (unread messages):\n" + "\n".join(lines)

    async def _run_delegate_step(
        self,
        task_id: str,
        workspace: Path,
        stage: AgentStage,
        step: Dict[str, object],
        on_log: Optional[LogCallback],
    ) -> str:
        """[delegate] TODO'sunu kendi worktree'si ve bütçesi olan bir alt ajana devreder."""
        parent = self.store.get_task(task_id) or {}
        meta = parent.get("metadata") or {}
        depth = int(meta.get("delegation_depth") or 0)
        max_depth = int(os.environ.get("CODDUR_MAX_DELEGATION_DEPTH", "1"))
        if depth >= max_depth:
            raise RuntimeError(f"Alt ajan derinliği sınırı aşıldı ({max_depth}).")

        sub_goal = str(step.get("custom_prompt") or step.get("title") or "").strip()
        if not sub_goal:
            raise RuntimeError("Delegate TODO'su boş hedef içeriyor.")

        # Alt ajan ana dala değil bu görevin worktree'sine yazsın; sonuç ebeveyne birleşir.
        if (workspace / ".git").exists():
            _git(
                workspace, "add", "-A", "--", ".",
                ":(exclude)node_modules", ":(exclude)__pycache__", ":(exclude).venv",
                timeout=60,
            )
            _git(workspace, "commit", "-m", f"coddur: delegate öncesi ara commit ({task_id})", timeout=60)

        child = self.store.create_task(
            goal=sub_goal,
            profile=parent.get("profile") or self.config.default_profile,
            workspace=str(workspace),
            test_cmd=parent.get("test_cmd") or "auto",
            project_id=parent.get("project_id") or "",
            metadata={
                "mode": meta.get("mode", "pipeline"),
                "repo_url": meta.get("repo_url", ""),
                "pipeline": meta.get("pipeline") or [],
                "parent_task_id": task_id,
                "delegation_depth": depth + 1,
                "auto_start_app": False,
                "test_notes": meta.get("test_notes", ""),
            },
        )
        await self._log(
            task_id,
            f"[delegate] Alt ajan başlatıldı: {child['id']} (derinlik {depth + 1}) → {sub_goal[:120]}",
            on_log,
        )

        async def child_log(line: str, _child_id: str = child["id"]) -> None:
            if on_log:
                await on_log(f"[alt {_child_id}] {line}")

        status = await self.run_pipeline_task(child["id"], on_log=child_log)

        child_final = self.store.get_task(child["id"]) or {}
        steps = child_final.get("steps") or []
        done_count = sum(1 for s in steps if s.get("done") or s.get("status") == "done")
        summary = f"Alt ajan {child['id']}: {status} • {done_count}/{len(steps)} TODO tamam."
        detail_lines = [
            f"- #{s.get('index')} [{s.get('status')}] {str(s.get('title'))[:80]} → {s.get('proof') or '(kanıt yok)'}"
            for s in steps[-12:]
        ]
        body = summary + ("\n" + "\n".join(detail_lines) if detail_lines else "")
        self.store.send_mail(
            task_id=task_id,
            sender=f"delegate:{child['id']}",
            recipient="lead",
            subject=f"Alt görev sonucu: {sub_goal[:80]}",
            body=body,
        )
        task_obj = self.store.get_task(task_id) or {}
        self.store.record_agent_message(
            task_id=task_id,
            project_id=task_obj.get("project_id", ""),
            role="mail",
            label=f"Alt Ajan Mesajı ({stage.label})",
            model=child["id"],
            prompt=sub_goal,
            response=body,
            status="ok" if status == "completed" else "error",
        )
        if status != "completed":
            raise RuntimeError(f"Alt ajan tamamlanamadı: {summary}")
        return summary

    async def _project_acceptance(
        self,
        lead_stage: Optional[AgentStage],
        brief: str,
        run_dir: Path,
        test_out: str,
        completed_titles: List[str],
        call_counts: Dict[str, int],
        task_id: str,
        project_id: str,
        uncensored_fallback: Optional[AgentStage],
        on_log: Optional[LogCallback],
    ) -> Tuple[bool, str]:
        """Proje gereklilikleri gerçekten karşılandı mı? Baş Komutan hakem olarak yanıtlar."""
        if not brief.strip() or lead_stage is None:
            return True, ""

        diff_stat = ""
        try:
            diff_stat = subprocess.run(
                ["git", "-C", str(run_dir), "diff", "--stat", "HEAD"],
                capture_output=True, text=True, timeout=20,
            ).stdout[-2000:]
        except Exception:
            pass

        files = [str(p.relative_to(run_dir)) for p in collect_workspace_files(run_dir)][:120]
        asset_exts = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".mp4"}
        try:
            assets = [
                str(p.relative_to(run_dir))
                for p in sorted(run_dir.rglob("*"))
                if p.is_file() and p.suffix.lower() in asset_exts
            ][:40]
        except Exception:
            assets = []
        done = "\n".join(f"- [DONE] {t}" for t in completed_titles[-20:]) or "(none)"

        reviewer = lead_stage.model_copy(
            update={
                "role": "acceptance",
                "label": "Kabul Hakemi (Proje Gereklilikleri)",
                "max_calls_per_run": 10,
                "system_prompt": (
                    "You are a strict but fair software acceptance reviewer. You verify whether a delivered "
                    "workspace satisfies the project requirements. Base your decision only on the evidence given."
                ),
            }
        )
        prompt = (
            "PROJECT REQUIREMENTS (all must be satisfied):\n"
            f"{brief[:6000]}\n\n"
            "DELIVERED WORK (completed TODOs):\n"
            f"{done}\n\n"
            "TEST RESULT (tail):\n"
            f"{test_out[-2500:]}\n\n"
            "CHANGED FILES (git diff --stat):\n"
            f"{diff_stat or '(no git diff)'}\n\n"
            "WORKSPACE FILES:\n"
            f"{chr(10).join(files)}\n\n"
            "GENERATED MEDIA ASSETS (images etc.):\n"
            f"{chr(10).join(assets) or '(none)'}\n\n"
            "Decide whether the requirements are fully met. Reply with EXACTLY one of:\n"
            "ACCEPTED\n"
            "GAPS: <short bullet list of concrete missing or incorrect items>"
        )
        try:
            reply = await self._call_chat_stage(
                reviewer,
                prompt,
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=uncensored_fallback,
                on_log=on_log,
            )
        except Exception as exc:
            await self._log(task_id, f"[acceptance] Hakem çağrısı başarısız ({exc}); test sonucu yeterli sayıldı.", on_log)
            return True, ""

        upper = reply.upper()
        negative = any(
            key in upper
            for key in ("GAPS", "GAP:", "MISSING", "NOT SATISFIED", "INCOMPLETE", "EKSİK", "EKSIK", "YETERSİZ")
        )
        if negative:
            return False, reply
        return True, reply

    async def _independent_verification(
        self,
        verifier: AgentStage,
        working_goal: str,
        requirements_block: str,
        run_dir: Path,
        test_out: str,
        call_counts: Dict[str, int],
        task_id: str,
        project_id: str,
        uncensored_stage: Optional[AgentStage],
        on_log: Optional[LogCallback],
    ) -> Tuple[bool, str]:
        """Yazan modelden bağımsız bir ajan diff'i onayladı mı? (Tribunal/assure deseni)"""
        diff_text = subprocess.run(
            ["git", "-C", str(run_dir), "diff", "--stat", "HEAD"],
            capture_output=True, text=True, timeout=20,
        ).stdout[-2000:]
        status_text = _git(run_dir, "status", "--porcelain", timeout=15).stdout[-2000:]
        try:
            verdict = await self._call_chat_stage(
                verifier,
                f"Task goal:\n{working_goal}{requirements_block}\n\n"
                f"Diff stat:\n{diff_text or '(no committed diff)'}\n\n"
                f"Working tree:\n{status_text or '(clean)'}\n\n"
                f"Test result:\n{test_out[-1500:]}\n\n"
                "Check whether the delivered changes actually satisfy the goal. "
                "Reply exactly VERIFIED or ISSUES: <bullets>.",
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=uncensored_stage,
                on_log=on_log,
            )
        except Exception as exc:
            await self._log(
                task_id,
                f"[verifier] Doğrulayıcı çağrılamadı ({exc}); test kanıtıyla devam ediliyor.",
                on_log,
            )
            return True, ""
        upper = verdict.upper()
        if "ISSUES" in upper or "GAPS" in upper:
            await self._log(task_id, f"[verifier] İtiraz: {verdict[:500]}", on_log)
            return False, verdict
        await self._log(task_id, "[verifier] Değişiklikler bağımsız doğrulayıcı tarafından onaylandı.", on_log)
        return True, verdict

    async def _translate_goal_to_english(
        self,
        goal: str,
        by_role: Dict[str, AgentStage],
        call_counts: Dict[str, int],
        task_id: str,
        project_id: str,
        on_log: Optional[LogCallback],
    ) -> str:
        """Türkçe veya karma hedefleri yerel modellerin en yüksek verimi için teknik İngilizceye çevirir."""
        # Zaten saf ASCII/İngilizce görünüyorsa ve Türkçe karakter/kelime yoksa çeviriyi atla
        tr_chars = set("çğıöşüÇĞİÖŞÜ")
        tr_words = ("istiyorum", "olsun", "yap", "ekle", "tasarla", "araştır", "kullan", "sitesi", "sitem", "oluştur")
        lower = goal.lower()
        looks_turkish = any(c in tr_chars for c in goal) or any(w in lower for w in tr_words)
        if not looks_turkish:
            return goal

        base_stage = by_role.get("tester") or by_role.get("researcher") or by_role.get("coder")
        translator_stage = AgentStage(
            role="translator",
            label="Çevirmen (TR → EN)",
            enabled=True,
            provider=base_stage.provider if base_stage else "lmstudio",
            model=base_stage.model if base_stage else "qwen/qwen3-4b-2507",
            fallback_provider=base_stage.fallback_provider if base_stage else None,
            fallback_model=base_stage.fallback_model if base_stage else None,
            max_calls_per_run=3,
            system_prompt=(
                "You are a precise technical translator. Translate the user's Turkish software or research goal "
                "into clear, unambiguous English engineering instructions for AI coding/research agents. "
                "If the user wants end-user UI text or final report prose to be in Turkish, explicitly state "
                "'Keep all visible UI copy / final user-facing text in Turkish.' Output ONLY the English prompt."
            ),
        )
        try:
            en_goal = await self._call_chat_stage(
                translator_stage,
                f"Translate this goal to English for our agent pipeline:\n\n{goal}",
                call_counts,
                task_id=task_id,
                project_id=project_id,
                uncensored_fallback=by_role.get("uncensored"),
                on_log=on_log,
            )
            cleaned = en_goal.strip()
            if cleaned:
                await self._log(task_id, f"[translator] TR → EN çevrildi: {cleaned[:160]}", on_log)
                return cleaned
        except Exception as exc:
            await self._log(task_id, f"[translator] Çeviri atlandı ({exc}); orijinal hedef kullanılıyor.", on_log)
        return goal

    async def _gather_live_docs(
        self,
        task_id: str,
        workspace: Path,
        goal: str,
        on_log: Optional[LogCallback],
    ) -> str:
        """Projede kullanılan kütüphaneler için MCP (Context7) üzerinden güncel doküman çeker."""
        hints = library_hints(workspace, goal)
        if not hints:
            return ""
        await self._log(
            task_id,
            f"[docs] Güncel kütüphane dokümanı sorgulanıyor (MCP/Context7): {', '.join(hints)}",
            on_log,
        )
        from coddur.mcp_client import gather_library_docs

        block = await gather_library_docs([(lib, goal) for lib in hints])
        if not block:
            await self._log(
                task_id,
                "[docs] MCP doküman servisi yanıt vermedi; proje haritasıyla devam ediliyor.",
                on_log,
            )
            return ""
        try:
            docs_dir = workspace / ".coddur"
            docs_dir.mkdir(parents=True, exist_ok=True)
            (docs_dir / "LIVE_DOCS.md").write_text(block, encoding="utf-8")
        except OSError:
            pass
        await self._log(
            task_id,
            f"[docs] {len(block)} karakter güncel doküman alındı → .coddur/LIVE_DOCS.md",
            on_log,
        )
        return (
            "\n\nLIVE LIBRARY DOCS (current upstream documentation; prefer over memory):\n"
            + block
            + "\n"
        )

    async def _skills_for(
        self, task_id: str, query: str, role: str, on_log: Optional[LogCallback]
    ) -> str:
        """Göreve uygun SKILL.md gövdesini seçip prompta eklenecek bloğa çevirir."""
        try:
            cfg = load_skills_config()
            if not cfg.get("enabled", True):
                return ""
            allow_by_role = cfg.get("role_allowlist") or {}
            allowlist = allow_by_role.get(role) if isinstance(allow_by_role, dict) else None
            picked = select_skills(
                query,
                role=role,
                limit=int(cfg.get("max_skills_per_step", 2)),
                max_chars=int(cfg.get("max_chars", 3500)),
                dirs=cfg.get("dirs"),
                allowlist=allowlist if isinstance(allowlist, list) else None,
                blocklist=cfg.get("blocklist") if isinstance(cfg.get("blocklist"), list) else None,
            )
        except Exception as exc:
            await self._log(task_id, f"[skills] yüklenemedi: {exc}", on_log)
            return ""
        if not picked:
            return ""
        await self._log(
            task_id, f"[skills] {role}: {', '.join(s['name'] for s in picked)} yüklendi.", on_log
        )
        return format_skills_block(picked)

    def _write_task_report(
        self,
        task: Dict[str, Any],
        workspace: Path,
        run_dir: Path,
        base_sha: str,
        completed_titles: List[str],
        last_test_output: str,
        last_report: str,
    ) -> Optional[Path]:
        """Görev bitince kalıcı bir Markdown raporu üretir (Savaş Odası'na da düşer)."""
        task_id = str(task["id"])
        fresh = self.store.get_task(task_id) or task
        status = str(fresh.get("status", "unknown"))
        if not run_dir.exists():
            run_dir = workspace
        workspace.mkdir(parents=True, exist_ok=True)
        head = git_head(run_dir)
        commits = ""
        diff_stat = ""
        if base_sha and head and head != base_sha:
            commits = _git(run_dir, "log", "--oneline", f"{base_sha}..{head}", timeout=15).stdout.strip()
            diff_stat = _git(run_dir, "diff", "--stat", base_sha, head, timeout=15).stdout.strip()
        dirty = _git(run_dir, "status", "--porcelain", timeout=15).stdout.strip()
        journal_ok = self.store.verify_journal(task_id)
        journal_head = self.store.journal_head(task_id)

        todo_lines = [f"- [x] {t}" for t in completed_titles] or ["- (henüz yok)"]
        steps = fresh.get("steps") or []
        proof_lines = [
            f"- #{s.get('index')} [{s.get('status')}] {str(s.get('title'))[:80]} → {s.get('proof') or '(kanıt yok)'}"
            for s in steps[-40:]
        ] or ["- (TODO yok)"]
        lines: List[str] = [
            "# Coddur Görev Raporu",
            "",
            f"- **Görev:** `{task_id}`",
            f"- **Durum:** `{status}`",
            f"- **Hedef:** {task.get('goal', '')}",
            f"- **Çalışma dizini:** `{workspace}`",
            f"- **Görev dizini:** `{run_dir}`",
            f"- **Taban commit:** `{base_sha or '(yok)'}`",
            f"- **Son commit:** `{head or '(yok)'}`",
            f"- **Rapor zamanı:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            "## Tamamlanan TODO'lar",
            *todo_lines,
            "",
            "## TODO Kanıtları",
            *proof_lines,
            "",
            "## Değişiklikler (commit'ler)",
            "```text",
            commits or "(yeni commit yok)",
            "```",
            "",
            "## Diff özeti",
            "```text",
            diff_stat or "(diff yok)",
            "```",
            "",
            "## Commit edilmemiş / yeni dosyalar",
            "```text",
            dirty or "(temiz)",
            "```",
            "",
            "## Son test çıktısı",
            "```text",
            clip_text(last_test_output or "(test çalışmadı)", 4000),
            "```",
            "",
            "## Son ajan raporu",
            "```text",
            (last_report or "(yok)")[:4000],
            "```",
            "",
            "## Denetim Günlüğü (Journal)",
            f"- Hash zinciri doğrulaması: {'OK' if journal_ok else 'BOZUK'}",
            f"- Son hash: `{journal_head or '(yok)'}`",
            "",
        ]
        content = "\n".join(lines)

        report_dir = workspace / ".coddur" / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{task_id}.md"
        report_path.write_text(content, encoding="utf-8")

        try:
            self.store.record_agent_message(
                task_id=task_id,
                project_id=str(task.get("project_id", "")),
                role="report",
                label="Nihai Görev Raporu",
                model="coddur",
                prompt="Görev sonu otomatik rapor",
                response=content,
                status="ok",
            )
        except Exception:
            pass
        return report_path

    async def run_pipeline_task(
        self,
        task_id: str,
        on_log: Optional[LogCallback] = None,
    ) -> str:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"Görev bulunamadı: {task_id}")

        project = self.store.get_project(task["project_id"]) if task.get("project_id") else None
        project_brief = (
            (project.get("brief") if project else "")
            or task.get("metadata", {}).get("brief", "")
            or ""
        ).strip()
        requirements_block = (
            "\n\nPROJECT REQUIREMENTS (the final deliverable must satisfy ALL of these):\n"
            f"{project_brief[:6000]}\n"
            if project_brief
            else ""
        )
        test_notes = (
            (project.get("test_notes") if project else "")
            or task.get("metadata", {}).get("test_notes", "")
            or ""
        ).strip()
        test_notes_block = (
            "\n\nMANUAL TEST INSTRUCTIONS (the user will verify these too):\n"
            f"{test_notes[:4000]}\n"
            if test_notes
            else ""
        )
        requirements_block += test_notes_block
        raw_pipeline = (project["pipeline"] if project else None) or task.get("metadata", {}).get("pipeline")
        stages = merge_pipeline_with_defaults(raw_pipeline)
        by_role = {s.role: s for s in stages if s.enabled}
        task_mode = str(task.get("metadata", {}).get("mode", "pipeline"))

        workspace = Path(task["workspace"]).expanduser().resolve()
        repo_url = (project["repo_url"] if project else "") or task.get("metadata", {}).get("repo_url", "")
        branch = (project["branch"] if project else "main") or "main"
        # Proje test komutu, görev "auto" bırakıldığında kaybolmasın: proje ayarı
        # otomatik algılamadan daha özgüldür (ör. pytest komutu).
        task_test_cmd = str(task.get("test_cmd") or "").strip()
        project_test_cmd = str((project or {}).get("test_cmd") or "").strip()
        if not task_test_cmd or task_test_cmd.lower() == "auto":
            test_cmd = project_test_cmd or task_test_cmd or "auto"
        else:
            test_cmd = task_test_cmd
        max_fix_cycles = int(project["max_fix_cycles"]) if project else 4
        call_counts: Dict[str, int] = {}
        self._task_limits[task_id] = {
            "started": time.monotonic(),
            "calls": 0,
            "max_calls": float(os.environ.get("CODDUR_MAX_MODEL_CALLS", "200")),
            "max_minutes": float(os.environ.get("CODDUR_MAX_TASK_MINUTES", "300")),
        }
        self.store.append_journal(
            task_id,
            "task.started",
            json.dumps({"goal": task["goal"][:800], "mode": task_mode}, ensure_ascii=False),
        )

        self.store.update_status(task_id, "running", current_stage="setup")
        active_wt: Optional[TaskWorktree] = None
        run_dir = workspace
        base_sha = ""
        base_status: set[str] = set()
        last_report = ""
        last_test_output = ""
        all_completed_titles: List[str] = []
        try:
            proj_id = task.get("project_id", "")
            working_goal = await self._translate_goal_to_english(
                task["goal"], by_role, call_counts, task_id, proj_id, on_log
            )

            # --- ARAŞTIRMA & RAPOR MODU (Kodlama / Aider olmadan saf çoklu ajan orkestrasyonu) ---
            if task_mode == "research":
                workspace.mkdir(parents=True, exist_ok=True)
                ensure_directives(
                    workspace,
                    (project["name"] if project else workspace.name),
                    project_brief,
                )
                directives_block = load_directives(workspace)
                docs_block = await self._gather_live_docs(task_id, workspace, working_goal, on_log)
                project_key = task.get("project_id") or workspace.name
                uncensored_stage = by_role.get("uncensored")
                sage_block = self.memory.format_recall_block(project_key, working_goal, limit=5)

                # 1. Araştırmacı
                research_out = ""
                if "researcher" in by_role:
                    self.store.update_status(task_id, "running", current_stage="research:researcher")
                    await self._log(task_id, f"[research] Researcher running ({by_role['researcher'].model})...", on_log)
                    research_out = await self._call_chat_stage(
                        by_role["researcher"],
                        f"Research Goal:\n{working_goal}{docs_block}\n\n{sage_block}{directives_block}"
                        + await self._skills_for(task_id, working_goal, "researcher", on_log),
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )

                # 2. Baş Komutan alt araştırma başlıklarını (TODO) çıkarır
                todos = [{"assigned_to": "researcher", "title": working_goal}]
                if "lead" in by_role:
                    self.store.update_status(task_id, "running", current_stage="research:lead")
                    await self._log(task_id, f"[research] Commander planning subtopics ({by_role['lead'].model})...", on_log)
                    plan_text = await self._call_chat_stage(
                        by_role["lead"],
                        f"Research Goal:\n{working_goal}{docs_block[:4000]}\n\nInitial Findings:\n{research_out}\n\n"
                        "Break this into 3-5 deep research subtopics (`1. [researcher] ...`, `2. [uncensored] ...`).",
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )
                    todos = parse_commander_todos(plan_text, working_goal)

                steps_state = [
                    {"index": i + 1, "title": t["title"], "assigned_to": t["assigned_to"], "status": "pending", "attempts": 1}
                    for i, t in enumerate(todos)
                ]
                self.store.set_steps(task_id, steps_state)

                # 3. Her alt başlığı atanan uzman modele (model bazlı gruplu) çözdür
                sections: List[str] = []
                for step in steps_state:
                    if task_id in self._cancelled:
                        return "stopped"
                    step["status"] = "running"
                    self.store.set_steps(task_id, steps_state)
                    role_name = str(step["assigned_to"])
                    stage_obj = by_role.get(role_name) or by_role.get("researcher") or by_role.get("lead")
                    if stage_obj:
                        self.store.update_status(task_id, "running", current_stage=f"research:{stage_obj.role}")
                        ans = await self._call_chat_stage(
                            stage_obj,
                            f"Ana Araştırma Konusu: {task['goal']}\nAlt Başlık: {step['title']}\n\nDetaylı, kanıta dayalı analiz yaz.",
                            call_counts,
                            task_id=task_id,
                            project_id=proj_id,
                            uncensored_fallback=uncensored_stage,
                            on_log=on_log,
                        )
                        sections.append(f"## {step['index']}. {step['title']}\n\n{ans}")
                    step["status"] = "done"
                    self.store.set_steps(task_id, steps_state)

                # 4. Son Sentez Raporu (Baş Komutan)
                final_report = "\n\n".join(sections)
                if "lead" in by_role and sections:
                    self.store.update_status(task_id, "running", current_stage="research:synthesis")
                    final_report = await self._call_chat_stage(
                        by_role["lead"],
                        f"Ana Araştırma Konusu: {task['goal']}\n\nAlt Raporlar:\n{final_report[:10000]}\n\n"
                        "Bunları tek bir net, çelişkileri ayıklanmış nihai raporda sentezle.",
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )

                report_path = workspace / f"rapor-{task_id}.md"
                report_path.write_text(final_report, encoding="utf-8")
                self.memory.remember(project_key, "research-report", task["goal"][:120], final_report[:2000], [report_path.name])
                self.store.update_status(task_id, "completed", current_stage="done")
                await self._log(task_id, f"[research] Nihai rapor kaydedildi: {report_path}", on_log)
                return "completed"

            prep_msg = self._prepare_workspace(workspace, repo_url, branch)
            await self._log(task_id, f"[setup] {prep_msg}", on_log)
            ensure_directives(
                workspace,
                (project["name"] if project else workspace.name),
                project_brief,
            )
            await self._log(
                task_id,
                f"[directives] Kalıcı proje direktifleri: {workspace / '.coddur' / 'INSTRUCTIONS.md'}",
                on_log,
            )

            # Agora kalıbı: ana dalı kirletmeden görev için izole git worktree aç
            use_worktree = bool(task.get("metadata", {}).get("use_worktree", True))
            if use_worktree:
                active_wt = create_task_worktree(workspace, task_id)
                run_dir = active_wt.worktree_path
                if active_wt.worktree_path != workspace:
                    await self._log(task_id, f"[worktree] İzole dal açıldı: {active_wt.branch} ({run_dir})", on_log)

            project_key = task.get("project_id") or repo_url or workspace.name
            sage_block = self.memory.format_recall_block(project_key, working_goal, limit=5)
            project_map_md = refresh_project_map(
                run_dir,
                project_name=(project["name"] if project else workspace.name),
                repo_url=repo_url,
                description=(project.get("description", "") if project else ""),
                branch=branch,
            )
            # Taban durumu harita yazıldıktan SONRA al: harita dosyası "ajan çıktısı" sayılmasın.
            base_sha = git_head(run_dir)
            base_status = git_status_entries(run_dir)
            if base_sha:
                await self._log(task_id, f"[worktree] Taban commit: {base_sha[:10]}", on_log)
            docs_block = await self._gather_live_docs(task_id, workspace, working_goal, on_log)

            # Bağımlılıklar bir kez deterministik olarak kurulsun (npm install, uv sync, flutter pub get...).
            prep_cmd = detect_prepare_command(run_dir)
            if prep_cmd:
                await self._log(task_id, f"[prepare] Bağımlılıklar kuruluyor: {prep_cmd}", on_log)
                prep_ok, prep_out = await self._run_shell_test(task_id, run_dir, prep_cmd)
                await self._log(
                    task_id,
                    f"[prepare] {'Tamamlandı' if prep_ok else 'Başarısız'}:\n{prep_out[-800:]}",
                    on_log,
                )

            try:
                image_ready = bool(get_image_status().get("models", {}).get("available"))
            except Exception:
                image_ready = False
            image_capability_note = (
                ""
                if image_ready
                else "\n\nCAPABILITY NOTE: IMAGE GENERATION IS NOT AVAILABLE right now "
                "(no local image model installed / still downloading). Do NOT assign "
                "[illustrator] TODOs this cycle; use text, CSS/SVG or placeholder assets instead "
                "and mention it in the report."
            )
            # Alt ajan zincirinin kartopu gibi büyümesini engelle: varsayılan derinlik 1.
            # Derinlik sınırına ulaşan görevler yeni [delegate] TODO'su açamaz.
            delegation_depth = int(task.get("metadata", {}).get("delegation_depth") or 0)
            max_delegation_depth = int(os.environ.get("CODDUR_MAX_DELEGATION_DEPTH", "1"))
            delegation_note = (
                "\n\nDELEGATION DISABLED: this task is already a delegated sub-task or the "
                "delegation depth limit is reached. Do NOT assign [delegate] TODOs; do the work "
                "directly with your other roles and models."
                if delegation_depth >= max_delegation_depth
                else ""
            )
            await self._log(task_id, "[project-map] `.coddur/PROJECT_MAP.md` güncellendi (kütüphane, yapı & asset haritası).", on_log)
            snapshot = f"{project_map_md}\n\n{_collect_repo_snapshot(run_dir)}"
            if sage_block:
                snapshot = f"{sage_block}\n\n{snapshot}"
                await self._log(task_id, "[sage] Önceki oturumlardan ilgili proje hafızası yüklendi.", on_log)

            # 1. Araştırmacı (yalnızca başlangıçta 1 kez)
            uncensored_stage = by_role.get("uncensored")
            research_notes = ""
            if "researcher" in by_role and task_id not in self._cancelled:
                self.store.update_status(task_id, "running", current_stage="researcher")
                await self._log(task_id, f"[researcher] Analyzing repo ({by_role['researcher'].model})...", on_log)
                research_notes = await self._call_chat_stage(
                    by_role["researcher"],
                    f"Main Goal:\n{working_goal}{requirements_block}\n\nRepository Snapshot:\n{snapshot}{docs_block}",
                    call_counts,
                    task_id=task_id,
                    project_id=proj_id,
                    uncensored_fallback=uncensored_stage,
                    on_log=on_log,
                )
                await self._log(task_id, f"[researcher] Completed ({len(research_notes)} chars).", on_log)

            coder = by_role.get("coder")
            tester_stage = by_role.get("tester")
            verifier = by_role.get("verifier")
            advisor = by_role.get("advisor")
            if not coder:
                raise RuntimeError("Zincirde aktif `coder` aşaması bulunamadı.")

            # 2. Tur Bazlı Ana Coddur (Baş Komutan) -> Model Bazlı Toplu TODO -> Toplu Test & Rapor Döngüsü
            max_cycles = max(2, max_fix_cycles + 2)
            loop_guard = RepetitionGuard(max_consecutive=3)
            last_report = research_notes or snapshot
            consecutive_failures = 0
            no_change_cycles = 0
            coder_steps_run = 0
            master_todos: List[Dict[str, object]] = []
            seen_user_prompt_count = 0

            def _format_live_user_prompts() -> tuple[str, int]:
                items = self.store.get_user_prompts(task_id)
                if not items:
                    return "", 0
                lines = [f"- ({i + 1}) {p.get('prompt', '').strip()}" for i, p in enumerate(items) if p.get("prompt")]
                if not lines:
                    return "", 0
                block = (
                    "\n\nUSER LIVE ADDITIONAL PROMPTS (HIGHEST PRIORITY — APPLY THESE IMMEDIATELY):\n"
                    + "\n".join(lines)
                )
                return block, len(lines)

            cut_escalated = False

            async def _escalate_repeated_failure(reason: str, evidence: str) -> bool:
                """Kısır döngüde bir kez farklı modele danışır; devam edilebilirse True."""
                nonlocal cut_escalated, max_cycles, last_report
                if cut_escalated:
                    return False
                cut_escalated = True
                stage = None
                if advisor and call_counts.get(advisor.role, 0) < advisor.max_calls_per_run:
                    stage = advisor
                elif "fixer" in by_role:
                    stage = by_role["fixer"]
                elif uncensored_stage:
                    stage = uncensored_stage
                if stage is None:
                    return False
                try:
                    advice = await self._call_chat_stage(
                        stage,
                        f"Kısır döngü: {reason}\n\nKanıt:\n{evidence[-3000:]}\n\n"
                        "Aynı çözümü tekrarlama. Kök nedeni farklı bir açıdan teşhis et ve uygulanabilir yeni bir strateji ver.",
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )
                except Exception as exc:
                    await self._log(task_id, f"[loop-guard] Kurtarma danışmanı çağrılamadı: {exc}", on_log)
                    return False
                last_report = f"YENİ STRATEJİ ({stage.label}):\n{advice}"
                max_cycles += 1
                await self._log(
                    task_id,
                    f"[loop-guard] Tekrar tespit edildi; {stage.label} yeni strateji önerdi, zincir bir tur daha deniyor.",
                    on_log,
                )
                return True

            cycle = 0
            while cycle < max_cycles:
                cycle += 1
                if task_id in self._cancelled:
                    return "stopped"

                live_user_block, current_user_prompt_count = _format_live_user_prompts()
                if current_user_prompt_count > seen_user_prompt_count and cycle >= max_cycles:
                    max_cycles += 1
                    await self._log(
                        task_id,
                        f"[tur {cycle}] Yeni kullanıcı talimatı geldi; zincir bir tur daha uzatıldı (limit: {max_cycles}).",
                        on_log,
                    )
                has_new_user_prompt = current_user_prompt_count > seen_user_prompt_count
                # Kullanıcı görev sürerken INSTRUCTIONS.md'yi düzenlerse bir sonraki turda devreye girer.
                directives_block = load_directives(workspace)
                mailbox_block = self._format_mailbox(task_id)
                if has_new_user_prompt:
                    await self._log(
                        task_id,
                        f"[tur {cycle}] Kullanıcının {current_user_prompt_count} ek talimatı Baş Komutan bağlamına enjekte edildi.",
                        on_log,
                    )

                # Faz A: Ana Coddur (Baş Komutan) her ajana özel promptla yeni TODO'ları çıkarır
                todos = [{"assigned_to": "coder", "title": working_goal, "custom_prompt": ""}]
                if "lead" in by_role:
                    self.store.update_status(task_id, "running", current_stage=f"tur-{cycle}:lead")
                    await self._log(
                        task_id,
                        f"[tur {cycle}/{max_cycles} • lead] Commander assigning TODOs ({by_role['lead'].model})...",
                        on_log,
                    )
                    done_summary = (
                        "\n".join(f"- [DONE] {t}" for t in all_completed_titles[-15:])
                        if all_completed_titles
                        else "(none yet)"
                    )
                    lead_prompt = (
                        f"Cycle: {cycle}/{max_cycles}\n"
                        f"Main Goal:\n{working_goal}{requirements_block}{live_user_block}{mailbox_block}\n\n"
                        f"WORKSPACE TREE (single source of truth; read files only when needed):\n"
                        f"{workspace_tree(run_dir)}\n"
                        f"{docs_block[:6000]}"
                        f"{image_capability_note}"
                        f"{delegation_note}"
                        f"\n\n{CONTINUITY_RULES}\n"
                        f"{directives_block}"
                        f"{self._roster_block(project_key, 'lead')}\n\n"
                        f"Completed TODOs so far:\n{done_summary}\n\n"
                        f"Current State / Latest Report:\n{clip_text(last_report, 3200)}\n\n"
                        "PLANNING FORMAT (preferred): reply with ONLY a JSON object that follows "
                        f"exactly this template:\n{TODO_PLAN_TEMPLATE}\n"
                        "Allowed roles: coder, researcher, illustrator, narrator, mcp, delegate, uncensored. "
                        "Assign work to different roles/models when that is faster (the engine batches "
                        "TODOs per model). Every TODO must be self-contained and must not repeat completed work. "
                        "LEGACY FALLBACK (only if JSON is impossible): "
                        "`1. [coder] Short title | PROMPT: Exact instructions`. "
                        "For visual assets use `[illustrator] ... | PROMPT: detailed English image prompt` "
                        "(separate multiple prompts with `||`; add [uncensored] for adult-only requests, never minors). "
                        "For voice-over / narration audio use `[narrator] ... | PROMPT: what should be said and in which language`. "
                        "To call a configured MCP tool use `[mcp] ... | MCP: server/tool {\"arg\": \"value\"}`. "
                        "For a self-contained sub-project that deserves its own worktree and budget use "
                        "`[delegate] ... | PROMPT: complete sub-task` (only when delegation is enabled above). "
                        "Order [illustrator] asset TODOs before [coder] TODOs that consume them. "
                        "Cover every unmet requirement and user additional prompt above. "
                        "If everything is complete and tests pass, reply ONLY: ALL_DONE."
                    )
                    plan_text = await self._call_chat_stage(
                        by_role["lead"],
                        lead_prompt,
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )
                    seen_user_prompt_count = current_user_prompt_count
                    self.store.update_task_metadata(
                        task_id, {"consumed_user_prompts": seen_user_prompt_count}
                    )
                    if "ALL_DONE" in plan_text.upper() and cycle > 1 and consecutive_failures == 0 and not has_new_user_prompt:
                        await self._log(
                            task_id,
                            f"[tur {cycle}] Commander confirmed ALL_DONE — yeni TODO yok, testler ve kabul hakemi doğrulayacak.",
                            on_log,
                        )
                        todos = []
                    else:
                        todos = parse_commander_todos(plan_text, working_goal)
                        todos = ensure_illustrator_todos(
                            todos, working_goal, count_valid_images(run_dir)
                        )
                        allowed_delegates = (
                            1 if delegation_depth < max_delegation_depth else 0
                        )
                        todos = limit_delegate_todos(todos, allowed_delegates)
                        if not todos:
                            todos = [
                                {
                                    "assigned_to": "coder",
                                    "title": working_goal,
                                    "custom_prompt": "",
                                }
                            ]

                start_idx = len(master_todos) + 1
                cycle_steps: List[Dict[str, object]] = [
                    {
                        "index": start_idx + i,
                        "cycle": cycle,
                        "title": t["title"],
                        "assigned_to": t["assigned_to"],
                        "custom_prompt": t.get("custom_prompt", ""),
                        "model": t.get("model", ""),
                        "depends_on": t.get("depends_on", []),
                        "proof": "",
                        "status": "pending",
                        "done": False,
                        "attempts": cycle,
                    }
                    for i, t in enumerate(todos)
                ]
                master_todos.extend(cycle_steps)
                self.store.set_steps(task_id, master_todos)
                await self._log(task_id, f"[tur {cycle}] {len(cycle_steps)} yeni TODO eklendi (toplam {len(master_todos)}).", on_log)

                # Faz B: Model Bazlı Toplu Yürütme (bir model kendi tüm TODO'larını bitirmeden diğerine geçilmez!)
                grouped = group_todos_by_model(cycle_steps, by_role)
                for role_name, model_id, batch_items in grouped:
                    if task_id in self._cancelled:
                        return "stopped"
                    stage_obj = by_role.get(role_name) or coder
                    self.store.update_status(task_id, "running", current_stage=f"tur-{cycle}:{role_name}")
                    await self._log(
                        task_id,
                        f"[tur {cycle} • batch:{role_name}] Model ({model_id}) tek seferde {len(batch_items)} TODO işliyor (swap minimize).",
                        on_log,
                    )

                    for step in batch_items:
                        if task_id in self._cancelled:
                            return "stopped"
                        self._check_task_budget(task_id)
                        step["status"] = "running"
                        self.store.set_steps(task_id, master_todos)
                        tailored = str(step.get("custom_prompt") or "").strip()
                        # Komutan JSON'da belirli bir model atadıysa yalnız bu TODO için
                        # o modele geç; rolün diğer TODO'ları kendi modelinde kalır.
                        step_stage = stage_obj
                        requested_model = str(step.get("model") or "").strip()
                        step_model = self._validate_plan_model(stage_obj, requested_model)
                        if requested_model and not step_model:
                            # Küçük modeller var olmayan model kimliği uydurabilir; sessizce
                            # rolün kendi modeline düş ve TODO'daki değeri temizle.
                            step["model"] = ""
                            await self._log(
                                task_id,
                                f"[tur {cycle} • {role_name}] Bilinmeyen model '{requested_model}' "
                                f"yok sayıldı; {stage_obj.model} kullanılıyor.",
                                on_log,
                            )
                        if stage_obj and step_model and step_model != stage_obj.model:
                            step_stage = stage_obj.model_copy(
                                update={
                                    "model": step_model,
                                    "editor_model": None,
                                    "label": f"{stage_obj.label} ({step_model})",
                                }
                            )
                            await self._log(
                                task_id,
                                f"[tur {cycle} • {role_name}] TODO #{step['index']} özel model: {step_model}",
                                on_log,
                            )
                        step_user_block, step_user_count = _format_live_user_prompts()
                        if step_user_count > seen_user_prompt_count:
                            seen_user_prompt_count = step_user_count
                            self.store.update_task_metadata(
                                task_id, {"consumed_user_prompts": seen_user_prompt_count}
                            )
                        generated_assets = [
                            t.split(": ", 1)[1]
                            for t in all_completed_titles
                            if t.startswith(("Görsel üretildi: ", "Ses üretildi: "))
                        ]
                        assets_block = (
                            "\n\nGENERATED MEDIA ASSETS (relative paths you can reference in the project):\n"
                            + "\n".join(f"- {a}" for a in generated_assets[-12:])
                            + "\nEach asset has a sibling `.json` sidecar (same name, .json) with the exact "
                            "generation spec: prompt, model, width/height, and attributes (age, hair, eyes, "
                            "skin, face, body, outfit, makeup, pose, background, lighting). Read the sidecar "
                            "to build metadata — never invent attributes or re-generate assets yourself."
                            if generated_assets
                            else ""
                        )
                        skill_query = f"{step['title']} {tailored}".strip()
                        if len(skill_query) < 16:
                            skill_query = f"{skill_query} {working_goal}".strip()
                        skills_block = await self._skills_for(
                            task_id, skill_query, role_name, on_log
                        )
                        # Kalıcı hafızadan yalnız bu TODO ile ilgili kompakt notlar.
                        # Tüm geçmişi bağlama dökmek yerine en fazla 3 kayıt getirilir.
                        try:
                            memory_block = self.memory.format_recall_block(
                                project_key, f"{step['title']} {tailored}".strip(), limit=3
                            )
                        except Exception:
                            memory_block = ""
                        instruction = (
                            f"Cycle {cycle} — Main Goal: {working_goal}\n"
                            f"TODO #{step['index']}: {step['title']}\n"
                            + (f"\nCommander's Tailored Prompt:\n{tailored}" if tailored else "")
                            + requirements_block
                            + step_user_block
                            + assets_block
                            + (clip_text(docs_block, 2500) if docs_block else "")
                            + (f"\n\n{memory_block}" if memory_block else "")
                            + skills_block
                            + directives_block
                            + "\n\n"
                            + CONTINUITY_RULES
                            + self._roster_block(project_key, role_name)
                        )
                        if role_name == "coder":
                            coder_steps_run += 1
                        try:
                            if role_name == "coder":
                                code = await self._run_coder_step(task_id, run_dir, step_stage, instruction, "", on_log)
                                if code != 0:
                                    raise RuntimeError(f"Kodlayıcı süreci {code} çıkış koduyla bitti.")
                                step["proof"] = f"kodlayıcı çıkış kodu {code}"
                            elif role_name == "illustrator":
                                if not image_ready:
                                    raise RuntimeError(
                                        "Görsel motoru hazır değil (model indiriliyor); [illustrator] TODO'su atlandı."
                                    )
                                generated_assets = await self._run_image_step(
                                    task_id, run_dir, step_stage, step, on_log
                                )
                                step["proof"] = ", ".join(generated_assets)
                                for asset in generated_assets:
                                    all_completed_titles.append(f"Görsel üretildi: {asset}")
                            elif role_name == "narrator":
                                narration = await self._call_chat_stage(
                                    step_stage,
                                    instruction
                                    + "\n\nWrite ONLY the text to be spoken aloud (no headings, no markdown, "
                                    "no stage directions). Match the requested language and keep it natural.",
                                    call_counts,
                                    task_id=task_id,
                                    project_id=proj_id,
                                    uncensored_fallback=uncensored_stage,
                                    on_log=on_log,
                                )
                                audio_dir = run_dir / "assets" / "audio"
                                wav_path = audio_dir / f"narration_{step['index']}.wav"
                                try:
                                    audio = await asyncio.to_thread(
                                        synthesize_tts, narration, wav_path
                                    )
                                    step["proof"] = audio["path"]
                                    try:
                                        rel_audio = str(
                                            Path(audio["path"]).resolve().relative_to(run_dir.resolve())
                                        )
                                    except ValueError:
                                        rel_audio = str(audio["path"])
                                    all_completed_titles.append(f"Ses üretildi: {rel_audio}")
                                except Exception as tts_exc:
                                    # TTS yoksa görev patlamaz: senaryo metni yine de üretilir.
                                    audio_dir.mkdir(parents=True, exist_ok=True)
                                    script_path = audio_dir / f"narration_{step['index']}.txt"
                                    script_path.write_text(narration, encoding="utf-8")
                                    step["proof"] = (
                                        f"senaryo kaydedildi ({len(narration)} karakter); "
                                        f"TTS kullanılamadı: {tts_exc}"
                                    )
                            elif role_name in ("mcp", "tool"):
                                mcp_result = await self._run_mcp_step(task_id, step, on_log)
                                step["proof"] = f"MCP yanıtı {len(mcp_result)} karakter"
                            elif role_name == "delegate":
                                delegate_summary = await self._run_delegate_step(
                                    task_id, run_dir, step_stage, step, on_log
                                )
                                step["proof"] = delegate_summary
                            else:
                                chat_reply = await self._call_chat_stage(
                                    step_stage,
                                    instruction,
                                    call_counts,
                                    task_id=task_id,
                                    project_id=proj_id,
                                    uncensored_fallback=uncensored_stage,
                                    on_log=on_log,
                                )
                                step["proof"] = f"{len(chat_reply)} karakter yanıt"
                            step["status"] = "done"
                            step["done"] = True
                            all_completed_titles.append(str(step["title"]))
                        except Exception as exc:
                            if isinstance(exc, TaskBudgetExceeded):
                                raise
                            self.store.learn_role(
                                project_key, role_name, f"Hata: {str(exc)[:300]}"
                            )
                            step["status"] = "failed"
                            step["done"] = False
                            last_report = f"TODO #{step['index']} ({role_name}) başarısız: {exc}"
                            # Başarısızlığı hafızaya yaz: sonraki tur/fixer aynı hatayı
                            # sıfırdan keşfetmesin, kısmi çıktı ve gerekçe kaybolmasın.
                            try:
                                self.memory.remember(
                                    project_key,
                                    "todo-failure",
                                    str(step["title"])[:120],
                                    f"{type(exc).__name__}: {exc}",
                                )
                            except Exception:
                                pass
                            await self._log(
                                task_id,
                                f"[tur {cycle} • {role_name}] TODO #{step['index']} başarısız: {exc}",
                                on_log,
                            )
                        self.store.set_steps(task_id, master_todos)

                # Faz C: Haritayı Güncelle + En Son Toplu Test + Diff İnceleme + Raporlama
                project_map_md = refresh_project_map(
                    run_dir,
                    project_name=(project["name"] if project else workspace.name),
                    repo_url=repo_url,
                    description=(project.get("description", "") if project else ""),
                    branch=branch,
                )
                self.store.update_status(task_id, "running", current_stage=f"tur-{cycle}:tester")
                ok, test_out = await self._run_shell_test(task_id, run_dir, test_cmd)
                findings = review_workspace_diff(run_dir)
                high_findings = [f for f in findings if f.severity == "high"]
                if ok and high_findings:
                    ok = False
                    test_out = "Chimera Diff İnceleme Engeli:\n" + "\n".join(f.message for f in high_findings)
                last_test_output = test_out
                changed_now = workspace_has_changes(run_dir, base_sha, base_status)
                self.store.append_journal(
                    task_id,
                    "cycle.test",
                    f"cycle={cycle} ok={ok} changed={changed_now} out={test_out[:600]}",
                )

                # Başarısız TODO varsa tur PASS sayılmaz. Aksi halde yalnızca
                # illustrator/mcp gibi bir adım düşse bile "testler geçti" denip
                # görev hiçbir şey yapmadan completed olabiliyordu.
                failed_steps = [s for s in cycle_steps if s.get("status") == "failed"]
                if ok and failed_steps:
                    ok = False
                    failed_lines = "\n".join(
                        f"- #{s['index']} [{s['assigned_to']}] {s['title']}" for s in failed_steps
                    )
                    test_out = (
                        f"{len(failed_steps)} TODO başarısız oldu; tur PASS sayılmadı:\n"
                        f"{failed_lines}\n\n{test_out}"
                    )
                    await self._log(
                        task_id,
                        f"[tur {cycle} • tester] {len(failed_steps)} TODO başarısız — tur PASS sayılmıyor.",
                        on_log,
                    )

                await self._log(task_id, f"[tur {cycle} • tester] Toplu Test Sonucu: {'PASS' if ok else 'FAIL'}", on_log)

                if ok:
                    accepted = True
                    review = ""
                    # Bağımsız doğrulayıcı: kodu yazan modelden farklı bir göz diff'i onaylamadan görev bitmez.
                    if changed_now and verifier and call_counts.get(verifier.role, 0) < verifier.max_calls_per_run:
                        verified, verdict = await self._independent_verification(
                            verifier,
                            working_goal,
                            requirements_block,
                            run_dir,
                            test_out,
                            call_counts,
                            task_id,
                            proj_id,
                            uncensored_stage,
                            on_log,
                        )
                        if not verified:
                            accepted = False
                            review = f"Bağımsız doğrulayıcı itirazı:\n{verdict}"
                    if accepted and project_brief:
                        self.store.update_status(task_id, "running", current_stage=f"tur-{cycle}:acceptance")
                        accepted, review = await self._project_acceptance(
                            by_role.get("lead"),
                            project_brief + test_notes_block + _format_live_user_prompts()[0] + directives_block,
                            run_dir,
                            test_out,
                            all_completed_titles,
                            call_counts,
                            task_id,
                            proj_id,
                            uncensored_stage,
                            on_log,
                        )
                        if accepted:
                            await self._log(task_id, "[acceptance] Proje gereklilikleri karşılandı: ACCEPTED.", on_log)
                        else:
                            await self._log(
                                task_id,
                                f"[acceptance] Gereklilikler henüz tamamlanmadı; zincir devam ediyor:\n{review[:900]}",
                                on_log,
                            )
                    if accepted:
                        # Sahte başarı engeli: kodlayıcı çalıştı ama tek bir dosya bile değişmediyse
                        # "testler geçti" boş bir depoda da doğru olur; projeyi tamamlamış sayma.
                        if coder_steps_run > 0 and not changed_now:
                            no_change_cycles += 1
                            accepted = False
                            review = (
                                "NO CHANGES DETECTED: Kodlayıcı çalıştı ama çalışma dizininde hiçbir dosya değişmedi. "
                                "Gereklilikleri gerçekten uygula; boş yanıtla TODO'yu tamamlanmış sayma."
                            )
                            await self._log(task_id, f"[verify] {review} ({no_change_cycles}/2)", on_log)
                            if no_change_cycles >= 2:
                                self.store.update_status(task_id, "failed", current_stage="no-output")
                                last_report = review
                                return "failed"
                        else:
                            no_change_cycles = 0
                    if accepted:
                        consecutive_failures = 0
                        if cycle > 1:
                            self.store.learn_role(
                                project_key,
                                "lead",
                                f"Kabul edildi (tur {cycle}): {len(all_completed_titles)} TODO tamamlandı.",
                            )
                        self.memory.remember(
                            project_key,
                            "completed-goal",
                            task["goal"][:120],
                            f"Tur {cycle} sonunda testler geçti. Tamamlanan: {', '.join(all_completed_titles[-10:])}",
                        )
                        self.store.update_status(task_id, "completed", current_stage="done")
                        await self._log(task_id, f"[engine] Tur {cycle} sonunda tüm testler geçti ve diff temiz.", on_log)
                        return "completed"

                    # Testler geçti ama proje gereklilikleri eksik: bir sonraki turda düzelt.
                    consecutive_failures += 1
                    self.store.learn_role(
                        project_key, "lead", f"Kabul edilmedi: {review[:300]}"
                    )
                    last_report = (
                        "ACCEPTANCE REVIEW — the following requirements are still missing or incorrect:\n"
                        f"{review[:4000]}\n\nLatest test output:\n{test_out[:1200]}"
                    )
                    loop_res = loop_guard.observe("acceptance-gap", review)
                    if loop_res.action == "cut":
                        if await _escalate_repeated_failure(loop_res.reason, review):
                            continue
                        await self._log(task_id, f"[loop-guard] Kabul döngüsü kesildi: {loop_res.reason}", on_log)
                        self.store.update_status(task_id, "failed", current_stage="acceptance-loop-cut")
                        return "failed"
                    continue

                consecutive_failures += 1
                loop_res = loop_guard.observe(f"cycle-test", test_out)
                if loop_res.action == "cut":
                    if await _escalate_repeated_failure(loop_res.reason, test_out):
                        continue
                    await self._log(task_id, f"[loop-guard] Kısır döngü kesildi: {loop_res.reason}", on_log)
                    self.memory.remember(project_key, "loop-cut", task["goal"][:100], f"{loop_res.reason}\n{test_out[:600]}")
                    self.store.update_status(task_id, "failed", current_stage="loop-cut")
                    return "failed"

                # Tester raporu (veya kilitlenmede tek seferlik Üst Danışman) -> bir sonraki turda Baş Komutan'a gidecek!
                if (
                    advisor
                    and consecutive_failures >= advisor.escalate_after_failures
                    and call_counts.get(advisor.role, 0) < advisor.max_calls_per_run
                ):
                    self.store.update_status(task_id, "running", current_stage=f"tur-{cycle}:advisor")
                    await self._log(task_id, "[advisor] Yerel turlar kilitlendi — üst danışmana tek seferlik soruluyor...", on_log)
                    last_report = await self._call_chat_stage(
                        advisor,
                        f"Hedef: {task['goal']}\nTur {cycle} Test Hatası:\n{test_out}",
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )
                elif tester_stage:
                    last_report = await self._call_chat_stage(
                        tester_stage,
                        f"Tur {cycle} toplu test çıktısını özetle ve Baş Komutan için kalan hataları listele:\n{test_out}"
                        f"{test_notes_block}",
                        call_counts,
                        task_id=task_id,
                        project_id=proj_id,
                        uncensored_fallback=uncensored_stage,
                        on_log=on_log,
                    )
                else:
                    last_report = f"Tur {cycle} test çıktısı (FAIL):\n{test_out[-2000:]}"

                if loop_res.action == "steer":
                    last_report = f"UYARI: {loop_res.reason}\n\n{last_report}"

            self.store.update_status(task_id, "failed", current_stage="max-cycles")
            await self._log(task_id, f"[engine] {max_cycles} tur tamamlandı ancak testler henüz geçmedi.", on_log)
            return "failed"
        except Exception as exc:
            if task_id in self._cancelled:
                self.store.update_status(task_id, "stopped", current_stage="stopped")
                return "stopped"
            self.store.update_status(task_id, "failed", current_stage="error")
            await self._log(task_id, f"[engine] HATA ({type(exc).__name__}): {exc}", on_log)
            return "failed"
        finally:
            # Her görev sonunda görünür bir çıktı bırak: rapor dosyası + Savaş Odası mesajı.
            final_status = str((self.store.get_task(task_id) or {}).get("status") or "")
            self.store.append_journal(task_id, "task.finished", final_status)
            try:
                append_memory(
                    workspace,
                    f"görev {task_id} [{final_status}] hedef: {str(task.get('goal', ''))[:120]} | "
                    f"TODO: {len(all_completed_titles)} | test: {last_test_output[:160]}",
                )
            except Exception:
                pass
            try:
                report_path = self._write_task_report(
                    task,
                    workspace,
                    run_dir,
                    base_sha,
                    all_completed_titles,
                    last_test_output,
                    last_report,
                )
                if report_path:
                    self.store.append_log(task_id, f"[rapor] Nihai görev raporu: {report_path}")
            except Exception as exc:  # rapor hatası asıl görevi maskelemesin
                self.store.append_log(task_id, f"[rapor] Rapor yazılamadı: {exc}")

            merged = True
            if active_wt is not None:
                merged, merge_msg = finalize_task_worktree(active_wt, task_id)
                self.store.append_log(task_id, f"[worktree] {merge_msg}")
                if merged:
                    cleanup_task_worktree(active_wt, keep_branch=True)

            # Görev başarıyla bittiyse uygulamayı da ayağa kaldır (web sitesi/API/statik).
            final_status = str((self.store.get_task(task_id) or {}).get("status") or "")
            if (
                merged
                and final_status == "completed"
                and bool(task.get("metadata", {}).get("auto_start_app", True))
            ):
                try:
                    started = await start_app(workspace)
                    if started:
                        self.store.append_log(
                            task_id,
                            f"[app] Uygulama başlatıldı: {started.get('url')} "
                            "— durdurmak için arayüzdeki 'Uygulamayı Durdur' düğmesi.",
                        )
                    else:
                        hint = run_hint(workspace)
                        if hint:
                            self.store.append_log(task_id, f"[app] Otomatik başlatma yok. {hint}")
                except Exception as exc:
                    self.store.append_log(task_id, f"[app] Uygulama başlatılamadı: {exc}")
            self._task_limits.pop(task_id, None)
            self._cancelled.discard(task_id)
