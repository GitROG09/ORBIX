from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orbix.database import (
    ConversationAccess,
    ConversationAccessError,
    ConversationVersionConflictError,
    ProfileRepository,
    ProfileVersionConflictError,
)
from orbix.domain import BusinessProfile, CONVERSATION_SOURCE_TYPES, FactStatus
from orbix.fact_extraction import (
    CORRECTION_INLINE, analyze_turnover_correction, correction_target_fields, correction_target_reply,
    fact_values_equivalent, has_correction, has_vague_correction_reference, parse_constitution_correction,
    parse_conversational_transcript, parse_typed_transcript,
)
from orbix.performance import MeasuredOperation
from orbix.providers import (
    ConversationProvider,
    FakeConversationProvider,
    InterpretationCandidate,
    ProviderInterpretation,
    ProviderUnavailable,
    parse_turnover_correction,
)

logger = logging.getLogger("orbix.conversation")

ConversationState = Literal[
    "awaiting_user_response", "awaiting_fact_review", "awaiting_clarification", "provider_error",
]


class UnsupportedInterpretation(ValueError):
    pass


class MalformedProviderOutput(ValueError):
    pass


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise MalformedProviderOutput("Duplicate response field.")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise MalformedProviderOutput("Invalid response constant.")


def _validate_provider_payload(payload: object) -> ProviderInterpretation:
    try:
        return ProviderInterpretation.model_validate(payload)
    except ValidationError:
        if not isinstance(payload, dict) or not isinstance(payload.get("candidates"), list):
            raise
        raw_candidates = payload["candidates"]
        if not 1 <= len(raw_candidates) <= 10:
            raise
        valid = []
        for raw in raw_candidates:
            try:
                valid.append(InterpretationCandidate.model_validate(raw).model_dump(mode="json"))
            except ValidationError:
                continue
        if not valid or len(valid) == len(raw_candidates):
            raise
        cleaned = ProviderInterpretation.model_validate({**payload, "candidates": valid})
        return cleaned.model_copy(update={
            "requires_clarification": True, "clarification_reason": "ambiguous",
        })


class InterpretedTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Literal["provide_facts", "correction", "clarification", "unsupported"]
    candidates: list[InterpretationCandidate]
    requires_clarification: bool
    clarification_reason: Literal[
        "ambiguous", "contradiction", "incomplete_correction", "unsupported"
    ] | None
    requires_review: bool
    prior_message_ids: list[str]
    earlier_candidates: list[InterpretationCandidate] = Field(default_factory=list)


@dataclass(frozen=True)
class PendingReview:
    message_id: str
    candidate: InterpretationCandidate
    review_type: Literal["candidate", "correction", "conflict"]


@dataclass(frozen=True)
class ConversationSnapshot:
    version: int
    profile_version: int
    state: ConversationState
    response_text: str
    pending_field: str | None
    pending_reviews: tuple[PendingReview, ...]
    correction_status: str
    assessment_available: bool
    provider_error: str | None


@dataclass(frozen=True)
class ConversationResult:
    ok: bool
    message_id: str
    version: int
    profile_version: int
    interpretation: InterpretedTurn | None = None
    error: str | None = None
    state: ConversationState = "awaiting_user_response"
    response_text: str = ""
    pending_field: str | None = None
    pending_reviews: tuple[PendingReview, ...] = ()
    correction_status: str = "none"
    assessment_available: bool = True
    provider_error: str | None = None


