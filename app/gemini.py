"""One place for every Gemini call (planner, scene images, director).

Paid tier only: client data (product pages, photos, briefs) must not go to Google's free tier, where prompts may
be used to improve Google's products. The API does not say which tier a key is on, so the founder confirms it in
.env with GEMINI_PAID_TIER=yes after billing is enabled on the key's Google Cloud project. Without it, every
Gemini call is refused (quick ads then fall back to the plain template text; storyboards show the error).

Every call's token counts are stored in llm_usage, so the admin page can show the Gemini cost later (Step 3).
"""
import os

from . import db

PAID_TIER = os.environ.get("GEMINI_PAID_TIER", "").strip().lower() == "yes"

NOT_PAID_MSG = ("Gemini is switched off: GEMINI_PAID_TIER=yes is not set. Turn on billing for the Google Cloud "
                "project of GEMINI_API_KEY (paid tier, so client data is not used by Google), then set "
                "GEMINI_PAID_TIER=yes in .env and recreate the container.")


PAUSED_MSG = ("AI writing is paused: the paid Gemini plan is not switched on yet. Quick ads still work with "
              "basic text; new storyboards and new shot ideas are unavailable until it is.")


def needed():
    """True if any configured provider uses Gemini."""
    return "gemini" in (os.environ.get("LLM_PROVIDER", ""), os.environ.get("IMAGE_PROVIDER", ""),
                        os.environ.get("DIRECTOR_PROVIDER", "gemini"))


def paused():
    """True if the app is set up for Gemini but the paid tier is not confirmed."""
    return needed() and not PAID_TIER


def client():
    """A Gemini client, or an error if the paid tier is not confirmed. Keep a reference to it while calling,
    or the connection closes mid-request."""
    if not PAID_TIER:
        raise RuntimeError(NOT_PAID_MSG)
    from google import genai
    from google.genai import types
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(api_version="v1beta"))


def log_usage(resp, model, purpose, client_id="admin"):
    """Store token counts of one response. Never breaks the call it belongs to."""
    try:
        um = getattr(resp, "usage_metadata", None)
        if um is None:
            return
        db.run("INSERT INTO llm_usage(client_id, provider, model, purpose, input_tokens, output_tokens, "
               "thinking_tokens) VALUES(?, 'gemini', ?, ?, ?, ?, ?)",
               (client_id, model, purpose, um.prompt_token_count or 0, um.candidates_token_count or 0,
                getattr(um, "thoughts_token_count", 0) or 0))
    except Exception as e:  # logging must never cost the user their ad
        print(f"[gemini usage log] {type(e).__name__}: {e}", flush=True)
