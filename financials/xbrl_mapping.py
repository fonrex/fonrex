"""From the XBRL facts of the SEC to annual financial statements.

The SEC publishes, for a company, every fact of its filings
(``companyfacts``): a concept (``us-gaap:Revenues``), a unit (``USD``), a
period and a value, with the filing it comes from. A figure of the statements
is not one concept:

* **several concepts for one figure.** Revenue is ``Revenues`` at JPMorgan,
  ``RevenueFromContractWithCustomerExcludingAssessedTax`` at Apple, ``Revenue``
  (IFRS) at SAP and ``RevenueFromSaleOfGoods`` at Novartis. Each column lists
  its concepts in order; for each year the first one published is taken.
* **one fact, several filings.** A 10-K repeats the two previous years, and may
  restate them. One value per period is kept: the one of the latest filing.
* **the length of the period, not the form.** A 10-Q also gives nine months
  from the start of the year. A fiscal year is a period of 350 to 380 days
  filed in an annual report; a balance is a fact at a date (0 days).
* **one currency.** A foreign filer may give a few figures twice, in its
  currency and in US dollars. The figures of a year are read in the currency
  of the latest annual report, never mixed.

Values are kept as the SEC publishes them: payments (capex, dividends,
repurchases) are positive amounts, flows may be negative. A figure the company
does not publish (a bank has no operating income) stays ``None``: a bank or an
insurer has an unclassified balance sheet, so its current assets and liabilities
stay ``None`` too, never zero, and ``FiscalYear.classified_balance_sheet`` tells
such a balance sheet from a line the company did not tag. Only published facts are
read: a figure the company does not tag (the income before tax of Airbus) is never
computed here. ``COMPONENTS`` are read the same way: published parts (the borrowings, the
lease liabilities, the selling and the administrative expenses...) from which the ratios
derive a figure, and the minority interests, none of them a column of the statements.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

US_GAAP = "us-gaap"
IFRS = "ifrs-full"
TAXONOMIES = (US_GAAP, IFRS)

# Forms of the annual reports: domestic (10-K), foreign (20-F), Canadian (40-F), amended.
ANNUAL_FORMS = frozenset({"10-K", "10-K/A", "10-KT", "20-F", "20-F/A", "40-F", "40-F/A"})
FISCAL_YEAR_DAYS = (350, 380)

# The accession number of a filing of the SEC: "0000320193-25-000079".
_ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")

MONEY = "money"
PER_SHARE = "per_share"
SHARES = "shares"


@dataclass(frozen=True)
class Column:
    """A column of ``financial_statements`` (or a part of ``COMPONENTS``) and the concepts
    that can fill it, in order."""

    name: str
    statement: str  # "income" | "balance" | "cashflow"
    kind: str  # MONEY | PER_SHARE | SHARES
    concepts: tuple[tuple[str, str], ...]

    @property
    def instant(self) -> bool:
        """A balance sheet figure is a fact at a date; the others cover the year."""
        return self.statement == "balance"


def _column(name: str, statement: str, gaap: tuple, ifrs: tuple, kind: str = MONEY) -> Column:
    return Column(
        name,
        statement,
        kind,
        tuple((US_GAAP, concept) for concept in gaap) + tuple((IFRS, concept) for concept in ifrs),
    )


COLUMNS: tuple[Column, ...] = (
    # Income statement
    _column(
        "revenue",
        "income",
        (
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
            "RevenuesNetOfInterestExpense",
        ),
        # IFRS 15 revenue is tagged either way: Airbus and Novo Nordisk use "Revenue",
        # TotalEnergies and Pernod Ricard "RevenueFromContractsWithCustomers".
        ("Revenue", "RevenueFromContractsWithCustomers", "RevenueFromSaleOfGoods"),
    ),
    _column("gross_profit", "income", ("GrossProfit",), ("GrossProfit",)),
    _column(
        "operating_income",
        "income",
        ("OperatingIncomeLoss",),
        ("ProfitLossFromOperatingActivities",),
    ),
    # A company without minority interests may tag only the profit of the group
    # (Novo Nordisk): it is then the profit of the owners of the parent.
    _column(
        "net_income",
        "income",
        ("NetIncomeLoss",),
        ("ProfitLossAttributableToOwnersOfParent", "ProfitLoss"),
    ),
    _column(
        "eps_basic", "income", ("EarningsPerShareBasic",), ("BasicEarningsLossPerShare",), PER_SHARE
    ),
    _column(
        "eps_diluted",
        "income",
        ("EarningsPerShareDiluted",),
        ("DilutedEarningsLossPerShare",),
        PER_SHARE,
    ),
    _column(
        "shares_basic",
        "income",
        ("WeightedAverageNumberOfSharesOutstandingBasic",),
        ("WeightedAverageShares",),
        SHARES,
    ),
    _column(
        "shares_diluted",
        "income",
        ("WeightedAverageNumberOfDilutedSharesOutstanding",),
        ("AdjustedWeightedAverageShares",),
        SHARES,
    ),
    _column(
        "rd_expense",
        "income",
        ("ResearchAndDevelopmentExpense",),
        ("ResearchAndDevelopmentExpense",),
    ),
    _column(
        "sga_expense",
        "income",
        ("SellingGeneralAndAdministrativeExpense",),
        ("SellingGeneralAndAdministrativeExpense",),
    ),
    _column(
        "interest_expense",
        "income",
        ("InterestExpense", "InterestExpenseNonoperating"),
        ("InterestExpense", "FinanceCosts"),
    ),
    _column(
        "tax_provision",
        "income",
        ("IncomeTaxExpenseBenefit",),
        ("IncomeTaxExpenseContinuingOperations",),
    ),
    # Continuing operations, before tax. US GAAP has two totals: with the share of
    # the profit of the equity-method investees (first), then without it.
    _column(
        "income_before_tax",
        "income",
        (
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFrom"
            "EquityMethodInvestments",
        ),
        ("ProfitLossBeforeTax",),
    ),
    # Balance sheet
    _column("total_assets", "balance", ("Assets",), ("Assets",)),
    _column("total_liabilities", "balance", ("Liabilities",), ("Liabilities",)),
    _column(
        "total_equity",
        "balance",
        ("StockholdersEquity",),
        ("EquityAttributableToOwnersOfParent", "Equity"),
    ),
    _column(
        "cash_and_equivalents",
        "balance",
        ("CashAndCashEquivalentsAtCarryingValue",),
        ("CashAndCashEquivalents",),
    ),
    _column(
        "short_term_investments",
        "balance",
        ("ShortTermInvestments", "MarketableSecuritiesCurrent"),
        ("CurrentInvestments",),
    ),
    # The receivables from customers first (days sales outstanding), as for the
    # payables: TotalEnergies, Novo Nordisk and Airbus tag only them. The wider
    # trade and other receivables (Pernod Ricard) only without them. US GAAP: the
    # same receivables tagged without "current" (equal to the current ones for two
    # listed filers in three that tag both), then the receivables with the other
    # current receivables; never the loans and notes (a lender's book).
    _column(
        "accounts_receivable",
        "balance",
        ("AccountsReceivableNetCurrent", "AccountsReceivableNet", "ReceivablesNetCurrent"),
        ("CurrentTradeReceivables", "TradeAndOtherCurrentReceivables"),
    ),
    _column("inventory", "balance", ("InventoryNet",), ("Inventories",)),
    _column("goodwill", "balance", ("Goodwill",), ("Goodwill",)),
    _column(
        "intangible_assets",
        "balance",
        ("IntangibleAssetsNetExcludingGoodwill",),
        ("IntangibleAssetsOtherThanGoodwill",),
    ),
    # Without the debt alone, the debt with the finance leases, as for the net PPE:
    # between 0.91 and 1.16 times the debt alone for eight listed filers in ten that
    # tag both.
    _column(
        "long_term_debt",
        "balance",
        (
            "LongTermDebtNoncurrent",
            "LongTermDebt",
            "LongTermDebtAndCapitalLeaseObligations",
            "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
        ),
        ("LongtermBorrowings",),
    ),
    _column(
        "retained_earnings",
        "balance",
        ("RetainedEarningsAccumulatedDeficit",),
        ("RetainedEarnings",),
    ),
    # Some IFRS filers (Airbus, Pernod Ricard) tag only the current assets and
    # liabilities other than those held for sale: read when the total is not given.
    _column(
        "total_current_assets",
        "balance",
        ("AssetsCurrent",),
        (
            "CurrentAssets",
            "CurrentAssetsOtherThanAssetsOrDisposalGroupsClassifiedAsHeldForSaleOr"
            "AsHeldForDistributionToOwners",
        ),
    ),
    _column(
        "total_current_liabilities",
        "balance",
        ("LiabilitiesCurrent",),
        (
            "CurrentLiabilities",
            "CurrentLiabilitiesOtherThanLiabilitiesIncludedInDisposalGroupsClassifiedAsHeldForSale",
        ),
    ),
    # Net of depreciation. Without that total, the one including the right-of-use
    # assets (IFRS 16, finance leases of US GAAP): Airbus and Pernod Ricard since 2024.
    _column(
        "ppe_net",
        "balance",
        (
            "PropertyPlantAndEquipmentNet",
            "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulated"
            "DepreciationAndAmortization",
        ),
        ("PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIncludingRightofuseAssets"),
    ),
    # The payables to the suppliers first (days payable); the wider trade and other
    # payables only without them. US GAAP: the trade payables when the payables are
    # not tagged; never the accrued liabilities added (2.5 to 2.7 times the payables at
    # the median of the listed filers that tag both).
    _column(
        "accounts_payable",
        "balance",
        ("AccountsPayableCurrent", "AccountsPayableTradeCurrent"),
        ("TradeAndOtherCurrentPayablesToTradeSuppliers", "TradeAndOtherCurrentPayables"),
    ),
    # Cash flow statement
    _column(
        "operating_cashflow",
        "cashflow",
        ("NetCashProvidedByUsedInOperatingActivities",),
        ("CashFlowsFromUsedInOperatingActivities",),
    ),
    _column(
        "investing_cashflow",
        "cashflow",
        ("NetCashProvidedByUsedInInvestingActivities",),
        ("CashFlowsFromUsedInInvestingActivities",),
    ),
    _column(
        "financing_cashflow",
        "cashflow",
        ("NetCashProvidedByUsedInFinancingActivities",),
        ("CashFlowsFromUsedInFinancingActivities",),
    ),
    _column(
        "capex",
        "cashflow",
        ("PaymentsToAcquirePropertyPlantAndEquipment",),
        (
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
            "PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwill"
            "InvestmentPropertyAndOtherNoncurrentAssets",
        ),
    ),
    _column(
        "dividends_paid",
        "cashflow",
        ("PaymentsOfDividends", "PaymentsOfDividendsCommonStock"),
        (
            "DividendsPaidToEquityHoldersOfParentClassifiedAsFinancingActivities",
            "DividendsPaidClassifiedAsFinancingActivities",
        ),
    ),
    # Without the common shares alone, the repurchases of any equity (preferred
    # shares included): the same amount for most filers that tag both.
    _column(
        "stock_repurchases",
        "cashflow",
        ("PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"),
        ("PaymentsToAcquireOrRedeemEntitysShares",),
    ),
    _column(
        "depreciation_amortization",
        "cashflow",
        (
            "DepreciationDepletionAndAmortization",
            "DepreciationAmortizationAndAccretionNet",
            "DepreciationAndAmortization",
        ),
        # IFRS filers rarely tag the expense itself: Airbus, Pernod Ricard and BNP Paribas
        # tag the adjustment of the cash flow statement, of the same nature as the US
        # GAAP line. Never the adjustment that adds the impairment losses (TotalEnergies,
        # Novo Nordisk): a figure of another scope, which stays None.
        (
            "DepreciationAndAmortisationExpense",
            "AdjustmentsForDepreciationAndAmortisationExpense",
        ),
    ),
)

COLUMNS_BY_NAME = {column.name: column for column in COLUMNS}

# The parts the ratios derive a figure from, and the minority interests: published facts
# that are not columns of ``financial_statements`` (Yahoo has no such line), read into
# ``FiscalYear.figures`` like the columns. Measured on the frames of the SEC (fiscal year
# 2025, filers listed on the NYSE, the Nasdaq and the Cboe) and on ESEF filings of 2025;
# ``financials/statement_years.py`` says how each derived figure is summed.
COMPONENTS: tuple[Column, ...] = (
    # The borrowings, current and non-current, in one total (US GAAP 6.1 %).
    _column("borrowings", "balance", ("DebtLongtermAndShorttermCombinedAmount",), ("Borrowings",)),
    # The long-term debt with its current maturities (US GAAP 38.9 % without the total).
    _column(
        "long_term_debt_with_current",
        "balance",
        ("LongTermDebt", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
        (),
    ),
    # The non-current borrowings: the debt maturing after a year.
    _column(
        "noncurrent_borrowings",
        "balance",
        ("LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"),
        ("NoncurrentPortionOfNoncurrentBorrowings", "LongtermBorrowings"),
    ),
    # The current borrowings: short-term debt and current maturities together.
    _column(
        "current_borrowings",
        "balance",
        ("DebtCurrent",),
        ("CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",),
    ),
    # The current maturities of the long-term debt alone.
    _column(
        "current_long_term_debt",
        "balance",
        ("LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"),
        ("CurrentPortionOfLongtermBorrowings",),
    ),
    # The short-term borrowings alone (commercial paper when nothing else is tagged).
    _column(
        "short_term_borrowings",
        "balance",
        ("ShortTermBorrowings", "CommercialPaper"),
        ("ShorttermBorrowings",),
    ),
    # The lease liabilities: every lease under IFRS 16; the operating leases under US GAAP,
    # whose finance leases are most often presented within the debt lines (76.7 %).
    _column("lease_liabilities", "balance", ("OperatingLeaseLiability",), ("LeaseLiabilities",)),
    _column(
        "current_lease_liabilities",
        "balance",
        ("OperatingLeaseLiabilityCurrent",),
        ("CurrentLeaseLiabilities",),
    ),
    _column(
        "noncurrent_lease_liabilities",
        "balance",
        ("OperatingLeaseLiabilityNoncurrent",),
        ("NoncurrentLeaseLiabilities",),
    ),
    # The equity of the minority shareholders (US GAAP 28.1 %).
    _column("minority_interest", "balance", ("MinorityInterest",), ("NoncontrollingInterests",)),
    # The total of the balance sheet (US GAAP 98.5 %).
    _column(
        "equity_and_liabilities",
        "balance",
        ("LiabilitiesAndStockholdersEquity",),
        ("EquityAndLiabilities",),
    ),
    # The equity with the minority interests (``total_equity`` is the owners' part).
    _column(
        "equity_with_minorities",
        "balance",
        ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",),
        ("Equity",),
    ),
    # US GAAP: the redeemable shares between the liabilities and the equity, in neither.
    _column(
        "temporary_equity",
        "balance",
        (
            "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests",
            "TemporaryEquityCarryingAmountAttributableToParent",
            "RedeemableNoncontrollingInterestEquityCarryingAmount",
        ),
        (),
    ),
    # The selling and the administrative expenses, when the SG&A is not tagged in one line.
    _column(
        "selling_expense",
        "income",
        ("SellingAndMarketingExpense", "SellingExpense"),
        ("SellingExpense", "DistributionCosts"),
    ),
    _column(
        "administrative_expense",
        "income",
        ("GeneralAndAdministrativeExpense",),
        ("AdministrativeExpense",),
    ),
    # The dividend per ordinary share of the fiscal year. IFRS: the one proposed after the
    # year end, never the one recognised in the year (that of the year before). It leaves
    # out the interim dividends already paid: the ratios say so. US GAAP: the one declared,
    # else the one paid (341 filers of fiscal year 2025 tag only it, beside the 1,182 that
    # tag the declared one; within 1 % of it for 77 % of the 168 that tag both).
    _column(
        "dividend_per_share",
        "income",
        ("CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"),
        (
            "DividendsProposedOrDeclaredBeforeFinancialStatementsAuthorisedForIssueBut"
            "NotRecognisedAsDistributionToOwnersPerShare",
        ),
        PER_SHARE,
    ),
)
COMPONENTS_BY_NAME = {column.name: column for column in COMPONENTS}
# The totals of a balance sheet presented as current and non-current (IAS 1, ASC 210),
# the variants other than held for sale included. A bank, an insurer or a company
# that presents its balance sheet by liquidity tags none of them: its current assets
# and liabilities are not missing, they do not exist.
BALANCE_PRESENTATION_CONCEPTS = frozenset(
    {
        *COLUMNS_BY_NAME["total_current_assets"].concepts,
        *COLUMNS_BY_NAME["total_current_liabilities"].concepts,
        (US_GAAP, "AssetsNoncurrent"),
        (US_GAAP, "LiabilitiesNoncurrent"),
        (IFRS, "NoncurrentAssets"),
        (IFRS, "NoncurrentLiabilities"),
    }
)
# The concepts Fonrex reads: only their facts are kept.
MAPPED_CONCEPTS = (
    frozenset(pair for column in (*COLUMNS, *COMPONENTS) for pair in column.concepts)
    | BALANCE_PRESENTATION_CONCEPTS
)
# The columns that date a fiscal year: a year is a period one of them covers.
_YEAR_COLUMNS = ("revenue", "net_income", "operating_cashflow")


class XbrlError(ValueError):
    """An answer of the SEC that cannot be read: nothing is stored from it."""


@dataclass(frozen=True)
class FactRow:
    """A fact as it is stored in ``xbrl_facts``."""

    cik: str
    taxonomy: str
    concept: str
    unit: str
    period_end: date
    duration_days: int
    period_start: date | None
    value: Decimal
    accession: str
    form: str
    fiscal_year: int | None
    fiscal_period: str | None
    filed: date
    frame: str | None

    @property
    def key(self) -> tuple:
        return (self.taxonomy, self.concept, self.unit, self.period_end, self.duration_days)

    @property
    def order(self) -> tuple:
        """Which of two filings of the same fact is the latest."""
        return (self.filed, self.accession)


def _date(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def _is_fiscal_year(days: int) -> bool:
    return FISCAL_YEAR_DAYS[0] <= days <= FISCAL_YEAR_DAYS[1]


def facts_to_rows(cik: str, companyfacts: Any) -> list[FactRow]:
    """The facts of the annual reports of the mapped concepts, latest filing first.

    Kept: forms of ``ANNUAL_FORMS``, balances (0 day) and fiscal years (350 to
    380 days). One row per concept, unit and period: the one filed last.
    """
    if not isinstance(companyfacts, dict) or not isinstance(companyfacts.get("facts"), dict):
        raise XbrlError("the answer of the SEC has no 'facts'")
    latest: dict[tuple, FactRow] = {}
    for taxonomy, concepts in companyfacts["facts"].items():
        if taxonomy not in TAXONOMIES or not isinstance(concepts, dict):
            continue
        for concept, body in concepts.items():
            if (taxonomy, concept) not in MAPPED_CONCEPTS or not isinstance(body, dict):
                continue
            for unit, facts in (body.get("units") or {}).items():
                for fact in facts or []:
                    row = _row(cik, taxonomy, concept, unit, fact)
                    if row is None:
                        continue
                    kept = latest.get(row.key)
                    if kept is None or row.order > kept.order:
                        latest[row.key] = row
    return sorted(latest.values(), key=lambda row: (row.period_end, row.concept, row.unit))


def _row(cik: str, taxonomy: str, concept: str, unit: str, fact: Any) -> FactRow | None:
    if not isinstance(fact, dict) or fact.get("form") not in ANNUAL_FORMS:
        return None
    end, start, filed = _date(fact.get("end")), _date(fact.get("start")), _date(fact.get("filed"))
    if end is None or filed is None or not fact.get("accn"):
        return None
    days = (end - start).days if start else 0
    if start is not None and not _is_fiscal_year(days):
        return None
    try:
        value = Decimal(str(fact["val"]))
    except (KeyError, InvalidOperation):
        return None
    if not value.is_finite():
        return None
    fiscal_year = fact.get("fy")
    return FactRow(
        cik=cik,
        taxonomy=taxonomy,
        concept=concept,
        unit=unit,
        period_end=end,
        duration_days=days,
        period_start=start,
        value=value,
        accession=str(fact["accn"]),
        form=str(fact["form"]),
        fiscal_year=fiscal_year if isinstance(fiscal_year, int) else None,
        fiscal_period=fact.get("fp"),
        filed=filed,
        frame=fact.get("frame"),
    )


@dataclass(frozen=True)
class Figure:
    """A figure of the statements and the fact it was read from."""

    value: Decimal
    taxonomy: str
    concept: str
    unit: str
    accession: str
    form: str
    filed: date

    @property
    def filing_url(self) -> str | None:
        """The index of the filing on EDGAR; ``None`` for a filing that is not the SEC's.

        An ESEF filing (``fxo_id``) has its own links, kept in ``esef_filings``.
        """
        if not _ACCESSION.fullmatch(self.accession):
            return None
        return (
            "https://www.sec.gov/Archives/edgar/data/"
            f"{int(self.accession.split('-')[0])}/{self.accession.replace('-', '')}/"
        )


@dataclass
class FiscalYear:
    """The figures of one fiscal year, read in one currency."""

    period_end: date
    currency: str
    figures: dict[str, Figure] = field(default_factory=dict)
    # A figure left out because it is not plausible, and why (ESEF: an error of scale).
    warnings: list[str] = field(default_factory=list)
    # True: one total of a current / non-current presentation is published at the date
    # of the balance sheet. False: a balance sheet (total assets) without any of them,
    # as a bank, an insurer or a presentation by liquidity gives. None: no balance sheet.
    classified_balance_sheet: bool | None = None

    def value(self, column: str) -> Decimal | None:
        figure = self.figures.get(column)
        return figure.value if figure else None


_CURRENCY = re.compile(r"[A-Z]{3}")


def reporting_currency(rows: Iterable[FactRow]) -> str | None:
    """The currency of the latest annual report: the most frequent money unit it uses.

    Only a code of ISO 4217 counts: a ratio (``pure``) or a unit of the filer is not money.
    """
    money = [row for row in rows if _CURRENCY.fullmatch(row.unit)]
    if not money:
        return None
    last_filed = max(row.order for row in money)
    units = Counter(row.unit for row in money if row.order == last_filed)
    return units.most_common(1)[0][0]


def _unit_for(column: Column, currency: str) -> str:
    if column.kind == PER_SHARE:
        return f"{currency}/shares"
    if column.kind == SHARES:
        return "shares"
    return currency


def annual_statements(rows: Iterable[FactRow]) -> list[FiscalYear]:
    """The fiscal years of a company, most recent first, from its stored facts.

    Only the balances and the fiscal years are read: a half-year or a quarter given by
    mistake never becomes a fiscal year of its own.
    """
    rows = [row for row in rows if row.duration_days == 0 or _is_fiscal_year(row.duration_days)]
    currency = reporting_currency(rows)
    if currency is None:
        return []
    by_key = {
        (row.taxonomy, row.concept, row.unit, row.period_end, row.duration_days): row
        for row in rows
    }
    by_concept: dict[tuple[str, str, str, bool], list[FactRow]] = {}
    for row in rows:
        instant = row.duration_days == 0
        by_concept.setdefault((row.taxonomy, row.concept, row.unit, instant), []).append(row)

    year_ends = sorted(
        {
            row.period_end
            for name in _YEAR_COLUMNS
            for taxonomy, concept in COLUMNS_BY_NAME[name].concepts
            for row in by_concept.get((taxonomy, concept, currency, False), [])
        },
        reverse=True,
    )
    years = []
    for end in year_ends:
        year = FiscalYear(end, currency)
        for column in (*COLUMNS, *COMPONENTS):
            unit = _unit_for(column, currency)
            for taxonomy, concept in column.concepts:
                row = _fact_at(by_key, by_concept, taxonomy, concept, unit, end, column.instant)
                if row is not None:
                    year.figures[column.name] = Figure(
                        row.value, taxonomy, concept, unit, row.accession, row.form, row.filed
                    )
                    break
        year.classified_balance_sheet = _classified(by_key, currency, end, year)
        years.append(year)
    return years


def _classified(by_key, currency: str, end: date, year: FiscalYear) -> bool | None:
    """Whether the balance sheet at ``end`` is presented as current and non-current."""
    if any(
        (taxonomy, concept, currency, end, 0) in by_key
        for taxonomy, concept in BALANCE_PRESENTATION_CONCEPTS
    ):
        return True
    return False if year.value("total_assets") is not None else None


def _fact_at(by_key, by_concept, taxonomy, concept, unit, end, instant) -> FactRow | None:
    if instant:
        return by_key.get((taxonomy, concept, unit, end, 0))
    for row in by_concept.get((taxonomy, concept, unit, False), []):
        if row.period_end == end:
            return row
    return None
