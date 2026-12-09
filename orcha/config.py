import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class ModelConfig:
    provider: str = "ollama"
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: str = ""
    model: str = "qwen3:4b"
    stall_seconds: float = 45
    total_seconds: float = 600
    retries: int = 2
    context_tokens: int = 32768
    max_tokens: int = 2048

    def __post_init__(self):
        if self.stall_seconds <= 0 or self.total_seconds <= 0 or self.retries < 0:
            raise ValueError("Timeouts must be positive; retries must be nonnegative")
        if self.max_tokens < 1 or self.context_tokens < self.max_tokens + 512:
            raise ValueError("Context must leave at least 512 tokens beyond max_tokens")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an HTTP(S) URL ending in /v1")

    def override(self, values=None):
        values = values or {}
        merged = {**asdict(self), **values}
        if values.get("base_url", self.base_url) != self.base_url and "api_key" not in values:
            merged["api_key"] = ""
        return ModelConfig(**merged)

    def key(self):
        # Persist references rather than secrets when possible: env:OPENROUTER_API_KEY.
        if self.api_key.startswith("env:"):
            name = self.api_key[4:]
            if not os.environ.get(name):
                raise ValueError("Missing API key environment variable: " + name)
            return os.environ[name]
        return self.api_key


@dataclass
class Config:
    data_dir: str = ".orcha"
    host: str = "127.0.0.1"
    port: int = 7331
    token: str = ""
    model: ModelConfig = field(default_factory=ModelConfig)
    skills: dict = field(default_factory=dict)
    mcp_servers: dict = field(default_factory=dict)
    permissions: dict = field(default_factory=dict)
    sandbox: dict = field(default_factory=dict)
    max_agents: int = 32
    engines: dict = field(default_factory=dict)

    def __post_init__(self):
        from .permissions import policy
        from .sandbox import sandbox_config
        self.permissions = policy(self.permissions)
        self.sandbox = sandbox_config(self.sandbox)
        if not isinstance(self.max_agents, int) or isinstance(self.max_agents, bool) or not 1 <= self.max_agents <= 256:
            raise ValueError("max_agents must be between 1 and 256")

    @classmethod
    def load(cls, path: Optional[str] = None):
        value = json.loads(Path(path).read_text()) if path else {}
        value["model"] = ModelConfig(**value.get("model", {}))
        value["token"] = os.environ.get("ORCHA_TOKEN", value.get("token", ""))
        return cls(**value)
