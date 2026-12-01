"""Tiny vision-model client: Ollama (/api/chat) or any OpenAI-compatible server (/v1/chat/completions).

Shared by the cogs in this repo that look at pictures (each cog carries its own copy so they install separately).
The API key, if your server needs one, comes from Red's shared API tokens:  [p]set api vision api_key,<key>
"""
import base64
import io
import json
import re
from typing import Optional

import aiohttp

MAX_SIDE = 1024   # big phone photos choke small vision models; shrink before sending


def shrink(data: bytes, max_side: int = MAX_SIDE) -> bytes:
    """Downscale to max_side (needs Pillow; returns the original bytes if Pillow is missing or the file is odd)."""
    try:
        from PIL import Image
    except ImportError:
        return data
    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        if max(im.size) <= max_side and im.format in ("JPEG", "PNG"):
            return data
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception:  # noqa: BLE001
        return data


def endpoint(url: str, api: str) -> str:
    url = (url or "").rstrip("/")
    if api == "openai":
        return url if url.endswith("/chat/completions") else url + "/chat/completions"
    return url if url.endswith("/api/chat") else url + "/api/chat"


async def ask(session: aiohttp.ClientSession, settings: dict, prompt: str, image: bytes, *, json_mode: bool = False,
              max_tokens: int = 300, temperature: float = 0.2, api_key: str = "", timeout: int = 180) -> str:
    """Send one picture + prompt, return the model's text. settings: {"url", "model", "api": "ollama"|"openai"}."""
    api = settings.get("api") or "ollama"
    url, model = settings.get("url"), settings.get("model")
    if not url or not model:
        raise RuntimeError("vision endpoint not configured")
    b64 = base64.b64encode(shrink(image)).decode()
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    if api == "openai":
        body = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
    else:
        body = {"model": model, "stream": False, "think": False, "keep_alive": "5m",
                "messages": [{"role": "user", "content": prompt, "images": [b64]}],
                "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": 8192}}
        if json_mode:
            body["format"] = "json"
    async with session.post(endpoint(url, api), json=body, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        if r.status != 200:
            raise RuntimeError("vision server answered %d: %s" % (r.status, (await r.text())[:200]))
        j = await r.json(content_type=None)
    if api == "openai":
        return ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return (j.get("message") or {}).get("content") or ""


def first_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    return json.loads(m.group(0)) if m else None
