from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


DEFAULT_MODEL = "Qwen/Qwen3-Embedding-0.6B"
DOCUMENT_TEMPLATE_VERSION = "movie-narrative-v1"
QUERY_INSTRUCTION_VERSION = "movie-retrieval-query-v1"
QUERY_INSTRUCTION = "Find movies matching the user's narrative, relationship, theme, plot, activity, and psychological description."


@dataclass(frozen=True)
class EmbeddingSettings:
    provider: str = "transformers"
    model_id: str = DEFAULT_MODEL
    revision: str = "main"
    device: str = "auto"
    precision: str = "auto"
    batch_size: int = 16
    max_length: int = 8192
    normalize: bool = True
    cache_dir: str = "./.cache/huggingface"
    dimensions: int = 1024
    similarity_metric: str = "COSINE"
    template_version: str = DOCUMENT_TEMPLATE_VERSION
    query_instruction_version: str = QUERY_INSTRUCTION_VERSION
    query_instruction: str = QUERY_INSTRUCTION
    pooling: str = "auto"
    document_locale: str = "*"

    @classmethod
    def from_environment(cls) -> "EmbeddingSettings":
        return cls(
            provider=os.getenv("EMBEDDING_PROVIDER", "transformers").strip().lower(),
            model_id=os.getenv("EMBEDDING_MODEL_ID", DEFAULT_MODEL).strip(),
            revision=os.getenv("EMBEDDING_MODEL_REVISION", "main").strip(),
            device=os.getenv("EMBEDDING_DEVICE", "auto").strip().lower(),
            precision=os.getenv("EMBEDDING_PRECISION", "auto").strip().lower(),
            batch_size=int(os.getenv("EMBEDDING_BATCH_SIZE", "16")),
            max_length=int(os.getenv("EMBEDDING_MAX_LENGTH", "8192")),
            normalize=os.getenv("EMBEDDING_NORMALIZE", "true").strip().lower() == "true",
            cache_dir=os.getenv("EMBEDDING_CACHE_DIR", os.getenv("HF_CACHE_DIR", "./.cache/huggingface")),
            dimensions=int(os.getenv("EMBEDDING_DIMENSIONS", "1024")),
            similarity_metric=os.getenv("EMBEDDING_SIMILARITY_METRIC", "COSINE").strip().upper(),
            template_version=os.getenv("EMBEDDING_TEMPLATE_VERSION", DOCUMENT_TEMPLATE_VERSION).strip(),
            query_instruction_version=os.getenv("EMBEDDING_QUERY_INSTRUCTION_VERSION", QUERY_INSTRUCTION_VERSION).strip(),
            query_instruction=os.getenv("EMBEDDING_QUERY_INSTRUCTION", QUERY_INSTRUCTION).strip(),
            pooling=os.getenv("EMBEDDING_POOLING", "auto").strip().lower(),
            document_locale=os.getenv("EMBEDDING_DOCUMENT_LOCALE", "*").strip(),
        ).validated()

    @classmethod
    def from_space(cls, space: dict[str, Any], *, cache_dir: str | None = None) -> "EmbeddingSettings":
        config = space["configuration"]
        return cls(
            provider=str(space["provider"]).lower(),
            model_id=str(space["model_name"]),
            revision=str(space["immutable_revision"]),
            device=str(config.get("device", "auto")),
            precision=str(config.get("precision", "auto")),
            batch_size=int(config.get("batch_size", 16)),
            max_length=int(config.get("max_length", 8192)),
            normalize=bool(config.get("normalize", True)),
            cache_dir=cache_dir or str(config.get("cache_dir", "./.cache/huggingface")),
            dimensions=int(space["dimensions"]),
            similarity_metric=str(space["similarity_metric"]),
            template_version=str(space["template_version"]),
            query_instruction_version=str(space["instruction_version"]),
            query_instruction=str(config.get("query_instruction", QUERY_INSTRUCTION)),
            pooling=str(config.get("pooling", "auto")),
            document_locale=str(config.get("document_locale", "*")),
        ).validated()

    def validated(self) -> "EmbeddingSettings":
        if self.provider not in {"transformers", "mock"}:
            raise ValueError("EMBEDDING_PROVIDER must be transformers or mock.")
        if not self.model_id or not self.revision or not self.template_version:
            raise ValueError("Embedding model ID, revision and document template version are required.")
        if self.device not in {"auto", "cpu", "cuda"}:
            raise ValueError("EMBEDDING_DEVICE must be auto, cpu or cuda.")
        if self.precision not in {"auto", "float32", "float16", "bfloat16"}:
            raise ValueError("EMBEDDING_PRECISION must be auto, float32, float16 or bfloat16.")
        if not 1 <= self.batch_size <= 256:
            raise ValueError("EMBEDDING_BATCH_SIZE must be between 1 and 256.")
        if not 8 <= self.max_length <= 32768:
            raise ValueError("EMBEDDING_MAX_LENGTH must be between 8 and 32768.")
        if not 1 <= self.dimensions <= 16000:
            raise ValueError("EMBEDDING_DIMENSIONS must be between 1 and 16000.")
        if self.similarity_metric not in {"COSINE", "INNER_PRODUCT", "L2"}:
            raise ValueError("EMBEDDING_SIMILARITY_METRIC must be COSINE, INNER_PRODUCT or L2.")
        if self.pooling not in {"auto", "last_token", "mean"}:
            raise ValueError("EMBEDDING_POOLING must be auto, last_token or mean.")
        return self

    def pooling_strategy(self) -> str:
        if self.pooling != "auto":
            return self.pooling
        model = self.model_id.casefold()
        if "qwen3-embedding" in model:
            return "last_token"
        if model.startswith("baai/bge-m3"):
            return "mean"
        raise ValueError("Set EMBEDDING_POOLING explicitly for this encoder model family.")

    def validate_dimensions_for_model(self, native_dimensions: int) -> None:
        model = self.model_id.casefold()
        if "qwen3-embedding" in model:
            if not 32 <= self.dimensions <= native_dimensions:
                raise ValueError("Qwen3 Embedding dimensions must be between 32 and its native output width.")
        elif self.dimensions != native_dimensions:
            raise ValueError("This model family does not support configurable output dimensions.")

    def model_token(self) -> str | None:
        return os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_HUB_TOKEN") or None

    def persistent_configuration(self) -> dict[str, Any]:
        config = asdict(self)
        config.pop("provider")
        config.pop("model_id")
        config.pop("revision")
        config.pop("dimensions")
        config.pop("similarity_metric")
        config.pop("template_version")
        config.pop("query_instruction_version")
        # The cache directory is operational; it is stored without expanding a user directory.
        config["cache_dir"] = str(config["cache_dir"])
        return config


def configuration_hash(value: dict[str, Any]) -> str:
    stable = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def local_cache_path(settings: EmbeddingSettings) -> Path:
    return Path(settings.cache_dir).expanduser()
