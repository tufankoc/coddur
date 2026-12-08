from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from coddur.config import DEFAULT_DATA_DIR, CoddurConfig, ProviderSettings

SECRETS_PATH = Path(
    os.environ.get("CODDUR_SECRETS_PATH") or (DEFAULT_DATA_DIR / "secrets.json")
)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"

# build.nvidia.com ücretsiz kataloğundan sohbet/kod için doğrulanmış modeller.
# `roles` yalnızca UI/preset önerisidir; her rol her modeli seçebilir.
NVIDIA_CURATED_MODELS: List[Dict[str, Any]] = [
    {
        "id": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "label": "Nemotron 3.5 Lightning 30B-A3B",
        "kind": "reasoning",
        "context": 131072,
        "roles": ["lead", "coder", "researcher"],
        "note": "Hızlı MoE akıl yürütme — varsayılan bulut beyin.",
    },
    {
        "id": "nvidia/nemotron-3-ultra-550b-a55b",
        "label": "Nemotron 3 Ultra 550B-A55B",
        "kind": "reasoning",
        "context": 131072,
        "roles": ["lead", "researcher"],
        "note": "En güçlü planlama/sentez; yavaş ama derin.",
    },
    {
        "id": "nvidia/nemotron-3.5-bolt-e4b",
        "label": "Nemotron 3.5 Bolt E4B",
        "kind": "chat",
        "context": 32768,
        "roles": ["tester", "fixer", "translator"],
        "note": "Çok hızlı küçük model — özet, çeviri, test raporu.",
    },
    {
        "id": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "label": "Nemotron 3 Nano Omni 30B-A3B",
        "kind": "reasoning",
        "context": 131072,
        "roles": ["researcher", "coder"],
        "note": "Çok kipli (metin+görsel) akıl yürütme.",
    },
    {
        "id": "poolside/laguna-xs-2.1",
        "label": "Poolside Laguna XS 2.1",
        "kind": "code",
        "context": 131072,
        "roles": ["coder"],
        "note": "Kodlama odaklı — Aider editörü için güçlü aday.",
    },
    {
        "id": "z-ai/glm-5.3-flash",
        "label": "GLM 5.3 Flash",
        "kind": "chat",
        "context": 131072,
        "roles": ["coder", "lead"],
        "note": "Hızlı genel amaçlı; kod ve araç kullanımı iyi.",
    },
    {
        "id": "minimaxai/minimax-m3.1-flash",
        "label": "MiniMax M3.1 Flash",
        "kind": "chat",
        "context": 131072,
        "roles": ["coder", "researcher"],
        "note": "Uzun bağlam, hızlı yanıt.",
    },
    {
        "id": "mistralai/mistral-large-4-1t-a52b",
        "label": "Mistral Large 4 (1T-A52B)",
        "kind": "chat",
        "context": 131072,
        "roles": ["lead", "researcher"],
        "note": "Güçlü genel akıl yürütme ve talimat takibi.",
    },
    {
        "id": "moonshotai/kimi-k3.1-pro",
        "label": "Kimi K3.1 Pro",
        "kind": "reasoning",
        "context": 131072,
        "roles": ["lead", "researcher", "coder"],
        "note": "Ajanik görevlerde güçlü; yoğun saatlerde 503 dönebilir.",
    },
    {
        "id": "stepfun-ai/step-5-preview",
        "label": "StepFun Step-5 Preview",
        "kind": "reasoning",
        "context": 131072,
        "roles": ["researcher", "coder"],
        "note": "Çok kipli genel model.",
    },
]

# Sohbet dışı (embedding / guard / görsel tanıma) modelleri UI listesinden ayıklar.
_NON_CHAT_MARKERS = (
    "embed",
    "nvclip",
    "nemoguard",
    "content-safety",
    "safety-guard",
    "detector",
    "retriever",
    "decider",
    "calibration",
    "gliner",
    "topic-control",
)

# Katalogda görünse de bu hesapta `/chat/completions` 404 dönen modeller.
NVIDIA_UNAVAILABLE = {
    "bigcode/starcoder2-15b",
    "google/gemma-3-12b-it",
    "google/gemma-3-4b-it",
    "nvidia/cosmos-reason2-8b",
}


