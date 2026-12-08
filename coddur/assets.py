from __future__ import annotations

"""Üretilen medya dosyaları için doğrulama, manifest (sidecar) ve envanter.

T2I motoru hangi projede kullanılırsa kullanılsın sözleşme aynıdır:

- Dosya gerçekten bir görsel mi? (magic byte + boyut, uzantıya güvenilmez)
- Üretim anındaki spec yanında `.json` sidecar olarak duruyor mu?
- Workspace'te kaç geçerli görsel var? (idempotent TODO enjeksiyonu için)

Harici bağımlılık yoktur; PNG/JPEG/WebP/GIF/BMP başlıkları elle okunur.
Böylece "metni .png olarak kaydetme" gibi sahte çıktılar sessizce geçmez.
"""

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# Envanter taramasında atlanan ağır/ilgisiz dizinler.
_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", ".next", ".nuxt", "target",
    "site-packages", ".cache", ".coddur-wt",
}

_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _png_size(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xD9:
            break
        seg_len = int.from_bytes(data[i + 2 : i + 4], "big")
        if seg_len < 2:
            break
        if marker in _SOF_MARKERS:
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return width, height
        i += 2 + seg_len
    return None


def _webp_size(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        return (
            1 + int.from_bytes(data[24:27], "little"),
            1 + int.from_bytes(data[27:30], "little"),
        )
    if chunk == b"VP8 ":
        return (
            int.from_bytes(data[26:28], "little") & 0x3FFF,
            int.from_bytes(data[28:30], "little") & 0x3FFF,
        )
    if chunk == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def _gif_size(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 10 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")


def _bmp_size(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 26 or data[:2] != b"BM":
        return None
    width = int.from_bytes(data[18:22], "little", signed=True)
    height = int.from_bytes(data[22:26], "little", signed=True)
    return abs(width), abs(height)


def probe_image(path: Path, header_bytes: int = 512 * 1024) -> Optional[Dict[str, Any]]:
    """Dosya başlığından format ve piksel boyutunu çıkarır; görsel değilse None."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            data = fh.read(header_bytes)
    except OSError:
        return None
    for fmt, reader in (
        ("png", _png_size),
        ("jpeg", _jpeg_size),
        ("webp", _webp_size),
        ("gif", _gif_size),
        ("bmp", _bmp_size),
    ):
        dims = reader(data)
        if dims and dims[0] > 0 and dims[1] > 0:
            return {"format": fmt, "width": dims[0], "height": dims[1], "bytes": size}
    return None


def validate_image(
    path: Path,
    *,
    min_width: int = 64,
    min_height: int = 64,
    min_bytes: int = 1024,
) -> Tuple[bool, str]:
    """Gerçek görsel mi diye kontrol eder. (geçerli, gerekçe) döndürür."""
    if not path.exists():
        return False, "dosya yok"
    if not path.is_file():
        return False, "dosya değil"
    info = probe_image(path)
    if not info:
        return False, "geçerli görsel başlığı yok (bozuk veya sahte dosya)"
    if info["bytes"] < min_bytes:
        return False, f"dosya çok küçük ({info['bytes']} bayt)"
    if info["width"] < min_width or info["height"] < min_height:
        return False, f"çözünürlük çok düşük ({info['width']}x{info['height']})"
    return True, "ok"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def sidecar_path(image_path: Path) -> Path:
    return image_path.with_suffix(".json")


def write_sidecar(
    image_path: Path,
    *,
    prompt: str,
    model: str = "",
    mode: str = "",
    attributes: Optional[Dict[str, Any]] = None,
    task_id: str = "",
    todo: str = "",
    root: Optional[Path] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Üretim spec'ini görselin yanına `.json` olarak yazar.

    Coder ajanı metadata'yı uydurmak yerine bu dosyayı okur. Görsel doğrulanamazsa
    sidecar yazılmaz (sahte çıktıya manifest verilmez).
    """
    info = probe_image(image_path)
    if not info:
        return None
    try:
        rel = str(image_path.resolve().relative_to(root.resolve())) if root else image_path.name
    except ValueError:
        rel = image_path.name
    payload: Dict[str, Any] = {
        "schema": "coddur.asset/1",
        "file": rel,
        "sha256": sha256_file(image_path),
        "bytes": info["bytes"],
        "format": info["format"],
        "width": info["width"],
        "height": info["height"],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": {"agent": "illustrator", "model": model, "mode": mode},
        "prompt": prompt,
        "attributes": attributes or {},
        "task_id": task_id,
        "todo": todo,
    }
    if extra:
        payload.update(extra)
    target = sidecar_path(image_path)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def read_sidecar(image_path: Path) -> Optional[Dict[str, Any]]:
    target = sidecar_path(image_path)
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def iter_image_files(root: Path, limit: int = 20000) -> Iterator[Path]:
    """Workspace içindeki görsel uzantılı dosyaları ağır dizinleri atlayarak gezer."""
    if not root.exists():
        return
    count = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [
            d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".coddur-wt")
        ]
        for name in files:
            if count >= limit:
                return
            if Path(name).suffix.lower() in IMAGE_EXTENSIONS:
                count += 1
                yield Path(current) / name


def asset_inventory(root: Path) -> List[Dict[str, Any]]:
    """Geçerli görselleri sidecar bilgisiyle birlikte listeler."""
    out: List[Dict[str, Any]] = []
    for path in iter_image_files(root):
        ok, reason = validate_image(path, min_width=128, min_height=128, min_bytes=2048)
        if not ok:
            continue
        try:
            rel = str(path.resolve().relative_to(root.resolve()))
        except ValueError:
            rel = str(path)
        out.append(
            {
                "path": str(path),
                "relative": rel,
                "sidecar": read_sidecar(path),
                "sha256": sha256_file(path),
            }
        )
    return out


def count_valid_images(root: Path) -> int:
    return len(asset_inventory(root))


def find_duplicates(root: Path) -> Dict[str, List[str]]:
    """Aynı içeriğe sahip görselleri (birebir kopya) gruplar."""
    groups: Dict[str, List[str]] = {}
    for item in asset_inventory(root):
        groups.setdefault(item["sha256"], []).append(item["relative"])
    return {digest: files for digest, files in groups.items() if len(files) > 1}
