from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://vidassist:vidassist@localhost:5433/vidassist"
    work_dir: Path = Path("./.work")
    upload_dir: Path = Path("./.uploads")
    max_upload_mb: int = 500
    max_duration_minutes: int = 120
    chunk_seconds: int = 600  # 10 min of 16 kHz mono 16-bit = 19.2 MB, under Groq's 25 MB limit
    chunk_overlap_seconds: int = 3
    groq_api_key: str = ""  # empty => the Groq providers are skipped
    groq_stt_models: list[str] = ["whisper-large-v3-turbo", "whisper-large-v3"]
    whisper_local_model: str = "base"  # multilingual, so the language can be checked before trusting it
    stt_parallel: int = 3
    gemini_api_key: str = ""
    openrouter_api_key: str = ""
    # Model names and limits live here, not in code: free tiers change and sources disagree.
    groq_llm_model: str = "openai/gpt-oss-120b"  # writes the brief: short input, the text the user reads
    # Bulk extraction, verification and chat. Groq meters every model separately, so each is its own token bucket.
    groq_fast_models: list[str] = ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    groq_reasoning_effort: str = "low"  # for gpt-oss models on the fast tasks; "" = provider default
    gemini_model: str = "gemini-2.5-flash"
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    llm_parallel: int = 2
    # provider -> (requests per minute, requests per day[, tokens per minute]); 0 = unlimited.
    # Groq's limits apply per model. 8,000 tokens/min was read from its response headers on 2026-11-11.
    llm_limits: dict[str, tuple[int, ...]] = {
        "groq": (30, 1000, 8000), "gemini": (10, 250), "openrouter": (15, 50), "ollama": (0, 0)}
    breaker_failures: int = 3  # consecutive failures that open a provider's circuit
    breaker_seconds: int = 60
    embed_model: str = "BAAI/bge-small-en-v1.5"  # 384 dims; the passages table is fixed to that size
    max_active_per_client: int = 2
    max_queue: int = Field(default=50, ge=1)
    cors_origins: list[str] = ["http://localhost:5173"]
    clerk_issuer: str = ""
    clerk_authorized_parties: list[str] = []
    clerk_audience: str = ""
    workspace_operator_subjects: list[str] = []
    workspace_local_uploads: bool = False  # enable only with an API/worker sharing a local volume
    workspace_s3_bucket: str = ""
    workspace_s3_endpoint: str = ""
    workspace_s3_region: str = "us-east-1"
    workspace_s3_path_style: bool = False
    workspace_direct_origins: list[str] = []
    workspace_twitch_download_origins: list[str] = ["https://production.assets.clips.twitchcdn.net"]
    workspace_import_redirect: str = ""
    workspace_google_client_id: str = ""
    workspace_google_client_secret: str = ""
    workspace_twitch_client_id: str = ""
    workspace_twitch_client_secret: str = ""
    workspace_chat_model: bool = False
    workspace_learning_model: bool = False
    workspace_monthly_media_seconds: int = Field(default=0, ge=0)
    run_worker: bool = False  # true: the API process also runs the job worker (the one-service setup)
    janitor_minutes: int = 10
    model_dir: Path = Path("./.models")  # downloaded Whisper / embedding models; baked into the Docker image
    lease_seconds: int = 120
    max_attempts: int = 3
    job_retention_hours: int = 24
    poll_seconds: float = 1.0


settings = Settings()
