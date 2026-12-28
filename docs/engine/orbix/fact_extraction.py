from __future__ import annotations

import math
import re
from decimal import Decimal, localcontext
from dataclasses import dataclass
from typing import Literal

from orbix.domain import BusinessFact, FactStatus

_SUPPORTED_FIELDS = {
    "business_name",
    "business_constitution",
    "premises_address",
    "operating_location",
    "business_activity",
    "product_description",
    "product_category",
    "annual_turnover",
    "production_capacity",
    "existing_fssai_status",
    "manufacturing_process",
}

_SMALL_NUMBERS = {
    name: value for value, name in enumerate((
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
        "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
        "sixteen", "seventeen", "eighteen", "nineteen",
    ))
}
_TENS = {
    name: value for value, name in (
        (20, "twenty"), (30, "thirty"), (40, "forty"), (50, "fifty"),
        (60, "sixty"), (70, "seventy"), (80, "eighty"), (90, "ninety"),
    )
}
_TURNOVER_PREFIX = re.compile(r"^\s*(?:(?:my|our|the)\s+)?(?:annual\s+)?(?:business\s+)?turnover\b", re.I)
CORRECTION_PREFIX = re.compile(
    r"^\s*(?:actually|correction|i meant|i mean|instead|rather|sorry|"
    r"no(?=\s*[,;:]|\s+it\b)|wrong|change|replace|update|"
    r"but\s+(?:it|the|my)|"
    r"(?:it|this|that|the\s+(?:previous|earlier)\s+value)\s+should\s+be|"
    r"(?:the\s+)?(?:previous|earlier)\s+(?:value|amount)\s+(?:was|is)\s+(?:wrong|incorrect))\b",
    re.I,
)
CORRECTION_INLINE = re.compile(
    r"\b(?:but\s+(?:it|the\s+(?:value|amount)|my\s+turnover)\s+(?:is|was|should\s+be)|"
    r"(?:it|the\s+(?:value|amount))\s+should\s+be|"
    r"(?:the\s+)?(?:previous|earlier)\s+(?:value|amount)\s+(?:was|is)\s+(?:wrong|incorrect))\b",
    re.I,
)
_CORRECTION_TARGETS = {
    "annual_turnover": r"(?:annual[_ ]?)?turnover",
    "business_constitution": (
        r"(?:(?:business[_ ]|legal[_ ])?constitution|legal[_ ]form|business[_ ]structure)"
    ),
    "business_name": r"business[_ ]name",
    "business_activity": r"business[_ ]activity",
    "premises_address": r"(?:premises[_ ])?address",
    "operating_location": r"(?:operating|business)[_ ]location",
    "product_description": r"product[_ ]description",
    "product_category": r"(?:product|food)[_ ]category",
    "manufacturing_process": r"manufacturing[_ ]process",
    "production_capacity": r"production[_ ]capacity",
    "existing_fssai_status": r"existing[_ ]fssai[_ ]status",
}
_FIELD_CORRECTION = re.compile(
    r"\b(?:" + "|".join(_CORRECTION_TARGETS.values()) +
    r")\b.{0,60}\b(?:was wrong|is wrong|was incorrect|is incorrect|should be)\b",
    re.I,
)
_UNPARSED_MONEY = re.compile(r"₹|\b(?:lakhs?|crores?|rupees?|inr|dollars?|usd|million)\b", re.I)
_TURNOVER_EXPRESSION = re.compile(
    r"^\s*(?:(?:my|our|the)\s+)?(?P<annual>annual\s+)?(?:business\s+)?turnover\s+(?:is|was)\s+"
    r"(?:(?P<qualifier>approximately|around|about|exactly)\s+)?"
    r"(?:(?P<currency>₹|rs\.?|inr)\s*)?"
    r"(?P<number>(?:[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3}|[0-9]+)(?:\.[0-9]+)?"
    r"|[a-z]+(?:[ -][a-z]+)*?)"
    r"(?:\s+(?P<unit>lakhs?|crores?))?"
    r"(?:\s+(?P<currency_suffix>rupees?|inr))?\s*\.?\s*$",
    re.I,
)
_CORRECTION_PREFIX_WITH_VALUE = re.compile(
    r"^\s*(?:actually|correction\s*:?|i meant|i mean|instead|rather|sorry|"
    r"no\s*[,;:]?\s*|wrong\s*[,;:]?\s*|change\s*[,;:]?\s*|replace\s*[,;:]?\s*|"
    r"update\s*[,;:]?\s*|but\s+|the\s+(?:previous|earlier)\s+(?:value|amount)\s+"
    r"(?:was|is)\s+(?:wrong|incorrect)\s*[,;:]?\s*|"
    r"(?:it|this|that)\s+should\s+be\s+)",
    re.I,
)
_CORRECTION_LEAD_IN = re.compile(
    r"^\s*(?:(?:it|that|this)\s+)?(?:is|was|should\s+be|to)\s+|"
    r"^\s*(?:the\s+)?(?:annual\s+)?turnover\s+(?:is|was|should\s+be)\s+",
    re.I,
)


