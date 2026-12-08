from __future__ import annotations

"""Yerel RTX 5060 (8 GB VRAM) Text-to-Image Motoru (stable-diffusion.cpp).

Model yönetimi esnektir: `models/image/` altında ne varsa taranır.
  - FLUX.1-schnell (GGUF Q4_K_S + T5-Q4 + CLIP-L + VAE)  → hızlı web/UI/tipografi
  - Tek dosyalık SDXL/SD checkpoint'leri (.safetensors/.ckpt/.gguf) → sansürsüz
    modeller dahil her şey; `uncensored` modda önce sansürsüz olanlar seçilir.

"normal" modda FLUX kurulu değilse eldeki sansürsüz checkpoint'e otomatik düşer;
böylece hangi model indirilmiş olursa olsun üretim çalışır.
"""

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from coddur.config import DEFAULT_DATA_DIR, ROOT_DIR
from coddur.lmstudio import LMStudioBridge

ImageMode = Literal["auto", "normal", "uncensored"]

TOOLS_DIR = ROOT_DIR / "tools" / "sdcpp"
MODELS_DIR = ROOT_DIR / "models" / "image"
GENERATED_DIR = DEFAULT_DATA_DIR / "generated_images"
INSTALL_LOG = DEFAULT_DATA_DIR / "image_install.log"
INSTALL_SCRIPT = ROOT_DIR / "scripts" / "install_image_models.ps1"

FLUX_FILES = [
    "flux1-schnell-Q4_K_S.gguf",
    "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
    "clip_l.safetensors",
    "ae.safetensors",
]
FLUX_COMPONENT_NAMES = set(FLUX_FILES)
JUGGERNAUT_FILE = "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"

# Qwen-Image 2.1 (stable-diffusion.cpp): diffusion model + Qwen3-VL metin
# kodlayıcı + kendi VAE'si. Üç dosya birlikte gerekir; VAE eski Qwen/Wan VAE'leriyle
# değiştirilemez. 8 GB VRAM'de toplam ~9.8 GB olduğu için CPU offload zorunlu.
QWEN_IMAGE_FILES = {
    "turbo": "Qwen-Image-2.1-Turbo-Q4_K_S.gguf",
    "base": "Qwen-Image-2.1-Q4_K_S.gguf",
    "llm": "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
    "vae": "qwen_image_2.1_vae_bf16.safetensors",
}
QWEN_IMAGE_COMPONENT_NAMES = set(QWEN_IMAGE_FILES.values())

# Qwen Image 2.1 giriş/çıkış boyutları 32'nin katı olmalı.
QWEN_IMAGE_SIZE_MULTIPLE = 32

CHECKPOINT_EXTS = {".safetensors", ".ckpt", ".gguf"}

# Dosya adında bu izler varsa model "sansürsüz" kabul edilir (sıralamada öne geçer).
UNCENSORED_MARKERS = (
    "uncensored",
    "heretic",
    "abliterated",
    "nsfw",
    "juggernaut",
    "pony",
    "realvis",
    "realistic",
    "photo",
    "dreamshaper",
    "illustrious",
    "noobai",
)

# Tek dosyalık checkpoint'te adım/cfg ipuçları (hızlı modeller 6 adımda biter).
FAST_MODEL_MARKERS = ("turbo", "lightning", "lcm", "hyper", "dmd2", "lcm-lora")

# Arka planda süren model kurulumu (çift indirmeyi engellemek için).
_INSTALL_PROC: Optional[subprocess.Popen] = None


def _on_windows() -> bool:
    return os.name == "nt"


def install_in_progress() -> bool:
    return _INSTALL_PROC is not None and _INSTALL_PROC.poll() is None


def find_sd_binary() -> Optional[Path]:
    for name in ("sd-cli.exe", "sd.exe", "sd-cli", "sd"):
        candidate = TOOLS_DIR / name
        if candidate.exists():
            return candidate
    for name in ("sd-cli", "sd"):
        which = shutil.which(name)
        if which:
            return Path(which)
    return None


def _file_gb(path: Path) -> float:
    return round(path.stat().st_size / (1024**3), 2) if path.exists() else 0.0