class ProviderError(RuntimeError):
    """Sağlayıcı çağrısı başarısız (ağ, kimlik, kota veya boş yanıt)."""


class ProviderNotConfigured(ProviderError):
    """Sağlayıcı için API anahtarı / adres tanımlı değil."""


@dataclass
class ResolvedProvider:
    name: str
    label: str
    base_url: str
    api_key: str
    kind: str = "cloud"
    free: bool = True
    default_model: str = ""
    max_rpm: int = 40
    context_window: int = 32768
    max_output_tokens: int = 8192
    fallback: Optional[str] = None

    @property
    def is_local(self) -> bool:
        return self.kind == "local"

    @property
    def timeout(self) -> float:
        # Yerel 8B/12B modeller 8192 bağlamda uzun yanıt üretirken 15 dk asılı
        # kalabiliyordu; 6 dk sonra hata verip zincirin devam etmesini sağla.
        return 360.0 if self.is_local else 240.0


DEFAULT_PROVIDER_SETTINGS: Dict[str, ProviderSettings] = {
    "lmstudio": ProviderSettings(
        label="LM Studio (Yerel 5060)",
        base_url="http://127.0.0.1:1234/v1",
        api_key="lm-studio",
        kind="local",
        free=True,
        default_model="qwen2.5-coder-14b-instruct",
        max_rpm=0,
        context_window=32768,
        fallback="nvidia",
    ),
    "nvidia": ProviderSettings(
        label="NVIDIA NIM (Ücretsiz Bulut)",
        base_url=NVIDIA_BASE_URL,
        api_key_env="NVIDIA_API_KEY",
        kind="cloud",
        free=True,
        default_model="nvidia/nemotron-3.5-lightning-30b-a3b",
        max_rpm=40,
        context_window=131072,
        fallback="lmstudio",
    ),
}


# --- Gizli anahtar deposu (data/secrets.json, 0600) ---


def _read_secrets() -> Dict[str, Any]:
    try:
        raw = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def read_provider_secret(provider: str) -> str:
    entry = _read_secrets().get(provider) or {}
    if isinstance(entry, str):
        return entry
    return str(entry.get("api_key") or "")


