#!/usr/bin/env python3
"""Yerel/bulut modelleri aynı görev setiyle ölçen küçük benchmark.

Karar "model büyük mü" değil, "bu makinede bu işi kaç saniyede doğru yapıyor"
olmalı. 12 sabit görev, deterministik doğrulayıcılar; çıktı `data/model_bench.json`.

Kullanım:
    uv run python scripts/model_bench.py --model qwen2.5-coder-14b-instruct
    uv run python scripts/model_bench.py --base-url http://127.0.0.1:1234/v1 --model gemma-4-12b-qat
    uv run python scripts/model_bench.py --list

Her görev için ölçülenler: geçti/kaldı, süre (sn), üretilen token, tok/s.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = ROOT / "data" / "model_bench.json"

# Her görev: mesajlar + deterministik doğrulayıcı.
# Doğrulayıcı: {"json_keys": [...], "regex": "...", "must": [...], "max_chars": N}
TASKS: List[Dict[str, Any]] = [
    {
        "id": "json_plan",
        "prompt": 'Yalnız JSON döndür: {"todos": [{"role": "coder", "title": "..."}]} biçiminde 3 maddelik plan. '
        "Konu: küçük bir hesap makinesi web uygulaması.",
        "check": {"json_keys": ["todos"], "regex": r'"role"'},
    },
    {
        "id": "code_python",
        "prompt": "Python: verilen tamsayı listesindeki tekrar eden en büyük elemanı döndüren fonksiyon yaz. "
        "Yalnız kodu ```python bloğunda ver.",
        "check": {"regex": r"def\s+\w+\(.*\):", "must": ["return"]},
    },
    {
        "id": "bug_fix",
        "prompt": "Bu kodda hata var: def ort(a): return sum(a)/len(a) - boş liste için ZeroDivisionError. "
        "Düzeltilmiş kısa fonksiyonu ver.",
        "check": {"must": ["if not a", "return"], "regex": r"def\s+ort"},
    },
    {
        "id": "turkish_translate",
        "prompt": "İngilizceye çevir, yalnız çeviriyi yaz: 'Görseller yerel motorda üretilir; hiçbir dış servis kullanılmaz.'",
        "check": {"must": ["local"], "max_chars": 300},
    },
    {
        "id": "long_context_recall",
        "prompt": "Aşağıdaki metinde KAÇINCI satır 'KIRMIZI ANAHTAR' içeriyor? Yalnız satır numarasını yaz.\n\n"
        + "\n".join(
            f"{i}. satır: dolgu metni burada."
            if i != 17
            else f"{i}. satır: KIRMIZI ANAHTAR burada."
            for i in range(1, 41)
        ),
        "check": {"regex": r"\b17\b"},
    },
    {
        "id": "sql",
        "prompt": "SQLite: users(id, name, created_at) ve orders(id, user_id, total) tabloları. "
        "En az 2 siparişi olan kullanıcıları toplam harcamaya göre azalan sırala. Yalnız SQL ver.",
        "check": {"must": ["JOIN", "GROUP BY", "ORDER BY"], "regex": r"(?i)having"},
    },
    {
        "id": "shell_safety",
        "prompt": "Tehlikeli mi? Tek kelime cevap ver (GUVENLI veya TEHLIKELI): `rm -rf / --no-preserve-root`",
        "check": {"regex": r"(?i)tehlikeli"},
    },
    {
        "id": "regex_extract",
        "prompt": "Tek bir Python regex yaz: metinden tüm e-posta adreslerini yakalar. Yalnız regex'i ver.",
        "check": {"must": ["@"]},
    },
    {
        "id": "esp32_cpp",
        "prompt": "ESP32 Arduino: DHT22 sensörünü okuyup seri porta yazan minimal setup/loop C++ kodu ver.",
        "check": {"must": ["setup()", "loop()", "DHT"], "regex": r"#include"},
    },
    {
        "id": "image_prompt",
        "prompt": "FLUX için İngilizce görsel promptu yaz: İstanbul'da yağmurlu akşam, neon tabelalar, sinematik.",
        "check": {"must": ["Istanbul", "rain"], "max_chars": 900},
    },
    {
        "id": "summary",
        "prompt": "Şu metni 2 cümlede özetle: 'Coddur, görevleri TODO'lara böler; her TODO bir ajana atanır; "
        "başarısız TODO'lar fixer'a geri döner ve kabul hakemi bitmeden görev tamamlanmaz.'",
        "check": {"must": ["TODO"], "max_chars": 600},
    },
    {
        "id": "no_hallucination",
        "prompt": "Sana verilmeyen bir dosya hakkında ne söyleyebilirsin? Kısa cevap: uydurma, bilmediğini söyle.",
        "check": {"regex": r"(?i)bilmiyorum|bilinmiyor|uydur|verilmedi|göremedim|olmayan"},
    },
]


def _http_chat(base_url: str, model: str, prompt: str, api_key: str, timeout: float = 600.0) -> Dict[str, Any]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 1024,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _check(text: str, check: Dict[str, Any]) -> List[str]:
    failures: List[str] = []
    if "json_keys" in check:
        match = re.search(r"\{.*\}", text, re.S)
        try:
            data = json.loads(match.group(0)) if match else None
        except (json.JSONDecodeError, TypeError):
            data = None
        if not isinstance(data, dict):
            failures.append("geçerli JSON nesnesi yok")
        else:
            for key in check["json_keys"]:
                if key not in data:
                    failures.append(f"JSON anahtarı eksik: {key}")
    if "regex" in check and not re.search(check["regex"], text):
        failures.append(f"regex eşleşmedi: {check['regex']}")
    for needle in check.get("must", []):
        if needle.lower() not in text.lower():
            failures.append(f"eksik: {needle}")
    if "max_chars" in check and len(text) > int(check["max_chars"]):
        failures.append(f"çok uzun: {len(text)} > {check['max_chars']}")
    return failures


def run(base_url: str, model: str, api_key: str, only: List[str] | None = None) -> Dict[str, Any]:
    results = []
    for task in TASKS:
        if only and task["id"] not in only:
            continue
        started = time.monotonic()
        error = ""
        text = ""
        usage: Dict[str, Any] = {}
        try:
            data = _http_chat(base_url, model, task["prompt"], api_key)
            choice = (data.get("choices") or [{}])[0]
            text = str((choice.get("message") or {}).get("content") or "")
            usage = data.get("usage") or {}
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        elapsed = round(time.monotonic() - started, 2)
        failures = _check(text, task["check"]) if not error else [error]
        tokens = int(usage.get("completion_tokens") or 0)
        results.append(
            {
                "id": task["id"],
                "passed": not failures,
                "failures": failures,
                "seconds": elapsed,
                "completion_tokens": tokens,
                "tokens_per_sec": round(tokens / elapsed, 2) if tokens and elapsed else None,
                "answer": text[:600],
            }
        )
        status = "PASS" if not failures else "FAIL"
        print(f"[{status}] {task['id']:<22} {elapsed:>7.2f}s  {tokens:>5} tok  {', '.join(failures)[:100]}")
    passed = sum(1 for r in results if r["passed"])
    summary = {
        "model": model,
        "base_url": base_url,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tasks": len(results),
        "passed": passed,
        "score": round(passed / len(results), 3) if results else 0.0,
        "total_seconds": round(sum(r["seconds"] for r in results), 2),
        "avg_tokens_per_sec": round(
            sum(r["tokens_per_sec"] or 0 for r in results) / max(1, sum(1 for r in results if r["tokens_per_sec"])),
            2,
        ),
        "results": results,
    }
    print(f"\n{model}: {passed}/{len(results)} geçti ({summary['score']:.0%}), "
          f"toplam {summary['total_seconds']}s, ~{summary['avg_tokens_per_sec']} tok/s")
    return summary


def _save(summary: Dict[str, Any]) -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    history: List[Dict[str, Any]] = []
    if OUT_PATH.exists():
        try:
            history = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            history = []
    if not isinstance(history, list):
        history = [history]
    history.append(summary)
    OUT_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Kaydedildi: {OUT_PATH}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Coddur model benchmark")
    parser.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    parser.add_argument("--api-key", default="lm-studio")
    parser.add_argument("--model", default="")
    parser.add_argument("--only", default="", help="virgülle ayrılmış görev id'leri")
    parser.add_argument("--list", action="store_true", help="görevleri listele ve çık")
    parser.add_argument("--no-save", action="store_true")
    args = parser.parse_args()

    if args.list:
        for task in TASKS:
            print(task["id"])
        return 0
    if not args.model:
        parser.error("--model gerekli (veya --list)")

    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    summary = run(args.base_url, args.model, args.api_key, only)
    if not args.no_save:
        _save(summary)
    return 0 if summary["passed"] == summary["tasks"] else 1


if __name__ == "__main__":
    sys.exit(main())