@dataclass(frozen=True)
class TurnoverCorrection:
    original_utterance: str
    correction_utterance: str
    value: int | float | None
    qualifier: Literal["exact", "approximate"] | None
    ambiguous: bool


def analyze_turnover_correction(text: str) -> TurnoverCorrection | None:
    statements = re.finditer(r"[^\r\n.!?;]+", text)
    corrections: list[tuple[int, str, str]] = []
    for match in statements:
        statement = match.group()
        inline = CORRECTION_INLINE.search(statement)
        prefix = _CORRECTION_PREFIX_WITH_VALUE.match(statement)
        if prefix and (inline is None or prefix.start() <= inline.start()):
            marker_index = match.start() + prefix.start()
            corrections.append((marker_index, statement, statement[prefix.end():]))
        elif inline:
            marker_index = match.start() + inline.start()
            corrections.append((marker_index, text[marker_index:], statement[inline.end():]))
    if not corrections:
        return None
    if len(corrections) != 1:
        first_index = corrections[0][0]
        original = text[:first_index].strip(" \r\n,;.")
        return TurnoverCorrection(original, text[first_index:].strip(), None, None, True)

    marker_index, correction_utterance, remainder = corrections[0]
    original = text[:marker_index].strip(" \r\n,;.")
    remainder = remainder.strip(" \t,;:")
    remainder = _CORRECTION_LEAD_IN.sub("", remainder, count=1).strip(" \t,;.")
    value: int | float | None = None
    qualifier: Literal["exact", "approximate"] | None = None
    if remainder:
        try:
            explicit_currency = re.fullmatch(
                r"(?:₹|rs\.?|inr)\s*([0-9]+(?:\.[0-9]{1,2})?)",
                remainder, re.I,
            )
            explicit_field = re.fullmatch(
                r"annual_turnover\s*:\s*([0-9]+(?:\.[0-9]{1,2})?)",
                remainder, re.I,
            )
            if explicit_currency or explicit_field:
                raw_amount = (explicit_currency or explicit_field).group(1)
                value = parse_annual_turnover(raw_amount)
                qualifier = "exact"
            else:
                value, qualifier = _parse_turnover_expression(f"My turnover is {remainder}")
        except ValueError:
            pass
    return TurnoverCorrection(original, correction_utterance.strip(), value, qualifier, False)


def has_correction(text: str) -> bool:
    statements = re.split(r"[\r\n]+|(?<=[.!?;])\s+", text)
    return any(CORRECTION_PREFIX.match(statement) or CORRECTION_INLINE.search(statement)
               or _FIELD_CORRECTION.search(statement)
               for statement in statements)


def correction_target_fields(text: str) -> set[str]:
    return {
        field_id for field_id, pattern in _CORRECTION_TARGETS.items()
        if re.search(r"\b" + pattern + r"\b", text, re.I)
    }


def correction_target_reply(text: str) -> str | None:
    matches = [
        field_id for field_id, pattern in _CORRECTION_TARGETS.items()
        if re.fullmatch(r"\s*(?:(?:the|my|our)\s+)?" + pattern + r"\s*[.!]?\s*", text, re.I)
    ]
    return matches[0] if len(matches) == 1 else None


def has_vague_correction_reference(text: str) -> bool:
    return bool(re.search(r"\b(?:that|this|the)\s+(?:information|data|detail|fact)\b", text, re.I))


