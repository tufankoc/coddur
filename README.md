# Coddur

RTX 5060 (8 GB VRAM) + LM Studio + NVIDIA NIM ücretsiz bulut + Aider tabanlı hibrit otonom kodlama orkestratörü.

## Mimari

- **Ajan Zinciri:** Çevirmen (TR → EN) → Araştırmacı → Baş Komutan (TODO planı) → Kodlayıcı / Görsel Üretici → Tester → Fixer/Danışman döngüsü. Her turda testler çalışır; proje gereklilikleri (brief) tamamlanana kadar zincir devam eder.
- **Canlı Yönlendirme:** Görev çalışırken arayüzdeki "Ek Prompt" çubuğundan yeni talimat gönderebilirsiniz; talimat bir sonraki adım/turda Baş Komutan'a ve ilgili ajana öncelikli olarak enjekte edilir, zincir yeniden şekillenir. Görev bitmişse aynı çalışma dizininde devam turu açılır.
- **Kodlama Motorları:**
  - **Aider** (yerel LM Studio): Architect/Editor modu, `--auto-test`, otomatik git commit.
  - **Doğrudan API** (bulut): Aider/litellm katmanı olmadan sağlayıcının sohbet uç noktasından tam dosya içerikleri alınır ve çalışma dizinine yazılır. NVIDIA NIM için varsayılan moddur.
- **Sağlayıcılar:** `lmstudio` (yerel, internetsiz), `nvidia` (NVIDIA NIM ücretsiz katman, OpenAI uyumlu), `openai_compatible` (harici). Her aşama için birincil + yedek sağlayıcı/model tanımlanabilir.
- **Güncel Yazılım Bilgisi (MCP):** `config/mcp_servers.yaml` içindeki MCP sunucuları (varsayılan: Context7) ajanlara güncel kütüphane dokümanlarını verir; projedeki kütüphaneler otomatik algılanıp görev başında sorgulanır ve `.coddur/LIVE_DOCS.md` dosyasına yazılır. Node/`npx` yoksa sessizce atlanır, zincir durmaz. `GET /api/docs?library=fastapi&topic=dependencies` ile elle de denenebilir.
- **Çoklu Platform Testi:** Test komutu projeye göre otomatik seçilir: npm, pytest, cargo, go, flutter, swift, gradle/Android, maven, dotnet, cmake, ruby, composer, mix. Mobil projelerde otomatik başlatma yerine çalıştırma talimatı raporlanır.
- **Kontrol Paneli (FastAPI + PWA):** `0.0.0.0:8420` portunda çalışır. Proje gerekliliklerini girip tek tıkla otonom zinciri başlatabilirsiniz.
- **Depolama:** Yerel SQLite (`data/coddur.db`). API anahtarları `data/secrets.json` (0600) içinde tutulur, git'e girmez.

## Çıktı & Güvenilirlik

