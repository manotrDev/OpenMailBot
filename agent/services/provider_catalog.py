"""
Provider catalog: the LLM, embedding and vector-DB providers OpenMailBot can use,
with the well-known models for each.

This is the single source for:
  - which providers the admin settings screen offers (GET /api/admin/provider-catalog)
  - the base URL of every OpenAI-compatible provider (LLMService, EmbeddingService,
    the label pipeline and /api/validate-provider all route through it)

Model lists are a starting point, not a limit: the settings screen's "Fetch" button
lists every model the provider's API reports for the user's key, and any model name
can be typed in by hand.

`kind` says how a provider is called:
  inbuilt            the bundled Manotr service, no key
  openai             OpenAI's own API
  openai_compatible  any API that speaks OpenAI's /chat/completions or /embeddings
                     format at `base_url` (OpenRouter, Groq, Mistral, Gemini, ...)
  anthropic          Anthropic Messages API
  ollama             Ollama server at a user-supplied URL
  gemini             Google's native embedding API
  nomic              Nomic's embedding API
  local              runs inside this server process
"""
from typing import Any, Dict, List, Optional

LLM_PROVIDERS: List[Dict[str, Any]] = [
    {
        "id": "manotr", "label": "Manotr (default)", "group": "Built-in",
        "kind": "inbuilt", "needs_key": False, "models": [],
    },
    {
        "id": "openai", "label": "OpenAI", "group": "Cloud APIs",
        "kind": "openai", "base_url": "https://api.openai.com/v1",
        "needs_key": True, "key_hint": "sk-...",
        "models": [
            "gpt-5.2", "gpt-5.1", "gpt-5", "gpt-5-mini", "gpt-5-nano",
            "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano",
            "gpt-4o", "gpt-4o-mini", "o3", "o4-mini",
        ],
    },
    {
        "id": "anthropic", "label": "Anthropic Claude", "group": "Cloud APIs",
        "kind": "anthropic", "needs_key": True, "key_hint": "sk-ant-...",
        "models": [
            "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
            "claude-fable-5-2", "claude-opus-5", "claude-sonnet-5",
            "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5",
        ],
    },
    {
        "id": "gemini", "label": "Google Gemini", "group": "Cloud APIs",
        "kind": "openai_compatible",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "needs_key": True, "key_hint": "AIza... (Google AI Studio key)",
        "models": [
            "gemini-3-pro-preview", "gemini-2.5-pro", "gemini-2.5-flash",
            "gemini-2.5-flash-lite", "gemini-2.0-flash",
        ],
    },
    {
        "id": "openrouter", "label": "OpenRouter (hundreds of models, one key)", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://openrouter.ai/api/v1",
        "needs_key": True, "key_hint": "sk-or-...",
        "models": [
            "openrouter/auto",
            "openai/gpt-5", "openai/gpt-5-mini", "openai/gpt-4o-mini",
            "anthropic/claude-sonnet-4.5", "anthropic/claude-haiku-4.5",
            "google/gemini-2.5-pro", "google/gemini-2.5-flash",
            "x-ai/grok-4", "deepseek/deepseek-chat", "deepseek/deepseek-r1",
            "meta-llama/llama-3.3-70b-instruct", "mistralai/mistral-large",
            "qwen/qwen3-235b-a22b", "openai/gpt-oss-120b",
        ],
    },
    {
        "id": "groq", "label": "Groq (fast open models)", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.groq.com/openai/v1",
        "needs_key": True, "key_hint": "gsk_...",
        "models": [
            "llama-3.3-70b-versatile", "llama-3.1-8b-instant",
            "openai/gpt-oss-120b", "openai/gpt-oss-20b",
            "meta-llama/llama-4-maverick-17b-128e-instruct",
            "qwen/qwen3-32b", "moonshotai/kimi-k2-instruct",
        ],
    },
    {
        "id": "mistral", "label": "Mistral AI", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.mistral.ai/v1",
        "needs_key": True, "key_hint": "Mistral API key",
        "models": [
            "mistral-large-latest", "mistral-medium-latest", "mistral-small-latest",
            "codestral-latest", "ministral-8b-latest", "open-mistral-nemo",
        ],
    },
    {
        "id": "deepseek", "label": "DeepSeek", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.deepseek.com/v1",
        "needs_key": True, "key_hint": "sk-...",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    {
        "id": "xai", "label": "xAI Grok", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.x.ai/v1",
        "needs_key": True, "key_hint": "xai-...",
        "models": ["grok-4", "grok-3", "grok-3-mini"],
    },
    {
        "id": "together", "label": "Together AI", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.together.xyz/v1",
        "needs_key": True, "key_hint": "Together API key",
        "models": [
            "meta-llama/Llama-3.3-70B-Instruct-Turbo", "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-72B-Instruct-Turbo", "openai/gpt-oss-120b",
        ],
    },
    {
        "id": "fireworks", "label": "Fireworks AI", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.fireworks.ai/inference/v1",
        "needs_key": True, "key_hint": "fw_...",
        "models": [
            "accounts/fireworks/models/llama-v3p3-70b-instruct",
            "accounts/fireworks/models/deepseek-v3",
            "accounts/fireworks/models/qwen2p5-72b-instruct",
        ],
    },
    {
        "id": "cerebras", "label": "Cerebras", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.cerebras.ai/v1",
        "needs_key": True, "key_hint": "csk-...",
        "models": ["llama-3.3-70b", "llama3.1-8b", "gpt-oss-120b", "qwen-3-32b"],
    },
    {
        "id": "ollama", "label": "Ollama (local or self-hosted)", "group": "Self-hosted",
        "kind": "ollama", "needs_key": False,
        "models": [
            "llama3.3", "llama3.2", "llama3.1", "qwen3", "qwen2.5", "gemma3",
            "gpt-oss", "deepseek-r1", "mistral", "phi4",
        ],
    },
    {
        "id": "custom", "label": "Custom (any OpenAI-compatible URL: vLLM, LM Studio, LiteLLM...)",
        "group": "Self-hosted", "kind": "openai_compatible", "base_url": None,
        "needs_key": False, "needs_base_url": True, "key_hint": "API key, if the server needs one",
        "models": [],
    },
]

# Embedding models carry their vector size: switching to a different size makes a
# user's stored vectors unusable until their mail is reprocessed.
EMBEDDING_PROVIDERS: List[Dict[str, Any]] = [
    {
        "id": "manotr", "label": "Manotr (default)", "group": "Built-in",
        "kind": "inbuilt", "needs_key": False, "models": [],
    },
    {
        "id": "openai", "label": "OpenAI", "group": "Cloud APIs",
        "kind": "openai", "base_url": "https://api.openai.com/v1",
        "needs_key": True, "key_hint": "sk-...",
        "models": [
            {"id": "text-embedding-3-small", "dims": 1536},
            {"id": "text-embedding-3-large", "dims": 3072},
            {"id": "text-embedding-ada-002", "dims": 1536},
        ],
    },
    {
        "id": "gemini", "label": "Google Gemini", "group": "Cloud APIs",
        "kind": "gemini", "needs_key": True, "key_hint": "AIza... (Google AI Studio key)",
        "models": [
            {"id": "gemini-embedding-001", "dims": 3072},
            {"id": "text-embedding-004", "dims": 768},
        ],
    },
    {
        "id": "mistral", "label": "Mistral AI", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.mistral.ai/v1",
        "needs_key": True, "key_hint": "Mistral API key",
        "models": [{"id": "mistral-embed", "dims": 1024}],
    },
    {
        "id": "together", "label": "Together AI", "group": "Cloud APIs",
        "kind": "openai_compatible", "base_url": "https://api.together.xyz/v1",
        "needs_key": True, "key_hint": "Together API key",
        "models": [
            {"id": "BAAI/bge-large-en-v1.5", "dims": 1024},
            {"id": "BAAI/bge-base-en-v1.5", "dims": 768},
        ],
    },
    {
        "id": "nomic", "label": "Nomic Atlas", "group": "Cloud APIs",
        "kind": "nomic", "needs_key": True, "key_hint": "nk-...",
        "models": [
            {"id": "nomic-embed-text-v1.5", "dims": 768},
            {"id": "nomic-embed-text-v1", "dims": 768},
        ],
    },
    {
        "id": "ollama", "label": "Ollama (local or self-hosted)", "group": "Self-hosted",
        "kind": "ollama", "needs_key": False,
        "models": [
            {"id": "nomic-embed-text", "dims": 768},
            {"id": "mxbai-embed-large", "dims": 1024},
            {"id": "bge-m3", "dims": 1024},
            {"id": "embeddinggemma", "dims": 768},
            {"id": "snowflake-arctic-embed", "dims": 1024},
            {"id": "all-minilm", "dims": 384},
        ],
    },
    {
        "id": "sentence-transformers", "label": "Sentence-Transformers (runs on this server)",
        "group": "Self-hosted", "kind": "local", "needs_key": False,
        "requires_package": "sentence_transformers",
        "models": [
            {"id": "all-MiniLM-L6-v2", "dims": 384},
            {"id": "all-mpnet-base-v2", "dims": 768},
            {"id": "BAAI/bge-small-en-v1.5", "dims": 384},
        ],
    },
    {
        "id": "custom", "label": "Custom (any OpenAI-compatible /embeddings URL)",
        "group": "Self-hosted", "kind": "openai_compatible", "base_url": None,
        "needs_key": False, "needs_base_url": True, "key_hint": "API key, if the server needs one",
        "models": [],
    },
]

# `supported: False` entries are listed so admins can see what is planned; the
# settings screen shows them disabled because get_vector_client() can't build them.
VECTOR_PROVIDERS: List[Dict[str, Any]] = [
    {"id": "manotr", "label": "Manotr Vector DB (default)", "supported": True,
     "needs_url": False, "needs_key": False},
    {"id": "local", "label": "Local ChromaDB (on this server)", "supported": True,
     "needs_url": False, "needs_key": False},
    {"id": "pinecone", "label": "Pinecone", "supported": True,
     "needs_url": True, "needs_key": True, "url_hint": "https://your-index.svc.pinecone.io"},
    {"id": "weaviate", "label": "Weaviate", "supported": True,
     "needs_url": True, "needs_key": True, "url_hint": "https://your-cluster.weaviate.network"},
    {"id": "qdrant", "label": "Qdrant", "supported": False},
    {"id": "milvus", "label": "Milvus / Zilliz", "supported": False},
    {"id": "pgvector", "label": "Postgres pgvector", "supported": False},
    {"id": "mongodb", "label": "MongoDB Atlas Vector Search", "supported": False},
]


def _find(providers: List[Dict[str, Any]], provider_id: Optional[str]) -> Optional[Dict[str, Any]]:
    pid = (provider_id or "").lower()
    return next((p for p in providers if p["id"] == pid), None)


def llm_provider(provider_id: Optional[str]) -> Optional[Dict[str, Any]]:
    return _find(LLM_PROVIDERS, provider_id)


def embedding_provider(provider_id: Optional[str]) -> Optional[Dict[str, Any]]:
    return _find(EMBEDDING_PROVIDERS, provider_id)


def openai_compatible_base_url(provider: Optional[Dict[str, Any]], settings: Dict[str, Any],
                               url_setting: str) -> Optional[str]:
    """Base URL for an OpenAI-compatible provider: the catalog's, or for `custom`
    the user's own (settings[url_setting]). None when a custom URL is missing."""
    if not provider:
        return None
    if provider.get("needs_base_url"):
        url = str(settings.get(url_setting) or "").strip().rstrip("/")
        return url or None
    return provider.get("base_url")


def is_openai_reasoning_model(model: Optional[str]) -> bool:
    """OpenAI's gpt-5 and o-series models reject `temperature` and `max_tokens`
    (they take `max_completion_tokens`)."""
    m = (model or "").lower().split("/")[-1]
    return m.startswith(("gpt-5", "o1", "o3", "o4"))


def anthropic_accepts_temperature(model: Optional[str]) -> bool:
    """Claude Opus 4.7 and every later model reject sampling parameters (temperature,
    top_p, top_k) with a 400; older models accept them."""
    m = (model or "").lower()
    rejects = ("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-sonnet-5",
               "claude-haiku-5", "claude-fable", "claude-mythos")
    return not m.startswith(rejects)


def short_name(provider: Optional[Dict[str, Any]], fallback: str = "") -> str:
    """'OpenRouter (hundreds of models, one key)' -> 'OpenRouter'."""
    return (provider or {}).get("label", fallback).split(" (")[0]


def public_catalog() -> Dict[str, Any]:
    """The catalog as the settings screen needs it (no secrets in it to begin with)."""
    import importlib.util

    embeddings = []
    for p in EMBEDDING_PROVIDERS:
        entry = dict(p)
        pkg = p.get("requires_package")
        entry["available"] = not pkg or importlib.util.find_spec(pkg) is not None
        embeddings.append(entry)
    return {"llm": LLM_PROVIDERS, "embedding": embeddings, "vector": VECTOR_PROVIDERS}