def parse_constitution_correction(text: str) -> str | None:
    if not has_correction(text) or correction_target_fields(text) != {"business_constitution"}:
        return None
    match = re.fullmatch(
        r"\s*(?:(?:actually|correction|i meant|i mean|no|sorry)\s*[,;:]?\s*)?"
        r"(?:(?:the|my|our)\s+)?"
        r"(?:(?:(?:business|legal)\s+)?constitution|legal\s+form|business\s+structure)"
        r"\s+(?:is|should be)\s+(?:an?\s+)?"
        r"(LLP|limited liability partnership|private limited company|partnership|sole proprietorship)"
        r"\s*[.!]?\s*",
        text, re.I,
    )
    return match.group(1) if match else None


def _written_number(text: str) -> int:
    words = text.lower().replace("-", " ").split()
    total = 0
    if len(words) >= 2 and words[0] in _SMALL_NUMBERS and words[1] == "hundred":
        hundreds = _SMALL_NUMBERS[words[0]]
        if not 1 <= hundreds <= 9:
            raise ValueError("Unsupported written turnover amount.")
        total = hundreds * 100
        words = words[2:]
        if words and words[0] == "and":
            words = words[1:]
            if not words:
                raise ValueError("Unsupported written turnover amount.")
    if not words:
        return total
    if len(words) == 1 and words[0] in _SMALL_NUMBERS:
        return total + _SMALL_NUMBERS[words[0]]
    if words[0] in _TENS and (
        len(words) == 1
        or (len(words) == 2 and words[1] in _SMALL_NUMBERS and 1 <= _SMALL_NUMBERS[words[1]] <= 9)
    ):
        return total + _TENS[words[0]] + (_SMALL_NUMBERS[words[1]] if len(words) == 2 else 0)
    raise ValueError("Unsupported written turnover amount.")


def _parse_turnover_expression(text: str) -> tuple[int | float, Literal["exact", "approximate"]]:
    match = _TURNOVER_EXPRESSION.fullmatch(text)
    if match is None or len(text) > 240:
        raise ValueError(
            "Use one unambiguous INR turnover amount; other currencies and units are unsupported."
        )
    number = match.group("number")
    unit = match.group("unit")
    if not unit:
        if not number[0].isdigit() or not (
            match.group("annual") or match.group("currency") or match.group("currency_suffix")
        ):
            raise ValueError("Specify annual turnover in rupees or use lakh or crore.")
        if "." in number and len(number.rsplit(".", 1)[1]) > 2:
            raise ValueError("Turnover cannot include fractions smaller than one paisa.")
    with localcontext() as context:
        context.prec = 500
        amount = Decimal(number.replace(",", "")) if number[0].isdigit() else Decimal(_written_number(number))
        if unit:
            amount *= 100_000 if unit.lower().startswith("lakh") else 10_000_000
        if amount * 100 != (amount * 100).to_integral_value():
            raise ValueError("Turnover cannot include fractions smaller than one paisa.")
        if amount == amount.to_integral_value():
            value: int | float = int(amount)
        else:
            value = float(amount)
            if not math.isfinite(value) or Decimal(str(value)) != amount:
                raise ValueError("Turnover amount cannot be represented accurately.")
    qualifier = match.group("qualifier")
    return value, "approximate" if qualifier and qualifier.lower() != "exactly" else "exact"


def parse_annual_turnover(value: object) -> int | float:
    if isinstance(value, str):
        text = value.strip()
        if len(text) <= 240 and re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", text):
            return float(text) if "." in text else int(text)
    elif isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    elif isinstance(value, float) and math.isfinite(value) and value >= 0:
        return value
    raise ValueError(
        "Enter annual_turnover as a non-negative number in rupees, without commas or words."
    )


def fact_values_equivalent(
    field_id: str, left: object, right: object, *,
    left_qualifier: str | None = None, right_qualifier: str | None = None,
) -> bool:
    if (left_qualifier or "exact") != (right_qualifier or "exact"):
        return False
    if field_id == "annual_turnover":
        try:
            return parse_annual_turnover(left) == parse_annual_turnover(right)
        except ValueError:
            return False
    return type(left) is type(right) and left == right


