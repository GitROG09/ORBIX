from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from orbix.domain import BusinessFact
from orbix.fact_extraction import (
    analyze_turnover_correction, has_correction, parse_conversational_transcript,
    parse_typed_transcript,
)


class ProviderUnavailable(RuntimeError):
    pass


class SpeechProvider(Protocol):
    @property
    def available(self) -> bool: ...

    def transcribe(self, audio: bytes, language: str) -> str: ...


class LLMProvider(Protocol):
    @property
    def available(self) -> bool: ...

    def generate(self, task: str, payload: dict[str, object]) -> str: ...


class InterpretationCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    field_id: Literal[
        "annual_turnover", "business_name", "business_constitution", "premises_address", "operating_location",
        "business_activity", "product_description", "manufacturing_process",
        "production_capacity", "existing_fssai_status",
    ]
    value: str | int | float
    qualifier: Literal["exact", "approximate", "unknown"]
    source_quote: str = Field(min_length=1, max_length=4000)
    confidence: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def validate_value(self) -> InterpretationCandidate:
        if isinstance(self.value, str) and not self.value.strip():
            raise ValueError("A candidate value is required.")
        if self.field_id == "annual_turnover":
            if (
                isinstance(self.value, str)
                or (isinstance(self.value, float) and not math.isfinite(self.value))
                or self.value < 0
            ):
                raise ValueError("Annual turnover must be a non-negative numeric INR value.")
        elif not isinstance(self.value, str):
            raise ValueError("This candidate requires a text value.")
        return self


class ProviderInterpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Literal["provide_facts", "correction", "clarification", "unsupported"]
    candidates: list[InterpretationCandidate] = Field(max_length=10)
    requires_clarification: bool
    clarification_reason: Literal[
        "ambiguous", "contradiction", "incomplete_correction", "unsupported"
    ] | None

    @model_validator(mode="after")
    def validate_clarification(self) -> ProviderInterpretation:
        if self.requires_clarification != (self.clarification_reason is not None):
            raise ValueError("Clarification status and reason must agree.")
        if self.intent == "unsupported" and not self.requires_clarification:
            raise ValueError("Unsupported input requires clarification.")
        if any(c.qualifier == "unknown" for c in self.candidates) and not self.requires_clarification:
            raise ValueError("Unknown precision requires clarification.")
        return self


@dataclass(frozen=True)
class ConversationProviderReply:
    content: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class ConversationProvider(Protocol):
    provider_id: str
    model_id: str
    supports_confidence: bool

    async def interpret(self, text: str, document_text: str | None = None) -> ConversationProviderReply: ...


def parse_turnover_correction(text: str) -> list[BusinessFact]:
    parsed = analyze_turnover_correction(text)
    if not parsed or parsed.ambiguous or parsed.value is None or parsed.qualifier is None:
        raise ValueError("The correction needs clarification.")
    return [BusinessFact(
        field_id="annual_turnover", value=parsed.value, value_qualifier=parsed.qualifier,
        status="extracted", source_type="typed_transcript", source_utterance=parsed.correction_utterance,
        extraction_method="english_turnover_correction", requires_confirmation=True,
    )]