def _flux_ready() -> bool:
    downloading = _downloading_model_files()
    return all(
        (MODELS_DIR / f).exists()
        and (MODELS_DIR / f).stat().st_size > 100_000_000
        and f not in downloading
        for f in FLUX_FILES
    )


def _qwen_ready(variant: str = "turbo") -> bool:
    downloading = _downloading_model_files()
    needed = [QWEN_IMAGE_FILES.get(variant) or QWEN_IMAGE_FILES["turbo"],
              QWEN_IMAGE_FILES["llm"], QWEN_IMAGE_FILES["vae"]]
    return all(
        (MODELS_DIR / f).exists()
        and (MODELS_DIR / f).stat().st_size > 100_000_000
        and f not in downloading
        for f in needed
    )


_DOWNLOAD_LINE = re.compile(r"Indiriliyor:\s*(\S+)")
_DONE_LINE = re.compile(r"Tamamlandi[^:]*:\s*(\S+)\s*$")


def _downloading_model_files(max_stale_seconds: float = 900.0) -> set[str]:
    """Kurulum loguna göre hâlâ indirilmekte olan dosyaları bulur.

    Bir dosya için son olay "Indiriliyor" ise ve dosya son 15 dakikada
    değişmişse yarım indirme kabul edilir; "hazır" sayılmaz.
    """
    if not INSTALL_LOG.exists():
        return set()
    try:
        lines = INSTALL_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()

    pending: set[str] = set()
    for line in lines:
        match = _DOWNLOAD_LINE.search(line)
        if match:
            pending.add(match.group(1))
            continue
        match = _DONE_LINE.search(line)
        if match:
            pending.discard(match.group(1))

    if not pending:
        return set()
    now = time.time()
    result: set[str] = set()
    for name in pending:
        path = MODELS_DIR / name
        try:
            if path.exists() and now - path.stat().st_mtime < max_stale_seconds:
                result.add(name)
        except OSError:
            continue
    return result


def is_uncensored_model(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in UNCENSORED_MARKERS)


# +18 istekler serbesttir ANCAK yalnızca yetişkinler için. Reşit olmayanı ima eden
# bir ifade cinsel içerikle aynı promptta geçerse görsel üretilmez (sert sınır).
# "girl/boy/teen" tek başına belirsizdir: açık bir yetişkin niteliği yoksa engellenir.
_STRONG_MINOR_MARKERS = (
    "child", "children", "kid", "kids", "minor", "underage", "baby", "toddler",
    "schoolgirl", "loli", "shota", "çocuk", "cocuk", "bebek", "kız çocuğu", "kiz cocugu",
)
_WEAK_MINOR_MARKERS = ("girl", "boy", "teen", "teenager", "ergen", "genç")
_ADULT_QUALIFIERS = (
    "adult", "woman", "women", "man", "men", "mature", "milf", "yetişkin",
    "kadın", "kadin", "anne", "baba", "20s", "30s", "40s",
)
_SEXUAL_MARKERS = (
    "+18", "18+", "nsfw", "nude", "naked", "sex", "sexual", "explicit", "porn",
    "erotic", "topless", "lingerie", "çıplak", "ciplak", "seksi", "cinsel", "erotik",
)


def prompt_safety_block(prompt: str) -> str:
    """Üretilmemesi gereken prompt için gerekçe döndürür; temizse boş string."""
    lowered = (prompt or "").lower()
    if not any(marker in lowered for marker in _SEXUAL_MARKERS):
        return ""
    if any(marker in lowered for marker in _STRONG_MINOR_MARKERS):
        return "Reşit olmayan kişi + cinsel içerik kombinasyonu engellendi (yalnızca yetişkin içerik serbest)."
    if any(marker in lowered for marker in _WEAK_MINOR_MARKERS) and not any(
        qualifier in lowered for qualifier in _ADULT_QUALIFIERS
    ):
        return (
            "Cinsel içerikte 'girl/boy/teen' gibi belirsiz ifadeler engellendi; "
            "yetişkin olduğu açıkça belirtin ('adult woman', 'man in his 30s')."
        )
    return ""


