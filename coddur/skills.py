from __future__ import annotations

"""SKILL.md kütüphanesinden göreve uygun becerileri seçip prompta enjekte eder.

Esat'ın iki kademeli modeli: 2.000+ skill'i bağlama dökmek yerine, her TODO için
yalnız ilgili 1-2 SKILL.md gövdesi yüklenir (progressive disclosure).
"""

import math
import re
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from coddur.config import ROOT_DIR

SKILLS_CONFIG_PATH = ROOT_DIR / "config" / "skills.yaml"
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
TOKEN_RE = re.compile(r"[A-Za-z0-9_ğüşıöçĞÜŞİÖÇ]{3,}")

# Her skill açıklamasında geçen genel kelimeler. Bunlar eşleşme sayılırsa
# "web sitesi yap" gibi bir görev alakasız (ör. reverse-engineer-anything)
# skill'ini yükleyip promptu ve ajanı yanlış yöne çekiyor.
GENERIC_TOKENS = {
    "build", "building", "code", "coding", "app", "apps", "application",
    "applications", "web", "website", "websites", "site", "sites", "page",
    "pages", "project", "projects", "file", "files", "test", "tests",
    "testing", "design", "designing", "source", "repository", "analysis",
    "analyze", "create", "creating", "make", "making", "add", "adding",
    "new", "use", "using", "used", "data", "user", "users", "system",
    "systems", "work", "working", "task", "tasks", "agent", "agents",
    "environment", "environments", "features", "guide", "ordinary", "live",
    "instance", "capture", "explain", "compare", "versions", "architecture",
}

# Bağlaç/ilgeç ve dolgu sözcükleri. Bunlar sayılırsa "and/for/with" içeren her
# skill eşleşir; 2.000+ skill kataloğunda sıralama rastgeleleşir.
STOPWORDS = {
    "and", "the", "for", "with", "from", "this", "that", "these", "those",
    "into", "onto", "over", "under", "about", "after", "before", "between",
    "during", "through", "without", "within", "across", "along", "around",
    "because", "while", "when", "where", "which", "who", "whom", "whose",
    "what", "why", "how", "all", "any", "both", "each", "every", "few",
    "more", "most", "other", "some", "such", "only", "own", "same", "than",
    "too", "very", "can", "will", "just", "should", "now", "also", "not",
    "but", "are", "was", "were", "been", "being", "have", "has", "had",
    "does", "did", "doing", "one", "two", "three", "first", "second",
    "next", "last", "old", "good", "best", "better", "like", "make", "made",
    "get", "got", "set", "put", "take", "taken", "give", "given", "see",
    "seen", "find", "found", "run", "runs", "works", "need", "needs",
    "want", "wants", "may", "might", "must", "shall", "would", "could",
    "its", "their", "them", "they", "you", "your", "our", "ours", "his",
    "her", "hers", "him", "she", "we", "me", "my", "mine", "via", "etc",
    # Türkçe dolgu sözcükleri
    "ve", "ile", "için", "bir", "çok", "daha", "gibi", "olarak", "olan",
    "var", "yok", "her", "hem", "ama", "fakat", "veya", "ancak", "göre",
    "kadar", "sonra", "önce", "üzere", "şey", "tüm", "bütün",
}

# Katalog süreç boyunca bir kez taranır (2.000+ klasör her adımda taranmasın).
_CATALOG_CACHE: Dict[str, List[Dict[str, str]]] = {}
_TOKEN_DF_CACHE: Dict[int, Counter] = {}


def _token_document_frequency(catalog: List[Dict[str, str]]) -> Counter:
    """Her terimin kaç skill'de geçtiğini sayar (nadir terimler ayırt edicidir)."""
    key = id(catalog)
    cached = _TOKEN_DF_CACHE.get(key)
    if cached is not None:
        return cached
    df: Counter = Counter()
    for item in catalog:
        tokens = set(TOKEN_RE.findall(f"{item['name']} {item['description']}".lower()))
        df.update(tokens)
    _TOKEN_DF_CACHE[key] = df
    return df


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
    allowlist: Optional[List[str]] = None,
    blocklist: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Sorgu/rol ile en çok örtüşen skill'leri seçer ve gövdelerini yükler.

    `allowlist` verilirse yalnız o isimler değerlendirilir (rol bazlı kilitleme);
    `blocklist` her zaman elenir. Bu, 2.000+ skill kataloğunda yanlış eşleşmeye
    karşı kullanıcıya kesin bir kontrol verir.
    """
    catalog = discover_skills(dirs)
    if allowlist is not None:
        allowed = {str(name).strip().lower() for name in allowlist}
        catalog = [item for item in catalog if item["name"].lower() in allowed]
    if blocklist:
        blocked = {str(name).strip().lower() for name in blocklist}
        catalog = [item for item in catalog if item["name"].lower() not in blocked]
    if not catalog:
        return []

    raw_tokens = set(TOKEN_RE.findall(f"{query} {role}".lower()))
    tokens = raw_tokens - GENERIC_TOKENS - STOPWORDS
    if not tokens:
        return []
    # Kataloğun %5'inden fazlasında geçen terimler ayırt edici değildir.
    df = _token_document_frequency(catalog)
    common_cutoff = max(20, int(len(catalog) * 0.05))
    tokens = {t for t in tokens if df.get(t, 0) <= common_cutoff}
    if not tokens:
        return []

    def _weight(token: str) -> float:
        """Nadir terim daha çok puan getirir (IDF); genel terimler neredeyse sıfır."""
        return 1.0 + math.log(max(1.0, len(catalog) / max(1, df.get(token, 1))))

    scored: List[tuple[float, Dict[str, str]]] = []
    for item in catalog:
        name_tokens = set(TOKEN_RE.findall(item["name"].lower()))
        desc_tokens = set(TOKEN_RE.findall(item["description"].lower()))
        matched_name = tokens & name_tokens
        matched_desc = tokens & desc_tokens
        # Skill adında ayırt edici bir eşleşme, ya da açıklamada en az iki
        # ayırt edici eşleşme şart. Tek genel kelimeyle skill yüklenmez.
        if matched_name:
            score = 3.0 + 2.0 * sum(_weight(t) for t in matched_name) + sum(
                _weight(t) for t in matched_desc
            )
        elif len(matched_desc) >= 2:
            score = sum(_weight(t) for t in matched_desc)
        else:
            continue
        if role and role.lower() in desc_tokens:
            score += 1.0
        scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))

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
