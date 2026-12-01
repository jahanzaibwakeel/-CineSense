"""Optional, lazy instruction-model intent extraction with a safe deterministic fallback."""
from __future__ import annotations

import json
import hashlib
import os
import platform
import re
import threading
import time
from typing import Literal, Protocol

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError


PROMPT_VERSION = "movie-intent-json-v1"
DEFAULT_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
DEFAULT_REVISION = "cdbee75f17c01a7cc42f958dc650907174af0554"


class ExtractedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(min_length=1, max_length=40)
    # Qwen sometimes emits the descriptive key ``concise_value`` even when
    # prompted for ``value``. Accept only that known alias; extra keys remain
    # forbidden so model output is still schema-validated and bounded.
    value: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("value", "concise_value"))
    evidence_text: str = Field(min_length=1, max_length=180)


class IntentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    required: list[ExtractedItem] = Field(default_factory=list, max_length=12)
    preferred: list[ExtractedItem] = Field(default_factory=list, max_length=20)
    excluded: list[ExtractedItem] = Field(default_factory=list, max_length=12)
    narrative: list[ExtractedItem] = Field(default_factory=list, max_length=20)
    reference_movies: list[ExtractedItem] = Field(default_factory=list, max_length=8)
    uncertain: list[str | ExtractedItem] = Field(default_factory=list, max_length=12)


class InstructionProvider(Protocol):
    model_id: str
    revision: str

    def interpret(self, query: str) -> IntentDraft: ...


class StructuredOutputError(ValueError):
    """Invalid model output with a bounded, redacted evaluation trace."""

    def __init__(self, trace: dict):
        super().__init__("instruction model returned invalid structured intent")
        self.trace = trace


class TransformersInstructionProvider:
    """Weights are loaded only on first request; downloads are disabled unless explicitly enabled."""

    def __init__(self) -> None:
        self.model_id = os.getenv("QUERY_MODEL_ID", DEFAULT_MODEL)
        self.revision = os.getenv("QUERY_MODEL_REVISION", DEFAULT_REVISION)
        self.device = os.getenv("QUERY_MODEL_DEVICE", "auto").lower()
        self.max_input = int(os.getenv("QUERY_MODEL_MAX_INPUT_TOKENS", "2048"))
        self.max_output = int(os.getenv("QUERY_MODEL_MAX_OUTPUT_TOKENS", "512"))
        self.allow_download = os.getenv("QUERY_MODEL_ALLOW_DOWNLOAD", "false").lower() == "true"
        self._tokenizer = None
        self._model = None
        self._torch = None
        self._lock = threading.Lock()

    def _load(self) -> float | None:
        if self._model is not None:
            return None
        with self._lock:
            if self._model is not None:
                return None
            started = time.perf_counter()
            try:
                import torch
                from transformers import AutoModelForCausalLM, AutoTokenizer
            except ImportError as exc:
                raise RuntimeError("optional transformers and torch packages are unavailable") from exc
            device = self.device
            if device == "auto":
                device = "cuda" if torch.cuda.is_available() else "cpu"
            if device not in {"cpu", "cuda"} or (device == "cuda" and not torch.cuda.is_available()):
                raise RuntimeError("requested query-model device is unavailable")
            local_only = not self.allow_download
            tokenizer = AutoTokenizer.from_pretrained(self.model_id, revision=self.revision,
                local_files_only=local_only, trust_remote_code=False)
            dtype = torch.float16 if device == "cuda" else torch.float32
            model = AutoModelForCausalLM.from_pretrained(self.model_id, revision=self.revision,
                local_files_only=local_only, trust_remote_code=False, torch_dtype=dtype)
            model.to(device)
            model.eval()
            self._tokenizer, self._model, self._torch = tokenizer, model, torch
            self.device = device
            return round((time.perf_counter() - started) * 1000, 3)

    def interpret(self, query: str) -> IntentDraft:
        draft, _ = self.interpret_with_trace(query)
        return draft

    def interpret_with_trace(self, query: str) -> tuple[IntentDraft, dict]:
        load_latency_ms = self._load()
        inference_started = time.perf_counter()
        messages = [
            {"role": "system", "content": "Extract only movie-request conditions supported by the user wording. Return JSON with required, preferred, excluded, narrative, reference_movies, uncertain arrays. Each array item must be an object with kind, concise_value, and evidence_text copied as a short exact phrase from the query. The uncertain array may also contain plain strings. Put named films used as references in reference_movies. Put an item under required/excluded only when the user explicitly states a categorical condition. Hedged phrases such as 'not too bleak' or 'not completely depressing' are uncertain, not exclusions or positive preferences. Do not invent movie facts, confidence scores, or unsupported constraints. Return JSON only."},
            {"role": "user", "content": query},
        ]
        prompt = self._tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = self._tokenizer(prompt, return_tensors="pt", truncation=True, max_length=self.max_input)
        inputs = inputs.to(next(self._model.parameters()).device)
        with self._torch.inference_mode():
            output = self._model.generate(**inputs, do_sample=False, max_new_tokens=self.max_output,
                pad_token_id=self._tokenizer.eos_token_id)
        suffix = output[0][inputs["input_ids"].shape[1]:]
        raw = self._tokenizer.decode(suffix, skip_special_tokens=True).strip()
        if raw.startswith("```"):
            raw = raw.strip("`").removeprefix("json").strip()
        sanitized = redact_model_output(raw)
        trace = {
            "provider": "transformers",
            "model_id": self.model_id,
            "model_revision": self.revision,
            "prompt_version": PROMPT_VERSION,
            "inference_latency_ms": round((time.perf_counter() - inference_started) * 1000, 3),
            "model_load_latency_ms": load_latency_ms,
            "input_token_count": int(inputs["input_ids"].shape[1]),
            "output_token_count": int(suffix.shape[0]),
            "hardware": model_hardware(self._torch, self.device),
            "raw_model_output": sanitized,
            "schema_valid": False,
        }
        try:
            draft = IntentDraft.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as exc:
            trace["failure_category"] = "INVALID_STRUCTURED_OUTPUT"
            raise StructuredOutputError(trace) from exc
        trace["schema_valid"] = True
        return draft, trace


