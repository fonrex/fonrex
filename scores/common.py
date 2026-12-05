"""What a score gives: its value, its components, and why it is ``null`` when it is.

A score is given only when every component is measured: a Piotroski score of the
criteria that could be read would read as a low score, not as an incomplete one. A
missing component makes the score ``None`` with ``missing_components``, and each
component keeps its own value or reason. A model estimated on non-financial companies is
not applied to a bank or an insurer (``financial_company``) or to a balance sheet without
current and non-current totals (``unclassified_balance_sheet``): there the score has no
components.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from ratios.inputs import ONE, ZERO, Measure, Operands, YearInputs
from ratios.reasons import Reason

INDEX = "index"


@dataclass(frozen=True)
class Score:
    """A score of one fiscal year."""

    model: str
    value: Decimal | None
    reason: Reason | None
    components: Mapping[str, Measure] = field(default_factory=dict)
    #: The zone of the value between the cut-offs of the model, when it has some.
    zone: str | None = None
    #: The probability the value stands for, when the model gives one (Ohlson).
    probability: Decimal | None = None
    #: What the reader needs to read the value (a scale, the cut-offs).
    notes: tuple[str, ...] = ()


def not_applicable(model: str, year: YearInputs, *, needs_classified: bool = True) -> Score | None:
    """The score of a company the model does not describe, or ``None`` when it applies."""
    if year.financial_company:
        return Score(model, None, Reason.FINANCIAL_COMPANY)
    if needs_classified and year.classified_balance_sheet is False:
        return Score(model, None, Reason.UNCLASSIFIED_BALANCE_SHEET)
    return None


def combine(
    model: str,
    components: Mapping[str, Measure],
    compute: Callable[[Mapping[str, Decimal]], Decimal],
    *,
    notes: tuple[str, ...] = (),
) -> tuple[Score, Decimal | None]:
    """The score of its components, or ``None`` with ``missing_components``."""
    if any(measure.value is None for measure in components.values()):
        return Score(model, None, Reason.MISSING_COMPONENTS, components, notes=notes), None
    known = {key: measure.value for key, measure in components.items() if measure.value is not None}
    value = compute(known)
    return Score(model, value, None, components, notes=notes), value


def zone(value: Decimal, cut_offs: tuple[Decimal, Decimal], names: tuple[str, str, str]) -> str:
    """Below the first cut-off, the first name; from the second, the last; else the middle."""
    low, high = cut_offs
    if value < low:
        return names[0]
    if value >= high:
        return names[2]
    return names[1]


def flag(operands: Operands, condition: bool | None) -> Measure:
    """A criterion worth 1 or 0, or ``None`` with the reason the operands hold."""
    if condition is None:
        return operands.result(None)
    return operands.result(ONE if condition else ZERO)


def greater(first: Decimal | None, second: Decimal | None) -> bool | None:
    if first is None or second is None:
        return None
    return first > second
