"""Explicit, non-persistent smoke check for configured real query embeddings."""

from __future__ import annotations

import json
import math

import torch

from data_platform.embeddings.config import EmbeddingSettings
from data_platform.embeddings.providers import TransformersEmbeddingProvider


def main() -> None:
    settings = EmbeddingSettings.from_environment()
    if settings.provider != "transformers":
        raise SystemExit("Set EMBEDDING_PROVIDER=transformers to run real inference.")
    provider = TransformersEmbeddingProvider(settings)
    revision = provider.resolve_revision()
    vectors = provider.embed_queries([
        "psychological thrillers involving manipulation",
        "movies about infidelity and broken relationships",
    ])
    norms = [math.sqrt(sum(value * value for value in vector)) for vector in vectors]
    print(json.dumps({
        "model_id": settings.model_id,
        "immutable_revision": revision,
        "device": str(next(provider._model.parameters()).device),
        "cuda_available": torch.cuda.is_available(),
        "dimensions": [len(vector) for vector in vectors],
        "l2_norms": [round(norm, 6) for norm in norms],
        "normalized": settings.normalize and all(math.isclose(norm, 1.0, rel_tol=1e-4, abs_tol=1e-4) for norm in norms),
        "persisted": False,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
