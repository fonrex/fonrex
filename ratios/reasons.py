"""Why a ratio or a score is ``null``: a closed list, the same words in every answer."""

from __future__ import annotations

from enum import StrEnum


class Reason(StrEnum):
    """The reason of a figure that cannot be measured, as written in the JSON answers."""

    #: The balance sheet is not presented as current and non-current (a bank, an insurer,
    #: a presentation by liquidity): its current assets and liabilities do not exist.
    UNCLASSIFIED_BALANCE_SHEET = "unclassified_balance_sheet"
    #: A line the formula needs is in none of the sources of the fiscal year.
    LINE_NOT_PUBLISHED = "line_not_published"
    #: A line of the formula is read from another concept than the year before.
    CONCEPT_CHANGED = "concept_changed"
    #: An average or a change needs the fiscal year before, which is not there.
    NO_PREVIOUS_YEAR = "no_previous_year"
    #: The denominator is zero.
    ZERO_DENOMINATOR = "zero_denominator"
    #: A tax rate of a year with a loss (or nothing) before tax means nothing.
    NON_POSITIVE_INCOME_BEFORE_TAX = "non_positive_income_before_tax"
    #: A logarithm of an amount that is not positive, or a payout ratio of a loss.
    NON_POSITIVE_AMOUNT = "non_positive_amount"
    #: A price to earnings to growth of earnings that do not grow, or that start from a loss.
    NON_POSITIVE_GROWTH = "non_positive_growth"
    #: No traded close within the days allowed before the fiscal year end.
    NO_PRICE = "no_price"
    #: No exchange rate to put the price or the amounts in the currency needed.
    NO_FX_RATE = "no_fx_rate"
    #: The number of shares jumps between two years as a share split does: the price,
    #: adjusted for the split, does not match the number of shares of the older years.
    SHARE_SPLIT_SUSPECTED = "share_split_suspected"
    #: No number of shares for the fiscal year.
    NO_SHARES = "no_shares"
    #: The model was estimated on non-financial companies: it says nothing of a bank.
    FINANCIAL_COMPANY = "financial_company"
    #: A score whose components are not all measured.
    MISSING_COMPONENTS = "missing_components"
    #: Inputs in two currencies that cannot be converted.
    CURRENCY_MISMATCH = "currency_mismatch"
    #: An estimate stored without its currency (before migration 033): never guessed.
    CURRENCY_UNKNOWN = "currency_unknown"
