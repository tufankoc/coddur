from __future__ import annotations

"""Yerel metin-konuşma (TTS) motoru: Windows SAPI, macOS `say`, Piper.

Video/anlatım hattının ilk taşı. Hiçbiri kurulu değilse görev patlamaz:
`available=False` döner, ajan senaryoyu `.txt` olarak kaydeder.

Harici Python bağımlılığı yoktur; her arka uç bir sistem aracıdır.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional


def _on_windows() -> bool:
    return os.name == "nt"


def _find_piper() -> Optional[str]:
    for name in ("piper", "piper.exe"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _piper_voice() -> Optional[str]:
    """Piper ses modeli: CODDUR_PIPER_VOICE veya models/tts/*.onnx içindeki ilk dosya."""
    explicit = os.environ.get("CODDUR_PIPER_VOICE")
    if explicit:
        return explicit
    from coddur.config import ROOT_DIR

    tts_dir = ROOT_DIR / "models" / "tts"
    if tts_dir.exists():
        for path in sorted(tts_dir.glob("*.onnx")):
            return str(path)
    return None


def tts_status() -> Dict[str, Any]:
    """Kullanılabilir TTS arka uçlarını listeler."""
    backends = []
    if _on_windows():
        backends.append("windows-sapi")
    if shutil.which("say"):
        backends.append("macos-say")
    if _find_piper() and _piper_voice():
        backends.append("piper")
    return {"available": bool(backends), "backends": backends}


def _synthesize_windows(text: str, out_path: Path, voice: str = "", rate: int = 0) -> None:
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        + (f"try {{ $s.SelectVoice('{voice}') }} catch {{}} " if voice else "")
        + f"$s.Rate = {int(rate)}; "
        + f"$s.SetOutputToWaveFile('{out_path}'); "
        "$s.Speak([Console]::In.ReadToEnd()); $s.Dispose()"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        input=text,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"Windows SAPI hatası: {(proc.stderr or proc.stdout)[-500:]}")


def _synthesize_macos(text: str, out_path: Path, voice: str = "", rate: int = 180) -> None:
    aiff = out_path.with_suffix(".aiff")
    cmd = ["say", "-o", str(aiff), "-r", str(rate or 180)]
    if voice:
        cmd.extend(["-v", voice])
    subprocess.run(cmd, input=text, text=True, check=True, timeout=600)
    if shutil.which("afconvert"):
        subprocess.run(
            ["afconvert", str(aiff), str(out_path), "-f", "WAVE", "-d", "LEI16"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        aiff.unlink(missing_ok=True)
    else:
        aiff.replace(out_path.with_suffix(".aiff"))


def _synthesize_piper(text: str, out_path: Path, voice: str = "") -> None:
    piper = _find_piper()
    model = voice or _piper_voice()
    if not piper or not model:
        raise RuntimeError("Piper veya ses modeli bulunamadı.")
    proc = subprocess.run(
        [piper, "--model", model, "--output_file", str(out_path)],
        input=text,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"Piper hatası: {(proc.stderr or proc.stdout)[-500:]}")


def synthesize(
    text: str,
    out_path: Path,
    *,
    voice: str = "",
    rate: int = 0,
    backend: str = "",
) -> Dict[str, Any]:
    """Metni WAV dosyasına çevirir. Arka uç seçilmezse mevcut en iyisi kullanılır."""
    text = (text or "").strip()
    if not text:
        raise RuntimeError("Seslendirilecek metin boş.")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    status = tts_status()
    if not status["available"]:
        raise RuntimeError("Hiç TTS arka ucu yok (Windows SAPI / macOS say / Piper).")

    chosen = backend or ("piper" if "piper" in status["backends"] else status["backends"][0])
    if chosen == "windows-sapi":
        _synthesize_windows(text, out_path, voice, rate)
    elif chosen == "macos-say":
        _synthesize_macos(text, out_path, voice, rate or 180)
    elif chosen == "piper":
        _synthesize_piper(text, out_path, voice)
    else:
        raise RuntimeError(f"Bilinmeyen TTS arka ucu: {chosen}")

    return {
        "ok": True,
        "backend": chosen,
        "path": str(out_path),
        "bytes": out_path.stat().st_size if out_path.exists() else 0,
        "chars": len(text),
    }
