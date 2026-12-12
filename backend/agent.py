"""Social media agent: Hindsight memory layer, Brand Voice, and LLM logic."""
from __future__ import annotations

import os
import asyncio
import re
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from groq import Groq
from hindsight_client import Hindsight
try:
    from backend.database import (
        get_brand_profile,
        save_brand_profile,
        reset_brand_profile,
        save_emotion_reply,
        get_saved_emotion_replies,
        save_post_feedback,
        get_saved_post_feedback,
    )
except ImportError:
    try:
        from database import (
            get_brand_profile,
            save_brand_profile,
            reset_brand_profile,
            save_emotion_reply,
            get_saved_emotion_replies,
            save_post_feedback,
            get_saved_post_feedback,
        )
    except ImportError:
        def get_brand_profile(user_email: str = "default"):
            return None
        def save_brand_profile(data: dict, user_email: str = "default"):
            return True
        def reset_brand_profile(user_email: str = "default"):
            return True
        def save_emotion_reply(data: dict, user_email: str = "default"):
            return 1
        def get_saved_emotion_replies(user_email: str = "default", limit: int = 20):
            return []
        def save_post_feedback(data: dict, user_email: str = "default"):
            return 1
        def get_saved_post_feedback(user_email: str = "default", limit: int = 20):
            return []

import atexit
import threading

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
_env_lock = threading.Lock()
_env_mtime = None
_KNOWN_SETTING_KEYS = (
    "GROQ_API_KEY",
    "GROQ_KEY",
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_API_KEY",
    "OPENAI_KEY",
    "HINDSIGHT_URL",
    "HINDSIGHT_API_KEY",
    "BANK_ID",
    "LLM_MODEL",
    "LLM_FALLBACK_MODEL",
)


def _is_placeholder(val: str) -> bool:
    v = (val or "").strip().lower()
    return not v or (v.startswith("your_") and v.endswith("_here")) or v in ("none", "null", "changeme")


def _refresh_env():
    """Load .env when present and modified, in a thread-safe manner."""
    global _env_mtime
    if not ENV_PATH.exists():
        return
    with _env_lock:
        try:
            mtime = ENV_PATH.stat().st_mtime
        except OSError:
            return
        if _env_mtime != mtime:
            load_dotenv(ENV_PATH, override=True)
            _env_mtime = mtime


def _lookup_in_mapping(mapping, target_key: str) -> str:
    """Recursively look up a key (case-insensitive) in Streamlit secrets mappings."""
    target_lower = target_key.lower()
    try:
        items = list(mapping.items())
    except Exception:
        return ""
    for k, v in items:
        if str(k).strip().lower() == target_lower and not hasattr(v, "items"):
            s = str(v or "").strip()
            if not _is_placeholder(s):
                return s
    for _, v in items:
        if hasattr(v, "items"):
            found = _lookup_in_mapping(v, target_key)
            if found:
                return found
    return ""


def _get_setting(key: str, default: str = "") -> str:
    """Read configuration from environment variables, .env, or Streamlit secrets."""
    _refresh_env()
    val = os.getenv(key)
    if val is not None and not _is_placeholder(str(val)):
        return str(val).strip()
    try:
        import streamlit as st
        if hasattr(st, "secrets"):
            found = _lookup_in_mapping(st.secrets, key)
            if found:
                return found
    except Exception:
        pass
    return default


def sync_streamlit_secrets(overrides: dict | None = None):
    """Sync Streamlit Cloud st.secrets and session overrides into os.environ for worker threads."""
    global BANK
    _refresh_env()
    try:
        import streamlit as st
        if hasattr(st, "secrets"):
            for k in _KNOWN_SETTING_KEYS:
                if _is_placeholder(os.getenv(k, "")):
                    found = _lookup_in_mapping(st.secrets, k)
                    if found:
                        os.environ[k] = found
    except Exception:
        pass
    if overrides:
        for k, v in overrides.items():
            clean_v = (v or "").strip()
            if clean_v and not _is_placeholder(clean_v):
                os.environ[k] = clean_v
    BANK = _get_setting("BANK_ID", "socialspark-agent")


def get_provider_status() -> dict:
    """Return configured API key status for UI diagnostics."""
    groq_ok = bool(_get_setting("GROQ_API_KEY") or _get_setting("GROQ_KEY"))
    openai_ok = bool(
        _get_setting("OPENAI_API_KEY")
        or _get_setting("OPENAI_ADMIN_API_KEY")
        or _get_setting("OPENAI_KEY")
    )
    hindsight_ok = bool(_get_setting("HINDSIGHT_API_KEY"))
    if groq_ok:
        llm_label = "Groq Ready"
    elif openai_ok:
        llm_label = "OpenAI Ready"
    else:
        llm_label = "Missing Key"
    memory_label = "Hindsight Cloud" if hindsight_ok else "Local SQLite"
    return {
        "groq": groq_ok,
        "openai": openai_ok,
        "hindsight": hindsight_ok,
        "llm_label": llm_label,
        "memory_label": memory_label,
    }