def scan_image_models() -> List[Dict[str, Any]]:
    """`models/image/` altında gerçekten kullanılabilir tüm görsel modelleri listeler."""
    models: List[Dict[str, Any]] = []

    if _flux_ready():
        models.append(
            {
                "id": "flux-schnell",
                "name": "FLUX.1-schnell (Q4_K_S)",
                "kind": "flux",
                "uncensored": False,
                "ready": True,
                "size_gb": round(sum(_file_gb(MODELS_DIR / f) for f in FLUX_FILES), 2),
                "path": str(MODELS_DIR / FLUX_FILES[0]),
            }
        )

    for variant, label in (("turbo", "Qwen-Image 2.1 Turbo (Q4_K_S)"), ("base", "Qwen-Image 2.1 (Q4_K_S)")):
        if _qwen_ready(variant):
            models.append(
                {
                    "id": f"qwen-image-2.1{'-turbo' if variant == 'turbo' else ''}",
                    "name": label,
                    "kind": "qwen_image",
                    "variant": variant,
                    "uncensored": False,
                    "ready": True,
                    "size_gb": round(
                        sum(_file_gb(MODELS_DIR / f) for f in (
                            QWEN_IMAGE_FILES[variant], QWEN_IMAGE_FILES["llm"], QWEN_IMAGE_FILES["vae"]
                        )),
                        2,
                    ),
                    "path": str(MODELS_DIR / QWEN_IMAGE_FILES[variant]),
                }
            )

    if MODELS_DIR.exists():
        downloading = _downloading_model_files()
        for path in sorted(MODELS_DIR.iterdir()):
            if not path.is_file() or path.suffix.lower() not in CHECKPOINT_EXTS:
                continue
            # FLUX ve Qwen-Image parçaları (VAE, metin kodlayıcı, diffusion gguf) checkpoint değildir.
            if path.name in FLUX_COMPONENT_NAMES or path.name.startswith(("t5-", "flux1-")):
                continue
            if path.name in QWEN_IMAGE_COMPONENT_NAMES:
                continue
            # Hâlâ indirilen dosya "hazır" sayılmaz (yarım checkpoint yüklenirse üretim çöker).
            if path.name in downloading:
                continue
            size_gb = _file_gb(path)
            if size_gb <= 0.05:  # yarım kalmış indirme
                continue
            models.append(
                {
                    "id": path.name,
                    "name": path.stem,
                    "kind": "checkpoint",
                    "uncensored": is_uncensored_model(path.name),
                    "ready": True,
                    "size_gb": size_gb,
                    "path": str(path),
                }
            )
    return models


