from __future__ import annotations

from funding_terminal.domain.errors import FundingTerminalError


class ExchangeAdapterError(FundingTerminalError):
    pass


class ExchangeAPIError(ExchangeAdapterError):
    pass
