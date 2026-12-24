from __future__ import annotations

import json
import os
import struct
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Optional

from membridge.config import EmbeddingConfig


def pack_float32_vector(values: list[float]) -> bytes:
    """sqlite-vec vec0 입력용 little-endian float32 바이트로 직렬화."""
    return struct.pack(f"<{len(values)}f", *values)


class EmbeddingProvider(ABC):
    """선택형 임베딩 제공자 인터페이스 (none | ollama | openai | gemini)."""

    provider_name: str = "none"
    model_id: str = "default"
    dim: int = 1024

    @abstractmethod
    def embed(self, text: str) -> Optional[bytes]:
        """텍스트를 float32 벡터 바이트로 변환한다. 비활성/장애 시 None 반환 (커밋 비차단)."""


class NoOpEmbeddingProvider(EmbeddingProvider):
    provider_name = "none"

    def __init__(self, model_id: str = "default", dim: int = 1024) -> None:
        self.model_id = model_id
        self.dim = dim

    def embed(self, text: str) -> Optional[bytes]:
        return None


class OllamaEmbeddingProvider(EmbeddingProvider):
    """로컬 Ollama HTTP API (/api/embed) 기반 임베딩 (표준 라이브러리만 사용)."""

    provider_name = "ollama"

    def __init__(
        self,
        *,
        model_id: str = "bge-m3",
        dim: int = 1024,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: int = 15,
    ) -> None:
        self.model_id = model_id
        self.dim = dim
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def embed(self, text: str) -> Optional[bytes]:
        url = f"{self.base_url}/api/embed"
        payload = json.dumps({"model": self.model_id, "input": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            embs = data.get("embeddings")
            if isinstance(embs, list) and embs and isinstance(embs[0], list):
                vec = [float(x) for x in embs[0]]
                if len(vec) != self.dim:
                    return None
                return pack_float32_vector(vec)
            emb = data.get("embedding")
            if isinstance(emb, list) and emb:
                vec = [float(x) for x in emb]
                if len(vec) != self.dim:
                    return None
                return pack_float32_vector(vec)
        except Exception:
            return None
        return None


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """OpenAI Embeddings API (/v1/embeddings) 기반 임베딩."""

    provider_name = "openai"

    def __init__(
        self,
        *,
        model_id: str = "text-embedding-3-small",
        dim: int = 1536,
        base_url: str = "https://api.openai.com/v1",
        api_key: Optional[str] = None,
        api_key_env: str = "OPENAI_API_KEY",
        timeout_seconds: int = 15,
    ) -> None:
        self.model_id = model_id
        self.dim = dim
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get(api_key_env or "OPENAI_API_KEY", "")
        self.timeout_seconds = timeout_seconds

    def embed(self, text: str) -> Optional[bytes]:
        if not self.api_key:
            return None
        url = f"{self.base_url}/embeddings"
        body: dict[str, object] = {"model": self.model_id, "input": text}
        if self.dim > 0:
            body["dimensions"] = self.dim
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = data.get("data")
            if isinstance(items, list) and items:
                vec = [float(x) for x in items[0]["embedding"]]
                return pack_float32_vector(vec)
        except Exception:
            return None
        return None


class GeminiEmbeddingProvider(EmbeddingProvider):
    """Google Gemini Embeddings API (embedContent) 기반 임베딩."""

    provider_name = "gemini"

    def __init__(
        self,
        *,
        model_id: str = "gemini-embedding-001",
        dim: int = 768,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        api_key: Optional[str] = None,
        api_key_env: str = "GEMINI_API_KEY",
        timeout_seconds: int = 15,
    ) -> None:
        self.model_id = model_id
        self.dim = dim
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get(api_key_env or "GEMINI_API_KEY", "")
        self.timeout_seconds = timeout_seconds

    def embed(self, text: str) -> Optional[bytes]:
        if not self.api_key:
            return None
        model_path = self.model_id if self.model_id.startswith("models/") else f"models/{self.model_id}"
        url = f"{self.base_url}/{model_path}:embedContent"
        body: dict[str, object] = {
            "content": {"parts": [{"text": text}]},
        }
        if self.dim > 0:
            body["outputDimensionality"] = self.dim
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            emb = data.get("embedding", {}).get("values")
            if isinstance(emb, list) and emb:
                return pack_float32_vector([float(x) for x in emb])
        except Exception:
            return None
        return None


def create_embedding_provider(cfg: EmbeddingConfig) -> EmbeddingProvider:
    prov = cfg.provider.strip().lower()
    if prov == "ollama":
        return OllamaEmbeddingProvider(
            model_id=cfg.model_id,
            dim=cfg.dim,
            base_url=cfg.base_url or "http://127.0.0.1:11434",
            timeout_seconds=cfg.timeout_seconds,
        )
    if prov == "openai":
        return OpenAIEmbeddingProvider(
            model_id=cfg.model_id,
            dim=cfg.dim,
            base_url=cfg.base_url if cfg.base_url.startswith("http") and "11434" not in cfg.base_url else "https://api.openai.com/v1",
            api_key_env=cfg.api_key_env or "OPENAI_API_KEY",
            timeout_seconds=cfg.timeout_seconds,
        )
    if prov == "gemini":
        return GeminiEmbeddingProvider(
            model_id=cfg.model_id,
            dim=cfg.dim,
            base_url=cfg.base_url if cfg.base_url.startswith("http") and "11434" not in cfg.base_url else "https://generativelanguage.googleapis.com/v1beta",
            api_key_env=cfg.api_key_env or "GEMINI_API_KEY",
            timeout_seconds=cfg.timeout_seconds,
        )
    return NoOpEmbeddingProvider(model_id=cfg.model_id, dim=cfg.dim)