- **Üretilen kod kaybolmaz:** Görev izole bir git worktree'de çalışır; bitince tüm değişiklikler commit'lenir ve ana çalışma dizinine geri birleştirilir. Birleştirme çakışırsa çıktı `coddur/<görevid>` dalında korunur ve arayüzde yolu bildirilir.
- **Görünür çıktı:** Her görev sonunda `.coddur/reports/<görevid>.md` raporu yazılır (tamamlanan TODO'lar, commit'ler, diff özeti, test çıktısı) ve Savaş Odası'na "Nihai Görev Raporu" olarak düşer.
- **Sahte başarı engeli:** Kodlayıcı çalıştığı halde tek bir dosya bile değişmediyse "testler geçti" olsa bile görev tamamlanmış sayılmaz.
- **Yeniden başlatmaya dayanıklı:** Sunucu kapanıp açıldığında yarıda kalmış görevler `interrupted` olarak işaretlenir (sonsuza dek "çalışıyor" görünmez) ve kuyruktaki görev otomatik sürdürülür.
- **Log şişmesi yok:** Görev başına son 2000 log satırı tutulur; tam ajan konuşmaları ayrı tabloda saklanır.
- **Uygulama otomatik ayağa kalkar:** Görev başarıyla bitince çalışma dizinindeki uygulama (Node/Vite, FastAPI, Python, statik site) arka planda başlatılır ve URL'si rapora/loga yazılır. Arayüzden "Uygulamayı Başlat / Durdur" ile de yönetilir; çıktı `.coddur/app.log`, durum `.coddur/app.json` içinde.
- **Kendi kendine tekrar:** Proje ayarındaki "Maksimum tur" zincirin kaç tura kadar süreceğini, "Otomatik tekrar" ise başarılı görevden sonra aynı hedefin kaç kez daha iyileştirilerek yeniden çalışacağını belirler.
- **Elle test talimatları:** Proje kartına yazdığınız "şunlar çalışmalı / şu şartları kontrol et" metinleri Baş Komutan, Tester ve Kabul Hakemi'ne iletilir.
- **Klasör yapısı görünür:** Arayüzdeki "Klasör Yapısı" sekmesinden tüm dosya ağacı görülür, dosyalar önizlenir. Ajanlar her turda kompakt ağacı + `.coddur/PROJECT_MAP.md` haritasını alır; körlemesine dosya okumak zorunda kalmaz.
- **Skill playbook'ları:** `config/skills.yaml` ile `SKILL.md` kütüphanesi (Gemini/Esat dahil) taranır; her TODO için rol + görev metniyle en çok örtüşen 1-2 skill gövdesi yüklenir. 2.000+ skill'in tamamı bağlama dökülmez.
- **MCP araç adımları:** Baş Komutan `[mcp] ... | MCP: sunucu/araç {"arg": "değer"}` atayabilir; `config/mcp_servers.yaml` içindeki herhangi bir MCP sunucusu zincir içinde çağrılır.
- **Bağımsız doğrulayıcı:** Kodu yazan modelden ayrı bir `verifier` ajanı diff'i onaylamadan görev tamamlanmaz (itiraz ederse yeni tur açılır).
- **Kanıt (proof):** Her TODO'nun kanıtı (yazılan dosyalar, üretilen görseller, MCP yanıtı, test sonucu) adım kaydına ve nihai rapora işlenir.
- **Bütçe koruması:** Görev başına çağrı ve süre sınırı: `CODDUR_MAX_MODEL_CALLS` (varsayılan 200) ve `CODDUR_MAX_TASK_MINUTES` (varsayılan 300).
- **Denetim günlüğü (journal):** Her görev olayı SQLite'ta hash zinciriyle tutulur; rapor zincirin bozulup bozulmadığını gösterir.
- **Alt ajan (delegate):** `[delegate] ... | PROMPT: ...` TODO'ları kendi git worktree'si ve kendi bütçesiyle ayrı bir zincir olarak koşar; sonucu mailbox'a ve Savaş Odası'na raporlar. Derinlik sınırı: `CODDUR_MAX_DELEGATION_DEPTH` (varsayılan 1) ve tur başına en fazla 1 delegate — alt ajanların kartopu gibi çoğalması engellenir.
- **Projeler kalıcıdır, üzerine eklenir:** Proje silme ucu yoktur; ajanlar mevcut dosyaları koruyarak artımlı çalışır. `git reset --hard`, `git clean -fd`, `rm -rf`, `Remove-Item -Recurse`, `del /s`, `rd /s` gibi toplu silme/sıfırlama komutları deterministik güvenlik filtresiyle engellenir. "Silip baştan yapalım" yalnızca kullanıcının açık talebiyle ve tek dosya düzeyinde geçerlidir.
- **JSON TODO planı (çoklu LLM zinciri):** Baş Komutan tercihen `{"todos":[{"role","title","prompt","model","depends_on"}]}` şablonuyla plan döndürür; aynı turda farklı roller/modeller farklı TODO'ları üstlenir. TODO'ya özel `model` yalnız `config/models.yaml` içinde kayıtlıysa uygulanır (uydurma model kimlikleri yok sayılır). Şema: `GET /api/pipeline/todo-template`.
- **Ajanlar arası mailbox:** delegate sonuçları `agent_mail` tablosunda tutulur; Baş Komutan her turda okunmamış mesajları bağlamına alır (`GET /api/tasks/{id}/mail`).
- **Kalıcı direktifler:** `.coddur/INSTRUCTIONS.md` her turda ajanlara iletilir (görev sürerken düzenlenirse bir sonraki turda devreye girer); `.coddur/MEMORY.md` görev notlarını biriktirir.
- **Self-improving roster:** rollerin önceki görevlerden çıkardığı dersler proje bazında saklanır ve aynı rolde sonraki görevde prompta yüklenir.