def parse_typed_transcript(
    text: str,
    *,
    source_type: Literal[
        "typed_transcript", "browser_speech_transcript", "edited_browser_speech_transcript"
    ] = "typed_transcript",
) -> list[BusinessFact]:
    """Parse supported transcript lines as unconfirmed candidates, never as decisions."""
    if has_correction(text):
        raise ValueError("A correction requires contextual review; it cannot be ignored or applied automatically.")
    facts: list[BusinessFact] = []
    for line in text.splitlines():
        match = re.match(r"^\s*([a-z][a-z0-9_]{1,63})\s*:\s*(.*?)\s*$", line, re.I)
        if match is None:
            if not _TURNOVER_PREFIX.match(line):
                if _UNPARSED_MONEY.search(line):
                    raise ValueError("Unsupported monetary expression; provide one explicit turnover amount.")
                continue
            field_id = "annual_turnover"
            value, qualifier = _parse_turnover_expression(line)
            extraction_method = "english_turnover_expression"
        else:
            field_id = match.group(1).lower()
            if field_id not in _SUPPORTED_FIELDS:
                continue
            text_value = match.group(2).strip()
            if not text_value or len(text_value) > 240:
                raise ValueError(f"Enter a non-empty value of at most 240 characters for {field_id}.")
            value = text_value
            qualifier = None
            if field_id == "annual_turnover":
                if re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", text_value):
                    value = parse_annual_turnover(text_value)
                    qualifier = "exact"
                else:
                    value, qualifier = _parse_turnover_expression(f"My turnover is {text_value}")
            extraction_method = "explicit_field_value"
        if field_id == "annual_turnover" and any(fact.field_id == field_id for fact in facts):
            raise ValueError("Provide only one turnover amount at a time.")
        facts.append(
            BusinessFact(
                field_id=field_id,
                value=value,
                value_qualifier=qualifier,
                status=FactStatus.EXTRACTED,
                source_type=source_type,
                source_utterance=line,
                extraction_method=extraction_method,
                requires_confirmation=True,
            )
        )
    return facts


@dataclass(frozen=True)
class ConversationalExtraction:
    facts: list[BusinessFact]
    unsupported: bool = False
    ambiguous_fields: tuple[str, ...] = ()
    clarification_question: str | None = None