class MockInstructionProvider:
    """Explicit deterministic fixture; never used for real inference claims."""
    model_id = "mock-intent-provider"
    revision = "test"

    def __init__(self, draft: IntentDraft):
        self.draft = draft

    def interpret(self, query: str) -> IntentDraft:
        return self.draft


_provider: InstructionProvider | None = None
_provider_lock = threading.Lock()


def configured_provider() -> InstructionProvider | None:
    global _provider
    if os.getenv("QUERY_UNDERSTANDING_PROVIDER", "deterministic").lower() != "transformers":
        return None
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                _provider = TransformersInstructionProvider()
    return _provider


def redact_model_output(value: str, limit: int = 8000) -> str:
    """Bound evaluation output and redact common credential-shaped strings."""
    text = str(value)[:limit]
    patterns = [
        (r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1[REDACTED]"),
        (r"(?i)(api[_ -]?key\s*[:=]\s*)[^\s,\"']+", r"\1[REDACTED]"),
        (r"\b(?:hf|ghp|github_pat)_[A-Za-z0-9_]{12,}\b", "[REDACTED]"),
        (r"(?i)(password\s*[:=]\s*)[^\s,\"']+", r"\1[REDACTED]"),
    ]
    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text)
    return text


def model_hardware(torch, device: str) -> dict:
    hardware = {"platform": platform.platform(), "cpu": platform.processor() or None,
                "logical_cpu_count": os.cpu_count(), "device": device}
    if device == "cuda" and torch.cuda.is_available():
        index = torch.cuda.current_device()
        props = torch.cuda.get_device_properties(index)
        hardware.update({"gpu": props.name, "gpu_memory_bytes": int(props.total_memory),
                         "gpu_memory_allocated_bytes": int(torch.cuda.memory_allocated(index))})
    return hardware


