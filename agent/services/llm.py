"""
LLM Service
Handles interactions with various LLM providers
"""
from typing import Optional, Dict, Any, List
import asyncio
import openai
from anthropic import Anthropic
import httpx
import logging
import os
import json
from agent.config import settings
from agent.services import provider_catalog

logger = logging.getLogger(__name__)

# # Load configuration
# CONFIG_PATH = "/home/manotr/openmailbot/openmailbot/agent/config.json"
# # openmailbot/openmailbot/agent/config.json
# with open(CONFIG_PATH, 'r') as f:
#     CONFIG = json.load(f)

class ProviderError(Exception):
    """Exception raised when an LLM provider fails"""
    def __init__(self, provider: str, message: str, original_error: Exception = None):
        self.provider = provider
        self.message = message
        self.original_error = original_error
        super().__init__(f"{provider} error: {message}")


class LLMService:
    def __init__(self, effective_settings: Optional[Dict[str, Any]] = None):
        """
        Initialize LLM service.
        
        Args:
            effective_settings: Optional dict with user-specific settings including:
                - llm_provider: 'openai', 'anthropic', 'gemini', 'ollama', 'inbuilt'
                - llm_api_key: API key for the provider
                - llm_model: Model name to use
                - ollama_url: URL for Ollama server (if using ollama)
                If not provided, uses CONFIG as fallback
        """
        # Use provided settings or fall back to global CONFIG
        self.effective_settings = effective_settings or {}
        
        # Use effective settings if provided, otherwise fall back to global config
        self.default_provider = self.effective_settings.get("llm_provider") or settings.DEFAULT_LLM_PROVIDER
        self.default_model = self.effective_settings.get("llm_model") or settings.DEFAULT_MODEL
        
        # Initialize clients based on settings
        self._init_clients()
    
    def _init_clients(self):
        """Initialize LLM clients from this user's settings only.

        There is deliberately no fallback to a server-wide key from the
        environment: a user without a key gets a "not configured" error, and
        an operator who wants to lend one sets it on that user via the admin
        dashboard (POST /api/admin/user/{user_id}/settings).
        """
        # OpenAI
        openai_key = self.effective_settings.get("llm_api_key")
        if openai_key:
            sanitized_key = str(openai_key).strip()
            if sanitized_key != openai_key:
                logger.warning("⚠️  Detected whitespace in OpenAI API key - automatically stripped")
            # One client per LLMService instance. Never assign openai.api_key:
            # it is process-global, so concurrent requests from different users
            # would call OpenAI with each other's keys.
            self.openai_client = openai.OpenAI(
                api_key=sanitized_key, timeout=120.0, max_retries=2
            )
        else:
            self.openai_client = None

        # OpenAI-compatible providers (Gemini, OpenRouter, Groq, Mistral, DeepSeek,
        # xAI, Together, Fireworks, Cerebras, custom URL): one client pointed at
        # the provider's base URL, keyed with this user's own key.
        self.compat_client = None
        self.compat_error = None
        entry = provider_catalog.llm_provider(self.default_provider)
        if entry and entry["kind"] == "openai_compatible":
            base_url = provider_catalog.openai_compatible_base_url(
                entry, self.effective_settings, "llm_base_url")
            key = str(self.effective_settings.get("llm_api_key") or "").strip()
            if not base_url:
                self.compat_error = "no base URL set for the custom provider"
            elif entry.get("needs_key") and not key:
                self.compat_error = f"{provider_catalog.short_name(entry)} API key not configured"
            else:
                self.compat_client = openai.OpenAI(
                    api_key=key or "not-needed", base_url=base_url,
                    timeout=120.0, max_retries=2,
                )
        
        # Anthropic
        anthropic_key = self.effective_settings.get("llm_api_key")
        if anthropic_key:
            sanitized_key = str(anthropic_key).strip()
            if sanitized_key != anthropic_key:
                logger.warning("⚠️  Detected whitespace in Anthropic API key - automatically stripped")
            self.anthropic_client = Anthropic(api_key=sanitized_key)
        else:
            self.anthropic_client = None
        
        # # Gemini
        # gemini_key = self.effective_settings.get("llm_api_key") or os.environ.get("GEMINI_API_KEY")
        # if gemini_key:
        #     try:
        #         import google.generativeai as genai
        #         genai.configure(api_key=gemini_key)
        #         self.gemini_configured = True
        #     except ImportError:
        #         logger.warning("google-generativeai not installed. Gemini support disabled.")
        #         self.gemini_configured = False
        # else:
        #     self.gemini_configured = False
    
    def _chat_params(self, model: str, temperature: Optional[float], max_tokens: Optional[int]) -> Dict[str, Any]:
        """gpt-5 and o-series models reject temperature and max_tokens."""
        if provider_catalog.is_openai_reasoning_model(model):
            return {"max_completion_tokens": max_tokens or settings.MAX_TOKENS}
        return {
            "temperature": temperature or settings.TEMPERATURE,
            "max_tokens": max_tokens or settings.MAX_TOKENS,
        }

    async def _call_openai_compatible(
        self,
        messages: list,
        provider: str,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """Call any provider that speaks OpenAI's Chat Completions format."""
        if not self.compat_client:
            raise ProviderError(provider, self.compat_error or f"{provider} is not configured")
        resolved_model = model or self.default_model
        if not resolved_model:
            raise ProviderError(provider, "no model selected")
        try:
            response = await asyncio.to_thread(
                self.compat_client.chat.completions.create,
                model=resolved_model,
                messages=messages,
                **self._chat_params(resolved_model, temperature, max_tokens),
            )
            return response.choices[0].message.content
        except Exception as e:
            raise ProviderError(provider, str(e), e)

    async def _call_openai(
        self,
        messages: list,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """Call OpenAI Chat Completions API.

        Falls back to gpt-4o-mini when the model name is invalid (e.g. a
        future/nonexistent model like 'gpt-5-nano' stored in user settings).
        """
        FALLBACK_MODEL = "gpt-4o-mini"
        resolved_model = model or self.default_model or FALLBACK_MODEL

        if not self.openai_client:
            raise ProviderError("openai", "OpenAI API key not configured")

        # The client is synchronous; run it in a worker thread so a slow
        # completion does not stall the event loop (and every other request).
        def create(**kwargs):
            return self.openai_client.chat.completions.create(**kwargs)

        try:
            response = await asyncio.to_thread(
                create,
                model=resolved_model,
                messages=messages,
                **self._chat_params(resolved_model, temperature, max_tokens),
            )
            return response.choices[0].message.content

        except openai.NotFoundError as e:
            if resolved_model != FALLBACK_MODEL:
                logger.warning(
                    f"⚠️  OpenAI model '{resolved_model}' not found — retrying with '{FALLBACK_MODEL}'. "
                    f"Update your LLM model setting."
                )
                try:
                    response = await asyncio.to_thread(
                create,
                        model=FALLBACK_MODEL,
                        messages=messages,
                        **self._chat_params(FALLBACK_MODEL, temperature, max_tokens),
                    )
                    return response.choices[0].message.content
                except Exception as fe:
                    raise ProviderError("openai", str(fe), fe)
            raise ProviderError("openai", str(e), e)

        except openai.BadRequestError as e:
            if resolved_model != FALLBACK_MODEL:
                logger.warning(
                    f"⚠️  OpenAI bad request for model '{resolved_model}' ({e}) — retrying with '{FALLBACK_MODEL}'."
                )
                try:
                    response = await asyncio.to_thread(
                create,
                        model=FALLBACK_MODEL,
                        messages=messages,
                        **self._chat_params(FALLBACK_MODEL, temperature, max_tokens),
                    )
                    return response.choices[0].message.content
                except Exception as fe:
                    raise ProviderError("openai", str(fe), fe)
            raise ProviderError("openai", str(e), e)

        except Exception as e:
            raise ProviderError("openai", str(e), e)
    
    async def _call_openai_responses(
        self,
        messages: list,
        model: str = "gpt-4o-mini",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """
        Call OpenAI Responses API (/v1/responses).
        NOTE: generate() no longer auto-routes to this method. Only call it
        explicitly when you know the model supports the Responses API.
        Falls back to _call_openai (Chat Completions) on any error.
        """
        try:
            api_key = self.effective_settings.get("llm_api_key")
            api_key = str(api_key).strip() if api_key else ""

            # Responses API: system messages go to 'instructions', rest go to 'input'
            instructions = None
            input_messages = []
            for msg in messages:
                if msg.get("role") == "system":
                    instructions = msg.get("content", "")
                else:
                    input_messages.append(msg)

            payload: Dict[str, Any] = {
                "model": model,
                "input": input_messages,
                "temperature": temperature or settings.TEMPERATURE,
                "max_output_tokens": max_tokens or settings.MAX_TOKENS
            }
            if instructions:
                payload["instructions"] = instructions

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    "https://api.openai.com/v1/responses",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json"
                    },
                    json=payload,
                    timeout=120.0
                )
                response.raise_for_status()
                data = response.json()

                # Responses API output: find first message item with output_text
                for item in data.get("output", []):
                    if item.get("type") == "message":
                        for part in item.get("content", []):
                            if part.get("type") == "output_text":
                                return part["text"]
                raise ValueError("Responses API returned no text output")

        except Exception as e:
            logger.warning(
                f"⚠️  OpenAI Responses API failed ({e}) — falling back to Chat Completions."
            )
            return await self._call_openai(messages, model, temperature, max_tokens)
    
    async def _call_anthropic(
        self,
        messages: list,
        model: str = "claude-3-sonnet-20240229",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """Call Anthropic Claude API"""
        
        if not self.anthropic_client:
            raise ProviderError("anthropic", "Anthropic API key not configured")
        
        try:
            # Convert messages format
            system_message = None
            claude_messages = []
            
            for msg in messages:
                if msg["role"] == "system":
                    system_message = msg["content"]
                else:
                    claude_messages.append({
                        "role": msg["role"],
                        "content": msg["content"]
                    })
            
            params: Dict[str, Any] = {
                "model": model,
                "system": system_message if system_message else "You are a helpful AI assistant.",
                "messages": claude_messages,
                "max_tokens": max_tokens or settings.MAX_TOKENS,
            }
            # Claude Opus 4.7 and later reject sampling parameters with a 400.
            if provider_catalog.anthropic_accepts_temperature(model):
                params["temperature"] = temperature or settings.TEMPERATURE
            response = await asyncio.to_thread(self.anthropic_client.messages.create, **params)

            # Newer models can return a thinking block first; answer is the text.
            text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
            if not text and getattr(response, "stop_reason", "") == "refusal":
                raise ProviderError("anthropic", "the model declined this request")
            return text
            
        except Exception as e:
            raise ProviderError("anthropic", str(e), e)
    
    async def _call_gemini(
        self,
        messages: list,
        model: str = "gemini-1.5-pro",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """Call Google Gemini API"""
        
        if not self.gemini_configured:
            raise ProviderError("gemini", "Gemini API key not configured or google-generativeai not installed")
        
        try:
            import google.generativeai as genai
            
            # Convert messages to Gemini format
            gemini_model = genai.GenerativeModel(model)
            
            # Extract system instruction and chat history
            system_instruction = None
            chat_history = []
            
            for msg in messages:
                if msg["role"] == "system":
                    system_instruction = msg["content"]
                elif msg["role"] == "user":
                    chat_history.append({"role": "user", "parts": [msg["content"]]})
                elif msg["role"] == "assistant":
                    chat_history.append({"role": "model", "parts": [msg["content"]]})
            
            # If system instruction, prepend to first user message
            if system_instruction and chat_history:
                first_msg = chat_history[0]
                if first_msg["role"] == "user":
                    first_msg["parts"][0] = f"{system_instruction}\n\n{first_msg['parts'][0]}"
            
            # Generate response
            generation_config = genai.GenerationConfig(
                temperature=temperature or settings.TEMPERATURE,
                max_output_tokens=max_tokens or settings.MAX_TOKENS
            )
            
            # For single turn
            if len(chat_history) == 1:
                response = gemini_model.generate_content(
                    chat_history[0]["parts"][0],
                    generation_config=generation_config
                )
            else:
                # Multi-turn chat
                chat = gemini_model.start_chat(history=chat_history[:-1])
                response = chat.send_message(
                    chat_history[-1]["parts"][0],
                    generation_config=generation_config
                )
            
            return response.text
            
        except Exception as e:
            raise ProviderError("gemini", str(e), e)
    
    async def _call_ollama(
        self,
        messages: list,
        model: Optional[str] = None,
        temperature: Optional[float] = None
    ) -> str:
        """Call Ollama LLM — supports local, self-hosted remote, and API-key-secured instances.

        Settings keys read from effective_settings:
          - ollama_base_url / llm_base_url : URL of the Ollama server
            (defaults to http://localhost:11434)
          - ollama_api_key                 : optional Bearer token for authenticated
            self-hosted instances (e.g. exposed via nginx with auth)
        """
        # Resolve the Ollama base URL: prefer dedicated key, fall back to legacy llm_base_url
        ollama_url = (
            self.effective_settings.get("ollama_base_url")
            or self.effective_settings.get("llm_base_url")
            or "http://localhost:11434"
        ).rstrip("/")

        # Optional API key for secured remote Ollama instances
        ollama_api_key = (
            self.effective_settings.get("ollama_api_key")
            or self.effective_settings.get("llm_ollama_api_key")  # admin settings screen
            or self.effective_settings.get("llm_api_key")  # fallback if user stored it there
            or ""
        ).strip()

        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if ollama_api_key:
            headers["Authorization"] = f"Bearer {ollama_api_key}"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{ollama_url}/api/chat",
                    headers=headers,
                    json={
                        "model": model or self.effective_settings.get("llm_model") or settings.OLLAMA_MODEL,
                        "messages": messages,
                        "stream": False,
                        "options": {
                            "temperature": temperature or settings.TEMPERATURE
                        }
                    },
                    timeout=120.0
                )
                response.raise_for_status()
                data = response.json()
                return data["message"]["content"]

        except Exception as e:
            raise ProviderError("ollama", str(e), e)
    
    async def _call_inbuilt(
        self,
        messages: list,
        model: Optional[str] = None,
        temperature: Optional[float] = None
    ) -> str:
        """Call inbuilt LLM service (uses utils.py)"""
        
        try:
            from agent.utils import call_chat_api
            
            # Convert messages to prompt format
            prompt_parts = []
            for msg in messages:
                role = msg["role"]
                content = msg["content"]
                if role == "system":
                    prompt_parts.append(f"System: {content}")
                elif role == "user":
                    prompt_parts.append(f"User: {content}")
                elif role == "assistant":
                    prompt_parts.append(f"Assistant: {content}")
            
            prompt = "\n\n".join(prompt_parts)
            
            # Call inbuilt API (synchronous, wrap in async context)
            import asyncio
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, call_chat_api, prompt)
            
            if isinstance(result, dict) and "error" in result:
                raise ProviderError("inbuilt", result["error"])
            
            return result
            
        except ImportError:
            raise ProviderError("inbuilt", "agent.utils not found or call_chat_api not available")
        except Exception as e:
            if isinstance(e, ProviderError):
                raise
            raise ProviderError("inbuilt", str(e), e)
    
    async def generate(
        self,
        messages: list,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """Generate response using specified or default LLM"""
        
        provider = provider or self.default_provider
        model = model or self.default_model
        
        # All OpenAI models — including gpt-5-* — use Chat Completions (/v1/chat/completions).
        # The Responses API (/v1/responses) has a completely different request format and
        # must not be auto-routed based on model name prefix.
        if provider == "openai":
            return await self._call_openai(messages, model, temperature, max_tokens)
        elif provider == "anthropic":
            return await self._call_anthropic(messages, model or "claude-sonnet-4-6", temperature, max_tokens)
        elif (provider_catalog.llm_provider(provider) or {}).get("kind") == "openai_compatible":
            # Gemini, OpenRouter, Groq, Mistral, DeepSeek, xAI, Together, Fireworks,
            # Cerebras and custom OpenAI-compatible servers.
            return await self._call_openai_compatible(messages, provider, model, temperature, max_tokens)
        elif provider == "ollama":
            return await self._call_ollama(messages, model, temperature)
        elif provider in ("inbuilt", "manotr"):
            return await self._call_inbuilt(messages, model, temperature)
        else:
            raise ProviderError(provider, f"Unsupported LLM provider: {provider}")
    
    async def summarize(
        self,
        content: str,
        user_id: str,
        tenant_id: str,
        provider: Optional[str] = None
    ) -> str:
        """Summarize email thread"""
        
        messages = [
            {
                "role": "system",
                "content": "You are an AI email assistant. Summarize the following email thread concisely, highlighting key points, decisions, and action items."
            },
            {
                "role": "user",
                "content": f"Please summarize this email thread:\n\n{content}"
            }
        ]
        
        return await self.generate(messages, provider=provider)
    
    async def generate_reply(
        self,
        email_content: str,
        from_address: str,
        thread_context: str,
        tone: str,
        additional_context: Optional[str],
        user_id: str,
        tenant_id: str,
        provider: Optional[str] = None
    ) -> str:
        """Generate context-aware email reply"""
        
        tone_instructions = {
            "professional": "Write a formal, professional reply.",
            "semi-professional": "Write a friendly but professional reply.",
            "casual": "Write a casual, conversational reply.",
            "personal": "Write a warm, personal reply."
        }
        
        tone_instruction = tone_instructions.get(tone, tone_instructions["professional"])
        
        system_message = f"""You are an AI email assistant. {tone_instruction}
Consider the email thread context and maintain consistency with the conversation tone.
Be concise and actionable. Do not include greetings like "Dear" or signatures - just the body of the reply."""
        
        user_message = f"""Generate a reply to this email:

From: {from_address}

Email content:
{email_content}

Thread context:
{thread_context}
"""
        
        if additional_context:
            user_message += f"\n\nAdditional context:\n{additional_context}"
        
        messages = [
            {"role": "system", "content": system_message},
            {"role": "user", "content": user_message}
        ]
        
        return await self.generate(messages, provider=provider)
    
    async def analyze_sentiment(
        self,
        text: str,
        provider: Optional[str] = None
    ) -> str:
        """Analyze sentiment of text"""
        
        messages = [
            {
                "role": "system",
                "content": "You are a sentiment analysis AI. Analyze the sentiment of the text and respond with one word: positive, negative, or neutral."
            },
            {
                "role": "user",
                "content": f"Analyze the sentiment of this text:\n\n{text}"
            }
        ]
        
        sentiment = await self.generate(messages, provider=provider, max_tokens=10)
        return sentiment.strip().lower()
