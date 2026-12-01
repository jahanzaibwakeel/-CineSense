from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence

from data_platform.embeddings.config import EmbeddingSettings, local_cache_path


class EmbeddingProvider(Protocol):
    dimensions: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...


@dataclass
class TransformersEmbeddingProvider:
    settings: EmbeddingSettings

    def __post_init__(self) -> None:
        self.settings.validated()
        self.model_name = self.settings.model_id
        self.revision = self.settings.revision
        self.dimensions = self.settings.dimensions
        self._tokenizer = None
        self._model = None
        self._torch = None
        self.last_load_latency_ms: float | None = None
        self.last_inference_latency_ms: float | None = None

    def resolve_revision(self) -> str:
        if re.fullmatch(r"[0-9a-f]{40}", self.revision):
            return self.revision
        try:
            from huggingface_hub import HfApi
            sha = HfApi(token=self.settings.model_token()).model_info(
                self.settings.model_id, revision=self.revision
            ).sha
        except Exception as exc:
            raise RuntimeError("Could not resolve embedding revision to an immutable commit; check network access or configure a commit SHA.") from exc
        if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RuntimeError("Hugging Face did not return an immutable 40-character commit SHA.")
        self.revision = sha
        return sha

    def _load(self) -> None:
        self.last_load_latency_ms = None
        if self._model is not None:
            return
        load_started = time.perf_counter()
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer
        except ImportError as exc:
            raise RuntimeError("Install the optional data-platform[hf] dependencies for local embeddings.") from exc

        device = self.settings.device
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA was requested but is unavailable. Set EMBEDDING_DEVICE=auto for CPU fallback.")
        if device not in {"cpu", "cuda"}:
            raise RuntimeError("EMBEDDING_DEVICE must be auto, cpu or cuda.")
        precision = {"auto": None, "float32": torch.float32, "float16": torch.float16, "bfloat16": torch.bfloat16}
        if self.settings.precision not in precision:
            raise RuntimeError("Unsupported embedding precision.")
        model_kwargs = {
            "revision": self.revision,
            "cache_dir": str(local_cache_path(self.settings)),
            "token": self.settings.model_token(),
            "trust_remote_code": False,
        }
        if precision[self.settings.precision] is not None:
            model_kwargs["dtype"] = precision[self.settings.precision]
        padding_side = "left" if self.settings.pooling_strategy() == "last_token" else "right"
        tokenizer = AutoTokenizer.from_pretrained(self.settings.model_id, padding_side=padding_side, **model_kwargs)
        model = AutoModel.from_pretrained(self.settings.model_id, **model_kwargs)
        model.to(device)
        model.eval()
        native_dimensions = int(model.config.hidden_size)
        self.settings.validate_dimensions_for_model(native_dimensions)
        self._torch, self._tokenizer, self._model = torch, tokenizer, model
        self.last_load_latency_ms = round((time.perf_counter() - load_started) * 1000, 3)

    def _pool(self, hidden, attention_mask):
        torch = self._torch
        if self.settings.pooling_strategy() == "last_token":
            if bool(torch.all(attention_mask[:, -1] == 1)):
                return hidden[:, -1, :]
            positions = attention_mask.sum(dim=1) - 1
            return hidden[torch.arange(hidden.shape[0], device=hidden.device), positions]
        mask = attention_mask.unsqueeze(-1).to(dtype=hidden.dtype)
        return (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1)

    def _embed(self, texts: Sequence[str], *, queries: bool) -> list[list[float]]:
        if not texts:
            return []
        self.last_inference_latency_ms = None
        self._load()
        inference_started = time.perf_counter()
        results: list[list[float]] = []
        instruction = f"Instruct: {self.settings.query_instruction}\nQuery: "
        for offset in range(0, len(texts), self.settings.batch_size):
            group = [str(text).strip() for text in texts[offset:offset + self.settings.batch_size]]
            if any(not item for item in group):
                raise ValueError("Embedding inputs must not be blank.")
            prepared = [instruction + item for item in group] if queries and self.settings.query_instruction else group
            tokens = self._tokenizer(
                prepared, padding=True, truncation=True, max_length=self.settings.max_length,
                return_tensors="pt",
            )
            tokens = tokens.to(next(self._model.parameters()).device)
            with self._torch.inference_mode():
                output = self._model(**tokens)
                pooled = self._pool(output.last_hidden_state, tokens["attention_mask"])
                # Convert reduced-precision model outputs to float32 before the
                # final Python-float normalization and persisted-vector validation.
                pooled = pooled[:, :self.settings.dimensions].float()
            vectors = pooled.cpu().tolist()
            if self.settings.normalize:
                vectors = [normalize_vector(vector, self.settings.dimensions) for vector in vectors]
            else:
                for vector in vectors:
                    validate_vector(vector, self.settings.dimensions)
            results.extend(vectors)
        self.last_inference_latency_ms = round((time.perf_counter() - inference_started) * 1000, 3)
        return results

    def runtime_info(self) -> dict:
        device = self.settings.device
        if device == "auto" and self._torch is not None:
            device = "cuda" if self._torch.cuda.is_available() else "cpu"
        info = {"device": device}
        if device == "cuda" and self._torch is not None and self._torch.cuda.is_available():
            index = self._torch.cuda.current_device()
            props = self._torch.cuda.get_device_properties(index)
            info.update({"gpu": props.name, "gpu_memory_bytes": int(props.total_memory),
                         "gpu_memory_allocated_bytes": int(self._torch.cuda.memory_allocated(index))})
        return info

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._embed(texts, queries=False)

    def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return self._embed(texts, queries=True)


