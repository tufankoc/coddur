from __future__ import annotations

"""Deterministik Proje Haritası (Single Source of Truth — `.coddur/PROJECT_MAP.md`).

Her tur başında ve her kodlama batch'i sonrası sıfır LLM maliyetiyle gerçek
dosyalardan üretilir. Tüm ajanlar (Araştırmacı, Baş Komutan, Kodlayıcı, Tester,
Hata Yöneticisi) kütüphane sürümlerini, klasör/dosya rollerini, asset yollarını
ve sayfaları/rotaları bu tek dosyadan okur.
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

_IGNORE_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".next",
    "dist",
    "build",
    ".coddur",
    "workspaces",
}

_DIR_DESCRIPTIONS: Dict[str, str] = {
    "src": "Ana kaynak kodlar",
    "app": "Uygulama çekirdeği / sayfalar",
    "pages": "Web sayfaları / rotalar",
    "components": "Tekrar kullanılabilir UI bileşenleri",
    "public": "Doğrudan servis edilen statik dosyalar ve medya",
    "assets": "Görseller, ikonlar, stiller ve medya assetleri",
    "static": "Statik CSS/JS ve görsel dosyalar",
    "images": "Görsel dosyaları (PNG/JPG/WebP/SVG)",
    "styles": "CSS / Tailwind stil dosyaları",
    "scripts": "Başlatıcı, otomasyon ve yardımcı betikler",
    "config": "Yapılandırma ve profil dosyaları",
    "tests": "Otomatik birim ve entegrasyon testleri",
    "docs": "Dokümantasyon ve mimari notlar",
    "web": "Web arayüzü (HTML/CSS/JS)",
    "coddur": "Coddur Python orkestrasyon çekirdeği",
}

_ASSET_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico", ".woff2", ".mp4", ".css"}


def _extract_dependencies(workspace: Path) -> List[str]:
    deps: List[str] = []

    pkg = workspace / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            for section in ("dependencies", "devDependencies"):
                for name, ver in (data.get(section) or {}).items():
                    deps.append(f"npm:{name}@{ver}")
        except Exception:
            pass

    pyproj = workspace / "pyproject.toml"
    if pyproj.exists():
        text = pyproj.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r'"([A-Za-z0-9_.\-\[\]]+\s*[><=~!][^"]+)"', text):
            deps.append(f"py:{m.group(1)}")

    # HTML içindeki CDN / kütüphane linklerini de yakala (örn. Tailwind CDN, Google Fonts)
    for html_path in list(workspace.glob("*.html")) + list(workspace.glob("web/*.html")) + list(workspace.glob("public/*.html")):
        try:
            html = html_path.read_text(encoding="utf-8", errors="replace")
            for url in re.findall(r'(?:src|href)=["\'](https?://[^"\']+)["\']', html):
                if any(k in url.lower() for k in ("tailwind", "cdn", "fonts", "unpkg", "jsdelivr", "alpine", "htmx")):
                    deps.append(f"cdn:{url}")
        except Exception:
            pass

    return list(dict.fromkeys(deps))[:40]


def _scan_structure(workspace: Path, max_files: int = 120) -> tuple[Dict[str, List[str]], List[str], List[str]]:
    by_dir: Dict[str, List[str]] = {}
    assets: List[str] = []
    entries: List[str] = []
    total = 0

    for root, dirs, filenames in os.walk(workspace):
        dirs[:] = [d for d in sorted(dirs) if d not in _IGNORE_DIRS]
        rel_dir = Path(root).relative_to(workspace)
        dir_key = "." if str(rel_dir) == "." else str(rel_dir).replace("\\", "/")

        for fname in sorted(filenames):
            rel_file = (rel_dir / fname) if dir_key != "." else Path(fname)
            rel_str = str(rel_file).replace("\\", "/")
            ext = Path(fname).suffix.lower()

            by_dir.setdefault(dir_key, []).append(fname)
            if ext in _ASSET_EXTS:
                assets.append(rel_str)
            if fname in ("index.html", "main.py", "server.py", "app.py", "App.tsx", "page.tsx", "layout.tsx"):
                entries.append(rel_str)

            total += 1
            if total >= max_files:
                return by_dir, assets, entries
    return by_dir, assets, entries


def build_project_map_markdown(
    workspace: Path,
    *,
    project_name: str = "",
    repo_url: str = "",
    description: str = "",
    branch: str = "main",
) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    deps = _extract_dependencies(workspace)
    by_dir, assets, entries = _scan_structure(workspace)

    lines: List[str] = [
        f"# PROJECT_MAP — {project_name or workspace.name}",
        f"_Otomatik güncellendi: {now} (Tek Doğruluk Kaynağı — tüm ajanlar buradan okur)_",
        "",
        "## 1. Proje Kimliği & Bağlantılar",
        f"- **Ad:** {project_name or workspace.name}",
        f"- **GitHub Repo:** {repo_url or '(yerel / belirtilmedi)'}",
        f"- **Dal (Branch):** `{branch}`",
        f"- **Kök Dizin:** `{workspace}`",
    ]
    if description.strip():
        lines.append(f"- **Açıklama:** {description.strip()}")

    lines.extend(["", "## 2. Kütüphaneler, Sürümler & Dış Linkler"])
    if deps:
        for d in deps:
            lines.append(f"- `{d}`")
    else:
        lines.append("- _(Henüz bağımlılık dosyası yok — eklendiğinde buraya otomatik işlenir)_")

    lines.extend(["", "## 3. Açıklamalı Dosya & Klasör Yapısı"])
    if by_dir:
        for dkey, files in by_dir.items():
            top = dkey.split("/")[0]
            hint = _DIR_DESCRIPTIONS.get(top, "Proje klasörü") if dkey != "." else "Proje kök dizini"
            preview = ", ".join(f"`{f}`" for f in files[:15])
            extra = f" (+{len(files) - 15} dosya)" if len(files) > 15 else ""
            lines.append(f"- **`{dkey}/`** — _{hint}_: {preview}{extra}")
    else:
        lines.append("- _(Boş çalışma dizini)_")

    lines.extend(["", "## 4. Asset & Medya Haritası"])
    if assets:
        for a in assets[:35]:
            lines.append(f"- `{a}`")
    else:
        lines.append("- _(Henüz görsel/CSS asset yok — önerilen konumlar: `assets/` veya `public/images/`)_")

    lines.extend(["", "## 5. Giriş Noktaları & Ana Sayfalar"])
    if entries:
        for e in entries[:20]:
            lines.append(f"- `{e}`")
    else:
        lines.append("- _(Henüz giriş dosyası yok)_")

    return "\n".join(lines) + "\n"


def refresh_project_map(
    workspace: Path,
    *,
    project_name: str = "",
    repo_url: str = "",
    description: str = "",
    branch: str = "main",
) -> str:
    """`.coddur/PROJECT_MAP.md` dosyasını oluşturur/günceller ve içeriğini döndürür."""
    md = build_project_map_markdown(
        workspace,
        project_name=project_name,
        repo_url=repo_url,
        description=description,
        branch=branch,
    )
    map_dir = workspace / ".coddur"
    map_dir.mkdir(parents=True, exist_ok=True)
    (map_dir / "PROJECT_MAP.md").write_text(md, encoding="utf-8")
    return md
