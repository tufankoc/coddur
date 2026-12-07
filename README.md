# Coddur

RTX 5060 (8 GB VRAM) + LM Studio + NVIDIA NIM ücretsiz bulut + Aider tabanlı hibrit otonom kodlama orkestratörü.

## Mimari

- **Ajan Zinciri:** Çevirmen (TR → EN) → Araştırmacı → Baş Komutan (TODO planı) → Kodlayıcı → Tester → Fixer/Danışman döngüsü. Her turda testler çalışır; proje gereklilikleri (brief) tamamlanana kadar zincir devam eder.
- **Kodlama Motorları:**
  - **Aider** (yerel LM Studio): Architect/Editor modu, `--auto-test`, otomatik git commit.
  - **Doğrudan API** (bulut): Aider/litellm katmanı olmadan sağlayıcının sohbet uç noktasından tam dosya içerikleri alınır ve çalışma dizinine yazılır. NVIDIA NIM için varsayılan moddur.
- **Sağlayıcılar:** `lmstudio` (yerel, internetsiz), `nvidia` (NVIDIA NIM ücretsiz katman, OpenAI uyumlu), `openai_compatible` (harici). Her aşama için birincil + yedek sağlayıcı/model tanımlanabilir.
- **Kontrol Paneli (FastAPI + PWA):** `0.0.0.0:8420` portunda çalışır. Proje gerekliliklerini girip tek tıkla otonom zinciri başlatabilirsiniz.
- **Depolama:** Yerel SQLite (`data/coddur.db`). API anahtarları `data/secrets.json` (0600) içinde tutulur, git'e girmez.

## Proje Gereklilikleri ile Otonom Çalışma

1. **+ Yeni Proje** → “Proje Gereklilikleri” alanına maddeleri yazın (ör. `- JWT giriş`, `- pytest testleri`, `- aylık özet grafiği`).
2. “Projeyi oluşturur oluşturmaz ajan zincirini başlat” işaretliyse zincir hemen başlar; değilse üst çubuktaki **▶ Projeyi Çalıştır** düğmesiyle başlatın.
3. Baş Komutan her turda eksik gereklilikler için TODO üretir; kodlayıcı uygular, tester doğrular.
4. Testler geçtiğinde **Kabul Hakemi** gereklilikleri kontrol eder: `ACCEPTED` ise proje tamamlanır, `GAPS:` varsa eksikler bir sonraki tura taşınır.

## NVIDIA NIM (Ücretsiz Bulut)

- `build.nvidia.com` üzerinden `nvapi-…` anahtarı alın.
- Arayüzde **Bulut Motorlar** sekmesinden anahtarı kaydedin (veya `NVIDIA_API_KEY` ortam değişkenini kullanın).
- **Motor Profili** seçicisinden:
  - `Yerel 5060 (İnternetsiz)` — her şey yerelde, bulut yalnızca yedek.
  - `NVIDIA NIM (Ücretsiz Bulut)` — VRAM kullanmadan tamamen bulutta.
  - `Hibrit: Bulut Beyin + Yerel Eller` — planlama bulutta, kod yerelde.
  - `NVIDIA Ağır (Kimi K3.1 Pro)` — en yüksek kalite, yoğun saatlerde yavaşlayabilir.

## Kurulum

```bash
# 1. Aider kurulumu (Python 3.12 izole ortam)
uv tool install --python 3.12 aider-chat

# 2. Coddur bağımlılıkları
uv sync --extra dev
```

## Çalıştırma

```bash
# Mac / Linux
./scripts/start_mac.sh

# Windows 5060 PC
scripts\start_windows.bat
```

Sunucu açıldığında:
- Yerel: `http://127.0.0.1:8420`
- Ev ağı (Mac / iPhone): `http://192.168.68.99:8420`

## Testler

```bash
uv run pytest -q
```
