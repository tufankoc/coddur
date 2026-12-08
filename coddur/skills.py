from __future__ import annotations

"""SKILL.md kütüphanesinden göreve uygun becerileri seçip prompta enjekte eder.

Esat'ın iki kademeli modeli: 2.000+ skill'i bağlama dökmek yerine, her TODO için
yalnız ilgili 1-2 SKILL.md gövdesi yüklenir (progressive disclosure).
"""

import re
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from coddur.config import ROOT_DIR

SKILLS_CONFIG_PATH = ROOT_DIR / "config" / "skills.yaml"
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
TOKEN_RE = re.compile(r"[A-Za-z0-9_ğüşıöçĞÜŞİÖÇ]{3,}")

# Katalog süreç boyunca bir kez taranır (2.000+ klasör her adımda taranmasın).
_CATALOG_CACHE: Dict[str, List[Dict[str, str]]] = {}


def load_skills_config(path: Optional[Path] = None) -> Dict:
    cfg_path = path or SKILLS_CONFIG_PATH
    if not cfg_path.exists():
        return {"enabled": True, "max_skills_per_step": 2, "max_chars": 3500, "dirs": []}
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        raw = {}
    return raw.get("skills") or {}


def _default_dirs() -> List[Path]:
    return [
        Path.home() / ".gemini" / "skills-library",
        Path.home() / ".gemini" / "config" / "skills",
        ROOT_DIR / "skills",
    ]


def _resolve_dirs(dirs: Optional[List[str]] = None) -> List[Path]:
    if not dirs:
        return [d for d in _default_dirs() if d.exists()]
    out: List[Path] = []
    for raw in dirs:
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            path = ROOT_DIR / path
        if path.exists():
            out.append(path)
    return out


def _parse_skill(path: Path) -> Optional[Dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    name = path.parent.name
    description = ""
    body = text
    match = FRONTMATTER_RE.match(text)
    if match:
        for line in match.group(1).splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower()
            value = value.strip().strip('"').strip("'")
            if key == "name" and value:
                name = value
            elif key == "description":
                description = value
        body = text[match.end():]
    return {
        "name": name,
        "description": description,
        "path": str(path),
        "content": body.strip(),
    }


def discover_skills(dirs: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """SKILL.md dosyalarını (yalnız metadata) tarar; gövde ihtiyaç anında okunur."""
    targets = _resolve_dirs(dirs)
    cache_key = "|".join(str(d) for d in targets)
    if cache_key in _CATALOG_CACHE:
        return _CATALOG_CACHE[cache_key]

    catalog: List[Dict[str, str]] = []
    for base in targets:
        try:
            candidates = list(base.glob("*/SKILL.md")) + list(base.glob("**/SKILL.md"))
        except OSError:
            continue
        seen: set[str] = set()
        for path in candidates:
            if str(path) in seen:
                continue
            seen.add(str(path))
            parsed = _parse_skill(path)
            if not parsed:
                continue
            catalog.append(
                {
                    "name": parsed["name"],
                    "description": parsed["description"],
                    "path": parsed["path"],
                }
            )
    _CATALOG_CACHE[cache_key] = catalog
    return catalog


def select_skills(
    query: str,
    role: str = "",
    *,
    limit: int = 2,
    max_chars: int = 3500,
    dirs: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Sorgu/rol ile en çok örtüşen skill'leri seçer ve gövdelerini yükler."""
    catalog = discover_skills(dirs)
    if not catalog:
        return []

    tokens = set(TOKEN_RE.findall(f"{query} {role}".lower()))
    scored: List[tuple[int, Dict[str, str]]] = []
    for item in catalog:
        haystack = f"{item['name']} {item['description']}".lower()
        score = sum(1 for token in tokens if token in haystack)
        if role and role.lower() in haystack:
            score += 3
        # En az iki anlamlı örtüşme olmadan rastgele skill yükleme.
        if score >= 2:
            scored.append((score, item))
    scored.sort(key=lambda pair: -pair[0])

    chosen: List[Dict[str, str]] = []
    used = 0
    for _score, item in scored:
        if len(chosen) >= limit:
            break
        parsed = _parse_skill(Path(item["path"]))
        if not parsed or not parsed["content"]:
            continue
        content = parsed["content"][:max_chars]
        if chosen and used + len(content) > max_chars:
            break
        chosen.append({"name": parsed["name"], "path": parsed["path"], "content": content})
        used += len(content)
    return chosen


def format_skills_block(skills: List[Dict[str, str]]) -> str:
    if not skills:
        return ""
    parts = ["\n\nRELEVANT SKILL PLAYBOOKS (apply only what fits this TODO):"]
    for skill in skills:
        parts.append(f"\n### SKILL: {skill['name']}\n{skill['content']}")
    return "\n".join(parts)
