"""Gemini API-based analysis pipeline using google-genai SDK."""

import asyncio
import json
import os

from google import genai

from src.analysis.prompts import TRIAGE_PROMPT, ANALYSIS_PROMPT, RESOURCES_PROMPT
from src.config import RawArticle

# Model configuration
FLASH_MODEL = os.getenv("GEMINI_FLASH_MODEL", "gemini-3.8-flash")
PRO_MODEL = os.getenv("GEMINI_PRO_MODEL", "gemini-3.1-pro-preview")


# Seconds to wait between tries when Gemini is busy (503) or briefly rate limited.
# Override with GEMINI_RETRY_DELAYS="10,30,60" (comma separated, "0" in tests).
RETRY_DELAYS = [
    float(x) for x in os.getenv("GEMINI_RETRY_DELAYS", "15,30,60,120,240").split(",") if x.strip()
]
TRANSIENT_CODES = {429, 500, 502, 503, 504}


def _error_code(exc: Exception) -> int | None:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    # google-genai errors read like "503 UNAVAILABLE. {...}"
    head = str(exc).split(" ", 1)[0]
    return int(head) if head.isdigit() else None


def _is_no_quota(exc: Exception) -> bool:
    """True when the model has no quota at all on this key (free tier "limit: 0").

    Waiting won't help, so the caller should move to the next model straight away.
    """
    return _error_code(exc) == 429 and "limit: 0" in str(exc)


async def _generate(client: genai.Client, models: list[str], label: str, **kwargs):
    """Call generate_content, retrying busy/rate-limited errors with backoff.

    Tries each model in order. A model with no quota is skipped at once; a busy
    model (503 and friends) is retried after each delay in RETRY_DELAYS before
    moving on. Any other error moves to the next model, or is raised on the last.
    """
    last_exc: Exception | None = None
    for i, model in enumerate(models):
        has_fallback = i < len(models) - 1
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return client.models.generate_content(model=model, **kwargs)
            except Exception as e:  # google.genai.errors.APIError carries .code
                last_exc = e
                code = _error_code(e)
                if _is_no_quota(e):
                    print(f"  {label}: {model} has no quota on this key, skipping it")
                    break
                if code not in TRANSIENT_CODES:
                    if has_fallback:
                        # e.g. a retired preview model (404): use the next model.
                        print(f"  {label}: {model} failed ({e}), trying {models[i + 1]}")
                        break
                    raise
                if attempt < len(RETRY_DELAYS):
                    delay = RETRY_DELAYS[attempt]
                    print(f"  {label}: {model} returned {code}, retrying in {delay:g}s "
                          f"(try {attempt + 2} of {len(RETRY_DELAYS) + 1})")
                    await asyncio.sleep(delay)
                else:
                    print(f"  {label}: {model} still failing with {code} after "
                          f"{len(RETRY_DELAYS) + 1} tries")
    assert last_exc is not None
    raise last_exc


def _get_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set")
    return genai.Client(api_key=api_key)


def _parse_json_response(text: str) -> dict:
    """Parse JSON from LLM response, handling potential markdown fencing."""
    text = text.strip()
    # Strip markdown code fences if present
    if text.startswith("```"):
        lines = text.split("\n")
        # Remove first line (```json or ```) and last line (```)
        lines = [l for l in lines if not l.strip().startswith("```")]
        text = "\n".join(lines)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        extracted = _extract_balanced_json(text)
        if extracted:
            return json.loads(extracted)
        raise


def _extract_balanced_json(text: str) -> str | None:
    """Best-effort extraction of the first balanced JSON object/array."""
    start = None
    for i, ch in enumerate(text):
        if ch in "{[":
            start = i
            break
    if start is None:
        return None

    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False

    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == "\"":
                in_string = False
            continue

        if ch == "\"":
            in_string = True
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]

    return None


def _articles_to_json(articles: list[RawArticle], max_content_len: int = 2000) -> str:
    """Convert articles to a JSON string for LLM input, truncating content."""
    items = []
    for i, article in enumerate(articles):
        content = article.content[:max_content_len]
        items.append({
            "index": i,
            "title": article.title,
            "url": article.url,
            "source": article.source,
            "content": content,
            "score": article.score,
            "tags": article.tags,
        })
    return json.dumps(items, indent=2)


