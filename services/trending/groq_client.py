"""
services/trending/groq_client.py
-----------------------------------
Thin wrapper around Groq's chat completion API.
Used only by the Trending Intelligence feature (Scale plan).
"""

import json
import httpx
from typing import Optional
from config.settings import settings
from logs.logger import get_logger

logger = get_logger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


async def ask_groq_json(system_prompt: str, user_prompt: str, timeout: int = 30) -> Optional[dict]:
    """
    Sends a system+user prompt to Groq, forces JSON-mode output, returns parsed dict.
    Returns None on any failure — caller must handle gracefully (never crash the route).
    """
    if not settings.GROQ_API_KEY:
        logger.error("GROQ_API_KEY not set — cannot run trending intelligence")
        return None

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.GROQ_API_KEY}",
    }
    payload = {
        "model": settings.GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.4,
        "response_format": {"type": "json_object"},
    }

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            res = await client.post(GROQ_URL, headers=headers, json=payload)
        if res.status_code != 200:
            logger.error(f"Groq error {res.status_code}: {res.text[:300]}")
            return None

        content = res.json()["choices"][0]["message"]["content"]
        return json.loads(content)

    except Exception as e:
        logger.error(f"Groq request failed: {e}")
        return None