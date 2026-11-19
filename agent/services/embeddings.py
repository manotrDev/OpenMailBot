"""
Embedding Service
Generates and manages embeddings for email content
Supports multiple embedding providers: OpenAI, Nomic, Gemini, Sentence-Transformers, Inbuilt
"""
from typing import List, Dict, Any, Optional
import numpy as np
import requests
import httpx
import asyncio
import os
import logging
import json
#from config import settings
from agent.vector import get_vector_client
from agent.services.llm import ProviderError
from agent.services import provider_catalog

logger = logging.getLogger(__name__)

NOMIC_EMBED_URL = "https://api-atlas.nomic.ai/v1/embedding/text"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
EMBED_HTTP_TIMEOUT = 60.0

# # Load configuration
# CONFIG_PATH = "/home/manotr/openmailbot/openmailbot/agent/config.json"
# with open(CONFIG_PATH, 'r') as f:
#     CONFIG = json.load(f)

class EmbeddingService:
    """
    Embedding service that supports multiple providers:
    - openai: OpenAI text-embedding-ada-002 or text-embedding-3-*
    - nomic: Nomic nomic-embed-text-v1.5
    - gemini: Google Gemini embeddings
    - sentence-transformers: Local sentence-transformers models
    - inbuilt: Uses utils.py call_embed_api for central server
    """
    
    def __init__(self, effective_settings: Optional[Dict[str, Any]] = None,):
        """
        Initialize embedding service.
        
        Args:
            effective_settings: Dict with:
                - user_id: User identifier (passed to vector DB for per-user storage)
                - embedding_provider: 'openai', 'nomic', 'gemini', 'sentence-transformers', 'inbuilt'
                - embedding_model: Model name (provider-specific)
                - embedding_api_key: API key for the provider
                - vector_provider: 'pinecone', 'chroma', 'weaviate', 'inbuilt'
                - Additional vector DB settings (chroma_url, weaviate_url, etc.)
                Must be provided - no fallback to CONFIG
        """
        # Use only the provided effective_settings - no CONFIG fallback
        self.effective_settings = effective_settings or {}
        self.user_id = self.effective_settings.get("user_id")
        if not self.user_id:
            
            raise ProviderError("embedding", "user_id missing in effective_settings")
        
        # Embedding provider config
        self.embedding_provider = self.effective_settings.get("embedding_provider") 
        self.embedding_model = self.effective_settings.get("embedding_model")
        
        # Legacy fallback for embedding API URL
        #self.embedding_api_url = settings.EMBEDDING_API_URL if hasattr(settings, 'EMBEDDING_API_URL') else None
        
        # Vector DB config
        vector_db_provider = self.effective_settings.get("vector_provider")
        
        
        # Initialize vector client via factory
        try:
            self.vector_client = get_vector_client(vector_db_provider, self.effective_settings)
        except Exception as e:
            logger.error(f"Failed to initialize vector client: {e}")
            raise ProviderError(vector_db_provider, f"Vector DB initialization failed: {e}")
        
        # Initialize embedding provider-specific clients
        self._init_embedding_clients()
    
    def _init_embedding_clients(self):
        """Initialize clients for embedding providers"""
        
        # OpenAI embeddings
        if self.embedding_provider == "openai":
            import openai
            openai_key = self.effective_settings.get("embedding_api_key")
            # Per-instance client: openai.api_key is process-global and would
            # leak one user's key into another user's concurrent request.
            self._openai_client = (
                openai.OpenAI(api_key=str(openai_key).strip(), timeout=60.0, max_retries=2)
                if openai_key else None
            )
            self.embedding_model = self.embedding_model or "text-embedding-ada-002"
        
        # OpenAI-compatible embedding APIs (Mistral, Together, a custom URL):
        # the OpenAI client pointed at the provider's base URL.
        elif (provider_catalog.embedding_provider(self.embedding_provider) or {}).get("kind") == "openai_compatible":
            import openai
            entry = provider_catalog.embedding_provider(self.embedding_provider)
            base_url = provider_catalog.openai_compatible_base_url(
                entry, self.effective_settings, "embedding_base_url")
            key = str(self.effective_settings.get("embedding_api_key") or "").strip()
            self._openai_client = (
                openai.OpenAI(api_key=key or "not-needed", base_url=base_url,
                              timeout=60.0, max_retries=2)
                if base_url and (key or not entry.get("needs_key")) else None
            )

        # Nomic embeddings
        elif self.embedding_provider == "nomic":
            # nomic.login() is process-global and would leak one user's key into
            # another user's concurrent request; call the HTTP endpoint directly
            # with this instance's own bearer key instead.
            nomic_key = self.effective_settings.get("embedding_api_key")
            self._nomic_api_key = str(nomic_key).strip() if nomic_key else ""
            self.embedding_model = self.embedding_model or "nomic-embed-text-v1.5"

        # Gemini embeddings
        # genai.configure() is process-global; use the REST API with the key in a
        # per-request header (no SDK, no global state).
        elif self.embedding_provider == "gemini":
            gemini_key = self.effective_settings.get("embedding_api_key")
            self._gemini_api_key = str(gemini_key).strip() if gemini_key else ""
            self.embedding_model = self.embedding_model or "models/embedding-001"
        
        # Ollama embeddings
        elif self.embedding_provider == "ollama":
            self._ollama_base_url = (
                self.effective_settings.get("ollama_base_url")
                or self.effective_settings.get("embedding_base_url")
                or "http://localhost:11434"
            ).rstrip("/")
            self._ollama_api_key = (
                self.effective_settings.get("ollama_api_key")
                or self.effective_settings.get("embedding_ollama_api_key")  # admin settings screen
                or self.effective_settings.get("embedding_api_key")
                or ""
            ).strip()
            self.embedding_model = self.embedding_model or "nomic-embed-text"

        # Sentence-transformers (local)
        elif self.embedding_provider == "sentence-transformers":
            try:
                from sentence_transformers import SentenceTransformer
                model_name = self.embedding_model or "all-MiniLM-L6-v2"
                self._st_model = SentenceTransformer(model_name)
                self._st_available = True
            except ImportError:
                logger.warning("sentence-transformers package not installed")
                self._st_available = False
    
    async def generate_embedding(self, text: str) -> List[float]:
        """Generate embedding for text using configured provider"""
        
        provider = self.embedding_provider
        
        if provider == "openai":
            return await self._embed_openai(text)
        elif (provider_catalog.embedding_provider(provider) or {}).get("kind") == "openai_compatible":
            return await self._embed_openai(text)
        elif provider == "nomic":
            return await self._embed_nomic(text)
        elif provider == "gemini":
            return await self._embed_gemini(text)
        elif provider == "ollama":
            return await self._embed_ollama(text)
        elif provider == "sentence-transformers":
            return await self._embed_sentence_transformers(text)
        elif provider in ("inbuilt", "manotr"):
            return await self._embed_inbuilt(text)
        else:
            # Fallback to inbuilt
            return await self._embed_inbuilt(text)
    
    async def _embed_openai(self, text: str) -> List[float]:
        """Generate embedding using OpenAI"""
        if not getattr(self, "_openai_client", None):
            raise ProviderError("openai", "OpenAI API key not configured for embeddings")
        try:
            response = await asyncio.to_thread(
                self._openai_client.embeddings.create,
                model=self.embedding_model,
                input=text,
            )
            return response.data[0].embedding
        except Exception as e:
            raise ProviderError("openai", f"Embedding error: {str(e)}", e)
    
    async def _embed_nomic(self, text: str) -> List[float]:
        """Generate embedding using Nomic"""
        api_key = getattr(self, "_nomic_api_key", "")
        if not api_key:
            raise ProviderError("nomic", "Nomic API key not configured for embeddings")

        def _post() -> List[float]:
            resp = requests.post(
                NOMIC_EMBED_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "texts": [text],
                    "model": self.embedding_model,
                    "task_type": "search_document",
                    # nomic package default; keeps vectors comparable
                    "long_text_mode": "mean",
                },
                timeout=EMBED_HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()["embeddings"][0]

        try:
            return await asyncio.to_thread(_post)
        except Exception as e:
            raise ProviderError("nomic", f"Embedding error: {str(e)}", e)
    
    async def _embed_gemini(self, text: str) -> List[float]:
        """Generate embedding using Google Gemini"""
        api_key = getattr(self, "_gemini_api_key", "")
        if not api_key:
            raise ProviderError("gemini", "Gemini API key not configured for embeddings")

        model = self.embedding_model
        if not model.startswith("models/"):
            model = f"models/{model}"

        def _post() -> List[float]:
            resp = requests.post(
                f"{GEMINI_API_BASE}/{model}:embedContent",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "content": {"parts": [{"text": text}]},
                    "taskType": "RETRIEVAL_DOCUMENT",
                },
                timeout=EMBED_HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()["embedding"]["values"]

        try:
            return await asyncio.to_thread(_post)
        except Exception as e:
            raise ProviderError("gemini", f"Embedding error: {str(e)}", e)
    
    async def _embed_sentence_transformers(self, text: str) -> List[float]:
        """Generate embedding using local sentence-transformers"""
        if not getattr(self, '_st_available', False):
            raise ProviderError("sentence-transformers", "Sentence-transformers not installed")
        
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            embedding = await loop.run_in_executor(None, self._st_model.encode, text)
            return embedding.tolist()
        except Exception as e:
            raise ProviderError("sentence-transformers", f"Embedding error: {str(e)}", e)

    async def _embed_ollama(self, text: str) -> List[float]:
        """Generate embedding using Ollama (local or self-hosted remote).

        Uses the Ollama /api/embed endpoint (v0.6+) with fallback to
        the older /api/embeddings endpoint for backwards compatibility.

        Supports optional Bearer token auth for secured self-hosted instances.
        """
        ollama_url = getattr(self, "_ollama_base_url", "http://localhost:11434")
        ollama_api_key = getattr(self, "_ollama_api_key", "")
        model = self.embedding_model or "nomic-embed-text"

        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if ollama_api_key:
            headers["Authorization"] = f"Bearer {ollama_api_key}"

        payload = {"model": model, "input": text}

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                # Try modern /api/embed first (Ollama ≥ 0.6)
                resp = await client.post(f"{ollama_url}/api/embed", headers=headers, json=payload)
                if resp.status_code == 404:
                    # Fallback to legacy /api/embeddings
                    resp = await client.post(
                        f"{ollama_url}/api/embeddings",
                        headers=headers,
                        json={"model": model, "prompt": text}
                    )
                resp.raise_for_status()
                data = resp.json()
                # /api/embed returns {"embeddings": [[...]]}
                # /api/embeddings returns {"embedding": [...]}
                if "embeddings" in data:
                    return data["embeddings"][0]
                return data["embedding"]
        except Exception as e:
            raise ProviderError("ollama", f"Embedding error: {str(e)}", e)


    async def _embed_inbuilt(self, text: str) -> List[float]:
        """Generate embedding using inbuilt service (utils.py)"""
        try:
            from agent.utils import call_embed_api
            import asyncio
            
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, call_embed_api, text)
            
            if isinstance(result, dict) and "error" in result:
                raise ProviderError("inbuilt", result["error"])
            
            return result
        except ImportError:
            # Fallback to embedding API URL if utils.py not available
            if self.embedding_api_url:
                try:
                    response = requests.post(
                        self.embedding_api_url,
                        json={"text": text}
                    )
                    response.raise_for_status()
                    data = response.json()
                    if "embedding" in data:
                        return data["embedding"]
                    return data
                except Exception as e:
                    raise ProviderError("inbuilt", f"Embedding API error: {str(e)}", e)
            raise ProviderError("inbuilt", "Neither utils.py nor embedding API URL available")
        except Exception as e:
            if isinstance(e, ProviderError):
                raise
            raise ProviderError("inbuilt", f"Embedding error: {str(e)}", e)
    
    async def generate_batch_embeddings(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings for multiple texts using embedding API"""
        
        embeddings = []
        for text in texts:
            embedding = await self.generate_embedding(text)
            embeddings.append(embedding)
        return embeddings
    
    async def store_embedding(
        self,
        embedding: List[float],
        metadata: Dict[str, Any],
        namespace: str,
        vector_id: Optional[str] = None
    ) -> str:
        """Store embedding in vector database"""
        
        return await self.vector_client.upsert(
            vector_id=vector_id,
            embedding=embedding,
            metadata=metadata,
            namespace=namespace
        )
    
    async def store_batch_embeddings(
        self,
        embeddings: List[List[float]],
        metadatas: List[Dict[str, Any]],
        namespace: str,
        vector_ids: Optional[List[str]] = None
    ) -> List[str]:
        """Store multiple embeddings"""
        
        return await self.vector_client.upsert_batch(
            vector_ids=vector_ids,
            embeddings=embeddings,
            metadatas=metadatas,
            namespace=namespace
        )
    
    async def find_similar(
        self,
        embedding: List[float],
        namespace: str,
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Find similar embeddings"""
        
        return await self.vector_client.query(
            embedding=embedding,
            namespace=namespace,
            limit=limit,
            filter=filter
        )
    
    async def find_similar_by_text(
        self,
        text: str,
        namespace: str,
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Find similar embeddings by text query"""
        
        # Generate embedding for the query text
        query_embedding = await self.generate_embedding(text)
        
        # Search for similar vectors
        return await self.find_similar(
            embedding=query_embedding,
            namespace=namespace,
            limit=limit,
            filter=filter
        )
    
    async def delete_embeddings(
        self,
        vector_id: str,
        namespace: str
    ):
        """Delete an embedding from vector database"""
        
        await self.vector_client.delete(
            vector_id=vector_id,
            namespace=namespace
        )
    
    async def get_embedding_by_id(
        self,
        vector_id: str,
        namespace: str
    ) -> Optional[Dict[str, Any]]:
        """Get embedding by ID"""
        
        return await self.vector_client.get_by_id(
            vector_id=vector_id,
            namespace=namespace
        )
