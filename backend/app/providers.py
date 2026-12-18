from dataclasses import dataclass
from typing import AsyncIterator, Callable

import httpx

from .ai.providers import anthropic, gemini, openai_compatible
from .config import settings


@dataclass(frozen=True)
class Model:
    id: str
    provider: str
    name: str
    raw_model_id: str
    description: str
    capabilities: tuple[str, ...]
    key: str
    image_input: bool = False
    context_limit: int | None = None
    byok: bool = False
    free: bool = False

    def public(self):
        return {
            "id": self.id,
            "provider": self.provider,
            "name": self.name,
            "model_id": self.raw_model_id,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "configured": bool(self.key),
            "text_input": True,
            "text_output": True,
            "image_input": self.image_input,
            "document_input": True,
            "audio_input": False,
            "audio_output": False,
            "native_realtime": False,
            "video_input": False,
            "streaming": True,
            "function_calling": False,
            "context_limit": self.context_limit,
            "free": self.free,
            "byok": self.byok,
        }


def _model(
    prefix: str,
    provider: str,
    model_name: str,
    key: str,
    image_input: bool,
    display_name: str | None = None,
    byok: bool = False,
    free: bool = False,
    context_limit: int | None = None,
) -> Model:
    capabilities = ["text", "streaming", "documents"]
    if image_input:
        capabilities.append("image")
    if byok:
        capabilities.append("byok")
    if free:
        capabilities.append("free")

    name = display_name or model_name
    description = f"{provider} {name}. Text, PDF, code and documents; "
    if byok:
        description += "Bring Your Own Key (BYOK) required for Anthropic Claude."
    else:
        description += "multimodal image and screen analysis enabled." if image_input else "text-only model."

    return Model(
        id=f"{prefix}:{model_name}",
        provider=provider,
        name=name,
        raw_model_id=model_name,
        description=description,
        capabilities=tuple(capabilities),
        key=key,
        image_input=image_input,
        context_limit=context_limit,
        byok=byok,
        free=free,
    )


def model_registry() -> list[Model]:
    return [
        # Google Gemini (Multimodal: Text, Vision, Native PDF)
        _model("gemini", "Google Gemini", settings.gemini_model, settings.gemini_api_key, settings.gemini_image_input, free=True),
        _model("gemini", "Google Gemini", "gemini-3.1-flash-lite", settings.gemini_api_key, True, display_name="Gemini 3.1 Flash Lite", free=True),
        _model("gemini", "Google Gemini", "gemini-3.5-flash-lite", settings.gemini_api_key, True, display_name="Gemini 3.5 Flash Lite", free=True),
        _model("gemini", "Google Gemini", "gemini-3.5-flash", settings.gemini_api_key, True, display_name="Gemini 3.5 Flash", free=True),
        # OpenRouter Vision & Free Models
        _model(
            "openrouter",
            "OpenRouter",
            "nvidia/nemotron-3.5-lightning:free",
            settings.openrouter_api_key,
            image_input=False,
            display_name="Nemotron 3.5 Lightning (Free)",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "z-ai/glm-5.3:free",
            settings.openrouter_api_key,
            image_input=False,
            display_name="GLM 5.3 (Free)",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "openrouter/free",
            settings.openrouter_api_key,
            image_input=True,
            display_name="OpenRouter Auto (Free)",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "google/gemma-4-31b-it:free",
            settings.openrouter_api_key,
            image_input=True,
            display_name="Gemma 4 31B (Free)",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "google/gemma-4-26b-a4b-it:free",
            settings.openrouter_api_key,
            image_input=True,
            display_name="Gemma 4 26B (Free)",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "nvidia/nemotron-3.5-super-vl:free",
            settings.openrouter_api_key,
            image_input=True,
            display_name="Nemotron 3.5 Super VL",
            free=True,
        ),
        _model(
            "openrouter",
            "OpenRouter",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
            settings.openrouter_api_key,
            image_input=True,
            display_name="Nemotron 3 Nano Omni",
            free=True,
        ),
        # Groq
        _model(
            "groq",
            "Groq",
            settings.groq_model,
            settings.groq_api_key,
            image_input=settings.groq_image_input,
            display_name="GPT-OSS 120B" if "120b" in settings.groq_model else "Llama 3.3 70B",
            free=True,
        ),
        _model(
            "groq",
            "Groq",
            "openai/gpt-oss-20b",
            settings.groq_api_key,
            image_input=False,
            display_name="GPT-OSS 20B",
            free=True,
        ),
        _model(
            "groq",
            "Groq",
            "qwen/qwen3.8-27b",
            settings.groq_api_key,
            image_input=True,
            display_name="Qwen 3.8 27B",
            free=True,
        ),
        # NVIDIA NIM
        _model(
            "nvidia",
            "NVIDIA NIM",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            settings.nvidia_api_key,
            image_input=True,
            display_name="Nemotron 3.5 Super VL 120B",
        ),
        # OpenAI API
        _model("openai", "OpenAI API", settings.openai_model, settings.openai_api_key, settings.openai_image_input),
        # Anthropic Claude (BYOK)
        _model(
            "anthropic",
            "Anthropic Claude",
            settings.anthropic_model,
            settings.anthropic_api_key,
            settings.anthropic_image_input,
            byok=True,
        ),
    ]


