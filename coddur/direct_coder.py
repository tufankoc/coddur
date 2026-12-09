"""Doğrudan API kodlayıcı — Aider/litellm katmanı olmadan dosya düzenleme.

Bulut sağlayıcıları (NVIDIA NIM vb.) OpenAI uyumlu bir sohbet uç noktası sunar.
Bu modül modelden tam dosya içerikleri ister, yanıtı ayrıştırır ve çalışma
dizinine yazar. Böylece Aider kurulu olmasa da, `OPENAI_API_BASE` ortam
değişkeni litellm tarafından yok sayılsa da zincir kesintisiz çalışır.

Kabul edilen yanıt biçimleri:
  1. ``### FILE: path/to/file.py`` başlığı + çitli kod bloğu
  2. Bilgi dizesi dosya yolu olan çitli kod bloğu (```python path/to/file.py)
  3. ``{"files": {"path": "content"}}`` veya ``{"files": [{"path", "content"}]}``
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from coddur.providers import ProviderError, ResolvedProvider, chat_completion

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".coddur",
    "dist",
    "build",
    "target",
    ".next",
    ".turbo",
}

BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".whl", ".so", ".dylib", ".dll", ".exe", ".bin", ".mp4", ".mp3",
    ".woff", ".woff2", ".ttf", ".otf", ".pyc",
}

MAX_FILE_CHARS = 24_000
DEFAULT_CONTEXT_CHARS = 70_000

FILE_HEADER_RE = re.compile(r"^[ \t]*(?:#{1,6}[ \t]*)?FILE:[ \t]*(.+?)[ \t]*$", re.IGNORECASE | re.MULTILINE)
FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)


def _is_probably_binary(path: Path) -> bool:
    return path.suffix.lower() in BINARY_SUFFIXES


def collect_workspace_files(workspace: Path) -> List[Path]:
    """Çalışma dizinindeki metin dosyalarını (gürültü hariç) döndürür."""
    files: List[Path] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace)
        if any(part in IGNORED_DIRS for part in rel.parts):
            continue
        if _is_probably_binary(path):
            continue
        try:
            if path.stat().st_size > MAX_FILE_CHARS * 4:
                continue
        except OSError:
            continue
        files.append(path)
    return files


def build_context(
    workspace: Path,
    instruction: str,
    *,
    max_chars: int = DEFAULT_CONTEXT_CHARS,
) -> str:
    """Model için dosya ağacı + öncelikli dosya içeriklerini üretir."""
    files = collect_workspace_files(workspace)
    tree = "\n".join(str(p.relative_to(workspace)) for p in files[:400]) or "(boş çalışma dizini)"

    # Talimatta adı geçen dosyalar önce gelsin
    mentioned = [p for p in files if p.name and p.name in instruction]
    mentioned_set = set(mentioned)
    ordered = mentioned + [p for p in files if p not in mentioned_set]

    chunks: List[str] = [f"PROJECT FILES:\n{tree}\n"]
    used = len(chunks[0])
    for path in ordered:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(text) > MAX_FILE_CHARS:
            text = text[:MAX_FILE_CHARS] + "\n... (kısaltıldı)\n"
        block = f"\n--- FILE: {path.relative_to(workspace)} ---\n{text}\n"
        if used + len(block) > max_chars:
            continue
        chunks.append(block)
        used += len(block)
    return "".join(chunks)


_STATUS_ANNOTATION_RE = re.compile(
    r"\s*[\(\[]\s*"
    r"(?:updated|new|modified|created|changed|final|full|complete|added|"
    r"rewritten|revised|edited|güncel|yeni|değişti)\s*[\)\]]\s*$",
    re.IGNORECASE,
)
_PARTIAL_ANNOTATION_RE = re.compile(
    r"[\(\[]\s*(?:partial|excerpt|parça|kısmi|devamı)\s*[\)\]]\s*$",
    re.IGNORECASE,
)
# Ajanların kullanıcıya ait kalıcı direktif dosyalarını ezmesi engellenir.
PROTECTED_PATHS = (".coddur/instructions.md", ".coddur/memory.md")


def _safe_rel_path(raw: str) -> Optional[str]:
    cleaned = raw.strip().strip("`'\"").replace("\\", "/").strip()
    # Model başlığa durum etiketi ekleyebiliyor: "app.py (Updated)". Bunu yol
    # sanıp "app.py (Updated)" adında çöp dosya oluşturmayı engelle.
    if _PARTIAL_ANNOTATION_RE.search(cleaned):
        return None
    cleaned = _STATUS_ANNOTATION_RE.sub("", cleaned).strip()
    cleaned = cleaned.strip("`'\"").strip()
    if not cleaned or cleaned.startswith("/") or cleaned.startswith("~"):
        return None
    if re.match(r"^[A-Za-z]:/", cleaned):
        return None
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    safe = "/".join(parts)
    if safe.lower() in PROTECTED_PATHS:
        return None
    return safe


def parse_file_blocks(reply: str) -> List[Tuple[str, str]]:
    """Model yanıtından (yol, içerik) çiftlerini çıkarır."""
    text = reply.strip()
    if not text:
        return []

    # 1) JSON biçimi
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            items = data.get("files") if isinstance(data, dict) else data
            result: List[Tuple[str, str]] = []
            if isinstance(items, dict):
                for path, content in items.items():
                    safe = _safe_rel_path(str(path))
                    if safe and isinstance(content, str):
                        result.append((safe, content))
            elif isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        safe = _safe_rel_path(str(item.get("path", "")))
                        content = item.get("content")
                        if safe and isinstance(content, str):
                            result.append((safe, content))
            if result:
                return result
        except (json.JSONDecodeError, TypeError):
            pass

    # 2) ### FILE: başlığı + çitli blok
    result = []
    headers = list(FILE_HEADER_RE.finditer(text))
    for idx, match in enumerate(headers):
        safe = _safe_rel_path(match.group(1))
        if not safe:
            continue
        start = match.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        segment = text[start:end]
        fence = FENCE_RE.search(segment)
        if fence:
            content = fence.group(2)
        elif "```" in segment:
            # Açılmış ama kapanmamış kod bloğu: yarım içerik asla diske yazılmaz.
            continue
        else:
            content = segment
        content = content.strip("\n")
        if content:
            result.append((safe, content + ("\n" if not content.endswith("\n") else "")))
    if result:
        return result

    # 3) Bilgi dizesi dosya yolu olan çitli bloklar
    for fence in FENCE_RE.finditer(text):
        info = (fence.group(1) or "").strip().split()
        candidate = next((token for token in info if "/" in token or "." in token), None)
        if not candidate:
            continue
        safe = _safe_rel_path(candidate)
        if not safe:
            continue
        content = fence.group(2).strip("\n")
        if content:
            result.append((safe, content + ("\n" if not content.endswith("\n") else "")))
    return result


def apply_file_blocks(workspace: Path, blocks: Iterable[Tuple[str, str]]) -> List[str]:
    """Ayrıştırılan dosyaları diske yazar; yazılan yolları döndürür."""
    written: List[str] = []
    root = workspace.resolve()
    for rel, content in blocks:
        if rel.strip().replace("\\", "/").lower() in PROTECTED_PATHS:
            continue
        target = (workspace / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            try:
                if target.read_text(encoding="utf-8", errors="replace") == content:
                    continue
            except OSError:
                pass
        target.write_text(content, encoding="utf-8")
        written.append(rel)
    return written


class NoFileBlocks(ProviderError):
    """Model yanıtı geçerli dosya bloğu içermediğinde fırlatılır."""


def _is_truncated(reply: str) -> bool:
    """Yanıt token limitinde kesilmiş mi? (kapanmamış kod bloğu = yarım yanıt)"""
    return reply.count("```") % 2 != 0


DIRECT_SYSTEM_PROMPT = (
    "You are a precise autonomous coding agent working inside a real project directory. "
    "You will receive the current file tree and the contents of the most relevant files, "
    "then a task. Modify or create only what the task requires.\n\n"
    "Respond with COMPLETE file contents using exactly this format for every file you create or modify:\n\n"
    "### FILE: relative/path/to/file.ext\n"
    "```language\n"
    "<the complete new content of the file>\n"
    "```\n\n"
    "Rules:\n"
    "- Output full file content, never diffs, placeholders or ellipses.\n"
    "- Use paths relative to the project root, no leading slash.\n"
    "- Include only files you actually create or change.\n"
    "- Keep existing behaviour unless the task asks to change it.\n"
    "- No prose outside the file blocks."
)


def build_direct_messages(
    workspace: Path,
    instruction: str,
    *,
    system_prompt: str = "",
    extra_context: str = "",
    max_chars: int = DEFAULT_CONTEXT_CHARS,
) -> List[Dict[str, str]]:
    system = (system_prompt.strip() + "\n\n" + DIRECT_SYSTEM_PROMPT).strip()
    context = build_context(workspace, instruction, max_chars=max_chars)
    user = f"{context}\n\nTASK:\n{instruction}"
    if extra_context:
        user += f"\n\nADDITIONAL CONTEXT:\n{extra_context}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def direct_edit(
    provider: ResolvedProvider,
    model: str,
    workspace: Path,
    instruction: str,
    *,
    system_prompt: str = "",
    max_tokens: Optional[int] = None,
    disable_thinking: bool = False,
    max_chars: int = DEFAULT_CONTEXT_CHARS,
    temperature: float = 0.15,
) -> Tuple[str, List[str]]:
    """Modelden tam dosyalar ister, uygular ve yazılan yolları döndürür."""
    messages = build_direct_messages(
        workspace,
        instruction,
        system_prompt=system_prompt,
        max_chars=max_chars,
    )
    extra_body: Dict[str, Any] = {}
    if disable_thinking:
        extra_body["chat_template_kwargs"] = {"thinking": False}

    reply = await chat_completion(
        provider,
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens or provider.max_output_tokens,
        extra_body=extra_body or None,
    )
    truncated = _is_truncated(reply)
    blocks = parse_file_blocks(reply)
    if not blocks and not truncated:
        # Tek seferlik onarım turu: model formatı kaçırdıysa net biçimde tekrar iste.
        repair_messages = messages + [
            {"role": "assistant", "content": reply[:4000]},
            {
                "role": "user",
                "content": (
                    "Your previous reply did not contain any `### FILE: path` blocks. "
                    "If code changes are required, output the COMPLETE new content of every "
                    "file you create or modify using the exact `### FILE: path` + fenced block format. "
                    "If no changes are needed for this task, reply with exactly: NO_CHANGES"
                ),
            },
        ]
        reply = await chat_completion(
            provider,
            model=model,
            messages=repair_messages,
            temperature=temperature,
            max_tokens=max_tokens or provider.max_output_tokens,
            extra_body=extra_body or None,
        )
        truncated = _is_truncated(reply)
        if "NO_CHANGES" in reply.upper() and not parse_file_blocks(reply):
            return reply, []
        blocks = parse_file_blocks(reply)

    if not blocks:
        if truncated:
            raise ProviderError(
                "Model yanıtı token limitinde kesildi ve tamamlanmış dosya bloğu yok; "
                "max_tokens değerini artırın veya görevi daha küçük parçalara bölün."
            )
        raise NoFileBlocks(
            f"{provider.label}/{model}: yanıt dosya bloğu içermiyor "
            f"(ilk 180 karakter: {reply.strip()[:180]!r})"
        )
    written = apply_file_blocks(workspace, blocks)
    if not written:
        # Bloklar geçerliydi ama içerik mevcut dosyalarla birebir aynı: değişiklik yok.
        return reply, []
    return reply, written