def write_provider_secret(provider: str, api_key: str) -> Path:
    secrets = _read_secrets()
    secrets[provider] = {
        "api_key": api_key.strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SECRETS_PATH.write_text(json.dumps(secrets, indent=2), encoding="utf-8")
    try:
        SECRETS_PATH.chmod(0o600)
    except OSError:
        pass
    return SECRETS_PATH


def delete_provider_secret(provider: str) -> bool:
    secrets = _read_secrets()
    if provider not in secrets:
        return False
    secrets.pop(provider, None)
    SECRETS_PATH.write_text(json.dumps(secrets, indent=2), encoding="utf-8")
    try:
        SECRETS_PATH.chmod(0o600)
    except OSError:
        pass
    return True


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return "•" * len(key)
    return f"{key[:6]}…{key[-4:]}"


# --- Sağlayıcı çözümleme ---


def provider_settings(config: CoddurConfig, name: str) -> ProviderSettings:
    base = DEFAULT_PROVIDER_SETTINGS.get(name)
    override = config.providers.get(name)
    if override is None:
        if base is None:
            raise ProviderNotConfigured(f"Bilinmeyen sağlayıcı: {name}")
        return base
    if base is None:
        return override
    merged = base.model_dump()
    merged.update(override.model_dump(exclude_unset=True))
    return ProviderSettings.model_validate(merged)


def resolve_provider(
    config: CoddurConfig,
    name: str,
    *,
    api_base: Optional[str] = None,
    api_key_env: Optional[str] = None,
) -> ResolvedProvider:
    if name == "openai_compatible":
        base_url = (api_base or os.environ.get("CODDUR_ADVISOR_API_BASE") or "").rstrip("/")
        env_name = api_key_env or "CODDUR_ADVISOR_API_KEY"
        api_key = os.environ.get(env_name, "").strip()
        if not base_url or not api_key:
            raise ProviderNotConfigured(
                "Harici API ayarları eksik: `api_base` ve `api_key_env` ortam değişkeni gerekli."
            )
        return ResolvedProvider(
            name=name,
            label="Harici OpenAI API",
            base_url=base_url,
            api_key=api_key,
            kind="cloud",
            free=False,
            max_rpm=0,
        )

    settings = provider_settings(config, name)

    # LM Studio ayarları geriye dönük uyumluluk için config.lmstudio'dan da okunur.
    base_url = (api_base or settings.base_url or "").rstrip("/")
    if not base_url and name == "lmstudio":
        base_url = config.lmstudio.base_url.rstrip("/")

    env_name = api_key_env or settings.api_key_env or ""
    api_key = os.environ.get(env_name, "").strip() if env_name else ""
    if not api_key:
        api_key = read_provider_secret(name)
    if not api_key:
        api_key = (settings.api_key or "").strip()
    if not api_key and name == "lmstudio":
        api_key = config.lmstudio.api_key or "lm-studio"

    if not base_url:
        raise ProviderNotConfigured(f"{settings.label or name}: API adresi tanımlı değil.")
    if not api_key:
        raise ProviderNotConfigured(
            f"{settings.label or name}: API anahtarı yok. "
            "Arayüzden 'Bulut Motorlar' bölümüne girin veya NVIDIA_API_KEY ortam değişkenini ayarlayın."
        )

    return ResolvedProvider(
        name=name,
        label=settings.label or name,
        base_url=base_url,
        api_key=api_key,
        kind=settings.kind or "cloud",
        free=settings.free,
        default_model=settings.default_model,
        max_rpm=settings.max_rpm,
        context_window=settings.context_window,
        max_output_tokens=settings.max_output_tokens,
        fallback=settings.fallback or None,
    )


# --- Model kataloğu ---


def is_chat_model(model_id: str) -> bool:
    lowered = model_id.lower()
    return not any(marker in lowered for marker in _NON_CHAT_MARKERS)


def _normalize_model_entry(model_id: str) -> Dict[str, Any]:
    curated = next((m for m in NVIDIA_CURATED_MODELS if m["id"] == model_id), None)
    if curated:
        return dict(curated)
    return {
        "id": model_id,
        "label": model_id,
        "kind": "chat",
        "context": 32768,
        "roles": [],
        "note": "",
    }


def fetch_model_catalog(provider: ResolvedProvider, timeout: float = 12.0) -> List[Dict[str, Any]]:
    """OpenAI uyumlu `/models` ucundan sohbet modellerini çeker."""
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(
                f"{provider.base_url}/models",
                headers={"Authorization": f"Bearer {provider.api_key}"},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        raise ProviderError(f"{provider.label}: model listesi alınamadı ({exc})") from exc

    ids = [item["id"] for item in payload.get("data", []) if item.get("id")]
    if provider.name == "nvidia":
        ids = [mid for mid in ids if mid not in NVIDIA_UNAVAILABLE]
    return [_normalize_model_entry(mid) for mid in ids if is_chat_model(mid)]


def curated_catalog(provider_name: str) -> List[Dict[str, Any]]:
    if provider_name == "nvidia":
        return [dict(m) for m in NVIDIA_CURATED_MODELS]
    return []


def provider_status(config: CoddurConfig, name: str) -> Dict[str, Any]:
    """Arayüz için anahtar durumu + canlı model listesi (senkron, thread'de çağırın)."""
    try:
        settings = provider_settings(config, name)
    except ProviderNotConfigured as exc:
        return {"name": name, "label": name, "online": False, "key_set": False, "error": str(exc)}

    env_name = settings.api_key_env or ""
    env_key = os.environ.get(env_name, "").strip() if env_name else ""
    stored_key = read_provider_secret(name)
    key = env_key or stored_key or settings.api_key or ("lm-studio" if name == "lmstudio" else "")
    base_url = settings.base_url or (config.lmstudio.base_url if name == "lmstudio" else "")

    status: Dict[str, Any] = {
        "name": name,
        "label": settings.label or name,
        "base_url": base_url,
        "kind": settings.kind,
        "free": settings.free,
        "default_model": settings.default_model,
        "max_rpm": settings.max_rpm,
        "context_window": settings.context_window,
        "key_set": bool(key),
        "key_source": "env" if env_key else ("secrets" if stored_key else ("config" if settings.api_key else "")),
        "key_hint": mask_key(key),
        "online": False,
        "models": [],
        "error": None,
    }
    if not key:
        status["models"] = curated_catalog(name)
        status["error"] = "API anahtarı girilmedi."
        return status

    provider = ResolvedProvider(
        name=name,
        label=settings.label or name,
        base_url=base_url.rstrip("/"),
        api_key=key,
        kind=settings.kind,
        free=settings.free,
        default_model=settings.default_model,
        max_rpm=settings.max_rpm,
        context_window=settings.context_window,
        max_output_tokens=settings.max_output_tokens,
        fallback=settings.fallback or None,
    )
    try:
        status["models"] = fetch_model_catalog(provider)
        status["online"] = True
    except ProviderError as exc:
        status["error"] = str(exc)
        status["models"] = curated_catalog(name)
    return status


# --- Eşzamanlı sohbet çağrısı (kota dostu) ---

_RATE_LIMITERS: Dict[str, "RateLimiter"] = {}


class RateLimiter:
    """Basit sıralı hız sınırlayıcı: dakikada en fazla `max_rpm` çağrı."""

    def __init__(self, max_rpm: int) -> None:
        self.min_interval = 60.0 / max_rpm if max_rpm > 0 else 0.0
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            wait = self._last + self.min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


def rate_limiter(provider: ResolvedProvider) -> RateLimiter:
    key = f"{provider.base_url}|{provider.max_rpm}"
    limiter = _RATE_LIMITERS.get(key)
    if limiter is None:
        limiter = RateLimiter(provider.max_rpm)
        _RATE_LIMITERS[key] = limiter
    return limiter


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            elif item:
                parts.append(str(item))
        return "".join(parts)
    return ""


def extract_reply(payload: Dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise ProviderError("Sağlayıcı boş `choices` döndürdü.")
    choice = choices[0] or {}
    message = choice.get("message") or {}
    text = _content_text(message.get("content")).strip()
    if not text:
        # Akıl yürütme modelleri küçük `max_tokens` ile yalnızca reasoning_content üretir.
        text = _content_text(message.get("reasoning_content")).strip()
    if not text:
        raise ProviderError(
            f"Model boş yanıt döndürdü (finish_reason={choice.get('finish_reason')})."
        )
    return text


def _merge_system_messages(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """System mesajını ilk user mesajına gömer (chat template system rolünü reddederse)."""
    system = [m for m in messages if m.get("role") == "system"]
    if not system:
        return messages
    rest = [dict(m) for m in messages if m.get("role") != "system"]
    text = "\n\n".join(str(m.get("content") or "") for m in system).strip()
    if not rest:
        return [{"role": "user", "content": text}]
    if rest[0].get("role") == "user":
        rest[0]["content"] = f"{text}\n\n---\n\n{rest[0].get('content') or ''}"
    else:
        rest.insert(0, {"role": "user", "content": text})
    return rest


def _shrink_messages(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Bağlam taşmasında en eski büyük mesajları atar; son mesajlar korunur."""
    if len(messages) <= 2:
        return messages
    target = int(sum(len(str(m.get("content") or "")) for m in messages) * 0.6)
    out = [dict(m) for m in messages]
    while len(out) > 2 and sum(len(str(m.get("content") or "")) for m in out) > target:
        # system mesajları ve son 2 mesaj korunur
        removable = [
            i for i, m in enumerate(out[:-2]) if m.get("role") != "system"
        ]
        if not removable:
            break
        del out[removable[0]]
    return out


def _adapt_request(
    payload: Dict[str, Any],
    messages: List[Dict[str, str]],
    status: int,
    body: str,
    applied: set,
) -> Optional[tuple]:
    """400/422 yanıtına göre isteği uyarlar.

    Dönüş: açıklama metni, ("system", yeni_mesajlar), ("context", yeni_mesajlar)
    ya da uyarlanabilecek bir şey yoksa None. Amaç: yerel modellerin chat
    template farklılıkları ve bağlam aşımı yüzünden görevi bırakmamak.
    """
    if status not in (400, 422):
        return None
    lowered = (body or "").lower()

    if "think" in lowered and "think" not in applied:
        for key in ("think", "enable_thinking", "reasoning_effort", "thinking"):
            if key in payload:
                payload.pop(key, None)
                applied.add("think")
                return f"thinking parametresi kaldırıldı ({key})"

    if any(k in lowered for k in ("system", "role", "template")) and "system" not in applied:
        merged = _merge_system_messages(messages)
        if merged != messages:
            applied.add("system")
            return ("system", merged)

    if any(
        k in lowered
        for k in ("context", "exceed", "too long", "n_ctx", "maximum context", "too many tokens")
    ) and "context" not in applied:
        max_tokens = int(payload.get("max_tokens") or 0)
        if max_tokens > 512:
            payload["max_tokens"] = max(512, max_tokens // 2)
            applied.add("context")
            return f"max_tokens {max_tokens} → {payload['max_tokens']}"
        shrunk = _shrink_messages(messages)
        if shrunk != messages:
            applied.add("context")
            return ("context", shrunk)
    return None


async def chat_completion(
    provider: ResolvedProvider,
    *,
    model: str,
    messages: List[Dict[str, str]],
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    extra_body: Optional[Dict[str, Any]] = None,
    retries: Optional[int] = None,
    timeout: Optional[float] = None,
) -> str:
    """OpenAI uyumlu tek sohbet çağrısı.

    - 429/5xx: üstel geri çekilme
    - 400/422: thinking parametresi, system rolü veya bağlam aşımı ise istek uyarlanıp yeniden denenir
    """
    if not model:
        raise ProviderError(f"{provider.label}: model adı boş.")

    attempts = retries if retries is not None else (0 if provider.is_local else 3)
    current = [dict(m) for m in messages]
    payload: Dict[str, Any] = {
        "model": model,
        "messages": current,
        "temperature": temperature,
        "max_tokens": max_tokens or provider.max_output_tokens,
    }
    if extra_body:
        payload.update(extra_body)

    limiter = rate_limiter(provider)
    last_error: Optional[Exception] = None
    applied: set = set()

    for attempt in range(attempts + 1):
        await limiter.acquire()
        try:
            async with httpx.AsyncClient(timeout=timeout or provider.timeout) as client:
                resp = await client.post(
                    f"{provider.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {provider.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            if resp.status_code in (400, 422):
                adapted = _adapt_request(payload, current, resp.status_code, resp.text, applied)
                if adapted is not None:
                    if isinstance(adapted, tuple):
                        kind, current = adapted[0], adapted[1]
                        payload["messages"] = current
                        note = "system rolü user mesajına gömüldü" if kind == "system" else "mesajlar kısaltıldı"
                    else:
                        note = adapted
                    # Uyarlama anında yeniden dene; geri çekilme bekleme.
                    continue
                raise ProviderError(
                    f"{provider.label} HTTP {resp.status_code}: {resp.text[:300]}"
                )
            if resp.status_code == 429 or resp.status_code >= 500:
                raise ProviderError(
                    f"{provider.label} geçici hata {resp.status_code}: {resp.text[:200]}"
                )
            resp.raise_for_status()
            return extract_reply(resp.json())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            if attempt >= attempts:
                raise ProviderError(f"{provider.label} bağlantı hatası: {exc}") from exc
        except ProviderError as exc:
            last_error = exc
            if attempt >= attempts:
                raise
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                f"{provider.label} HTTP {exc.response.status_code}: {exc.response.text[:300]}"
            ) from exc

        backoff = min(2 ** (attempt + 1), 20)
        await asyncio.sleep(backoff)

    raise ProviderError(f"{provider.label} çağrısı başarısız: {last_error}")