class FakeConversationProvider:
    provider_id = "fake"
    model_id = "deterministic-fixture"
    supports_confidence = False

    def __init__(
        self,
        scenario: Literal[
            "normal", "ambiguity", "contradiction", "incomplete_correction", "malformed",
            "failure", "timeout", "unknown_field", "invalid_field_id", "unsupported",
        ] = "normal",
    ) -> None:
        if scenario not in {
            "normal", "ambiguity", "contradiction", "incomplete_correction", "malformed",
            "failure", "timeout", "unknown_field", "invalid_field_id", "unsupported",
        }:
            raise ValueError("Unknown fake provider scenario.")
        self.scenario = scenario

    async def interpret(self, text: str, document_text: str | None = None) -> ConversationProviderReply:
        if self.scenario == "failure":
            raise ProviderUnavailable("Fake provider unavailable.")
        if self.scenario == "timeout":
            await asyncio.sleep(3600)
        if self.scenario == "malformed":
            return ConversationProviderReply("{invalid")
        if self.scenario in {"unknown_field", "invalid_field_id"}:
            candidate = {"field_id": "annual_turnover", "value": 1, "qualifier": "exact",
                         "source_quote": text}
            if self.scenario == "unknown_field":
                candidate["confirmation_status"] = "confirmed"
            else:
                candidate["field_id"] = "licence_pathway"
            return ConversationProviderReply(json.dumps({
                "intent": "provide_facts", "candidates": [candidate],
                "requires_clarification": False, "clarification_reason": None,
            }))
        if self.scenario in {"ambiguity", "contradiction", "incomplete_correction", "unsupported"}:
            reason = {"ambiguity": "ambiguous", "contradiction": "contradiction",
                      "incomplete_correction": "incomplete_correction",
                      "unsupported": "unsupported"}[self.scenario]
            return ConversationProviderReply(json.dumps({
                "intent": "unsupported" if reason == "unsupported" else "clarification",
                "candidates": [], "requires_clarification": True, "clarification_reason": reason,
            }))
        correction = has_correction(text)
        try:
            facts = parse_turnover_correction(text) if correction else parse_typed_transcript(text)
        except ValueError:
            facts = []
        if not facts:
            reason = "incomplete_correction" if correction else "unsupported"
            return ConversationProviderReply(json.dumps({
                "intent": "clarification" if correction else "unsupported", "candidates": [],
                "requires_clarification": True, "clarification_reason": reason,
            }))
        if any(fact.field_id == "product_category" for fact in facts):
            return ConversationProviderReply(json.dumps({
                "intent": "unsupported", "candidates": [],
                "requires_clarification": True, "clarification_reason": "unsupported",
            }))
        candidates = [
            {"field_id": fact.field_id, "value": fact.value,
             "qualifier": fact.value_qualifier or "exact", "source_quote": text}
            for fact in facts
        ]
        return ConversationProviderReply(json.dumps({
            "intent": "correction" if correction else "provide_facts", "candidates": candidates,
            "requires_clarification": False, "clarification_reason": None,
        }, ensure_ascii=False))

    async def interpret_dialogue(
        self, text: str, *, pending_field: str | None = None,
    ) -> ConversationProviderReply:
        if self.scenario != "normal" or has_correction(text):
            return await self.interpret(text)
        try:
            extracted = parse_conversational_transcript(
                text, pending_field=pending_field, allow_partial_conflicts=True,
            )
        except ValueError:
            extracted = None
        facts = extracted.facts if extracted else []
        clarification = not extracted or extracted.unsupported or bool(extracted.clarification_question) or not facts
        understood = bool(extracted and extracted.clarification_question)
        return ConversationProviderReply(json.dumps({
            "intent": "provide_facts" if facts else "clarification" if understood else "unsupported",
            "candidates": [
                {"field_id": fact.field_id, "value": fact.value,
                 "qualifier": fact.value_qualifier or "exact",
                 "source_quote": fact.source_utterance}
                for fact in facts
            ],
            "requires_clarification": clarification,
            "clarification_reason": "ambiguous" if clarification and (facts or understood) else (
                "unsupported" if clarification else None
            ),
        }, ensure_ascii=False))


@dataclass(frozen=True)
class ProviderStatus:
    provider: str
    available: bool
    message: str


class UnconfiguredSpeechProvider:
    @property
    def available(self) -> bool:
        return False

    def transcribe(self, audio: bytes, language: str) -> str:
        raise ProviderUnavailable(
            "Speech transcription is not configured. Enter text or configure a speech provider."
        )


class UnconfiguredLLMProvider:
    @property
    def available(self) -> bool:
        return False

    def generate(self, task: str, payload: dict[str, object]) -> str:
        raise ProviderUnavailable(
            "No LLM provider is configured. Deterministic ORBIX workflows remain available."
        )


def browser_speech_outcome(result: object) -> str:
    if not isinstance(result, dict):
        return "invalid_response"
    if result.get("supported") is False:
        return "unsupported"
    if result.get("supported") is not True:
        return "invalid_response"
    error = result.get("error")
    if error is not None:
        if not isinstance(error, str) or not error:
            return "invalid_response"
        if error in {"no-speech", "no_speech"}:
            return "no_speech"
        if error in {"not-allowed", "service-not-allowed"}:
            return "permission_denied"
        if error == "network":
            return "network_error"
        if error == "timeout":
            return "timeout"
        return "recognition_error"
    transcript = result.get("transcript")
    if not isinstance(transcript, str):
        return "invalid_response"
    if not transcript.strip():
        return "no_speech"
    return "success"


def provider_status(provider_name: str | None) -> ProviderStatus:
    selected = (provider_name or "none").strip().lower()
    if selected in {"", "none", "disabled"}:
        return ProviderStatus(
            provider="Not configured",
            available=False,
            message="No speech provider is configured; typed input is available.",
        )
    return ProviderStatus(
        provider=selected,
        available=False,
        message=(
            f"Provider '{selected}' is not implemented in this build. "
            "No transcription or LLM result will be fabricated."
        ),
    )
