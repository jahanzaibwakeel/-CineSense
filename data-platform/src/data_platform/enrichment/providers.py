from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


SYSTEM_PROMPT = """You propose movie annotations using ONLY the supplied source assertions. Return one JSON object with a candidates array. Every claim must include exact evidence quotes and assertion IDs from the input. Do not infer events from genre or title, do not invent facts, and do not copy a synopsis. Use UNKNOWN or INSUFFICIENT when evidence does not support a conclusion. Do not omit evidence. Taxonomy terms are proposals and will be resolved against an existing vocabulary. All output is untrusted until a human reviews it."""
PROMPT_VERSION = "evidence-annotation-v1"


class ModelProvider(Protocol):
    model_name: str
    revision: str

    def generate(self, prompt: str) -> str: ...


@dataclass(frozen=True)
class ModelSettings:
    model_id: str = "Qwen/Qwen3-4B-Instruct-2507"
    revision: str = "main"
    cache_dir: str = "./.cache/huggingface"
    device: str = "auto"
    precision: str = "auto"
    trust_remote_code: bool = False
    token: str | None = None

    @classmethod
    def from_environment(cls) -> "ModelSettings":
        import os
        return cls(
            model_id=os.getenv("HF_MODEL_ID", "Qwen/Qwen3-4B-Instruct-2507"),
            revision=os.getenv("HF_MODEL_REVISION", "main"),
            cache_dir=os.getenv("HF_CACHE_DIR", "./.cache/huggingface"),
            device=os.getenv("HF_DEVICE", "auto").lower(),
            precision=os.getenv("HF_PRECISION", "auto").lower(),
            trust_remote_code=os.getenv("HF_TRUST_REMOTE_CODE", "false").lower() == "true",
            token=os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_HUB_TOKEN") or None,
        )


class TransformersProvider:
    """Loads a Transformers model only on the first explicit generate() call."""

    def __init__(self, settings: ModelSettings):
        self.settings = settings
        self.model_name = settings.model_id
        self.revision = settings.revision
        self._tokenizer = None
        self._model = None
        self._torch = None

    def resolve_revision(self) -> str:
        """Resolve mutable refs to a commit before fingerprinting; does not download model weights."""
        import re
        if re.fullmatch(r"[0-9a-f]{40}", self.revision):
            return self.revision
        try:
            from huggingface_hub import HfApi
            resolved = HfApi(token=self.settings.token).model_info(self.settings.model_id, revision=self.revision).sha
        except Exception as exc:
            raise RuntimeError("Could not resolve HF_MODEL_REVISION to an immutable model commit; verify network access or configure a commit SHA.") from exc
        if not resolved or not re.fullmatch(r"[0-9a-f]{40}", resolved):
            raise RuntimeError("Hugging Face did not return a valid immutable model revision.")
        self.revision = resolved
        return resolved

    def _load(self) -> None:
        if self._model is not None:
            return
        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
        except ImportError as exc:
            raise RuntimeError("Install the optional data-platform[hf] dependencies to run model inference.") from exc
        device = self.settings.device
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("HF_DEVICE=cuda was requested but CUDA is unavailable; use HF_DEVICE=auto for CPU fallback.")
        if device not in {"cpu", "cuda"}:
            raise RuntimeError("HF_DEVICE must be auto, cpu, or cuda.")
        dtype_names = {"auto": None, "float32": torch.float32, "float16": torch.float16, "bfloat16": torch.bfloat16}
        if self.settings.precision not in dtype_names:
            raise RuntimeError("HF_PRECISION must be auto, float32, float16, or bfloat16.")
        kwargs = {
            "revision": self.settings.revision,
            "cache_dir": str(Path(self.settings.cache_dir).expanduser()),
            "token": self.settings.token,
            "trust_remote_code": self.settings.trust_remote_code,
        }
        dtype = dtype_names[self.settings.precision]
        if dtype is not None:
            kwargs["dtype"] = dtype
        tokenizer = AutoTokenizer.from_pretrained(self.settings.model_id, **kwargs)
        model = AutoModelForCausalLM.from_pretrained(self.settings.model_id, **kwargs)
        model.to(device)
        model.eval()
        self._torch, self._tokenizer, self._model = torch, tokenizer, model

    def generate(self, prompt: str) -> str:
        self._load()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
        encoded = self._tokenizer.apply_chat_template(messages, add_generation_prompt=True, return_tensors="pt")
        encoded = encoded.to(next(self._model.parameters()).device)
        with self._torch.inference_mode():
            output = self._model.generate(encoded, max_new_tokens=1800, do_sample=False)
        suffix = output[0][encoded.shape[-1]:]
        return self._tokenizer.decode(suffix, skip_special_tokens=True)


class MockModelProvider:
    """Test adapter that requires caller-supplied output; it has no fabricated movie data."""

    model_name = "injected-mock"
    revision = "test-only"

    def __init__(self, output: str):
        self.output = output

    def generate(self, prompt: str) -> str:
        del prompt
        return self.output
