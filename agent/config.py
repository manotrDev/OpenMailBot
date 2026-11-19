"""
Configuration management using Pydantic Settings

This file defines default/fallback configuration from environment variables.
In production, user-specific settings are fetched from the backend and passed
as 'effective_settings' to service methods.

Provider priorities:
1. effective_settings (per-request user config from backend)
2. Environment variables (tenant-level defaults from .env file)
3. Hardcoded defaults below (inbuilt mode - for localhost URLs only)

⚠️  IMPORTANT: Secret URLs (like INBUILT_FLASK_URL, INBUILT_OLLAMA_URL) MUST be
configured via .env file. No hardcoded defaults for security.
"""
from pydantic_settings import BaseSettings
from typing import Optional, Dict, Any
import os
from pydantic import field_validator
from dotenv import load_dotenv
import re 
import json

# Load environment variables from .env file
load_dotenv()

def _load_required_env(key: str, description: str) -> str:
    """
    Load a required environment variable or raise an error.
    
    Args:
        key: Environment variable name
        description: Human-readable description for error message
        
    Raises:
        ValueError: If environment variable is not set
    """
    value = os.environ.get(key)
    if not value:
        raise ValueError(
            f"\n❌ ERROR: Required environment variable '{key}' not found in .env file.\n"
            f"   This is needed for: {description}\n"
            f"   Please add to .env file:\n"
            f"   {key}=<your-{description.lower()}>\n"
        )
    return value.strip()  # Remove whitespace