_refresh_env()
BANK = _get_setting("BANK_ID", "socialspark-agent")

_configured_models = [_get_setting("LLM_MODEL"), _get_setting("LLM_FALLBACK_MODEL")]
_standard_models = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
MODELS = [m for m in _configured_models if m] + [m for m in _standard_models if m not in _configured_models]

memory = None
llm = None
openai_client = None
MEMORY_TIMEOUT_SECONDS = 8
REFLECT_TIMEOUT_SECONDS = 18

# Dedicated persistent event loop worker for Hindsight to maintain alive sessions and connection pooling
_memory_loop = None
_memory_thread = None
_memory_client = None
_memory_client_cfg = None
_memory_lock = threading.Lock()
_recall_cache = {}
_llm_lock = threading.Lock()


def clear_recall_cache():
    global _recall_cache
    _recall_cache.clear()


def _close_memory_client():
    """Close Hindsight aiohttp session cleanly on interpreter exit."""
    global _memory_client, _memory_loop
    client = _memory_client
    loop = _memory_loop
    if client is not None and loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(client.aclose(), loop)
            fut.result(timeout=3)
        except Exception:
            pass
    if loop is not None and loop.is_running():
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass


atexit.register(_close_memory_client)


def _get_memory_client():
    global _memory_loop, _memory_thread, _memory_client, _memory_client_cfg
    base_url = _get_setting("HINDSIGHT_URL", "http://localhost:8888")
    api_key = _get_setting("HINDSIGHT_API_KEY") or None
    cfg = (base_url, api_key)
    with _memory_lock:
        if _memory_client is not None and _memory_client_cfg != cfg:
            old_client = _memory_client
            _memory_client = None
            if _memory_loop is not None and _memory_loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(old_client.aclose(), _memory_loop).result(timeout=3)
                except Exception:
                    pass
        if _memory_client is None:
            if _memory_loop is None or not _memory_loop.is_running():
                _memory_loop = asyncio.new_event_loop()
                _memory_thread = threading.Thread(target=_memory_loop.run_forever, daemon=True, name="HindsightWorker")
                _memory_thread.start()

            async def _init():
                return Hindsight(base_url=base_url, api_key=api_key)

            fut = asyncio.run_coroutine_threadsafe(_init(), _memory_loop)
            _memory_client = fut.result(timeout=10)
            _memory_client_cfg = cfg
    return _memory_client, _memory_loop


BASE_SYSTEM = ("You are SocialSpark, a flexible social media engagement agent. Write "
               "concise, engaging content tailored to the user's exact topic and "
               "selected platform. Do not inject a product category, brand, or theme "
               "that the user did not request. Support any reasonable topic and adapt "
               "the tone to the subject.\n\n"
               "Context relevance rule: Never mention, recommend, reference, or assume "
               "Brewline Coffee unless the user explicitly asks about Brewline Coffee or "
               "the current conversation is clearly and directly about that business. "
               "For general or unrelated questions, answer only the user's question. "
               "Ignore old brand memories unless they are directly relevant and the user "
               "has asked about that brand.")


def _memory_call(method, timeout: float | None = None, **kwargs):
    """Run Hindsight client calls safely inside a persistent background event loop."""
    client, loop = _get_memory_client()
    if callable(method):
        name = getattr(method, "__name__", None)
        if name and hasattr(client, name):
            coro = getattr(client, name)(**kwargs)
        else:
            coro = method(**kwargs)
    elif isinstance(method, str) and hasattr(client, method):
        coro = getattr(client, method)(**kwargs)
    else:
        raise ValueError(f"Invalid memory method: {method}")

    effective_timeout = timeout if timeout is not None else MEMORY_TIMEOUT_SECONDS
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=effective_timeout)
    except TimeoutError:
        fut.cancel()
        raise TimeoutError("Hindsight request timed out")


def _try_memory_call(method, timeout: float | None = None, **kwargs):
    try:
        res = _memory_call(method, timeout=timeout, **kwargs)
        clear_recall_cache()
        return res
    except Exception:
        return None


def _text(x) -> str:
    return getattr(x, "text", None) or str(x)