class ConversationService:
    def __init__(
        self, repository: ProfileRepository, provider: ConversationProvider, *,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not 0 < timeout_seconds <= 60:
            raise ValueError("Provider timeout must be greater than zero and at most 60 seconds.")
        if not all(
            re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value)
            for value in (provider.provider_id, provider.model_id)
        ):
            raise ValueError("Provider and model identifiers must be safe fixed identifiers.")
        self.repository = repository
        self.provider = provider
        self.timeout_seconds = timeout_seconds

    def review_candidate(
        self, access: ConversationAccess, message_id: str, field_id: str, *,
        accept: bool, reviewer: str, expected_version: int, expected_profile_version: int,
    ) -> BusinessProfile:
        return self.repository.review_conversation_candidate(
            access, message_id, field_id, accept=accept, reviewer=reviewer,
            expected_version=expected_version, expected_profile_version=expected_profile_version,
        )

    def resolve_correction(
        self, access: ConversationAccess, field_id: str, *, selection: str, reviewer: str,
        expected_version: int, expected_profile_version: int,
    ) -> BusinessProfile:
        return self.repository.resolve_fact_correction(
            access.profile_id, expected_profile_version, field_id=field_id,
            selection=selection, reviewer=reviewer, access=access,
            expected_conversation_version=expected_version,
        )

    def resolve_conflict(
        self, access: ConversationAccess, field_id: str, *, choose_candidate: bool, reviewer: str,
        expected_version: int, expected_profile_version: int,
    ) -> BusinessProfile:
        return self.repository.resolve_conversation_conflict(
            access, field_id, choose_candidate=choose_candidate, reviewer=reviewer,
            expected_version=expected_version, expected_profile_version=expected_profile_version,
        )

    @staticmethod
    def _pending_reviews(messages: list[dict], profile: BusinessProfile) -> tuple[PendingReview, ...]:
        reviewed = {
            (review["message_id"], review["field_id"])
            for item in messages
            if (review := item["interpretation"].get("review"))
        }
        pending = []
        for item in messages:
            record = item["interpretation"]
            interpretation = record.get("interpretation") or {}
            if not record.get("ok") or record.get("existing_correction"):
                continue
            for raw in interpretation.get("candidates", []):
                candidate = InterpretationCandidate.model_validate(raw)
                if (item["message_id"], candidate.field_id) in reviewed:
                    continue
                fact = profile.facts.get(candidate.field_id)
                if fact and fact.status is FactStatus.CONFIRMED and not (
                    fact.requires_confirmation or fact.contradicts or fact.pending_transcript
                    or fact.pending_evidence or fact.pending_corrections
                ):
                    continue
                if fact and fact.status is FactStatus.REJECTED and fact.source_reference == item["message_id"]:
                    continue
                if fact and fact.pending_transcript and (
                    fact.pending_transcript.source_reference != item["message_id"]
                    or fact.pending_transcript.value is None
                ):
                    continue
                correction = bool(
                    fact and any(c.message_id == item["message_id"] for c in fact.pending_corrections)
                )
                if fact and fact.pending_corrections and not correction and not (
                    fact.pending_transcript
                    and fact.pending_transcript.source_reference == item["message_id"]
                ):
                    continue
                if interpretation.get("intent") == "correction" and not correction:
                    continue
                conflict = bool(
                    fact and fact.pending_transcript
                    and item["message_id"] == fact.pending_transcript.source_reference
                )
                pending.append(PendingReview(
                    item["message_id"], candidate,
                    "correction" if correction else "conflict" if conflict else "candidate",
                ))
        return tuple(pending)

    def get_state(self, access: ConversationAccess) -> ConversationSnapshot:
        history = self.repository.read_conversation(access)
        profile = self.repository.load_latest(access.profile_id)
        if profile is None:
            raise ValueError("The conversation profile no longer exists.")
        last_user = next(
            (item for item in reversed(history["messages"]) if item.get("role") != "assistant"), None,
        )
        record = last_user["interpretation"] if last_user else {}
        dialogue = record.get("dialogue", {})
        error = record.get("error")
        provider_error = error if error != "unsupported" else None
        needs_clarification = bool(
            profile.pending_correction_intents or error == "unsupported"
            or (record.get("interpretation") or {}).get("requires_clarification")
        )
        pending = self._pending_reviews(history["messages"], profile)
        return ConversationSnapshot(
            version=history["version"],
            profile_version=profile.profile_version,
            state="provider_error" if provider_error else "awaiting_clarification" if needs_clarification
            else "awaiting_fact_review" if pending
            else "awaiting_user_response",
            response_text=(
                history["messages"][-1]["text"]
                if history["messages"] and history["messages"][-1].get("role") == "assistant"
                else dialogue.get("response_text", "")
            ),
            pending_field=self.repository.conversation_pending_field(access, history["version"]),
            pending_reviews=pending,
            correction_status="unidentified" if profile.pending_correction_intents else
            "pending_review" if any(f.pending_corrections for f in profile.facts.values()) else
            "conflict" if any(f.pending_transcript for f in profile.facts.values()) else "none",
            assessment_available=not bool(profile.pending_correction_intents),
            provider_error=provider_error,
        )

    def _validate(
        self, interpretation: ProviderInterpretation, text: str, history: dict,
        pending_field: str | None = None,
    ) -> InterpretedTurn:
        correction = has_correction(text)
        if interpretation.intent == "correction" and not correction:
            raise UnsupportedInterpretation("The proposed correction is not grounded in the message.")
        prior_messages = [
            item for item in history["messages"]
            if item["interpretation"].get("ok")
            and item["interpretation"].get("interpretation", {}).get("candidates")
        ] if correction else []
        prior_ids = [
            item["message_id"] for item in prior_messages
            if any(
                candidate.get("field_id") == "annual_turnover"
                for candidate in item["interpretation"]["interpretation"]["candidates"]
            )
        ]
        if correction and interpretation.candidates:
            prior_candidates = (
                prior_messages[-1]["interpretation"]["interpretation"]["candidates"]
                if prior_messages else []
            )
            embedded_prior = []
            analyzed = analyze_turnover_correction(text)
            if analyzed and analyzed.original_utterance:
                try:
                    embedded_prior = [
                        item for item in parse_typed_transcript(analyzed.original_utterance)
                        if item.field_id == "annual_turnover"
                    ]
                except ValueError:
                    embedded_prior = []
            if (
                not (
                    len(prior_candidates) == 1
                    and prior_candidates[0].get("field_id") == "annual_turnover"
                )
                and len(embedded_prior) != 1
                and correction_target_fields(text) != {"annual_turnover"}
            ):
                raise UnsupportedInterpretation("A turnover correction needs an unambiguous earlier turnover candidate.")
        if interpretation.candidates:
            try:
                if correction:
                    facts = parse_turnover_correction(text)
                else:
                    natural = parse_conversational_transcript(
                        text, pending_field=pending_field, allow_partial_conflicts=True,
                    )
                    facts = natural.facts
            except ValueError as error:
                raise UnsupportedInterpretation("The proposed candidate cannot be validated.") from error
            expected = {fact.field_id: fact for fact in facts}
            seen: set[str] = set()
            valid_candidates = []
            invalid_candidates = False
            for candidate in interpretation.candidates:
                fact = expected.get(candidate.field_id)
                quote_grounded = False
                if candidate.source_quote in text and fact is not None:
                    try:
                        quoted = (
                            facts if candidate.source_quote == text
                            else parse_conversational_transcript(
                                candidate.source_quote, pending_field=pending_field, allow_partial_conflicts=True,
                            ).facts
                        )
                        quote_grounded = any(
                            item.field_id == candidate.field_id and item.value == candidate.value
                            and (item.value_qualifier or "exact") == candidate.qualifier
                            for item in quoted
                        )
                    except ValueError:
                        quote_grounded = False
                if (
                    candidate.field_id in seen
                    or fact is None
                    or not quote_grounded
                    or candidate.value != fact.value
                    or candidate.qualifier != (fact.value_qualifier or "exact")
                    or (candidate.confidence is not None and not self.provider.supports_confidence)
                ):
                    invalid_candidates = True
                    continue
                seen.add(candidate.field_id)
                valid_candidates.append(candidate)
            if not valid_candidates:
                raise UnsupportedInterpretation("The proposed candidate is not grounded in the message.")
        else:
            valid_candidates = []
            invalid_candidates = False
        if not interpretation.candidates and not interpretation.requires_clarification:
            raise UnsupportedInterpretation("An empty interpretation requires clarification.")
        return InterpretedTurn(
            intent="correction" if correction else interpretation.intent,
            candidates=valid_candidates,
            requires_clarification=interpretation.requires_clarification or invalid_candidates,
            clarification_reason="ambiguous" if invalid_candidates else interpretation.clarification_reason,
            requires_review=bool(valid_candidates),
            prior_message_ids=prior_ids,
        )

    async def process_message(
        self, access: ConversationAccess, text: str, *, expected_version: int,
        document_text: str | None = None, source_type: str = "typed_transcript",
        original_recognized_text: str | None = None,
        retry_of: str | None = None, expected_profile_version: int | None = None,
    ) -> ConversationResult:
        if not isinstance(source_type, str) or source_type not in CONVERSATION_SOURCE_TYPES:
            raise ValueError("Invalid conversation input source.")
        if original_recognized_text is not None and (
            source_type in {"typed_transcript", "quick_reply"} or not isinstance(original_recognized_text, str)
            or not original_recognized_text.strip() or len(original_recognized_text) > 4000
        ):
            raise ValueError("Invalid original speech transcript.")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("A non-empty message of at most 4000 characters is required.")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("A non-negative conversation version is required.")
        if expected_profile_version is not None and (
            type(expected_profile_version) is not int or expected_profile_version < 1
        ):
            raise ValueError("A positive profile version is required.")
        if document_text is not None and (not isinstance(document_text, str) or len(document_text) > 4000):
            raise ValueError("Document context must be text of at most 4000 characters.")
        history = self.repository.read_conversation(access)
        if history["version"] != expected_version:
            raise ConversationVersionConflictError("Conversation changed; reload before adding a message.")
        profile = self.repository.load_latest(access.profile_id)
        if profile is None:
            raise ValueError("The conversation profile no longer exists.")
        if expected_profile_version is not None and profile.profile_version != expected_profile_version:
            raise ProfileVersionConflictError(access.profile_id, expected_profile_version, profile.profile_version)
        pending_field = self.repository.conversation_pending_field(access, expected_version)
        details = {"provider": self.provider.provider_id, "model": self.provider.model_id}
        with MeasuredOperation(self.repository, "conversation_interpretation", details) as operation:
            result: InterpretedTurn | None = None
            error: str | None = None
            try:
                reply = await asyncio.wait_for(
                    self.provider.interpret(text, document_text), timeout=self.timeout_seconds
                )
                if type(self.provider) is FakeConversationProvider and self.provider.scenario == "normal" \
                        and not has_correction(text):
                    reply = await asyncio.wait_for(
                        self.provider.interpret_dialogue(text, pending_field=pending_field),
                        timeout=self.timeout_seconds,
                    )
                for name, count in (("input_tokens", reply.input_tokens), ("output_tokens", reply.output_tokens)):
                    if count is not None:
                        if type(count) is not int or count < 0:
                            raise ValueError("Invalid provider usage metadata.")
                        operation.details[name] = count
                try:
                    if not isinstance(reply.content, str) or len(reply.content) > 32768:
                        raise MalformedProviderOutput("Provider response is invalid or too large.")
                    payload = json.loads(
                        reply.content, object_pairs_hook=_json_object, parse_constant=_invalid_constant
                    )
                except (json.JSONDecodeError, TypeError) as exc:
                    raise MalformedProviderOutput from exc
                interpretation = _validate_provider_payload(payload)
                result = self._validate(interpretation, text, history, pending_field)
                if result.intent == "unsupported":
                    if result.candidates:
                        result = result.model_copy(update={"intent": "provide_facts"})
                    else:
                        error = "unsupported"
            except TimeoutError:
                error = "timeout"
            except ProviderUnavailable:
                error = "provider_unavailable"
            except MalformedProviderOutput:
                error = "malformed_output"
            except ValidationError:
                error = "schema_validation"
            except UnsupportedInterpretation:
                error = "unsupported"
            except Exception as exc:
                logger.error("Conversation interpretation internal failure: %s", type(exc).__name__)
                error = "internal_failure"
            cancel_intent = bool(re.fullmatch(
                r"\s*(?:please\s+)?cancel\s+(?:the\s+|my\s+)?correction\s*[.!]?\s*",
                text, re.I,
            ))
            own_intents = [
                item for item in profile.pending_correction_intents if item.owner_id == access.owner_id
            ]
            identify_intent = bool(
                own_intents and not has_correction(text) and correction_target_reply(text)
            )
            why_turnover = bool(re.fullmatch(
                r"\s*why\s+do\s+you\s+need\s+(?:my|our|the)\s+(?:exact\s+)?"
                r"(?:annual\s+)?turnover\s*\??\s*", text, re.I,
            ))
            if error == "unsupported" and (why_turnover or (own_intents and (cancel_intent or identify_intent))):
                error = None
                result = InterpretedTurn(
                    intent="clarification", candidates=[], requires_clarification=False,
                    clarification_reason=None, requires_review=False, prior_message_ids=[],
                )
            if error:
                result = None
                operation.mark_failed()
            if result and result.requires_clarification and has_correction(text):
                leading_lines = []
                for line in re.split(r"[\r\n]+|(?<=[.!?;])\s+", text):
                    if has_correction(line):
                        marker = CORRECTION_INLINE.search(line)
                        if marker and marker.start():
                            leading_lines.append(line[:marker.start()].rstrip())
                        break
                    leading_lines.append(line)
                if leading_lines:
                    leading_text = "\n".join(leading_lines)
                    try:
                        earlier = parse_typed_transcript(leading_text)
                    except ValueError:
                        earlier = []
                    if len(earlier) == 1 and earlier[0].field_id == "annual_turnover":
                        fact = earlier[0]
                        result = result.model_copy(update={"earlier_candidates": [
                            InterpretationCandidate(
                                field_id="annual_turnover", value=fact.value,
                                qualifier=fact.value_qualifier or "exact", source_quote=leading_text,
                            )
                        ]})
            operation.details["outcome"] = error or "success"
            record = {
                "ok": error is None,
                "error": error,
                "interpretation": result.model_dump(mode="json") if result else None,
            }
            candidates = result.candidates if result else []
            clarification_question = None
            if result and result.requires_clarification and not has_correction(text):
                clarification_question = parse_conversational_transcript(
                    text, pending_field=pending_field, allow_partial_conflicts=True,
                ).clarification_question
            if why_turnover:
                response_text = (
                    "Turnover is one business fact that the deterministic rules may need; "
                    "an exact amount avoids treating an estimate as confirmed."
                )
                next_field = pending_field
            elif cancel_intent and own_intents:
                response_text, next_field = "The unidentified correction was cancelled.", None
            elif identify_intent:
                response_text, next_field = "The identified fact needs correction review.", None
            elif has_correction(text):
                response_text = (
                    "The correction requires review." if len(correction_target_fields(text)) == 1
                    else "Which information would you like to correct?"
                )
                next_field = None
            elif clarification_question:
                response_text, next_field = clarification_question, None
            elif any(c.field_id == "annual_turnover" and c.qualifier == "approximate" for c in candidates):
                response_text, next_field = "Please provide the exact annual turnover.", "annual_turnover"
            elif any(c.field_id == "annual_turnover" for c in candidates):
                if profile.confirmed_value("business_constitution")[0]:
                    response_text, next_field = "I've recorded what you shared.", None
                else:
                    response_text, next_field = "What is the legal constitution of your business?", "business_constitution"
            elif any(c.field_id == "business_constitution" for c in candidates):
                candidate = next(c for c in candidates if c.field_id == "business_constitution")
                confirmed, value = profile.confirmed_value("business_constitution")
                if confirmed and fact_values_equivalent("business_constitution", value, candidate.value):
                    response_text = "This matches the business constitution already confirmed."
                else:
                    response_text = "Please review the proposed constitution."
                next_field = None
            elif candidates:
                if profile.confirmed_value("annual_turnover")[0]:
                    response_text, next_field = "I've recorded what you shared.", None
                else:
                    response_text, next_field = "What is your annual turnover?", "annual_turnover"
            elif error:
                response_text, next_field = "I could not interpret that. Please clarify.", pending_field
            else:
                response_text, next_field = "Please clarify your response.", pending_field
            if result and result.requires_clarification and candidates and not clarification_question:
                response_text = "Some information needs clarification. " + response_text
            if any(
                (old := profile.facts.get(candidate.field_id)) is not None
                and old.value is not None and old.status is not FactStatus.REJECTED
                and not fact_values_equivalent(
                    candidate.field_id, old.value, candidate.value,
                    left_qualifier=old.value_qualifier, right_qualifier=candidate.qualifier,
                )
                for candidate in candidates
            ):
                response_text = "A proposed value conflicts with earlier information and needs review. " + response_text
            record["dialogue"] = {"pending_field": next_field, "response_text": response_text}
            correction: dict[str, object] | None = None
            prior = [
                item for item in history["messages"]
                if item["interpretation"].get("ok")
                and item["interpretation"].get("interpretation", {}).get("candidates")
            ]
            prior_candidates = (
                prior[-1]["interpretation"]["interpretation"]["candidates"] if prior else []
            )
            annual_candidate = next(
                (item for item in (result.candidates if result else [])
                 if item.field_id == "annual_turnover"), None,
            )
            prior_annual = (
                prior_candidates[0] if len(prior_candidates) == 1
                and prior_candidates[0].get("field_id") == "annual_turnover" else None
            )
            mentioned_fields = correction_target_fields(text) if has_correction(text) else set()
            last_turn_candidates = []
            last_user = next(
                (item for item in reversed(history["messages"]) if item.get("role") != "assistant"), None,
            )
            if last_user:
                last_record = last_user["interpretation"]
                if last_record.get("ok"):
                    last_turn_candidates = (last_record.get("interpretation") or {}).get("candidates", [])
            contextual_turnover = (
                len(last_turn_candidates) == 1
                and last_turn_candidates[0].get("field_id") == "annual_turnover"
                and not has_vague_correction_reference(text)
            )
            target = (
                next(iter(mentioned_fields)) if len(mentioned_fields) == 1
                else "annual_turnover" if not mentioned_fields and contextual_turnover
                else None
            ) if has_correction(text) else None
            if has_correction(text) and target is None:
                annual_candidate = None
                if result:
                    result = result.model_copy(update={
                        "candidates": [], "requires_review": False,
                        "requires_clarification": True, "clarification_reason": "ambiguous",
                    })
                    record["interpretation"] = result.model_dump(mode="json")
            elif target and target != "annual_turnover":
                annual_candidate = None
                value = parse_constitution_correction(text) if target == "business_constitution" else None
                if result:
                    candidates = [
                        InterpretationCandidate(
                            field_id="business_constitution", value=value, qualifier="exact",
                            source_quote=text,
                        )
                    ] if value is not None else []
                    result = result.model_copy(update={
                        "intent": "correction", "candidates": candidates,
                        "requires_review": bool(candidates), "requires_clarification": not candidates,
                        "clarification_reason": None if candidates else "incomplete_correction",
                        "prior_message_ids": [],
                    })
                    record["interpretation"] = result.model_dump(mode="json")
            contradictory_turn = bool(
                annual_candidate and prior_annual
                and (annual_candidate.value != prior_annual.get("value")
                     or annual_candidate.qualifier != prior_annual.get("qualifier"))
            )
            if contradictory_turn and result:
                result = result.model_copy(update={
                    "intent": "correction", "prior_message_ids": [prior[-1]["message_id"]],
                })
                record["interpretation"] = result.model_dump(mode="json")
            if annual_candidate or (has_correction(text) and target == "annual_turnover"):
                correction = {
                    "force": bool(has_correction(text) or contradictory_turn),
                }
                if annual_candidate:
                    correction.update({"value": annual_candidate.value,
                                       "qualifier": annual_candidate.qualifier})
            try:
                if target and target != "annual_turnover":
                    saved = self.repository.append_conversation_message(
                        access, expected_version, text, record, correction_field=target,
                        expected_profile_version=profile.profile_version, source_type=source_type,
                        original_recognized_text=original_recognized_text,
                        retry_of=retry_of,
                    )
                elif correction is None:
                    saved = self.repository.append_conversation_message(
                        access, expected_version, text, record,
                        expected_profile_version=profile.profile_version, source_type=source_type,
                        original_recognized_text=original_recognized_text,
                        retry_of=retry_of,
                    )
                else:
                    saved = self.repository.append_conversation_message(
                        access, expected_version, text, record, turnover_correction=correction,
                        expected_profile_version=profile.profile_version, source_type=source_type,
                        original_recognized_text=original_recognized_text,
                        retry_of=retry_of,
                    )
            except ConversationVersionConflictError:
                operation.details["outcome"] = "concurrent_update"
                operation.mark_failed()
                raise
            except ConversationAccessError:
                operation.details["outcome"] = "access_denied"
                operation.mark_failed()
                raise
            except sqlite3.Error:
                operation.details["outcome"] = "persistence_failure"
                operation.mark_failed()
                raise
            except Exception:
                operation.details["outcome"] = "internal_failure"
                operation.mark_failed()
                raise
        latest = self.repository.load_latest(access.profile_id)
        if latest is None:
            raise ValueError("The conversation profile no longer exists.")
        if saved.get("existing_correction"):
            response_text = "This correction already needs review. Review the existing correction."
            next_field = None
            record["existing_correction"] = True
        return ConversationResult(
            ok=error is None, message_id=saved["message_id"], version=saved["version"],
            profile_version=saved["profile_version"],
            interpretation=result, error=error,
            state="provider_error" if error and error != "unsupported" else "awaiting_clarification"
            if latest.pending_correction_intents or error == "unsupported"
            or (result and result.requires_clarification) else "awaiting_fact_review" if result and result.candidates
            else "awaiting_user_response",
            response_text=response_text, pending_field=next_field,
            pending_reviews=self._pending_reviews([
                *history["messages"], {"message_id": saved["message_id"], "interpretation": record},
            ], latest),
            correction_status="unidentified" if latest.pending_correction_intents else
            "pending_review" if any(f.pending_corrections for f in latest.facts.values()) else
            "conflict" if any(f.pending_transcript for f in latest.facts.values()) else "none",
            assessment_available=not bool(latest.pending_correction_intents),
            provider_error=error if error != "unsupported" else None,
        )