class Settings(BaseSettings):
    # Server
    HOST: str = "0.0.0.0"
    @field_validator("HOST")
    @classmethod
    def sanitize_host(cls, v: str) -> str:
        valid = re.match(r'^(\d{1,3}\.){3}\d{1,3}$', v) or v in ('localhost', '0.0.0.0', '127.0.0.1')
        if not valid:
            print(f"⚠️  HOST='{v}' is invalid (conda env var?), using 0.0.0.0")
            return "0.0.0.0"
        return v
    PORT: int = 5051

    # Chat prompts (which contain email text) are written to the log in full
    # while the pipelines are being tested. Set LOG_FULL_PROMPTS=false to log
    # only their sizes.
    LOG_FULL_PROMPTS: bool = True

    # Add-on pairing (backend/pairing.py)
    # True: every API call must come from a paired device. Leave False while
    # any client that cannot pair yet (the Gmail add-on) still uses this server.
    REQUIRE_DEVICE_KEY: bool = False
    # Approving a pairing from another machine needs the server's pairing key,
    # which is generated on first start (printed at startup, shown in /admin).
    # Set this only to replace that generated key with one of your own.
    PAIRING_PASSWORD: Optional[str] = None
    # Gmail add-on sign-in (backend/google_identity.py): comma-separated OAuth
    # client ids of the add-on's Google Cloud project(s). A Google identity token
    # whose `aud` is listed authenticates the request for the token's email only.
    # Empty (the default): identity tokens are not accepted at all.
    GOOGLE_ADDON_CLIENT_IDS: str = ""
    ENVIRONMENT: str = "development"
    
    # Backend API
    BACKEND_API_URL: str = "http://localhost:3000"
    
    # MongoDB
    MONGODB_URI: str = ""
    
    # ==========================================================================
    # Provider Defaults (can be overridden per-user via effective_settings)
    # ==========================================================================
    
    # Default providers - "inbuilt" uses central servers defined in utils.py
    LLM_PROVIDER: str = "inbuilt"  # openai, anthropic, gemini, ollama, inbuilt
    EMBEDDING_PROVIDER: str = "inbuilt"  # openai, nomic, gemini, sentence-transformers, inbuilt
    VECTOR_PROVIDER: str = "inbuilt"  # pinecone, chroma, local, weaviate, inbuilt
    
    # OpenAI
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_MODEL: str = "gpt-5-nano"
    
    # Anthropic
    ANTHROPIC_API_KEY: Optional[str] = None
    ANTHROPIC_MODEL: str = "claude-3-sonnet-20240229"
    
    # Google Gemini
    GOOGLE_API_KEY: Optional[str] = None
    GEMINI_MODEL: str = "gemini-pro"
    
    # Ollama (self-hosted)
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "gemma4"
    
    # ==========================================================================
    # Inbuilt Mode - Central Servers (MUST be configured via .env for security)
    # ==========================================================================
    # These URLs are loaded from .env file - no hardcoded defaults for production
    
    @classmethod
    def _setup_inbuilt_urls(cls):
        """Setup inbuilt mode URLs from .env file"""
        try:
            flask_url = _load_required_env(
                "INBUILT_FLASK_URL",
                "Central Flask server for LLM and embedding services"
            )
            ollama_url = _load_required_env(
                "INBUILT_OLLAMA_URL", 
                "Central Ollama server for LLM access"
            )
            return flask_url, ollama_url
        except ValueError as e:
            print(str(e))
            raise
    
    # Initialize these after class is fully loaded
    INBUILT_FLASK_URL: str = ""
    INBUILT_OLLAMA_URL: str = ""
    INBUILT_CHROMA_URL: str = "http://localhost:8500"  # Local ChromaDB default
    
    # ==========================================================================
    # Vector Database Settings
    # ==========================================================================
    
    # Pinecone
    PINECONE_API_KEY: Optional[str] = ""
    PINECONE_ENVIRONMENT: str = "us-east-1-aws"
    PINECONE_INDEX_NAME: str = "openmailbot-emails"
    
    # ChromaDB (HTTP-only, remote)
    CHROMA_HOST: str = "localhost"
    CHROMA_PORT: int = 8500
    
    # Weaviate (HTTP-only, remote)
    WEAVIATE_URL: str = "http://localhost:8080"
    WEAVIATE_API_KEY: Optional[str] = None
    
    # Neo4j (graph relationships)
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: Optional[str] = None
    
    # ==========================================================================
    # Embedding Settings
    # ==========================================================================
    EMBEDDING_MODEL: str = "text-embedding-3-small"
    EMBEDDING_DIMENSION: int = 1536
    
    # Nomic
    NOMIC_API_KEY: Optional[str] = None
    NOMIC_MODEL: str = "nomic-embed-text-v1.5"
    
    # Sentence Transformers (local)
    SENTENCE_TRANSFORMER_MODEL: str = "all-MiniLM-L6-v2"
    
    # ==========================================================================
    # LLM Generation Settings
    # ==========================================================================
    MAX_TOKENS: int = 2048
    TEMPERATURE: float = 0.7
    
    # Legacy compatibility
    DEFAULT_LLM_PROVIDER: str = "inbuilt"
    DEFAULT_MODEL: str = "gpt-5-nano"
    VECTOR_DB_TYPE: str = "inbuilt"  # Deprecated: use VECTOR_PROVIDER
    
    def update_settings(self, new_settings: Dict[str, Any], persist: bool = True) -> None:
        """
        Dynamically update settings attributes.
        This allows settings to be changed at runtime without restarting the app.
        
        Args:
            new_settings: Dictionary of settings to update
            persist: If True, saves settings to disk (default: True)
            
        Example:
            settings.update_settings({
                'LLM_PROVIDER': 'openai',
                'OPENAI_API_KEY': 'sk-...',
                'TEMPERATURE': 0.5
            })
        """
        for key, value in new_settings.items():
            if hasattr(self, key):
                setattr(self, key, value)
            else:
                # Warn about unknown settings but still set them
                print(f"⚠️  Warning: Unknown setting '{key}' will be added to Settings")
                setattr(self, key, value)
        
        # Persist to disk if requested
        if persist:
            self.save_to_file()
    
    def get_settings_dict(self) -> Dict[str, Any]:
        """
        Get all current settings as a dictionary.
        
        Returns:
            Dictionary containing all current settings
        """
        return self.model_dump()
    
    def reload_from_dict(self, settings_dict: Dict[str, Any]) -> None:
        """
        Reload all settings from a dictionary.
        Replaces current settings entirely.
        
        Args:
            settings_dict: Dictionary of all settings to load
        """
        self.update_settings(settings_dict, persist=True)
    
    def save_to_file(self, filepath: Optional[str] = None) -> str:
        """
        Save current settings to a JSON file for persistence.
        
        Args:
            filepath: Path to save settings file. If None, uses default location.
            
        Returns:
            Path to the saved file
        """
        if filepath is None:
            # Default location: agent/config_settings.json
            filepath = os.path.join(os.path.dirname(__file__), "config_settings.json")
        
        # Create directory if it doesn't exist
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        
        # Save settings to file
        settings_dict = self.model_dump()
        with open(filepath, 'w') as f:
            json.dump(settings_dict, f, indent=2, default=str)
        
        print(f"✅ Settings saved to {filepath}")
        return filepath
    
    def load_from_file(self, filepath: Optional[str] = None) -> None:
        """
        Load settings from a JSON file.
        
        Args:
            filepath: Path to load settings file. If None, uses default location.
        """
        if filepath is None:
            # Default location: agent/config_settings.json
            filepath = os.path.join(os.path.dirname(__file__), "config_settings.json")
        
        # Load settings from file if it exists
        if os.path.exists(filepath):
            try:
                with open(filepath, 'r') as f:
                    settings_dict = json.load(f)
                self.update_settings(settings_dict, persist=False)
                print(f"✅ Settings loaded from {filepath}")
            except Exception as e:
                print(f"⚠️  Failed to load settings from {filepath}: {e}")
        else:
            print(f"ℹ️  No saved settings file found at {filepath}")


# Create global settings instance
settings = Settings()

# Load inbuilt mode URLs from .env file (required for production)
try:
    settings.INBUILT_FLASK_URL, settings.INBUILT_OLLAMA_URL = Settings._setup_inbuilt_urls()
except ValueError as e:
    # Re-raise with clear error message
    raise ValueError(
        "❌ Failed to initialize settings. Required environment variables missing.\n"
        "Please configure .env file with required URLs."
    ) from e

# Load persisted settings on startup if available
settings.load_from_file()

# ==========================================================================
# USER SETTINGS - Synced f