class MockEmbeddingProvider:
    """Caller-supplied vectors for tests. No hash-generated or fabricated vectors."""

    def __init__(self, document_vectors: dict[str, list[float]], query_vectors: dict[str, list[float]] | None = None):
        self.document_vectors = document_vectors
        self.query_vectors = query_vectors if query_vectors is not None else document_vectors
        all_vectors = [*self.document_vectors.values(), *self.query_vectors.values()]
        self.dimensions = len(all_vectors[0]) if all_vectors else 0
        if any(len(vector) != self.dimensions for vector in all_vectors):
            raise ValueError("Mock vectors must have consistent dimensions.")

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._select(texts, self.document_vectors)

    def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return self._select(texts, self.query_vectors)

    def _select(self, texts: Sequence[str], mapping: dict[str, list[float]]) -> list[list[float]]:
        try:
            return [list(mapping[text]) for text in texts]
        except KeyError as exc:
            raise ValueError("Mock provider has no explicitly configured vector for an input.") from exc


def validate_vector(vector: Sequence[float], dimensions: int, *, require_unit_norm: bool = False) -> None:
    if len(vector) != dimensions:
        raise ValueError(f"Vector dimension mismatch: expected {dimensions}, received {len(vector)}.")
    if any(not math.isfinite(float(value)) for value in vector):
        raise ValueError("Embedding vectors must contain only finite values.")
    if require_unit_norm:
        norm = math.sqrt(math.fsum(float(value) ** 2 for value in vector))
        if not math.isclose(norm, 1.0, rel_tol=1e-4, abs_tol=1e-4):
            raise ValueError("Normalized embeddings must have unit L2 norm.")


def normalize_vector(vector: Sequence[float], dimensions: int) -> list[float]:
    """Normalize the final Python-float representation that will be persisted."""
    values = [float(value) for value in vector]
    validate_vector(values, dimensions)
    norm = math.sqrt(math.fsum(value * value for value in values))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError("Embedding vectors must have a positive finite norm.")
    normalized = [value / norm for value in values]
    validate_vector(normalized, dimensions, require_unit_norm=True)
    return normalized