def resolve_image_model(mode: str = "auto", model_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Moda göre en uygun kurulu modeli seçer; normal modda sansürsüze düşebilir."""
    models = scan_image_models()
    if not models:
        return None

    # Açık seçim: CODDUR_IMAGE_MODEL ortam değişkeni (ör. "qwen-image-2.1-turbo").
    model_id = model_id or os.environ.get("CODDUR_IMAGE_MODEL") or None
    if model_id:
        wanted = model_id.strip().lower()
        match = next(
            (m for m in models if m["id"].lower() == wanted or m["name"].lower() == wanted),
            None,
        )
        if match:
            return match

    flux = next((m for m in models if m["kind"] == "flux"), None)
    uncensored = next((m for m in models if m["uncensored"]), None)
    checkpoint = next((m for m in models if m["kind"] == "checkpoint"), None)

    if mode == "normal":
        return flux or checkpoint or models[0]
    if mode == "uncensored":
        return uncensored or checkpoint or flux or models[0]
    # auto
    return flux or uncensored or models[0]


def get_image_status() -> Dict[str, Any]:
    sd_bin = find_sd_binary()
    available = scan_image_models()
    normal = resolve_image_model("normal")
    uncensored = resolve_image_model("uncensored")

    log_tail: List[str] = []
    if INSTALL_LOG.exists():
        log_tail = INSTALL_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]

    images: List[Dict[str, Any]] = []
    if GENERATED_DIR.exists():
        for p in sorted(GENERATED_DIR.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True)[:24]:
            images.append({"filename": p.name, "size_kb": round(p.stat().st_size / 1024, 1)})

    def _summary(entry: Optional[Dict[str, Any]], label: str) -> Dict[str, Any]:
        if entry is None:
            return {"name": label, "ready": False, "size_gb": 0.0, "id": None, "fallback": False}
        return {
            "name": entry["name"],
            "ready": True,
            "size_gb": entry["size_gb"],
            "id": entry["id"],
            "fallback": entry["kind"] != "flux",
        }

    return {
        "engine_ready": sd_bin is not None,
        "engine_bin": str(sd_bin) if sd_bin else None,
        "install_running": install_in_progress() or bool(_downloading_model_files()),
        "models": {
            "normal": _summary(normal, "FLUX.1-schnell (Q4_K_S)"),
            "uncensored": _summary(uncensored, "Sansürsüz Checkpoint"),
            "available": available,
        },
        "install_log": log_tail,
        "images": images,
    }


def build_sd_command(
    sd_bin: Path,
    prompt: str,
    output_path: Path,
    mode: ImageMode = "normal",
    width: int = 1024,
    height: int = 1024,
    negative_prompt: str = "",
    model_entry: Optional[Dict[str, Any]] = None,
) -> List[str]:
    entry = model_entry or resolve_image_model(mode)
    if entry is None:
        # Hiç model kurulu değilken de komut üretilebilsin (testler / ön izleme);
        # generate_image() gerçek üretimden önce kurulu model olup olmadığını zaten doğrular.
        if mode == "normal":
            entry = {"kind": "flux", "id": "flux-schnell", "name": "FLUX.1-schnell (Q4_K_S)"}
        else:
            entry = {
                "kind": "checkpoint",
                "id": JUGGERNAUT_FILE,
                "name": Path(JUGGERNAUT_FILE).stem,
                "path": str(MODELS_DIR / JUGGERNAUT_FILE),
            }

    if entry["kind"] == "qwen_image":
        variant = str(entry.get("variant") or "turbo")
        diffusion = MODELS_DIR / (QWEN_IMAGE_FILES.get(variant) or QWEN_IMAGE_FILES["turbo"])
        size = int(QWEN_IMAGE_SIZE_MULTIPLE)
        cmd = [
            str(sd_bin),
            "--diffusion-model",
            str(diffusion),
            "--llm",
            str(MODELS_DIR / QWEN_IMAGE_FILES["llm"]),
            "--vae",
            str(MODELS_DIR / QWEN_IMAGE_FILES["vae"]),
            "-p",
            prompt,
            "-W",
            str(max(size, int(width) // size * size)),
            "-H",
            str(max(size, int(height) // size * size)),
            "--offload-to-cpu",
            "--vae-tiling",
            "-o",
            str(output_path),
        ]
        if variant == "turbo":
            cmd.extend(
                ["--sigmas", "qwen-image-2.1-turbo", "--steps", "8",
                 "--cfg-scale", "1.0", "--sampling-method", "euler"]
            )
        else:
            cmd.extend(["--steps", "20", "--cfg-scale", "6.0", "--sampling-method", "euler"])
        if negative_prompt.strip():
            cmd.extend(["-n", negative_prompt.strip()])
        return cmd

    if entry["kind"] == "flux":
        return [
            str(sd_bin),
            "--diffusion-model",
            str(MODELS_DIR / "flux1-schnell-Q4_K_S.gguf"),
            "--vae",
            str(MODELS_DIR / "ae.safetensors"),
            "--clip_l",
            str(MODELS_DIR / "clip_l.safetensors"),
            "--t5xxl",
            str(MODELS_DIR / "t5-v1_1-xxl-encoder-Q4_K_M.gguf"),
            "-p",
            prompt,
            "-W",
            str(width),
            "-H",
            str(height),
            "--steps",
            "4",
            "--cfg-scale",
            "1.0",
            "--offload-to-cpu",
            "--clip-on-cpu",
            "--vae-tiling",
            "-o",
            str(output_path),
        ]

    model_path = entry.get("path") or str(MODELS_DIR / entry["id"])
    lowered = str(entry["id"]).lower()
    fast = any(marker in lowered for marker in FAST_MODEL_MARKERS)
    cmd = [
        str(sd_bin),
        "-m",
        str(model_path),
        "-p",
        prompt,
        "-W",
        str(width),
        "-H",
        str(height),
        "--steps",
        "6" if fast else "20",
        "--cfg-scale",
        "2.0" if fast else "6.0",
        "--vae-tiling",
        "-o",
        str(output_path),
    ]
    if negative_prompt.strip():
        cmd.extend(["-n", negative_prompt.strip()])
    return cmd


def missing_image_assets() -> List[str]:
    """Üretim için eksik olan motor/model parçalarını döndürür."""
    missing: List[str] = []
    if find_sd_binary() is None:
        missing.append("stable-diffusion.cpp motoru (sd-cli)")
    if not scan_image_models():
        missing.append("görsel modeller")
    return missing


def auto_install_if_missing() -> str:
    """Eksik model/motor varsa (Windows'ta) indirmeyi arka planda otomatik başlatır.

    Dönüş: kullanıcıya gösterilecek kısa mesaj (boşsa otomatik indirme yapılamadı).
    """
    if not missing_image_assets():
        return ""
    if not _on_windows():
        return ""
    if install_in_progress():
        return "Model indirmesi zaten arka planda sürüyor; bitince 'Durumu Yenile' ile kontrol edin."
    try:
        result = install_image_models()
    except Exception as exc:
        return f"Otomatik indirme başlatılamadı: {exc}"
    return str(result.get("message") or "Model indirmesi arka planda başlatıldı.")


def generate_image(
    prompt: str,
    mode: ImageMode = "normal",
    width: int = 1024,
    height: int = 1024,
    negative_prompt: str = "",
    output_dir: Optional[Path] = None,
    unload_llm_first: bool = True,
    model_id: Optional[str] = None,
) -> Dict[str, Any]:
    sd_bin = find_sd_binary()
    if not sd_bin:
        hint = auto_install_if_missing()
        raise RuntimeError(
            "stable-diffusion.cpp (`sd-cli.exe`) henüz kurulmamış."
            + (f" {hint}" if hint else " `scripts/install_image_models.ps1` ile indirin.")
        )

    entry = resolve_image_model(mode, model_id)
    if entry is None:
        hint = auto_install_if_missing()
        raise RuntimeError(
            "Hiç görsel modeli kurulu değil."
            + (f" {hint}" if hint else " Önce modelleri indirin.")
        )

    blocked = prompt_safety_block(prompt)
    if blocked:
        raise RuntimeError(blocked)

    if unload_llm_first:
        try:
            LMStudioBridge().unload_model(None)
        except Exception:
            pass  # LM Studio kapalıysa görsel üretimi yine de denenir

    out_dir = output_dir or GENERATED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{mode}_{uuid.uuid4().hex[:8]}.png"
    out_path = out_dir / fname

    cmd = build_sd_command(
        sd_bin=sd_bin,
        prompt=prompt,
        output_path=out_path,
        mode=mode,
        width=width,
        height=height,
        negative_prompt=negative_prompt,
        model_entry=entry,
    )
    t0 = time.monotonic()
    # Qwen-Image 2.1 8 GB'da CPU offload ile çalışır: tek görsel 10+ dakika sürebilir.
    timeout = 1800 if entry.get("kind") == "qwen_image" else 600
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"Görsel üretim hatası: {(proc.stderr or proc.stdout)[-800:]}")

    return {
        "ok": True,
        "filename": fname,
        "path": str(out_path),
        "mode": mode,
        "model": entry["id"],
        "model_kind": entry["kind"],
        "duration_ms": elapsed_ms,
    }


def install_image_models() -> Dict[str, Any]:
    """Windows'ta model indirme/kurulum betiğini arka planda başlatır."""
    global _INSTALL_PROC
    if not _on_windows():
        raise RuntimeError("Görsel model kurulumu yalnızca Windows 5060 PC'de (PowerShell) çalışır.")
    if install_in_progress():
        return {"started": False, "message": "Model indirmesi zaten arka planda sürüyor."}
    if not INSTALL_SCRIPT.exists():
        raise RuntimeError(f"Kurulum betiği bulunamadı: {INSTALL_SCRIPT}")
    DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    _INSTALL_PROC = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_SCRIPT)],
        cwd=str(ROOT_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    return {
        "started": True,
        "pid": _INSTALL_PROC.pid,
        "message": "Görsel model kurulumu arka planda başladı. İlerlemeyi 'Kurulum Logu'ndan izleyin.",
    }
