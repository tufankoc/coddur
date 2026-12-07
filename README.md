# Coddur

RTX 5060 (8 GB VRAM) + LM Studio + Aider tabanlı, internetsiz çalışabilen hibrit otonom kodlama orkestratörü.

## Mimari

- **Motor (Aider Architect/Editor):** Ana düşünce modeli (`qwen3.8-27b-heretic-abliterated-uncensored`) mimariyi ve görev planını çıkarır; kodlayıcı (`qwen2.5-coder-14b-instruct` veya `fast_8gb` profili) uygular, `--auto-test` ile test eder ve git commit alır.
- **Kontrol Paneli (FastAPI + PWA):** Windows 5060 PC üzerinde `0.0.0.0:8420` portunda çalışır. Ev ağındaki Mac ve iPhone tarayıcılarından (Ana Ekrana Ekle → PWA) hedef verilir, canlı çıktı izlenir.
- **Dış Danışman Paketi:** İnternet gerektirmeyen yerel çalışma esastır; istenirse tek tıkla kopyalanabilir bağlam paketi üretip dış modellere (DeepSeek/Qwen Web vb.) manuel danışmaya uygundur.
- **Depolama:** Yerel SQLite (`data/coddur.db`). Depo katmanı ileride Supabase'e geçilebilecek şekilde soyutlanmıştır.

## Kurulum

```bash
# 1. Aider kurulumu (Python 3.12 izole ortam)
uv tool install --python 3.12 aider-chat

# 2. Coddur bağımlılıkları
uv sync --extra dev
```

## Çalıştırma (Hazır Olduğunda)

```bash
# Mac / Linux
./scripts/start_mac.sh

# Windows 5060 PC
scripts\start_windows.bat
```

Sunucu açıldığında:
- Yerel: `http://127.0.0.1:8420`
- Ev ağı (Mac / iPhone): `http://192.168.68.99:8420`
