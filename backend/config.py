"""Centralized configuration - loads .env via python-dotenv."""

import os
import secrets
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - defensive fallback for startup reliability
    def load_dotenv(*args, **kwargs):
        return False


BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"
DOTENV_LOADED = load_dotenv(ENV_FILE, override=True)


def _env_flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


def _env_int(name: str, default: str) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return int(default)


REPOS_DIR = BASE_DIR / "data" / "repos"
OUTPUTS_DIR = BASE_DIR / "data" / "outputs"
UPLOADS_DIR = BASE_DIR / "data" / "uploads"
REPOS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

PORT = _env_int("PORT", "8000")
DEFAULT_EXECUTION_MODE = os.getenv("EXECUTION_MODE", "autonomous")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
GROK_API_KEY = os.getenv("GROK_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_DEFAULT_MODEL = os.getenv("OPENROUTER_DEFAULT_MODEL", "google/gemini-2.5-flash")
OPENROUTER_TIMEOUT_SEC = _env_int("OPENROUTER_TIMEOUT_SEC", "60")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN") or os.getenv("GITHUB_API_KEY", "")
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "")
# Render injects RENDER_EXTERNAL_URL; there the UI is served by this same app.
FRONTEND_URL = os.getenv("FRONTEND_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://localhost:5173"
# Without an explicit key, sign sessions with a per-process random key instead of a public default.
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)

_has_llm = bool(OPENROUTER_API_KEY or GEMINI_API_KEY or OPENAI_API_KEY or DEEPSEEK_API_KEY or GROK_API_KEY or ANTHROPIC_API_KEY or GROQ_API_KEY)
LOW_COST_MODE = _env_flag("LOW_COST_MODE", "false" if _has_llm else "true")

USE_LOCAL_MODELS = _env_flag("USE_LOCAL_MODELS", "false")
LOCAL_MODEL = os.getenv("LOCAL_MODEL", "deepseek-coder")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

MODEL_CONFIG = {
    "fix_agent": os.getenv("FIX_AGENT_MODEL", OPENROUTER_DEFAULT_MODEL),
    "explanation_agent": os.getenv("EXPLANATION_AGENT_MODEL", OPENROUTER_DEFAULT_MODEL),
    "security_agent": os.getenv("SECURITY_AGENT_MODEL", OPENROUTER_DEFAULT_MODEL),
    "impact_agent": os.getenv("IMPACT_AGENT_MODEL", OPENROUTER_DEFAULT_MODEL),
}

MAX_REPO_FILES = _env_int("MAX_REPO_FILES", "8000")
# How long cloned repos and uploaded folders are kept before pruning.
WORKSPACE_TTL_SECONDS = _env_int("WORKSPACE_TTL_HOURS", "6") * 3600
CLONE_CACHE_TTL_SECONDS = _env_int("CLONE_CACHE_TTL_MINUTES", "30") * 60
MAX_CONCURRENT_ANALYSES = _env_int("MAX_CONCURRENT_ANALYSES", "3")
CLONE_TIMEOUT_SEC = _env_int("CLONE_TIMEOUT_SEC", "120")
OPENAI_TIMEOUT_SEC = _env_int("OPENAI_TIMEOUT_SEC", "30")
GEMINI_TIMEOUT_SEC = _env_int("GEMINI_TIMEOUT_SEC", "30")
GITHUB_TIMEOUT_SEC = _env_int("GITHUB_TIMEOUT_SEC", "25")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")

AGENT_IDS = [
    "DependencyAgent",
    "SecurityAgent",
    "ImpactAgent",
    "FixAgent",
    "MonitorAgent",
    "ExplanationAgent",
    "ArchitectureAgent",
]
import sys
settings = sys.modules[__name__]
