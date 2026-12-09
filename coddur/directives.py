from __future__ import annotations

"""Kalıcı proje direktifleri.

`.coddur/INSTRUCTIONS.md` proje sahibinin kalıcı kurallarıdır ve her turda
ajanlara iletilir; görev sürerken düzenlenirse bir sonraki turda devreye girer.
`.coddur/MEMORY.md` ise görevlerden biriken kısa notlardır (motor otomatik ekler).
"""

import time
from pathlib import Path
from typing import Dict

DIRECTIVE_DIR = ".coddur"
INSTRUCTIONS_FILE = "INSTRUCTIONS.md"
MEMORY_FILE = "MEMORY.md"
MAX_INSTRUCTIONS_CHARS = 3000
MAX_MEMORY_CHARS = 2000
MAX_MEMORY_LINES = 400

# Her ajan promptuna eklenen değişmez süreklilik kuralları. "Silip baştan
# yapalım" yaklaşımı yalnızca kullanıcı açıkça isterse ve tek dosya düzeyinde
# geçerlidir; otonom zincir mevcut projenin üzerine ekleyerek ilerler.
CONTINUITY_RULES = """PROJECT CONTINUITY RULES (non-negotiable):
- NEVER delete the project, wipe the workspace, or "start over from scratch".
- Keep existing files and user work. Read a file before changing it; edit incrementally.
- NEVER run destructive commands: git reset --hard, git clean -fd, rm -rf, Remove-Item -Recurse, del /s, rmdir /s.
- Deletion is the LAST RESORT. Only delete a single named file when the user explicitly asks for it; never bulk-delete.
- If something is broken, fix or extend the existing implementation instead of replacing the whole project.
- Preserve git history and existing branches; never rewrite or force-push history.
(Türkçe: Projeyi asla silme/sıfırlama. Mevcut dosyaların üzerine ekleyerek devam et.
Silme son çaredir; yalnızca kullanıcı açıkça isterse tek dosya silinir.)"""


def ensure_directives(workspace: Path, project_name: str = "", brief: str = "") -> Dict[str, Path]:
    """Direktif dosyaları yoksa şablonla oluşturur (mevcut içeriğe asla dokunmaz)."""
    base = workspace / DIRECTIVE_DIR
    base.mkdir(parents=True, exist_ok=True)

    instructions = base / INSTRUCTIONS_FILE
    if not instructions.exists():
        lines = [
            "# Coddur Proje Direktifleri",
            "",
            "Bu dosya her turda tüm ajanlara iletilir. Kalıcı kuralları buraya yazın.",
            "Görev sürerken düzenlerseniz bir sonraki turda devreye girer.",
            "",
        ]
        if project_name.strip():
            lines.append(f"## Proje: {project_name.strip()}")
        if brief.strip():
            lines += ["", "## Proje Gereklilikleri", brief.strip()]
        lines += [
            "",
            "## Değişmez Kurallar",
            "- Projeyi asla silme veya sıfırdan başlatma; mevcut dosyaların üzerine ekleyerek ilerle.",
            "- `git reset --hard`, `git clean -fd`, `rm -rf`, `Remove-Item -Recurse`, `del /s` yasak.",
            "- Silme son çaredir; yalnızca kullanıcı açıkça isterse tek dosya silinir.",
            "",
            "## Ek Kurallar",
            "- (buraya elle ekleyin)",
        ]
        instructions.write_text("\n".join(lines) + "\n", encoding="utf-8")

    memory = base / MEMORY_FILE
    if not memory.exists():
        memory.write_text(
            "# Coddur Proje Hafızası\n\n"
            "Coddur görev sonlarında buraya otomatik not ekler; elle de yazabilirsiniz.\n",
            encoding="utf-8",
        )
    return {"instructions": instructions, "memory": memory}


def load_directives(workspace: Path) -> str:
    """Ajan promptlarına eklenecek direktif + hafıza bloğunu üretir."""
    base = workspace / DIRECTIVE_DIR
    parts: list[str] = []

    instructions = base / INSTRUCTIONS_FILE
    if instructions.exists():
        text = instructions.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            parts.append(
                f"PROJECT DIRECTIVES ({DIRECTIVE_DIR}/{INSTRUCTIONS_FILE}):\n"
                f"{text[:MAX_INSTRUCTIONS_CHARS]}"
            )

    memory = base / MEMORY_FILE
    if memory.exists():
        text = memory.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            parts.append(f"PROJECT MEMORY (recent notes):\n{text[-MAX_MEMORY_CHARS:]}")

    return ("\n\n" + "\n\n".join(parts)) if parts else ""


def append_memory(workspace: Path, line: str) -> None:
    """MEMORY.md'ye zaman damgalı tek satır ekler ve dosyayı sınırda tutar."""
    clean = " ".join((line or "").split())
    if not clean:
        return
    base = workspace / DIRECTIVE_DIR
    base.mkdir(parents=True, exist_ok=True)
    memory = base / MEMORY_FILE
    if not memory.exists():
        memory.write_text("# Coddur Proje Hafızası\n", encoding="utf-8")
    stamp = time.strftime("%Y-%m-%d %H:%M")
    with memory.open("a", encoding="utf-8") as handle:
        handle.write(f"\n- [{stamp}] {clean[:500]}")
    try:
        lines = memory.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > MAX_MEMORY_LINES:
            memory.write_text("\n".join(lines[-MAX_MEMORY_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass
