"""The currency a report is asked for in: a fiat instrument's ISO 4217 code, else the setting
(investment returns design §4.7)."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from lararium.core.settings_store import get_setting
from lararium.modules.finance import instruments
from lararium.modules.finance.errors import NotACurrencyError


@dataclass(frozen=True)
class ReportCurrency:
    id: UUID
    code: str


async def report_currency(session: AsyncSession, code: str | None) -> ReportCurrency:
    """The fiat instrument with the ISO 4217 code; None means the setting
    finance.reporting_currency."""
    if code is None:
        code = str(await get_setting(session, instruments.REPORTING_CURRENCY_KEY))
    found = await instruments.find_by_identifier(session, "iso4217", code)
    if found is None or found.kind != "fiat":
        raise NotACurrencyError(code)
    return ReportCurrency(id=found.id, code=instruments.normalize_identifier("iso4217", code))