def get_model(model_id: str) -> Model | None:
    registry = model_registry()
    for m in registry:
        if (
            m.id == model_id
            or m.name == model_id
            or m.raw_model_id == model_id
            or m.id.endswith(":" + model_id)
        ):
            return m
    # Handle retired or aliased models smoothly
    if "11b" in model_id or "llama-3.2-11b" in model_id:
        for m in registry:
            if m.provider == "NVIDIA NIM":
                return m
    if "gemma" in model_id.lower():
        for m in registry:
            if "gemma" in m.raw_model_id.lower():
                return m
    if "gemini" in model_id.lower():
        for m in registry:
            if m.provider == "Google Gemini":
                return m
    if "groq" in model_id.lower() or "llama" in model_id.lower():
        for m in registry:
            if m.provider == "Groq" and not m.image_input:
                return m
        for m in registry:
            if m.provider == "Groq":
                return m
    return None


async def stream_completion(
    model: Model,
    messages: list[dict],
    on_usage: Callable[[dict], None] | None = None,
) -> AsyncIterator[str]:
    key = model.key
    if not key:
        if model.byok:
            raise RuntimeError(f"{model.provider} requires your Anthropic API key (BYOK). Enter your key in Settings to use Claude.")
        raise RuntimeError(f"{model.provider} is not configured. Add its API key to backend/.env and restart the server.")

    if model.provider == "Google Gemini":
        active_id = "gemini-3.1-flash-lite" if model.raw_model_id == "gemini-3.8-flash" else model.raw_model_id
        yielded = False
        try:
            async for text in gemini.stream(active_id, key, messages, on_usage):
                yielded = True
                yield text
            return
        except (RuntimeError, httpx.TimeoutException) as exc:
            if yielded:
                raise
            last_exc: Exception = exc
            for alt_id in ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash"):
                if alt_id == active_id:
                    continue
                try:
                    sent = False
                    async for text in gemini.stream(alt_id, key, messages, on_usage):
                        if not sent:
                            sent = True
                            yield f"*({model.name} unavailable; routed via {alt_id})*\n\n"
                        yield text
                    if sent:
                        return
                except (RuntimeError, httpx.TimeoutException) as alt_exc:
                    last_exc = alt_exc
            raise last_exc

    if model.provider == "OpenRouter":
        referer = next((o.strip().rstrip("/") for o in settings.omniassist_web_origin.split(",") if o.strip()), "http://localhost:5173")
        headers = {
            "HTTP-Referer": referer,
            "X-Title": "OmniAssist",
        }
        yielded = False
        try:
            async for text in openai_compatible.stream(
                model.provider,
                settings.openrouter_base_url,
                model.raw_model_id,
                key,
                messages,
                on_usage,
                extra_headers=headers,
            ):
                yielded = True
                yield text
            return
        except (RuntimeError, httpx.TimeoutException) as exc:
            err_str = str(exc).lower()
            is_transient = isinstance(exc, httpx.TimeoutException) or any(
                code in err_str for code in ("503", "429", "404", "410", "unavailable", "temporarily busy", "rate limit")
            )
            if yielded or not model.free or not is_transient:
                raise
            has_images = any(item.get("images") for item in messages)
            has_documents = any(item.get("documents") for item in messages)
            candidate_ids = (
                [
                    "openrouter:google/gemma-4-26b-a4b-it:free",
                    "openrouter:google/gemma-4-31b-it:free",
                    "openrouter:openrouter/free",
                ]
                if has_images
                else [
                    "openrouter:nvidia/nemotron-3.5-lightning:free",
                    "openrouter:z-ai/glm-5.3:free",
                    "openrouter:google/gemma-4-26b-a4b-it:free",
                    "openrouter:google/gemma-4-31b-it:free",
                    "openrouter:openrouter/free",
                ]
            )
            last_exc: Exception = exc
            for cid in candidate_ids:
                fallback = get_model(cid)
                if not fallback or not fallback.key or fallback.id == model.id:
                    continue
                try:
                    sent_notice = False
                    async for text in openai_compatible.stream(
                        fallback.provider,
                        settings.openrouter_base_url,
                        fallback.raw_model_id,
                        key,
                        messages,
                        on_usage,
                        extra_headers=headers,
                    ):
                        if not sent_notice:
                            sent_notice = True
                            yield f"*({model.name} is temporarily unavailable upstream. Routed response via {fallback.name})*\n\n"
                        yield text
                    if sent_notice:
                        return
                except (RuntimeError, httpx.TimeoutException) as fb_exc:
                    last_exc = fb_exc
            cross_ids = ["gemini:gemini-3.1-flash-lite"] if has_documents else ["groq:qwen/qwen3.8-27b", "gemini:gemini-3.1-flash-lite"]
            for cid in cross_ids:
                fallback = get_model(cid)
                if not fallback or not fallback.key:
                    continue
                try:
                    sent_notice = False
                    async for text in stream_completion(fallback, messages, on_usage):
                        if not sent_notice:
                            sent_notice = True
                            yield f"*({model.name} is temporarily rate-limited upstream. Routed response via {fallback.provider} {fallback.name})*\n\n"
                        yield text
                    if sent_notice:
                        return
                except Exception as cross_exc:
                    last_exc = cross_exc
            raise last_exc

    if model.provider == "NVIDIA NIM":
        yielded = False
        try:
            async for text in openai_compatible.stream(
                model.provider,
                settings.nvidia_base_url,
                model.raw_model_id,
                key,
                messages,
                on_usage,
            ):
                yielded = True
                yield text
            return
        except (RuntimeError, httpx.TimeoutException) as exc:
            if yielded:
                raise
            has_documents = any(item.get("documents") for item in messages)
            cross_ids = ["gemini:gemini-3.1-flash-lite"] if has_documents else ["groq:qwen/qwen3.8-27b", "gemini:gemini-3.1-flash-lite"]
            for cid in cross_ids:
                fallback = get_model(cid)
                if not fallback or not fallback.key:
                    continue
                try:
                    sent_notice = False
                    async for text in stream_completion(fallback, messages, on_usage):
                        if not sent_notice:
                            sent_notice = True
                            yield f"*({model.provider} is temporarily unavailable upstream. Routed response via {fallback.provider} {fallback.name})*\n\n"
                        yield text
                    if sent_notice:
                        return
                except Exception:
                    continue
            raise

    if model.provider == "OpenAI API":
        try:
            async for text in openai_compatible.stream(
                model.provider,
                "https://api.openai.com/v1",
                model.raw_model_id,
                key,
                messages,
                on_usage,
            ):
                yield text
            return
        except RuntimeError as e:
            err_str = str(e).lower()
            if "credit balance exhausted" in err_str or "quota" in err_str or "429" in err_str:
                fallback = get_model("nvidia:nvidia/nemotron-3.5-super-vl-120b-a12b") or get_model("groq:qwen/qwen3.8-27b") or get_model("gemini:gemini-flash-lite-latest")
                if fallback and fallback.key:
                    yield "*(OpenAI account has $0 balance. Automatically routed response via " + fallback.name + ")*\n\n"
                    async for text in stream_completion(fallback, messages, on_usage):
                        yield text
                    return
            raise

    if model.provider == "Groq":
        async for text in openai_compatible.stream(
            model.provider,
            "https://api.groq.com/openai/v1",
            model.raw_model_id,
            key,
            messages,
            on_usage,
        ):
            yield text
        return

    async for text in anthropic.stream(model.raw_model_id, key, messages, on_usage):
        yield text
