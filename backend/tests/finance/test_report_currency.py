import pytest

from lararium.core.settings_store import set_setting
from lararium.modules.finance.errors import NotACurrencyError
from lararium.modules.finance.report_currency import ReportCurrency, report_currency


async def test_default_is_setting(session, run, gbp, usd) -> None:
    assert await report_currency(session, None) == ReportCurrency(id=gbp.id, code="GBP")
    await run(set_setting, "finance.reporting_currency", "USD")
    assert await report_currency(session, None) == ReportCurrency(id=usd.id, code="USD")


async def test_code_is_normalised(session, usd) -> None:
    assert await report_currency(session, " usd") == ReportCurrency(id=usd.id, code="USD")


async def test_unknown_code_raises(session) -> None:
    with pytest.raises(NotACurrencyError):
        await report_currency(session, "XYZ")


async def test_non_fiat_raises(session, btc) -> None:
    with pytest.raises(NotACurrencyError):
        await report_currency(session, btc.symbol)
