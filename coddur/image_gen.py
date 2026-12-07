from __future__ import annotations

"""Yerel RTX 5060 (8 GB VRAM) Text-to-Image Motoru (stable-diffusion.cpp).

İki yerel model desteklenir:
  - normal:     FLUX.1-schnell (GGUF Q4_K_S + T5-Q4 + CLIP-L + VAE) — 4 adım, hızlı web/UI/tipografi
  - uncensored: Juggernaut-XL v9 (.safetensors, sıfır safety checker) — 20 adım, tam özgür üretim
"""

import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from coddur.config import DEFAULT_DATA_DIR, ROOT_DIR
from coddur.lmstudio import LMStudioBridge

ImageMode = Literal["normal", "uncensored"]

TOOLS_DIR = ROOT_DIR / "tools" / "sdcpp"
MODELS_DIR = ROOT_DIR / "models" / "image"
GENERATED_DIR = DEFAULT_DATA_DIR / "generated_images"
INSTALL_LOG = DEFAULT_DATA_DIR / "image_install.log"

FLUX_FILES = [
    "flux1-schnell-Q4_K_S.gguf",
    "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
    "clip_l.safetensors",
    "ae.safetensors",
]
JUGGERNAUT_FILE = "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"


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


def get_image_status() -> Dict[str, Any]:
    sd_bin = find_sd_binary()
    flux_ready = all((MODELS_DIR / f).exists() and (MODELS_DIR / f).stat().st_size > 100_000_000 for f in FLUX_FILES)
    jugg_path = MODELS_DIR / JUGGERNAUT_FILE
    jugg_ready = jugg_path.exists() and jugg_path.stat().st_size > 1_000_000_000

    log_tail: List[str] = []
    if INSTALL_LOG.exists():
        log_tail = INSTALL_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]

    images: List[Dict[str, Any]] = []
    if GENERATED_DIR.exists():
        for p in sorted(GENERATED_DIR.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True)[:24]:
            images.append({"filename": p.name, "size_kb": round(p.stat().st_size / 1024, 1)})

    return {
        "engine_ready": sd_bin is not None,
        "engine_bin": str(sd_bin) if sd_bin else None,
        "models": {
            "normal": {
                "name": "FLUX.1-schnell (Q4_K_S)",
                "ready": flux_ready,
                "size_gb": round(sum(_file_gb(MODELS_DIR / f) for f in FLUX_FILES), 2),
            },
            "uncensored": {
                "name": "Juggernaut-XL v9 (Uncensored)",
                "ready": jugg_ready,
                "size_gb": _file_gb(jugg_path),
            },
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
) -> List[str]:
    if mode == "uncensored":
        cmd = [
            str(sd_bin),
            "-m",
            str(MODELS_DIR / JUGGERNAUT_FILE),
            "-p",
            prompt,
            "-W",
            str(width),
            "-H",
            str(height),
            "--steps",
            "20",
            "--cfg-scale",
            "6.0",
            "--vae-tiling",
            "-o",
            str(output_path),
        ]
        if negative_prompt.strip():
            cmd.extend(["-n", negative_prompt.strip()])
        return cmd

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


def generate_image(
    prompt: str,
    mode: ImageMode = "normal",
    width: int = 1024,
    height: int = 1024,
    negative_prompt: str = "",
    output_dir: Optional[Path] = None,
    unload_llm_first: bool = True,
) -> Dict[str, Any]:
    sd_bin = find_sd_binary()
    if not sd_bin:
        raise RuntimeError("stable-diffusion.cpp (`sd-cli.exe`) henüz kurulmamış veya indirme devam ediyor.")

    status = get_image_status()
    if not status["models"][mode]["ready"]:
        raise RuntimeError(f"Seçili görsel modeli ({status['models'][mode]['name']}) henüz inmemiş.")

    if unload_llm_first:
        LMStudioBridge().unload_model(None)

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
    )
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"Görsel üretim hatası: {(proc.stderr or proc.stdout)[-800:]}")

    return {
        "ok": True,
        "filename": fname,
        "path": str(out_path),
        "mode": mode,
        "duration_ms": elapsed_ms,
    }