## Görsel Üretici (Text-to-Image)

- `models/image/` altındaki **tüm** modeller taranır: FLUX.1-schnell bileşenleri ve tek dosyalık SDXL/SD checkpoint'leri (`.safetensors`, `.ckpt`, `.gguf`).
- **Normal mod** FLUX kuruluysa onu kullanır; değilse elinizdeki ilk checkpoint'e (sansürsüz modeller dahil) otomatik düşer. **Sansürsüz mod** önce sansürsüz olarak işaretlenen modelleri seçer. Arayüzden belirli bir model de seçebilirsiniz.
- Windows 5060 PC'de **Modelleri Kur / İndir** düğmesi `scripts/install_image_models.ps1` betiğini arka planda başlatır; kendi model URL'lerinizi betikteki `$ExtraModels` listesine ekleyebilirsiniz.
- **Otomatik indirme:** Üretim başlatıldığında motor veya model eksikse Windows'ta indirme kendiliğinden arka planda başlar (çift indirme engellenir); durum sayfası ilerlemeyi otomatik tazeler.
- **Zincir içi görsel ajanı:** Baş Komutan `[illustrator]` TODO'ları atadığında görseller otomatik üretilip projenin `assets/generated/` klasörüne yazılır. Tek TODO'da çoklu görsel için promptları `||` ile ayırın. +18/sansürsüz istekler sansürsüz model modunda çalışır; **yalnızca yetişkinler** için geçerlidir, reşit olmayan + cinsel içerik motor tarafından reddedilir.
- Windows PC kapalıyken görsel üretimi bu makinede kurulu motor varsa yerelde denenir; yoksa net bir hata döner.
- **Qwen-Image 2.1** de desteklenir (`Qwen-Image-2.1-Turbo-Q4_K_S.gguf` + `Qwen3VL-8B-Instruct-Q4_K_M.gguf` + `qwen_image_2.1_vae_bf16.safetensors`). 8 GB VRAM'de CPU offload ile yavaş ama yüksek kalitededir; `CODDUR_IMAGE_MODEL=qwen-image-2.1-turbo` ile açıkça seçilir.
- Üretilen her dosya doğrulanır (gerçek görsel başlığı, boyut) ve yanına `.json` sidecar yazılır: prompt, model, en-boy, nitelikler. Metni `.png` olarak kaydeden sahte çıktılar reddedilir; coder metadata'yı uydurmaz, sidecar'ı okur.
- Görsel TODO'ları her turda yeniden üretilmez: workspace'teki geçerli görsel sayısı ölçülür, yalnız eksik olan üretilir.

## Model Kaydı ve Benchmark

- `config/models.yaml`: her model quant, VRAM, bağlam, hız sınıfı ve yetenekleriyle tanımlanır (`reasoning`, `code`, `vision`, `uncensored`, `tts`, `image`...). "Ana model" yoktur; roller yeteneğe göre seçilir.
- `scripts/model_bench.py`: 12 sabit görevle bir modeli ölçer; geçme oranı, süre ve tok/s değerlerini `data/model_bench.json`'a yazar. Bir modeli ana model yapmadan önce bu tabloya bakın.
- 8 GB VRAM'de (RTX 5060) 16 GB+ ağırlıklı modeller CPU offload ile 2-5 tok/s'ye düşer; benchmark bunu sayısal olarak gösterir.

## Anlatıcı (TTS)

- `[narrator]` TODO'ları senaryoyu yazar ve yerel TTS ile sese çevirir: Windows'ta SAPI, macOS'ta `say`, kuruluysa Piper (`models/tts/*.onnx`).
- TTS yoksa görev patlamaz: senaryo `assets/audio/narration_N.txt` olarak kaydedilir.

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

# Windows 5060 PC (çift tık: scripts\Coddur_Baslat.bat)
scripts\start_windows.bat
```

Windows'ta `uv` yoksa `.venv\Scripts\python.exe -m coddur` geri dönüşü kullanılır (`coddur/__main__.py`).
`.bat` dosyaları `.gitattributes` sayesinde her zaman CRLF olarak checkout edilir.

Sunucu açıldığında:
- Yerel: `http://127.0.0.1:8420`
- Ev ağı (Mac / iPhone): `http://192.168.68.99:8420`

## Testler

```bash
uv run pytest -q
```
