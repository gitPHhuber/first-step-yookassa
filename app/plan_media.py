from base64 import b64encode
from secrets import token_urlsafe

import httpx

from model import MILLION, RESPONSE_ERROR, json_text
from service import moscow_day
from treatment import PARSE_PLAN, parsed_draft, plan_prompt

GEMINI = "https://generativelanguage.googleapis.com/v1beta"
AUDIO_RATES = {"gemini-2.5-flash-lite": 3, "gemini-3.5-flash-lite": 1}
MEDIA_LIMIT = 4 * 1024 * 1024
VOICE_SECONDS = 60
IMAGE_TYPES = {
    "image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF",
    "application/pdf": b"%PDF-",
}
AUDIO_TYPES = {"audio/ogg": b"OggS", "audio/webm": b"\x1a\x45\xdf\xa3"}
MEDIA_ERROR = "Прикрепите JPEG, PNG, WebP, PDF или запись до минуты размером до 4 МБ."


def accepts_plan_media(model):
    settings = getattr(model, "settings", None)
    return bool(getattr(model, "configured", False) and getattr(settings, "base_url", None) == GEMINI + "/openai"
                and settings.model in AUDIO_RATES)


def parse_plan_media(model, shop, mime, content):
    if not accepts_plan_media(model):
        raise ValueError("Настроенная модель не принимает фото, PDF и голос для плана.")
    signature = IMAGE_TYPES.get(mime) or AUDIO_TYPES.get(mime)
    if (not signature or len(content) > MEDIA_LIMIT or not content.startswith(signature)
            or mime == "image/webp" and content[8:12] != b"WEBP"):
        raise ValueError(MEDIA_ERROR)

    settings = model.settings
    tool = PARSE_PLAN["function"]
    operation = tool["name"]
    usage_ref = "draft:" + token_urlsafe(24)
    audio_rate = AUDIO_RATES[settings.model] if mime in AUDIO_TYPES else 1
    # Reserve the model's full input window because encoded size does not bound document or audio tokens.
    call_id = model._reserve(shop.id, b"", 1024, chat_id=usage_ref, operation=operation,
                             input_units=1_048_576 * audio_rate)
    body = {
        "systemInstruction": {"parts": [{"text": plan_prompt(moscow_day(model.clock()))}]},
        "contents": [{"role": "user", "parts": [{"inlineData": {
            "mimeType": mime, "data": b64encode(content).decode("ascii"),
        }}]}],
        "tools": [{"functionDeclarations": [{"name": operation, "description": tool["description"],
                                            "parametersJsonSchema": tool["parameters"]}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [operation]}},
        "generationConfig": {"maxOutputTokens": 1024},
    }
    try:
        with httpx.Client(timeout=25, proxy=settings.proxy, trust_env=False, transport=model.transport) as client:
            response = client.post(f"{GEMINI}/models/{settings.model}:generateContent",
                                   headers={"x-goog-api-key": settings.api_key, "Content-Type": "application/json"},
                                   content=json_text(body).encode())
            response.raise_for_status()
            result = response.json()
        bill_plan_media(model, call_id, result.get("usageMetadata"), audio_rate - 1)
        parts = result["candidates"][0]["content"]["parts"]
        calls = [part["functionCall"] for part in parts if "functionCall" in part]
        if len(calls) != 1 or calls[0]["name"] != operation or not isinstance(calls[0].get("args"), dict):
            raise ValueError
    except httpx.HTTPStatusError as error:
        model._status(call_id, f"http_{error.response.status_code}")
    except (httpx.HTTPError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        model._status(call_id, "error")
    else:
        return parsed_draft(calls[0]["args"], usage_ref)
    raise ValueError(RESPONSE_ERROR) from None


def bill_plan_media(model, call_id, usage, audio_markup):
    if not isinstance(usage, dict):
        model._status(call_id, "no_usage")
        return
    prompt = usage.get("promptTokenCount")
    output = usage.get("candidatesTokenCount", 0)
    thoughts = usage.get("thoughtsTokenCount", 0)
    tool = usage.get("toolUsePromptTokenCount", 0)
    counts = [prompt, output, thoughts, tool]
    if any(type(value) is not int or not 0 <= value < 2**31 for value in counts):
        model._status(call_id, "no_usage")
        return
    tokens = {"prompt_tokens": prompt + tool, "completion_tokens": output + thoughts,
              "total_tokens": usage.get("totalTokenCount")}
    if audio_markup:
        details = usage.get("promptTokensDetails")
        if not isinstance(details, list):
            model._status(call_id, "no_usage")
            return
        audio_tokens = [item.get("tokenCount") for item in details if isinstance(item, dict)
                        and item.get("modality") == "AUDIO"]
        if (not audio_tokens or any(type(value) is not int or not 0 <= value <= prompt for value in audio_tokens)
                or sum(audio_tokens) > prompt):
            model._status(call_id, "no_usage")
            return
        model._settle(call_id, tokens, extra_input_usd=audio_markup * model.settings.input_rate * sum(audio_tokens) / MILLION)
    else:
        model._settle(call_id, tokens)