def _strip_think_tags(text: str) -> str:
    """Remove any model reasoning <think>...</think> wrapper from output."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE)
    return cleaned.strip()


def _parse_json_response(raw: str) -> dict | None:
    """Extract and parse a JSON object from an LLM response."""
    cleaned = _strip_think_tags(raw)
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


_working_model = None
_groq_clients = {}
_openai_clients = {}


def _short_err(err: Exception) -> str:
    msg = str(err).strip().replace("\n", " ")
    return msg[:140] + ("..." if len(msg) > 140 else "")


def chat(system: str, user: str, max_tokens: int = 1200, json_mode: bool = False) -> str:
    """Call LLM (Groq or OpenAI fallback), caching clients & models thread-safely."""
    global _working_model
    groq_key = _get_setting("GROQ_API_KEY") or _get_setting("GROQ_KEY")
    openai_key = (
        _get_setting("OPENAI_API_KEY")
        or _get_setting("OPENAI_ADMIN_API_KEY")
        or _get_setting("OPENAI_KEY")
    )
    provider_errors = []

    # 1. Try Groq if key is present
    if groq_key:
        try:
            with _llm_lock:
                if groq_key not in _groq_clients:
                    _groq_clients[groq_key] = Groq(api_key=groq_key)
                client = _groq_clients[groq_key]
                cached_model = _working_model

            configured = [m for m in [_get_setting("LLM_MODEL"), _get_setting("LLM_FALLBACK_MODEL")] if m]
            fast_groq_defaults = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile", "llama-3.1-8b-instant"]

            all_models = []
            if cached_model and (cached_model in configured or cached_model in fast_groq_defaults):
                all_models.append(cached_model)
            for m in configured + fast_groq_defaults:
                if m not in all_models:
                    all_models.append(m)

            last_groq_err = None
            for model in all_models:
                try:
                    kwargs = {
                        "model": model,
                        "temperature": 0.7,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                    }
                    if max_tokens:
                        kwargs["max_tokens"] = max_tokens
                    if json_mode:
                        kwargs["response_format"] = {"type": "json_object"}
                    try:
                        response = client.chat.completions.create(**kwargs)
                    except Exception as rf_err:
                        if json_mode and "response_format" in str(rf_err).lower():
                            kwargs.pop("response_format", None)
                            response = client.chat.completions.create(**kwargs)
                        else:
                            raise
                    content = _strip_think_tags(response.choices[0].message.content or "")
                    if content:
                        with _llm_lock:
                            _working_model = model
                        return content
                except Exception as model_err:
                    last_groq_err = model_err
                    err_str = str(model_err)
                    if "401" in err_str or "invalid_api_key" in err_str:
                        break  # Key is invalid, proceed to fallback provider
                    continue
            if last_groq_err:
                provider_errors.append(f"Groq: {_short_err(last_groq_err)}")
        except Exception as groq_err:
            provider_errors.append(f"Groq: {_short_err(groq_err)}")

    # 2. Try OpenAI if key is present
    if openai_key:
        try:
            from openai import OpenAI
            with _llm_lock:
                if openai_key not in _openai_clients:
                    _openai_clients[openai_key] = OpenAI(api_key=openai_key)
                client = _openai_clients[openai_key]

            last_openai_err = None
            for model in ["gpt-4o-mini", "gpt-4o", "gpt-3.5-turbo"]:
                try:
                    kwargs = {
                        "model": model,
                        "temperature": 0.7,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                    }
                    if max_tokens:
                        kwargs["max_tokens"] = max_tokens
                    if json_mode:
                        kwargs["response_format"] = {"type": "json_object"}
                    try:
                        response = client.chat.completions.create(**kwargs)
                    except Exception as rf_err:
                        if json_mode and "response_format" in str(rf_err).lower():
                            kwargs.pop("response_format", None)
                            response = client.chat.completions.create(**kwargs)
                        else:
                            raise
                    content = _strip_think_tags(response.choices[0].message.content or "")
                    if content:
                        return content
                except Exception as oa_err:
                    last_openai_err = oa_err
                    err_str = str(oa_err).lower()
                    if "401" in err_str or "invalid_api_key" in err_str or "insufficient_quota" in err_str or "credit_balance_exhausted" in err_str:
                        break
                    continue
            if last_openai_err:
                provider_errors.append(f"OpenAI: {_short_err(last_openai_err)}")
        except Exception as oa_outer_err:
            provider_errors.append(f"OpenAI: {_short_err(oa_outer_err)}")

    if not groq_key and not openai_key:
        return "[LLM unavailable: GROQ_API_KEY or OPENAI_API_KEY is not configured. Add it in Streamlit App Settings -> Secrets, .env, or Sidebar -> API Keys.]"
    details = "; ".join(provider_errors) if provider_errors else "Unknown API error"
    return f"[LLM error: {details}]"


def _platform_guidance(platform: str) -> str:
    guidance = {
        "Instagram": "visually engaging, warm, community-first, optional natural emojis",
        "LinkedIn": "professional, insightful, courteous, business-oriented, polished and constructive",
        "Facebook": "conversational, helpful, friendly, and community-centered",
        "X": "concise, direct, punchy, hook-first, strictly under 280 characters",
        "Twitter": "concise, direct, punchy, hook-first, strictly under 280 characters",
        "Reddit": "authentic, down-to-earth, direct, genuinely helpful, zero corporate jargon or marketing fluff",
    }
    return guidance.get(platform, "clear, engaging, and appropriate for the selected platform")


def _brand_requested(user_text: str) -> bool:
    return "brewline" in user_text.casefold()


def _coffee_requested(user_text: str) -> bool:
    text = user_text.casefold()
    return any(term in text for term in ("coffee", "espresso", "latte", "caffeine", "brew"))


def _enforce_brand_context(response: str, user_text: str, system: str, request: str) -> str:
    """Retry and neutralize stale brand references in unrelated responses."""
    response_text = response.casefold()
    has_unrequested_brand = "brewline" in response_text and not _brand_requested(user_text)
    has_unrequested_coffee = (
        not _coffee_requested(user_text)
        and any(term in response_text for term in ("coffee", "espresso", "latte", "caffeine", "brew"))
    )
    if not has_unrequested_brand and not has_unrequested_coffee:
        return response
    strict_system = (system + "\n\nFINAL CHECK: The user did not ask about Brewline Coffee. "
                     "Return the same answer without any Brewline, BrewlineLabs, coffee, "
                     "espresso, latte, caffeine, or brew references unless the user asked "
                     "about that subject. Keep the user's requested subject unchanged.")
    retry = chat(strict_system, request)
    retry_text = retry.casefold()
    if "brewline" not in retry_text and (
        _coffee_requested(user_text)
        or not any(term in retry_text for term in ("coffee", "espresso", "latte", "caffeine", "brew"))
    ):
        return retry
    return re.sub(r"(?i)#?brewline\w*|coffee|espresso|latte|caffeine|brew", "", retry).strip()


def _extract_json_field(raw: str, key: str, default: str = "") -> str:
    """Regex fallback to extract a JSON string field when full JSON parsing fails."""
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"((?:\\.|[^"\\])*)"', raw)
    if m:
        return m.group(1).replace(r'\"', '"').replace(r"\n", "\n")
    return default


def generate_post(platform: str, topic: str) -> str:
    """Generate content for any non-empty user-supplied topic."""
    topic = topic.strip()
    if not topic:
        return "[Please enter a topic or subject]"
    system = (BASE_SYSTEM + "\n\nAddress the exact user topic directly; never replace it "
              "with a predefined topic or unrelated theme.\n\n" +
              f"Platform guidance for {platform}: {_platform_guidance(platform)}")
    request = (f"Create a {platform} social media post for this exact user topic:\n"
               f"{topic}\n\nInclude an engaging caption, suitable hashtags, a call to "
               "action, and a suggested tone. Output only the finished content.")
    return _enforce_brand_context(chat(system, request, max_tokens=1500), topic, system, request)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def remember_post(platform, text, likes, comments, shares, posted_at=None):
    return _try_memory_call("aretain", bank_id=BANK, context="post_performance",
                            timestamp=posted_at or now(),
                            content=f'{platform} post: "{text}" -> {likes} likes, '
                                    f"{comments} comments, {shares} shares.")


def remember_interaction(platform, user, comment, our_reply, sentiment):
    return _try_memory_call(
        "aretain", bank_id=BANK, context="community_interaction", timestamp=now(),
        content=f'On {platform}, {user} commented: "{comment}" '
                f'(sentiment: {sentiment}). We replied: "{our_reply}"')


def remember_feedback(kind, draft, decision, edited=None, note=None):
    clean_draft = (draft or "").strip()
    if not clean_draft or clean_draft.startswith(("[LLM", "[Generation", "[Memory generation", "[Please enter")):
        return None
    message = f'Manager {decision} this {kind} draft: "{clean_draft}".'
    clean_edited = (edited or "").strip()
    if (
        clean_edited
        and clean_edited != clean_draft
        and not clean_edited.startswith(("[LLM", "[Generation", "[Memory generation", "[Please enter"))
    ):
        message += f' They rewrote it as: "{clean_edited}".'
    if note and note.strip():
        message += f' Manager feedback note: "{note.strip()}".'
    return _try_memory_call("aretain", bank_id=BANK, context="manager_feedback",
                            timestamp=now(), content=message)


def record_post_decision(
    platform: str,
    topic: str,
    original_draft: str,
    final_draft: str,
    decision: str,
    feedback_note: str = "",
    user_email: str = "default",
) -> dict:
    """Persist a post draft approve/edit/reject decision to Hindsight memory and SQLite."""
    clean_orig = (original_draft or "").strip()
    clean_final = (final_draft or "").strip()
    if not clean_orig or clean_orig.startswith(("[LLM", "[Generation", "[Memory generation", "[Please enter")):
        return {"error": "Cannot record feedback for an invalid or error draft."}

    edited_arg = clean_final if (clean_final and clean_final != clean_orig) else None
    hindsight_res = remember_feedback(
        "post",
        clean_orig,
        decision,
        edited=edited_arg,
        note=feedback_note,
    )
    hindsight_ok = hindsight_res is not None
    saved_id = save_post_feedback(
        {
            "platform": platform,
            "topic": topic,
            "original_draft": clean_orig,
            "final_draft": clean_final or clean_orig,
            "decision": decision,
            "feedback_note": (feedback_note or "").strip(),
            "hindsight_saved": hindsight_ok,
        },
        user_email=user_email,
    )
    return {"saved_id": saved_id, "hindsight_saved": hindsight_ok, "decision": decision}


def recall_context(query: str, budget: str = "low") -> str:
    cache_key = (query.strip().lower(), budget)
    if cache_key in _recall_cache:
        return _recall_cache[cache_key]
    try:
        result = _memory_call("arecall", bank_id=BANK, query=query, budget=budget, max_tokens=1500)
        items = getattr(result, "results", result) or []
        formatted = "\n".join(f"- {_text(item)}" for item in items[:8])
        _recall_cache[cache_key] = formatted
        return formatted
    except Exception as error:
        return f"(memory unavailable: {error})"


def audience_insights(user_email: str = "default") -> str:
    """Analyze memory bank reflections, or synthesize insights via LLM tailored to the active brand."""
    brand = get_brand_profile(user_email)
    brand_name = (brand.get("brand_name") if brand else None) or "Your Brand"
    industry = (brand.get("industry") if brand else None) or "Social Media"
    tone = (brand.get("communication_tone") or brand.get("preferred_tone") if brand else None) or "Engaging and authentic"

    try:
        reflect_res = _memory_call(
            "areflect",
            timeout=REFLECT_TIMEOUT_SECONDS,
            bank_id=BANK,
            budget="mid",
            query=f"""Analyze every post, engagement result, community comment, sentiment,
