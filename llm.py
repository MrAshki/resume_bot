import json
import logging
import os
import time
from typing import Any, TypeVar

import ollama
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

load_dotenv()

logger = logging.getLogger(__name__)

MODEL_NAME = os.getenv("MODEL_NAME", "qwen2.5:14b")
VISION_MODEL = os.getenv("VISION_MODEL", "llama3.2-vision")
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "30m")

T = TypeVar("T", bound=BaseModel)

_PROMPTS = {
    "extract": (
        "Extract candidate information from this resume. "
        "Return JSON with keys: name, email, phone, years_experience (int), "
        "skills (list of strings), current_role, education (single string summary)."
    ),
    "summary": (
        "Write a concise 3-4 sentence professional summary of this candidate "
        "for a hiring manager. Plain prose, no bullet points."
    ),
    "fit": (
        "Assess this candidate for a general software engineering role. "
        "Return JSON with: recommendation ('interview' or 'reject'), "
        "reason (string), seniority (exactly one of: junior, mid, senior — never n/a)."
    ),
    "email": (
        "Write a warm interview invitation email in plain prose. No em-dashes. "
        "Use ONLY the real values from the data (candidate name, role, slot, interviewer name, "
        "interviewer email, timezone). Never use placeholders like [Company Name] or [Your Name]. "
        "Sign off with the interviewer's real name and email. No subject line."
    ),
}


def _serialize_content(content: Any) -> str:
    if isinstance(content, BaseModel):
        return content.model_dump_json()
    if isinstance(content, dict):
        return json.dumps(content, indent=2)
    return str(content)


def _pick_model(task: str, image_paths: list[str] | None) -> str:
    if image_paths:
        return VISION_MODEL
    return MODEL_NAME


def _call_ollama(
    task: str,
    model: str,
    prompt: str,
    content: str,
    image_paths: list[str] | None = None,
    json_format: bool = False,
) -> str:
    user_content = f"{prompt}\n\n{content}" if content else prompt
    message: dict[str, Any] = {"role": "user", "content": user_content}
    if image_paths:
        message["images"] = image_paths

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": [message],
        "keep_alive": OLLAMA_KEEP_ALIVE,
    }
    if json_format:
        kwargs["format"] = "json"

    logger.info(
        "LLM call started — task=%s model=%s in_chars=%d",
        task,
        model,
        len(user_content),
    )
    t0 = time.perf_counter()
    response = ollama.chat(**kwargs)
    elapsed = time.perf_counter() - t0
    logger.info("LLM call finished — task=%s model=%s in %.1fs", task, model, elapsed)
    return response["message"]["content"]


def _parse_json(raw: str, schema: type[T]) -> T:
    data = json.loads(raw)
    return schema.model_validate(data)


def call_llm(
    task: str,
    content: Any = "",
    schema: type[T] | None = None,
    image_paths: list[str] | None = None,
) -> T | str:
    """Unified LLM entry point. All model calls go through here."""
    model = _pick_model(task, image_paths)
    prompt = _PROMPTS.get(task, "")
    text = _serialize_content(content)

    if image_paths and task == "extract":
        raw = _call_ollama(task, model, prompt, text, image_paths=image_paths, json_format=False)
        return raw

    attempts = 2 if schema else 1
    last_error: Exception | None = None

    for attempt in range(attempts):
        try:
            raw = _call_ollama(
                task,
                model,
                prompt,
                text,
                image_paths=None,
                json_format=schema is not None,
            )
            if schema:
                return _parse_json(raw, schema)
            return raw
        except (json.JSONDecodeError, ValidationError) as exc:
            last_error = exc
            logger.warning("LLM parse/validation failed (attempt %d/%d): %s", attempt + 1, attempts, exc)

    raise RuntimeError(f"LLM output failed validation after {attempts} attempts") from last_error