async def triage_articles(articles: list[RawArticle]) -> dict:
    """Call 1 — Triage and categorize articles using Gemini Flash.

    Returns dict with 'stories' key containing list of triaged stories.
    """
    client = _get_client()
    articles_json = _articles_to_json(articles)

    user_message = f"Here are the collected articles from this week:\n\n{articles_json}"

    for attempt in range(2):
        try:
            response = await _generate(
                client,
                [FLASH_MODEL],
                "Triage",
                contents=[
                    {"role": "user", "parts": [{"text": f"{TRIAGE_PROMPT}\n\n{user_message}"}]}
                ],
                config={
                    "temperature": 0.3,
                    "max_output_tokens": 16000,
                    "response_mime_type": "application/json",
                },
            )

            result = _parse_json_response(response.text)

            # Log token usage
            if hasattr(response, "usage_metadata"):
                usage = response.usage_metadata
                print(f"  Triage tokens — input: {usage.prompt_token_count}, output: {usage.candidates_token_count}")

            return result
        except json.JSONDecodeError:
            if attempt == 0:
                print("  Triage JSON parse failed, retrying...")
                continue
            raise

    return {"stories": []}


async def deep_analysis(triage: dict, articles: list[RawArticle]) -> str:
    """Call 2 — Deep analysis using Gemini Pro.

    Returns the full markdown analysis text.
    """
    client = _get_client()

    # Build context: triaged stories + relevant source material
    stories_context = json.dumps(triage.get("stories", []), indent=2)

    # Gather source articles referenced by the triage
    referenced_indices = set()
    for story in triage.get("stories", []):
        for idx in story.get("source_article_indices", []):
            referenced_indices.add(idx)

    source_material = []
    for idx in sorted(referenced_indices):
        if idx < len(articles):
            a = articles[idx]
            source_material.append({
                "index": idx,
                "title": a.title,
                "url": a.url,
                "source": a.source,
                "content": a.content[:3000],
            })

    source_json = json.dumps(source_material, indent=2)
    user_message = f"Triaged stories:\n{stories_context}\n\nSource material:\n{source_json}"

    # Pro is a preview model and may be retired or have no free quota; Flash is the fallback.
    models = [PRO_MODEL] if PRO_MODEL == FLASH_MODEL else [PRO_MODEL, FLASH_MODEL]
    response = await _generate(
        client,
        models,
        "Analysis",
        contents=[
            {"role": "user", "parts": [{"text": f"{ANALYSIS_PROMPT}\n\n{user_message}"}]}
        ],
        config={
            "temperature": 0.7,
            "max_output_tokens": 32000,
        },
    )

    if hasattr(response, "usage_metadata"):
        usage = response.usage_metadata
        print(f"  Analysis tokens — input: {usage.prompt_token_count}, output: {usage.candidates_token_count}")

    return response.text or ""


async def curate_resources(triage: dict, articles: list[RawArticle]) -> dict:
    """Call 3 — Resource curation using Gemini Flash.

    Returns dict with 'resources' key containing list of curated resources.
    """
    client = _get_client()

    stories_context = json.dumps(triage.get("stories", []), indent=2)
    articles_summary = _articles_to_json(articles[:50], max_content_len=500)

    user_message = (
        f"Top stories this week:\n{stories_context}\n\n"
        f"All collected articles:\n{articles_summary}"
    )

    for attempt in range(2):
        try:
            response = await _generate(
                client,
                [FLASH_MODEL],
                "Resources",
                contents=[
                    {"role": "user", "parts": [{"text": f"{RESOURCES_PROMPT}\n\n{user_message}"}]}
                ],
                config={
                    "temperature": 0.3,
                    "max_output_tokens": 16000,
                    "response_mime_type": "application/json",
                },
            )

            result = _parse_json_response(response.text)

            if hasattr(response, "usage_metadata"):
                usage = response.usage_metadata
                print(f"  Resources tokens — input: {usage.prompt_token_count}, output: {usage.candidates_token_count}")

            return result
        except json.JSONDecodeError:
            if attempt == 0:
                print("  Resources JSON parse failed, retrying...")
                continue
            raise

    return {"resources": []}