def parse_conversational_transcript(
    text: str, *, pending_field: str | None = None, allow_partial_conflicts: bool = False,
) -> ConversationalExtraction:
    """Recognize a bounded set of English statements without inferring regulatory facts."""
    if has_correction(text):
        raise ValueError("Corrections require the existing correction review workflow.")
    if pending_field not in {None, "annual_turnover", "business_constitution"}:
        raise ValueError("Unsupported follow-up field.")
    clauses = re.split(
        r"[\r\n;]+|(?<=[.!?])\s+|,\s+(?=(?:our|my|we|the)\b)"
        r"|\s+and\s+(?=(?:our|my|we|the)\b)",
        text.strip(), flags=re.I,
    )
    facts: list[BusinessFact] = []
    unsupported = False
    invalid_turnover = False
    clarification_question = None

    def add(
        field_id: str, value: str | int | float, quote: str,
        qualifier: Literal["exact", "approximate"] | None = None,
    ) -> None:
        facts.append(BusinessFact(
            field_id=field_id, value=value, value_qualifier=qualifier,
            status=FactStatus.EXTRACTED, source_type="typed_transcript",
            source_utterance=quote, extraction_method="english_conversation_pattern",
            requires_confirmation=True,
        ))

    for raw in clauses:
        clause = raw.strip().rstrip(".!?").strip()
        if not clause:
            continue
        manufacture = re.fullmatch(
            r"(?:we|i|our business|my company|our company)\s+"
            r"(manufacture|manufactures|make|makes|produce|produces)\s+"
            r"([A-Za-z][A-Za-z0-9 ,&'-]{0,160})",
            clause, re.I,
        )
        constitution = re.fullmatch(
            r"(?:(?:our|my|the)\s+(?:business\s+)?(?:legal\s+)?constitution\s+is\s+"
            r"|(?:we|our business)\s+(?:are|is)\s+(?:an?\s+)?|(?:it|this)\s+is\s+(?:an?\s+)?)"
            r"(LLP|limited liability partnership|private limited company|partnership|sole proprietorship)",
            clause, re.I,
        )
        name = re.fullmatch(
            r"(?:my|our)\s+business\s+(?:is called|is named|name is)\s+"
            r"([A-Za-z][A-Za-z0-9 &'.,-]{0,160})", clause, re.I,
        )
        turnover = re.fullmatch(
            r"(?:(?:my|our|the)\s+)?(?:annual\s+)?(?:business\s+)?turnover\s+(?:is|was)(?:\s+.*)?",
            clause, re.I,
        )
        introduction = re.fullmatch(
            r"(?:i|we)\s+(?:run|own|operate|have)\s+an?\s+(?:small\s+)?"
            r"(?P<kind>(?:(?:food|textile|garment)\s+)?manufacturing\s+business|"
            r"(?:garment|textile)\s+factory|food\s+processing\s+unit|bakery)"
            r"\s+in\s+(?P<location>[A-Za-z]+(?:[ -][A-Za-z]+){0,4})",
            clause, re.I,
        )
        location = re.fullmatch(
            r"(?:we|i)\s+operate\s+in\s+([A-Za-z][A-Za-z -]{0,80})", clause, re.I,
        )
        vague_business = re.fullmatch(
            r"(?:i|we)\s+(?:have|run|own|operate)\s+an?\s+(?:small\s+)?business", clause, re.I,
        )
        vague_location = re.fullmatch(
            r"(?:my|our|the)\s+business\s+is\s+in\s+maharashtra", clause, re.I,
        )
        if introduction and not re.search(r"\b(?:or|and)\b", introduction.group("location"), re.I):
            kind = introduction.group("kind").lower()
            activity = "bakery" if kind == "bakery" else (
                "food processing" if kind == "food processing unit" else "manufacture"
            )
            add("business_activity", activity, clause)
            add("operating_location", introduction.group("location").strip(), clause)
        elif vague_business:
            clarification_question = clarification_question or "What kind of business do you run?"
        elif vague_location:
            clarification_question = clarification_question or "Which city or town does your business operate in?"
        elif location:
            add("operating_location", location.group(1).strip(), clause)
        elif manufacture:
            add("business_activity", "manufacture", clause)
            add("product_description", manufacture.group(2).strip(), clause)
            if manufacture.group(2).strip().lower() in {"products", "goods", "things"}:
                clarification_question = clarification_question or "What products do you make?"
        elif constitution and (
            not re.match(r"^(?:it|this)\b", clause, re.I)
            or pending_field == "business_constitution"
        ):
            add("business_constitution", constitution.group(1), clause)
        elif name:
            add("business_name", name.group(1).strip(), clause)
        elif turnover or (pending_field == "annual_turnover" and len(clauses) == 1):
            try:
                value, qualifier = _parse_turnover_expression(
                    clause if turnover else f"My turnover is {clause}"
                )
            except ValueError:
                unsupported = True
                if turnover:
                    invalid_turnover = True
            else:
                add("annual_turnover", value, clause, qualifier)
        else:
            try:
                explicit = parse_typed_transcript(clause)
            except ValueError:
                explicit = []
            if explicit:
                facts.extend(explicit)
            else:
                unsupported = True
                if _UNPARSED_MONEY.search(clause) or re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?", clause):
                    invalid_turnover = True
    unique: dict[str, BusinessFact] = {}
    ambiguous: set[str] = (
        {"annual_turnover"}
        if invalid_turnover and any(fact.field_id == "annual_turnover" for fact in facts)
        else set()
    )
    for fact in facts:
        if fact.field_id in ambiguous:
            continue
        existing = unique.get(fact.field_id)
        if existing and not fact_values_equivalent(
            fact.field_id, existing.value, fact.value,
            left_qualifier=existing.value_qualifier, right_qualifier=fact.value_qualifier,
        ):
            unique.pop(fact.field_id)
            ambiguous.add(fact.field_id)
            unsupported = True
            continue
        if existing is None:
            unique[fact.field_id] = fact
    if ambiguous and not allow_partial_conflicts:
        raise ValueError("Multiple values for the same field require clarification.")
    return ConversationalExtraction(
        facts=list(unique.values()), unsupported=unsupported, ambiguous_fields=tuple(sorted(ambiguous)),
        clarification_question=clarification_question,
    )