def apply_draft(base, draft: IntentDraft, *, model_id: str, revision: str, audit: dict | None = None):
    """Accept only exact quoted evidence; generated interpretations never invent hard conditions."""
    from app.query_understanding import IntentItem, NarrativeConcept, Uncertainty

    query = base.original_query
    def span(text: str):
        start = query.casefold().find(text.casefold())
        return [] if start < 0 else [{"start": start, "end": start + len(text), "text": query[start:start + len(text)]}]
    def normalized(value: str) -> str:
        return " ".join(value.casefold().replace("_", " ").split())

    def canonical(value: str) -> str:
        return normalized(value).replace("romantic relationship", "romance").replace("romantic comedy", "romance")

    def hard_supported(value: ExtractedItem, group: str) -> bool:
        deterministic = base.required_constraints if group == "required" else base.excluded_attributes
        candidate = normalized(value.value)
        for known in deterministic:
            canonical = normalized(known.value)
            if candidate == canonical:
                return True
            # Permit a model to add descriptive words around an already
            # deterministically recognized required genre (e.g. "psychological
            # thriller" around the parser's explicit "thriller"). Never widen
            # or invent an exclusion.
            if group == "required" and value.kind == "genre" and known.kind == "genre" and canonical in candidate.split():
                return True
        return False

    if audit is not None:
        audit.update({"model_hard_candidates": len(draft.required) + len(draft.excluded),
                      "accepted_model_hard_conditions": 0, "softened_model_requirements": 0,
                      "rejected_model_exclusions": 0, "discarded_items_without_exact_evidence": 0,
                      "gate_passed": True})
    unresolved_exclusions = []
    uncertain_negatives = []

    def items(values, group):
        accepted = []
        for value in values:
            spans = span(value.evidence_text)
            if not spans or not value.value.strip():
                if audit is not None:
                    audit["discarded_items_without_exact_evidence"] += 1
                continue
            evidence_text = spans[0]["text"].casefold()
            if group == "preferred" and any(token in evidence_text for token in (
                "not too ", "not completely ", "not very ", "not especially ",
                "not overly ", "not so ", "hardly ",
            )):
                uncertain_negatives.append(value.value.strip()[:100])
                continue
            destination = group
            if group in {"required", "excluded"} and not hard_supported(value, group):
                if group == "excluded":
                    unresolved_exclusions.append(value.value.strip()[:100])
                    if audit is not None:
                        audit["rejected_model_exclusions"] += 1
                    continue
                # Model-derived requirements may soften to a preference, but
                # cannot create hard filters without deterministic support.
                destination = "preferred"
                if audit is not None:
                    audit["softened_model_requirements"] += 1
            elif group in {"required", "excluded"} and audit is not None:
                audit["accepted_model_hard_conditions"] += 1
            accepted.append((destination, IntentItem(id=f"intent-{abs(hash((group,value.kind,value.value,spans[0]['start']))) & 0xffffffffffff:x}",
                kind=value.kind[:40], value=value.value[:100], display_text=value.value[:120], source="explicit",
                confidence=1.0, evidence=spans, catalog_support="unknown")))
        return accepted
    grouped = [*items(draft.required,"required"), *items(draft.preferred,"preferred"), *items(draft.excluded,"excluded")]
    def merge(existing, additions):
        merged = list(existing)
        seen = {canonical(item.value) for item in merged}
        for item in additions:
            key = canonical(item.value)
            if key not in seen:
                merged.append(item)
                seen.add(key)
        return merged

    # The model may enrich the deterministic parse, but it must never erase an
    # explicit constraint/exclusion the deterministic parser already verified.
    model_required = [item for group, item in grouped if group == "required"]
    model_excluded = [item for group, item in grouped if group == "excluded"]
    hard_values = {canonical(item.value) for item in [*base.required_constraints, *base.excluded_attributes]}
    replaced_values = {
        canonical(change.target.split(" with ", 1)[0])
        for change in base.context_changes
        if change.action in {"removed", "replaced"} and " with " in change.target
    }
    model_preferred = [item for group, item in grouped if group == "preferred"
                       and canonical(item.value) not in hard_values
                       and canonical(item.value) not in replaced_values]
    required = merge(base.required_constraints, model_required)
    excluded = merge(base.excluded_attributes, model_excluded)
    preferred = merge(base.preferred_attributes, model_preferred)
    narrative = list(base.narrative_concepts)
    narrative_preferences = []
    existing_preference_values = [canonical(item.value) for item in preferred]
    for value in draft.narrative:
        spans = span(value.evidence_text)
        if spans:
            if any(token in spans[0]["text"].casefold() for token in (
                "not too ", "not completely ", "not very ", "not especially ",
                "not overly ", "not so ", "hardly ",
            )):
                continue
            model_concept = NarrativeConcept(kind=value.kind[:40], value=value.value[:100], source="explicit", confidence=1.0,
                                             evidence=spans)
            existing_index = next((i for i, item in enumerate(narrative)
                                   if canonical(item.value) == canonical(value.value)), None)
            if existing_index is None:
                narrative.append(model_concept)
            elif not narrative[existing_index].evidence:
                narrative[existing_index] = model_concept
            concept_value = canonical(value.value)
            if (concept_value and not any(existing == concept_value or existing in concept_value
                                          for existing in existing_preference_values)):
                narrative_preferences.append(IntentItem(
                    id=f"narrative-{hashlib.sha256((concept_value + str(spans[0]['start'])).encode('utf-8')).hexdigest()[:24]}",
                    kind=value.kind[:40], value=value.value[:100], display_text=value.value[:120], source="explicit",
                    confidence=1.0, evidence=spans, catalog_support="unknown"))
                existing_preference_values.append(concept_value)
    preferred = merge(preferred, narrative_preferences)
    reference_movies = []
    for value in draft.reference_movies:
        title_start = query.casefold().find(value.value.casefold())
        title_span = span(value.value)
        evidence_spans = span(value.evidence_text)
        evidence_contains_title = bool(title_span and evidence_spans and
            evidence_spans[0]["start"] <= title_span[0]["start"] and
            evidence_spans[0]["end"] >= title_span[0]["end"])
        reference_cue = bool(title_start > 0 and re.search(
            r"\b(?:like|liked|love|loved|enjoyed|similar to|more like|as in|reminds me of|in the vein of)\b",
            query[:title_start], re.IGNORECASE))
        if title_span and evidence_contains_title and reference_cue and len(value.value.strip()) <= 80:
            ref_key = f"{canonical(value.value)}:{title_span[0]['start']}"
            ref_id = hashlib.sha256(ref_key.encode("utf-8")).hexdigest()[:24]
            reference_movies.append(IntentItem(id=f"reference-{ref_id}",
                kind="reference_movie", value=value.value[:100], display_text=value.value[:120], source="explicit",
                confidence=1.0, evidence=title_span, catalog_support="unknown"))
    uncertainties = list(base.uncertainty)
    for i, item in enumerate(draft.uncertain):
        if isinstance(item, str):
            if item.strip():
                uncertainties.append(Uncertainty(target_id=f"llm-uncertain-{i+1}", state="ambiguous", reason=item[:240],
                                                 evidence=span(item)))
            continue
        spans = span(item.evidence_text)
        if spans:
            uncertainties.append(Uncertainty(target_id=f"llm-uncertain-{i+1}", state="ambiguous",
                reason=f"The request expresses uncertainty about '{item.value[:100]}'.", evidence=spans))
    uncertainties.extend(Uncertainty(target_id=f"llm-unverified-exclusion-{i+1}", state="ambiguous",
                                     reason=f"The model marked '{value}' as excluded, but deterministic validation did not confirm a hard exclusion.")
                         for i, value in enumerate(unresolved_exclusions))
    uncertainties.extend(Uncertainty(target_id=f"llm-uncertain-negative-{i+1}", state="ambiguous",
                                     reason=f"The phrase about '{value}' is hedged; it was not converted into a positive preference or hard exclusion.")
                         for i, value in enumerate(uncertain_negatives))
    return base.model_copy(update={
        "required_constraints": required,
        "preferred_attributes": preferred,
        "excluded_attributes": excluded,
        "reference_movies": merge(base.reference_movies, reference_movies),
        "narrative_concepts": narrative,
        "uncertainty": uncertainties[:20],
        "retrieval_plan": base.retrieval_plan.model_copy(update={
            "hard_filters": base.retrieval_plan.hard_filters,
            "hard_exclusions": base.retrieval_plan.hard_exclusions,
            "preferred_features": list(dict.fromkeys([*base.retrieval_plan.preferred_features,
                                                        *[item.value for item in preferred]])),
            "semantic_query": base.original_query,
        }),
        "interpretation": base.interpretation.model_copy(update={"model_id": model_id,"model_revision": revision,"prompt_version": PROMPT_VERSION}),
    })