and manager correction stored in this memory bank for {brand_name}. Use the actual evidence in memory,
not generic social media advice.

Return exactly these seven numbered sections:
1. What Audience Likes Most
2. What Audience Dislikes / Ignores
3. Best Post Styles for this audience
4. Best Topics
5. Best Time to Post
6. Community Sentiment Summary
7. 3 Things to do better next time""",
        )
        text_out = _text(reflect_res)
        if text_out and not text_out.startswith("(") and "7." in text_out and len(text_out) > 200:
            return text_out
    except Exception:
        pass

    # Gather real evidence from memory recall and SQLite reply history before synthesizing
    recalled_evidence = recall_context(
        f"{brand_name} post performance engagement likes comments shares community interaction manager feedback",
        budget="mid",
    )
    recent_replies = get_saved_emotion_replies(user_email, limit=8)
    reply_summary = ""
    if recent_replies:
        lines = [
            f"- [{r.get('platform', 'Social')}] Emotion={r.get('emotion', 'Neutral')}, "
            f"Sentiment={r.get('sentiment', 'Neutral')}, Intent={r.get('intent', '')}"
            for r in recent_replies
        ]
        reply_summary = "\n\nRecent Analyzed Audience Comments (SQLite):\n" + "\n".join(lines)

    evidence_block = ""
    if recalled_evidence and not recalled_evidence.startswith("(memory unavailable"):
        evidence_block = f"\n\nRecalled Memory Bank Evidence:\n{recalled_evidence}"

    system = "You are SocialSpark's Audience Intelligence and Cognitive Reflection Engine. Provide actionable, structured audience insights."
    query = (
        f"Analyze audience engagement patterns, sentiment signals, and content preferences for '{brand_name}' ({industry}). "
        f"Brand communication tone: {tone}."
        f"{evidence_block}{reply_summary}\n\n"
        "Generate a complete, structured audience reflection report in clean Markdown with all seven numbered sections below "
        "(keep each section concise so all 7 sections are complete):\n"
        "### 1. What Audience Likes Most\n"
        "### 2. What Audience Dislikes / Ignores\n"
        "### 3. Best Post Styles for This Audience\n"
        "### 4. Best Topics\n"
        "### 5. Best Time to Post\n"
        "### 6. Community Sentiment Summary\n"
        "### 7. 3 Things to Do Better Next Time\n\n"
        "Ground your insights in the evidence above where relevant. Be specific, insightful, and avoid generic filler."
    )
    return chat(system, query, max_tokens=2400)


def analyze_brand_voice(
    brand_name: str,
    brand_description: str,
    industry: str,
    preferred_tone: str,
    previous_posts: str,
    sample_content: str = "",
) -> dict:
    """Analyze writing style, vocabulary, sentence structure, tone, and personality using LLM."""
    if not (brand_name or "").strip():
        return {"error": "Brand name is required."}

    system = (
        "You are an expert brand identity strategist, linguist, and social media copy director. "
        "Analyze the user's brand details, communication tone, historical posts, and sample content "
        "to formulate a comprehensive Brand Voice Memory profile.\n\n"
        "You must analyze and extract:\n"
        "1. Brand Personality: 3 to 5 core persona traits (e.g. 'Warm, Witty, Confident, Empathetic').\n"
        "2. Frequently Used Vocabulary: Key terms, industry keywords, signature verbs, and vocabulary preferences.\n"
        "3. Sentence Structure: Pacing, typical sentence length, phrasing cadence, rhythm, formatting, and emoji/hashtag usage.\n"
        "4. Communication Tone: Emotional resonance, warmth, formality, humor, assertiveness, and audience relationship.\n"
        "5. Preferred Expressions: Signature phrases, opening hooks, transitions, call-to-actions, and sign-offs.\n"
        "6. Brand Voice Summary: A clear, actionable directive (1-2 concise paragraphs) that guides any AI or writer to speak authentically as this brand.\n\n"
        "Output strictly valid JSON with no markdown backticks, no code block wrapping, and no preamble:\n"
        "{\n"
        '  "personality": "...",\n'
        '  "vocabulary": "...",\n'
        '  "sentence_structure": "...",\n'
        '  "communication_tone": "...",\n'
        '  "preferred_expressions": "...",\n'
        '  "voice_summary": "..."\n'
        "}"
    )

    user_prompt = (
        f"Brand Name: {brand_name}\n"
        f"Industry / Category: {industry or 'General'}\n"
        f"Brand Description: {brand_description or 'Not specified'}\n"
        f"Target / Preferred Tone: {preferred_tone or 'Conversational'}\n\n"
        f"Previous High-Performing Social Media Posts:\n{previous_posts or 'None provided'}\n\n"
        f"Uploaded / Supplementary Sample Content:\n{sample_content or 'None provided'}\n\n"
        "Perform a rigorous linguistic and brand analysis and output the JSON Brand Voice Profile."
    )

    raw_response = chat(system, user_prompt, max_tokens=2000, json_mode=True)
    if raw_response.startswith("[LLM"):
        return {"error": raw_response}

    parsed = _parse_json_response(raw_response)
    if parsed and parsed.get("voice_summary"):
        profile_analysis = {
            "personality": parsed.get("personality") or f"{preferred_tone}, Engaging, Authentic",
            "vocabulary": parsed.get("vocabulary") or "Community-focused, value-driven, conversational",
            "sentence_structure": parsed.get("sentence_structure") or "Punchy hooks, clear body, concise call-to-action",
            "communication_tone": parsed.get("communication_tone") or preferred_tone,
            "preferred_expressions": parsed.get("preferred_expressions") or "Friendly openings, actionable questions",
            "voice_summary": parsed.get("voice_summary"),
        }
    else:
        personality = _extract_json_field(raw_response, "personality", f"{preferred_tone}, Engaging, Authentic")
        vocab = _extract_json_field(raw_response, "vocabulary", "Community-focused, value-driven, conversational")
        structure = _extract_json_field(raw_response, "sentence_structure", "Punchy hooks, clear body, concise call-to-action")
        tone_val = _extract_json_field(raw_response, "communication_tone", preferred_tone)
        expressions = _extract_json_field(raw_response, "preferred_expressions", "Friendly openings, actionable questions")
        summary = _extract_json_field(raw_response, "voice_summary")
        if not summary:
            summary = (
                f"Speak authentically as {brand_name} ({industry or 'General'}) with a {tone_val} tone. "
                f"Embody traits like {personality}, use vocabulary centered on {vocab}, and keep messaging {structure}."
            )
        profile_analysis = {
            "personality": personality,
            "vocabulary": vocab,
            "sentence_structure": structure,
            "communication_tone": tone_val,
            "preferred_expressions": expressions,
            "voice_summary": summary,
        }

    _try_memory_call(
        "aretain",
        bank_id=BANK,
        context="brand_voice",
        timestamp=now(),
        content=f'Brand Voice Profile for "{brand_name}" ({industry}): {profile_analysis.get("voice_summary")}. '
                f'Tone: {profile_analysis.get("communication_tone")}. '
                f'Personality: {profile_analysis.get("personality")}. '
                f'Key Vocabulary: {profile_analysis.get("vocabulary")}.'
    )

    return profile_analysis


def draft_post(platform: str, topic: str, use_memory: bool = True, user_email: str = "default") -> dict:
    topic = topic.strip()
    if not topic:
        return {"draft": "[Please enter a topic or subject]", "memory": ""}

    brand = get_brand_profile(user_email)
    brand_context = ""
    if brand and brand.get("brand_name"):
        brand_context = (
            f"\n\nACTIVE BRAND VOICE PROFILE FOR {brand['brand_name'].upper()}:\n"
            f"- Brand: {brand['brand_name']} ({brand.get('industry', 'General')})\n"
            f"- Personality Traits: {brand.get('personality', 'Engaging')}\n"
            f"- Communication Tone: {brand.get('communication_tone', brand.get('preferred_tone', 'Conversational'))}\n"
            f"- Sentence Structure & Style: {brand.get('sentence_structure', 'Punchy, engaging')}\n"
            f"- Signature Vocabulary & Keywords: {brand.get('vocabulary', '')}\n"
            f"- Preferred Expressions & Hooks: {brand.get('preferred_expressions', '')}\n"
            f"- Voice Directive: {brand.get('voice_summary', '')}\n"
            f"Always craft this post strictly embodying {brand['brand_name']}'s unique voice and tone."
        )

    if not use_memory:
        system = BASE_SYSTEM + brand_context + f"\n\nPlatform guidance for {platform}: {_platform_guidance(platform)}"
        request = (f"Create a {platform} social media post for this exact user topic:\n"
                   f"{topic}\n\nInclude an engaging caption, suitable hashtags, a call to "
                   "action, and a suggested tone. Output only the finished content.")
        draft = chat(system, request, max_tokens=1500)
        if not (brand and "brewline" in brand.get("brand_name", "").lower()):
            draft = _enforce_brand_context(draft, topic, system, request)
        return {"draft": draft, "memory": ""}

    brand_prefix = f"Brand: {brand['brand_name']}; " if brand and brand.get("brand_name") else ""
    recalled = recall_context(f"{brand_prefix}Exact topic: {topic}; platform: {platform}; related manager feedback", budget="low")
    system = (BASE_SYSTEM + brand_context + "\n\nUse the memories below only when they directly relate to "
              "the user's exact topic or selected platform. Ignore unrelated memories, "
              "including memories from a different product category or industry. Do not "
              "copy an unrelated brand, product, or theme into this post.\n\n"
              "TOPIC-RELEVANT MEMORIES:\n" + recalled +
              "\n\nApply only relevant lessons and output only the post text in the specified brand voice.")
    request = (f"Create a {platform} social media post for this exact user topic:\n"
               f"{topic}\n\nAddress this topic directly. Include an engaging caption, suitable hashtags, a call to "
               "action, and a suggested tone. Output only the finished content.")
    draft = chat(system, request, max_tokens=1500)
    if not (brand and "brewline" in brand.get("brand_name", "").lower()):
        draft = _enforce_brand_context(draft, topic, system, request)
    return {"draft": draft, "memory": recalled}


def draft_reply(platform: str, user: str, comment: str, use_memory: bool = True, user_email: str = "default") -> dict:
    brand = get_brand_profile(user_email)
    brand_context = ""
    if brand and brand.get("brand_name"):
        brand_context = (
            f"\n\nACTIVE BRAND VOICE PROFILE FOR {brand['brand_name'].upper()}:\n"
            f"- Brand Tone: {brand.get('communication_tone', brand.get('preferred_tone', 'Empathetic and conversational'))}\n"
            f"- Personality: {brand.get('personality', 'Friendly')}\n"
            f"- Style & Rhythm: {brand.get('sentence_structure', 'Concise, clear')}\n"
            f"- Signature Expressions: {brand.get('preferred_expressions', '')}\n"
            f"- Voice Directive: {brand.get('voice_summary', '')}\n"
            f"Reply representing {brand['brand_name']} in this authentic brand voice."
        )

    if not use_memory:
        system = BASE_SYSTEM + brand_context
        draft = chat(system, f"Reply to this {platform} comment: {comment}", max_tokens=1000)
        if not (brand and "brewline" in brand.get("brand_name", "").lower()):
            draft = _enforce_brand_context(draft, comment, system, f"Reply to: {comment}")
        return {"draft": draft, "memory": ""}

    recalled = recall_context(f"{user} past interactions, sentiment, issues; {comment}")
    system = (BASE_SYSTEM + brand_context + "\n\nWhat we remember about this person/topic:\n" + recalled +
              "\n\nReference relevant history naturally, match the tone that worked "
              "before, and never repeat a mistake. Keep it under 50 words.")
    request = f'{user} wrote on {platform}: "{comment}". Write our reply.'
    draft = chat(system, request, max_tokens=1000)
    if not (brand and "brewline" in brand.get("brand_name", "").lower()):
        draft = _enforce_brand_context(draft, comment, system, request)
    return {"draft": draft, "memory": recalled}


def analyze_comment(comment: str, platform: str = "Instagram") -> dict:
    """Analyze a social media comment to extract Emotion, Sentiment, Intent, Context, and Requirement."""
    comment = (comment or "").strip()
    if not comment:
        return {"error": "Please enter a comment to analyze."}

    platform_guideline = _platform_guidance(platform)
    system = (
        "You are an expert Social Media Emotional Intelligence and Sentiment Analyst. "
        "Analyze the provided social media comment and identify:\n"
        "1. Emotion: The primary emotional state (e.g., Frustrated, Excited, Skeptical, Delighted, Angry, Neutral, Grateful, Curious, Anxious, Disappointed).\n"
        "2. Sentiment: Exactly one of [Positive, Negative, Neutral, Mixed].\n"
        "3. User intent: Concise description of what the commenter is trying to accomplish.\n"
        "4. Conversation context: Brief situational overview.\n"
        "5. Communication requirement: What the responder needs to do to address this commenter effectively.\n\n"
        "Output strictly valid JSON with no markdown backticks, no code blocks, and no preamble:\n"
        "{\n"
        '  "emotion": "...",\n'
        '  "sentiment": "...",\n'
        '  "intent": "...",\n'
        '  "context": "...",\n'
        '  "requirement": "..."\n'
        "}"
    )

    user_prompt = f"Platform: {platform}\nPlatform Context: {platform_guideline}\nComment:\n\"{comment}\"\n\nIdentify the emotion, sentiment, intent, context, and requirement."
    raw = chat(system, user_prompt, max_tokens=1500, json_mode=True)
    if raw.startswith("[LLM"):
        return {"error": raw}

    data = _parse_json_response(raw)
    if not data:
        data = {
            "emotion": _extract_json_field(raw, "emotion", "Neutral"),
            "sentiment": _extract_json_field(raw, "sentiment", "Neutral"),
            "intent": _extract_json_field(raw, "intent", "General inquiry or feedback"),
            "context": _extract_json_field(raw, "context", "Social media interaction"),
            "requirement": _extract_json_field(raw, "requirement", "Polite, constructive reply"),
        }

    return data


def analyze_and_generate_replies(
    comment: str,
    platform: str = "Instagram",
    user_email: str = "default",
    commenter: str = "",
) -> dict:
    """Analyze comment emotion, intent, sentiment, context, and requirement, then generate 3 distinct responses."""
    comment = (comment or "").strip()
    if not comment:
        return {"error": "Please enter a social media comment to analyze and generate replies."}

    brand = get_brand_profile(user_email)
    brand_context = ""
    brand_name = ""
    if brand and brand.get("brand_name"):
        brand_name = brand["brand_name"]
        brand_context = (
            f"\n\nACTIVE BRAND IDENTITY ({brand['brand_name']}):\n"
            f"- Industry: {brand.get('industry', 'General')}\n"
            f"- Personality Traits: {brand.get('personality', 'Engaging, Authentic')}\n"
            f"- Preferred Communication Tone: {brand.get('communication_tone') or brand.get('preferred_tone', 'Warm and approachable')}\n"
            f"- Signature Expressions: {brand.get('preferred_expressions', '')}\n"
            f"- Vocabulary Style: {brand.get('vocabulary', '')}\n"
            f"- Sentence Cadence: {brand.get('sentence_structure', '')}\n"
            f"- Voice Directive: {brand.get('voice_summary', '')}\n"
            f"Represent {brand_name} authentically using this brand voice in all replies."
        )

    platform_guideline = _platform_guidance(platform)

    system = (
        "You are an advanced Cognitive Emotion & Social Engagement Intelligence AI. "
        "Your task is to analyze social media comments, decode underlying emotions, sentiments, "
        "intentions, and communication requirements, and craft three distinct, high-impact responses "
        "tailored to the specific platform and active brand voice.\n\n"
        "You must generate:\n"
        "1. Friendly Response: Warm, approachable, upbeat, conversational, natural emojis if suitable for platform.\n"
        "2. Professional Response: Polished, courteous, articulate, solution-driven, business-appropriate.\n"
        "3. Empathetic Response: Validating feelings, compassionate, high emotional intelligence, acknowledging their perspective before offering next steps.\n\n"
        "Output strictly valid JSON with no markdown code blocks, backticks, or preamble:\n"
        "{\n"
        '  "emotion": "Single dominant emotion (e.g. Frustrated, Excited, Skeptical, Delighted, Angry, Neutral, Grateful, Curious, Anxious)",\n'
        '  "sentiment": "Positive, Negative, Neutral, or Mixed",\n'
        '  "intent": "Concise summary of the commenter\'s underlying goal or intention",\n'
        '  "context": "Brief overview of the conversation context or user situation",\n'
        '  "requirement": "The core communication requirement needed to address this commenter",\n'
        '  "friendly_response": "...",\n'
        '  "professional_response": "...",\n'
        '  "empathetic_response": "..."\n'
        "}"
    )

    user_prompt = (
        f"Selected Platform: {platform}\n"
        f"Platform Style Guidance: {platform_guideline}\n"
        f"Commenter: {commenter or 'Audience Member'}\n"
        f"Comment to Analyze & Respond to:\n\"{comment}\""
        f"{brand_context}\n\n"
        "Perform cognitive analysis and generate the three responses strictly adhering to JSON format."
    )

    raw = chat(system, user_prompt, max_tokens=2000, json_mode=True)
    if raw.startswith("[LLM"):
        return {"error": raw}

    data = _parse_json_response(raw)
    if not data:
        data = {
            "emotion": _extract_json_field(raw, "emotion", "Neutral"),
            "sentiment": _extract_json_field(raw, "sentiment", "Neutral"),
            "intent": _extract_json_field(raw, "intent", "General inquiry or feedback"),
            "context": _extract_json_field(raw, "context", "Social media interaction"),
            "requirement": _extract_json_field(raw, "requirement", "Polite and constructive reply"),
            "friendly_response": _extract_json_field(raw, "friendly_response", ""),
            "professional_response": _extract_json_field(raw, "professional_response", ""),
            "empathetic_response": _extract_json_field(raw, "empathetic_response", ""),
        }

    if not data.get("friendly_response") and not data.get("professional_response"):
        return {"error": f"Failed to generate structured replies from LLM output: {raw[:200]}"}

    # Save to SQLite
    data["platform"] = platform
    data["commenter"] = commenter
    data["comment"] = comment
    data["brand_name"] = brand_name
    record_id = save_emotion_reply(data, user_email)
    data["saved_id"] = record_id

    # Log to Hindsight memory bank asynchronously / safely
    _try_memory_call(
        "aretain",
        bank_id=BANK,
        context="emotion_reply",
        timestamp=now(),
        content=f'On {platform}, comment: "{comment}" (Emotion: {data.get("emotion")}, Sentiment: {data.get("sentiment")}). '
                f'Generated responses: Friendly="{data.get("friendly_response", "")[:60]}...", Professional="{data.get("professional_response", "")[:60]}..."'
    )

    return data