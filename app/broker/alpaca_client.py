"""Alpaca paper broker client adapter.

This module is intentionally additive. It does not change the active execution
router; it only normalizes Alpaca paper responses into the project's existing
broker and execution models.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import (
    CryptoBarsRequest,
    CryptoLatestQuoteRequest,
    StockBarsRequest,
    StockLatestQuoteRequest,
    StockLatestTradeRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, OrderType, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrderByIdRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLimitOrderRequest,
    StopLossRequest,
    StopOrderRequest,
    TakeProfitRequest,
)

from app.broker import crypto as crypto_symbols
from app.broker.etoro_client import BrokerClient
from app.live_signal_schema import MarketQuote
from app.models.execution import (
    AccountSummary,
    BrokerOrderResponse,
    ExecutionRecord,
    PortfolioPosition,
    PortfolioSummary,
)
from app.models.trade import TradeOrder

logger = logging.getLogger(__name__)


class AlpacaClient(BrokerClient):
    """Paper-first Alpaca broker adapter behind the existing broker interface."""

    def __init__(
        self,
        *,
        api_key: str,
        secret_key: str,
        base_url: str,
        paper: bool = True,
        data_feed: str = "iex",
        data_url: str = "https://data.alpaca.markets",
    ):
        self.api_key = api_key
        self.secret_key = secret_key
        self.base_url = base_url
        self.paper = paper
        self.data_feed = data_feed
        self.data_url = data_url
        trading_base_url = _sdk_base_url(base_url)
        data_base_url = _sdk_base_url(data_url)
        self.trading_client = TradingClient(
            api_key=api_key,
            secret_key=secret_key,
            paper=paper,
            url_override=trading_base_url,
        )
        self.data_client = StockHistoricalDataClient(
            api_key=api_key,
            secret_key=secret_key,
            url_override=data_base_url,
        )
        # Crypto uses a separate historical client and its own request types;
        # it shares the same keys and trades 24/7.
        self.crypto_data_client = CryptoHistoricalDataClient(
            api_key=api_key,
            secret_key=secret_key,
        )

    def get_portfolio(self) -> PortfolioSummary:
        """Call TradingClient.get_account/get_all_positions and return PortfolioSummary."""

        account = self.trading_client.get_account()
        positions = self.trading_client.get_all_positions()
        account_summary = AccountSummary(
            cash_balance=_to_float(getattr(account, "cash", 0.0)),
            equity=_to_float(getattr(account, "equity", 0.0)),
            daily_pnl=0.0,
            currency=str(getattr(account, "currency", "USD") or "USD"),
        ).model_copy(
            update={
                "buying_power": _to_float(getattr(account, "buying_power", 0.0)),
                "day_trade_count": int(_to_float(getattr(account, "day_trade_count", 0))),
            }
        )
        return PortfolioSummary(
            mode="alpaca_paper" if self.paper else "alpaca_live",
            account=account_summary,
            positions=[
                PortfolioPosition(
                    symbol=str(getattr(item, "symbol", "")).upper(),
                    position_id=None,
                    instrument_id=None,
                    is_buy=_signed_qty(item) >= 0,
                    leverage=1,
                    quantity=_signed_qty(item),
                    average_price=_to_float(getattr(item, "avg_entry_price", 0.0)),
                    market_value=_to_float(getattr(item, "market_value", 0.0)),
                    unrealized_pnl=_to_float(getattr(item, "unrealized_pl", 0.0)),
                )
                for item in positions
            ],
        )

    def get_balance(self) -> AccountSummary:
        """Call TradingClient.get_account through get_portfolio and return AccountSummary."""

        return self.get_portfolio().account

    def get_account_identity(self) -> dict[str, Any]:
        """Return the non-secret identity and trading status for the configured account."""

        account = self.trading_client.get_account()
        return {
            "id": str(getattr(account, "id", "") or ""),
            "account_number": str(getattr(account, "account_number", "") or ""),
            "status": _enum_value(getattr(account, "status", "")),
            "trading_blocked": bool(getattr(account, "trading_blocked", False)),
            # Paper shorts (2026-11-16): a short sell needs a margin account with shorting on.
            "shorting_enabled": bool(getattr(account, "shorting_enabled", False)),
            "equity": _to_float(getattr(account, "equity", 0.0)),
            "last_equity": _to_float(getattr(account, "last_equity", 0.0)),
            "cash": _to_float(getattr(account, "cash", 0.0)),
        }

    def is_regular_market_open(self) -> bool:
        """Return Alpaca's authoritative US equity market-open state."""

        return bool(getattr(self.trading_client.get_clock(), "is_open", False))

    def market_clock(self) -> tuple[bool, datetime | None]:
        """Return (is_open, next_close) from Alpaca's clock (handles half-days)."""

        clock = self.trading_client.get_clock()
        return bool(getattr(clock, "is_open", False)), getattr(clock, "next_close", None)

    def is_supported_equity(self, symbol: str) -> bool:
        """Return whether Alpaca currently exposes the symbol as a tradable US equity."""

        asset = self.trading_client.get_asset(symbol.upper().strip())
        asset_class = _enum_value(
            getattr(asset, "asset_class", getattr(asset, "class", ""))
        ).lower()
        status = _enum_value(getattr(asset, "status", "")).lower()
        return (
            bool(getattr(asset, "tradable", False))
            and asset_class in {"us_equity", "equity"}
            and status in {"", "active"}
        )

    def is_supported_crypto(self, symbol: str) -> bool:
        """Return whether Alpaca currently exposes the symbol as a tradable crypto pair."""

        if not crypto_symbols.is_crypto_symbol(symbol):
            return False
        asset = self.trading_client.get_asset(crypto_symbols.to_alpaca_symbol(symbol))
        asset_class = _enum_value(
            getattr(asset, "asset_class", getattr(asset, "class", ""))
        ).lower()
        status = _enum_value(getattr(asset, "status", "")).lower()
        return (
            bool(getattr(asset, "tradable", False))
            and asset_class in {"crypto"}
            and status in {"", "active"}
        )

    def _get_crypto_quote(self, symbol: str) -> MarketQuote:
        pair = crypto_symbols.to_alpaca_symbol(symbol)
        response = self.crypto_data_client.get_crypto_latest_quote(
            CryptoLatestQuoteRequest(symbol_or_symbols=pair)
        )
        quote = _extract_symbol_payload(response, pair)
        bid = _to_float(getattr(quote, "bid_price", getattr(quote, "bp", None)))
        ask = _to_float(getattr(quote, "ask_price", getattr(quote, "ap", None)))
        mid = None
        if bid and ask:
            mid = round((bid + ask) / 2.0, 8)
        timestamp = getattr(quote, "timestamp", None) or getattr(quote, "t", None)
        return MarketQuote(
            symbol=pair,
            bid=bid,
            ask=ask,
            last_execution=mid if mid is not None else (ask or bid),
            timestamp=_iso_timestamp(timestamp),
            source="alpaca_crypto",
            is_primary=True,
            used_fallback=False,
            from_cache=False,
            quote_derived_from_history=False,
            data_age_seconds=_data_age_seconds(timestamp),
        )

    def get_asset_capabilities(self, symbol: str) -> dict[str, Any]:
        """Return Alpaca's current asset-level trading and shortability flags."""

        asset = self.trading_client.get_asset(symbol.upper().strip())
        return {
            "symbol": str(getattr(asset, "symbol", symbol)).upper(),
            "tradable": bool(getattr(asset, "tradable", False)),
            "marginable": bool(getattr(asset, "marginable", False)),
            "shortable": bool(getattr(asset, "shortable", False)),
            "easy_to_borrow": bool(getattr(asset, "easy_to_borrow", False)),
            "fractionable": bool(getattr(asset, "fractionable", False)),
            # Alpaca's % maintenance margin for the name (None when it publishes none).
            "maintenance_margin_requirement": _optional_float(
                getattr(asset, "maintenance_margin_requirement", None)
            ),
            "status": _enum_value(getattr(asset, "status", "")).lower(),
            "borrow_cost_available": False,  # Alpaca's asset API publishes no borrow rate
        }

    def get_capabilities(self) -> dict[str, Any]:
        """Return normalized Alpaca account-mode capabilities."""

        return {
            "supports_equities": True,
            "supports_native_protection": True,
            "supports_client_idempotency": True,
            "supports_shorting": True,
            "supports_borrow_checks": True,
            "supports_financing_costs": False,
            "verified": False,
            "paper": self.paper,
        }

    def get_quote(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
        timeframe: str = "1d",
    ) -> MarketQuote:
        """Call StockHistoricalDataClient.get_stock_latest_quote/trade."""

        del force_refresh, timeframe
        normalized = symbol.upper().strip()
        if crypto_symbols.is_crypto_symbol(normalized):
            return self._get_crypto_quote(normalized)
        feed = self._data_feed()
        quote_response = self.data_client.get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=normalized, feed=feed)
        )
        trade_response = self.data_client.get_stock_latest_trade(
            StockLatestTradeRequest(symbol_or_symbols=normalized, feed=feed)
        )
        quote = _extract_symbol_payload(quote_response, normalized)
        trade = _extract_symbol_payload(trade_response, normalized)
        timestamp = (
            getattr(trade, "timestamp", None)
            or getattr(quote, "timestamp", None)
            or getattr(quote, "t", None)
        )
        return MarketQuote(
            symbol=normalized,
            bid=_to_float(getattr(quote, "bid_price", getattr(quote, "bp", None))),
            ask=_to_float(getattr(quote, "ask_price", getattr(quote, "ap", None))),
            last_execution=_to_float(getattr(trade, "price", getattr(trade, "p", None))),
            timestamp=_iso_timestamp(timestamp),
            source="alpaca",
            is_primary=True,
            used_fallback=False,
            from_cache=False,
            quote_derived_from_history=False,
            data_age_seconds=_data_age_seconds(timestamp),
        )

    def get_bars(
        self,
        symbol: str,
        *,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> pd.DataFrame:
        """Call StockHistoricalDataClient.get_stock_bars and return normalized OHLCV.

        ``1w`` is built here from the daily bars (see ``_weekly``), adjusted for splits: a weekly
        history reaches back years, and a split in it would read as a crash."""

        normalized = symbol.upper().strip()
        weekly = timeframe.strip().lower() == "1w"
        if weekly:
            timeframe = "1d"
            start = (start - timedelta(days=start.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        if crypto_symbols.is_crypto_symbol(normalized):
            pair = crypto_symbols.to_alpaca_symbol(normalized)
            request = CryptoBarsRequest(
                symbol_or_symbols=pair,
                timeframe=_to_timeframe(timeframe),
                start=start,
                end=end,
            )
            response = self.crypto_data_client.get_crypto_bars(request)
            return _weekly(_bars_to_frame(response, pair)) if weekly else _bars_to_frame(response, pair)
        request = StockBarsRequest(
            symbol_or_symbols=normalized,
            timeframe=_to_timeframe(timeframe),
            start=start,
            end=end,
            feed=self._data_feed(),
            adjustment=Adjustment.SPLIT if weekly else None,  # None: as before, not adjusted
        )
        response = self.data_client.get_stock_bars(request)
        return _weekly(_bars_to_frame(response, normalized)) if weekly else _bars_to_frame(response, normalized)

    def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        order_type: str,
        limit_price: float | None = None,
        stop_price: float | None = None,
        time_in_force: str = "day",
        client_order_id: str | None = None,
        extended_hours: bool = False,
    ) -> ExecutionRecord:
        """Call TradingClient.submit_order and preserve client_order_id idempotency."""

        request = self._order_request(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=time_in_force,
            client_order_id=client_order_id,
            extended_hours=extended_hours,
        )
        try:
            order = self.trading_client.submit_order(request)
            logger.info(
                "alpaca_order_submitted",
                extra=_order_log_fields(
                    symbol=symbol,
                    side=side,
                    qty=qty,
                    client_order_id=client_order_id,
                    broker_order_id=getattr(order, "id", None),
                    status=getattr(order, "status", None),
                ),
            )
            return _execution_record(order, paper=self.paper, request=request)
        except APIError as exc:
            return self._handle_order_error(
                exc,
                symbol=symbol,
                side=side,
                qty=qty,
                client_order_id=client_order_id,
                request=request,
            )
        except Exception as exc:
            return self._handle_order_error(
                exc,
                symbol=symbol,
                side=side,
                qty=qty,
                client_order_id=client_order_id,
                request=request,
            )

    def submit_bracket_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: int,
        take_profit_price: float,
        stop_loss_price: float,
        time_in_force: str = "day",
        client_order_id: str | None = None,
        extended_hours: bool = False,
        opens_short: bool = False,
    ) -> ExecutionRecord:
        """Submit a broker-native protected market entry.

        A SELL is accepted only with ``opens_short`` (paper shorts, 2026-11-16: a sell-to-open
        whose stop leg is a buy-stop ABOVE the entry and whose target is a buy-limit BELOW it);
        the caller passes it only for a tagged paper short (app/execution/short_orders.py)."""

        if extended_hours:
            raise ValueError("Alpaca bracket orders cannot be submitted for extended hours")
        normalized_side = _to_order_side(side)
        short = normalized_side == OrderSide.SELL and bool(opens_short)
        if normalized_side != OrderSide.BUY and not short:
            raise ValueError("Unattended Alpaca bracket execution currently supports long entries only")
        if int(qty) < 1:
            raise ValueError("Bracket order quantity must be at least one whole share")
        if float(stop_loss_price) <= 0 or float(take_profit_price) <= 0:
            raise ValueError("Bracket stop-loss and take-profit prices must be positive")
        if short and float(stop_loss_price) <= float(take_profit_price):
            raise ValueError("Bracket stop-loss must be above take-profit for a short entry")
        if not short and float(stop_loss_price) >= float(take_profit_price):
            raise ValueError("Bracket stop-loss must be below take-profit for a long entry")

        request = MarketOrderRequest(
            symbol=symbol.upper().strip(),
            qty=int(qty),
            side=normalized_side,
            type=OrderType.MARKET,
            time_in_force=_to_time_in_force(time_in_force),
            order_class=OrderClass.BRACKET,
            take_profit=TakeProfitRequest(limit_price=round(float(take_profit_price), 2)),
            stop_loss=StopLossRequest(stop_price=round(float(stop_loss_price), 2)),
            client_order_id=client_order_id,
        )
        try:
            order = self.trading_client.submit_order(request)
            return _execution_record(order, paper=self.paper, request=request)
        except Exception as exc:
            return self._handle_order_error(
                exc,
                symbol=symbol,
                side=side,
                qty=float(qty),
                client_order_id=client_order_id,
                request=request,
            )

    def submit_crypto_protected_order(
        self,
        *,
        symbol: str,
        qty: float,
        stop_loss_price: float,
        take_profit_price: float | None = None,
        client_order_id: str | None = None,
    ) -> ExecutionRecord:
        """Open a long crypto position and immediately protect it with a stop.

        Alpaca has no native bracket (OCO/OTO) orders for crypto, so protection
        is a separate stop-limit sell for the full quantity, submitted right
        after the entry fills. Crypto is long-only and requires GTC. If the
        protective order cannot be placed, the position is left for the
        reconciliation sweep, which flattens any owned position without a live
        protective order — so a naked crypto position never persists.
        """

        pair = crypto_symbols.to_alpaca_symbol(symbol)
        quantity = float(qty)
        if quantity <= 0:
            raise ValueError("Crypto order quantity must be positive")
        if float(stop_loss_price) <= 0:
            raise ValueError("Crypto stop-loss price must be positive")
        entry_request = MarketOrderRequest(
            symbol=pair,
            qty=quantity,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            time_in_force=TimeInForce.GTC,
            client_order_id=client_order_id,
        )
        try:
            entry_order = self.trading_client.submit_order(entry_request)
        except Exception as exc:  # noqa: BLE001
            return self._handle_order_error(
                exc, symbol=pair, side="buy", qty=quantity,
                client_order_id=client_order_id, request=entry_request,
            )
        entry_record = _execution_record(entry_order, paper=self.paper, request=entry_request)

        # Protective stop-limit sell for the full quantity. Limit sits a touch
        # below the stop so a fast move still fills.
        stop = round(float(stop_loss_price), 2)
        limit = round(stop * 0.995, 2)
        protective_status = "not_submitted"
        protective_order_id = None
        try:
            protective = self.trading_client.submit_order(
                StopLimitOrderRequest(
                    symbol=pair,
                    qty=quantity,
                    side=OrderSide.SELL,
                    time_in_force=TimeInForce.GTC,
                    stop_price=stop,
                    limit_price=limit,
                    client_order_id=(f"{client_order_id}-stop" if client_order_id else None),
                )
            )
            protective_order_id = str(getattr(protective, "id", "") or "")
            protective_status = str(_enum_value(getattr(protective, "status", "")) or "submitted")
            logger.info(
                "alpaca_crypto_protective_order_submitted",
                extra=_order_log_fields(symbol=pair, side="sell", qty=quantity,
                                        broker_order_id=protective_order_id, status=protective_status),
            )
        except Exception as exc:  # noqa: BLE001 - protection failure must not raise; auto-flatten is the net
            protective_status = f"error:{exc}"
            logger.warning("alpaca_crypto_protective_order_failed", extra={"symbol": pair, "error": str(exc)})

        payload = dict(entry_record.response_payload or {})
        payload.update({
            "asset_class": "crypto",
            "protective_order_id": protective_order_id,
            "protective_status": protective_status,
            "stop_loss_price": stop,
            "take_profit_price": float(take_profit_price) if take_profit_price else None,
        })
        entry_record.response_payload = payload
        return entry_record

    def cancel_order(self, broker_order_id: str) -> bool:
        """Call TradingClient.cancel_order_by_id for one broker order."""

        try:
            self.trading_client.cancel_order_by_id(broker_order_id)
            logger.info(
                "alpaca_order_cancelled",
                extra=_order_log_fields(broker_order_id=broker_order_id, status="cancelled"),
            )
            return True
        except Exception as exc:
            message = str(exc).lower()
            if any(token in message for token in ("already", "filled", "canceled", "cancelled", "not found")):
                logger.info(
                    "alpaca_order_cancel_noop",
                    extra=_order_log_fields(broker_order_id=broker_order_id, status="already_done"),
                )
                return False
            logger.exception(
                "alpaca_order_cancel_error",
                extra=_order_log_fields(broker_order_id=broker_order_id, status="error"),
            )
            raise

    def cancel_all_orders(self) -> int:
        """Call TradingClient.cancel_orders and return the number cancelled."""

        try:
            responses = self.trading_client.cancel_orders()
            count = len(responses or [])
            logger.info("alpaca_cancel_all_orders", extra={"status": "submitted", "count": count})
            return count
        except Exception:
            logger.exception("alpaca_cancel_all_orders_error", extra={"status": "error"})
            raise

    def close_all_positions(self) -> int:
        """Call TradingClient.close_all_positions(cancel_orders=True)."""

        try:
            responses = self.trading_client.close_all_positions(cancel_orders=True)
            count = len(responses or [])
            logger.info("alpaca_close_all_positions", extra={"status": "submitted", "count": count})
            return count
        except Exception:
            logger.exception("alpaca_close_all_positions_error", extra={"status": "error"})
            raise

    def get_executions(self, since: datetime | None = None) -> list[ExecutionRecord]:
        """Call TradingClient.get_orders with QueryOrderStatus.ALL and optional after."""

        request = GetOrdersRequest(status=QueryOrderStatus.ALL, after=since)
        orders = self.trading_client.get_orders(filter=request)
        return [_execution_record(order, paper=self.paper, request=request) for order in orders]

    def get_order(self, broker_order_id: str) -> ExecutionRecord:
        """Return one broker order, including nested bracket legs when available."""

        order = self.trading_client.get_order_by_id(
            broker_order_id,
            filter=GetOrderByIdRequest(nested=True),
        )
        return _execution_record(order, paper=self.paper, request={})

    def get_all_orders(self, since: datetime | None = None) -> list[ExecutionRecord]:
        """Return all orders with nested bracket legs for reconciliation."""

        request = GetOrdersRequest(status=QueryOrderStatus.ALL, after=since, nested=True, limit=500)
        orders = self.trading_client.get_orders(filter=request)
        return [_execution_record(order, paper=self.paper, request=request) for order in orders]

    def open_market_order_by_amount(
        self,
        order: TradeOrder,
        *,
        client_order_id: str | None = None,
    ) -> BrokerOrderResponse:
        """Call submit_order after converting TradeOrder notional into share quantity."""

        qty = float(order.amount_usd) / float(order.proposed_price)
        execution = self.submit_order(
            symbol=order.symbol,
            side=order.side.value,
            qty=qty,
            order_type="market",
            client_order_id=client_order_id,
        )
        return BrokerOrderResponse(
            order_id=execution.broker_order_id or "",
            status=execution.status,
            mode=execution.mode,
            message="Order submitted to Alpaca",
            raw_response=execution.response_payload,
        )

    def close_position(self, symbol: str) -> BrokerOrderResponse:
        """Call TradingClient.close_position for one symbol."""

        response = self.trading_client.close_position(symbol.upper().strip())
        return BrokerOrderResponse(
            order_id=str(getattr(response, "id", "")),
            status=str(getattr(response, "status", "submitted")),
            mode="alpaca_paper" if self.paper else "alpaca_live",
            message=f"Close request submitted for {symbol.upper().strip()}",
            raw_response=_model_payload(response),
        )

    def list_supported_instruments(self) -> list[dict[str, Any]]:
        """Return an empty list; Alpaca asset discovery is not routed in Phase A."""

        return []

    def _data_feed(self) -> DataFeed:
        return DataFeed(str(self.data_feed or "iex").lower())

    def _order_request(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        order_type: str,
        limit_price: float | None,
        stop_price: float | None,
        time_in_force: str,
        client_order_id: str | None,
        extended_hours: bool = False,
    ) -> MarketOrderRequest | LimitOrderRequest | StopOrderRequest:
        normalized_type = order_type.strip().lower()
        normalized_time_in_force = _to_time_in_force(time_in_force)
        if extended_hours:
            if normalized_type != "limit":
                raise ValueError("Alpaca extended-hours orders must be limit orders")
            if normalized_time_in_force != TimeInForce.DAY:
                raise ValueError("Alpaca extended-hours orders require time_in_force='day'")
        common = {
            "symbol": symbol.upper().strip(),
            "qty": float(qty),
            "side": _to_order_side(side),
            "time_in_force": normalized_time_in_force,
            "client_order_id": client_order_id,
        }
        if extended_hours:
            common["extended_hours"] = True
        if normalized_type == "market":
            return MarketOrderRequest(type=OrderType.MARKET, **common)
        if normalized_type == "limit":
            if limit_price is None:
                raise ValueError("limit_price is required for limit orders")
            return LimitOrderRequest(type=OrderType.LIMIT, limit_price=float(limit_price), **common)
        if normalized_type == "stop":
            if stop_price is None:
                raise ValueError("stop_price is required for stop orders")
            return StopOrderRequest(type=OrderType.STOP, stop_price=float(stop_price), **common)
        raise ValueError(f"Unsupported Alpaca order_type: {order_type}")

    def _handle_order_error(
        self,
        exc: Exception,
        *,
        symbol: str,
        side: str,
        qty: float,
        client_order_id: str | None,
        request: MarketOrderRequest | LimitOrderRequest | StopOrderRequest,
    ) -> ExecutionRecord:
        message = str(exc)
        duplicate = client_order_id and "client_order_id" in message.lower() and any(
            token in message.lower() for token in ("exist", "duplicate", "already", "unique")
        )
        logger.error(
            "alpaca_order_error",
            extra=_order_log_fields(
                symbol=symbol,
                side=side,
                qty=qty,
                client_order_id=client_order_id,
                status="duplicate" if duplicate else "error",
            ),
        )
        if not duplicate:
            raise exc
        existing = self.trading_client.get_order_by_client_id(client_order_id)
        logger.info(
            "alpaca_order_duplicate_reused",
            extra=_order_log_fields(
                symbol=symbol,
                side=side,
                qty=qty,
                client_order_id=client_order_id,
                broker_order_id=getattr(existing, "id", None),
                status=getattr(existing, "status", None),
            ),
        )
        return _execution_record(existing, paper=self.paper, request=request)


def _to_order_side(side: str) -> OrderSide:
    normalized = side.strip().lower()
    if normalized == "buy":
        return OrderSide.BUY
    if normalized == "sell":
        return OrderSide.SELL
    raise ValueError(f"Unsupported Alpaca order side: {side}")


def _to_time_in_force(value: str) -> TimeInForce:
    mapping = {
        "day": TimeInForce.DAY,
        "gtc": TimeInForce.GTC,
        "ioc": TimeInForce.IOC,
        "fok": TimeInForce.FOK,
    }
    try:
        return mapping[value.strip().lower()]
    except KeyError as exc:
        raise ValueError(f"Unsupported Alpaca time_in_force: {value}") from exc


def _to_timeframe(value: str) -> TimeFrame:
    normalized = value.strip().lower()
    if normalized == "1d":
        return TimeFrame.Day
    if normalized == "1h":
        return TimeFrame.Hour
    if normalized.endswith("m"):
        return TimeFrame(int(normalized[:-1]), TimeFrameUnit.Minute)
    if normalized.endswith("h"):
        return TimeFrame(int(normalized[:-1]), TimeFrameUnit.Hour)
    raise ValueError(f"Unsupported Alpaca timeframe: {value}")


def _extract_symbol_payload(response: Any, symbol: str) -> Any:
    if isinstance(response, dict):
        return response.get(symbol) or response.get(symbol.upper()) or next(iter(response.values()))
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        return data.get(symbol) or data.get(symbol.upper()) or next(iter(data.values()))
    return response


def _bars_to_frame(response: Any, symbol: str) -> pd.DataFrame:
    raw_df = getattr(response, "df", None)
    if raw_df is not None:
        frame = raw_df.copy()
        if isinstance(frame.index, pd.MultiIndex):
            frame = frame.xs(symbol, level=0, drop_level=True)
        frame = frame.reset_index()
    else:
        bars = _extract_symbol_payload(response, symbol)
        if isinstance(bars, list):
            rows = [_model_payload(item) for item in bars]
        else:
            rows = [_model_payload(item) for item in getattr(bars, "data", [])]
        frame = pd.DataFrame(rows)
    if frame.empty:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume", "vwap"])
    rename = {
        "t": "timestamp",
        "o": "open",
        "h": "high",
        "l": "low",
        "c": "close",
        "v": "volume",
        "vw": "vwap",
    }
    frame = frame.rename(columns=rename)
    if "timestamp" not in frame.columns and "index" in frame.columns:
        frame = frame.rename(columns={"index": "timestamp"})
    keep = ["timestamp", "open", "high", "low", "close", "volume", "vwap"]
    for column in keep:
        if column not in frame.columns:
            frame[column] = pd.NA
    frame = frame[keep]
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    for column in ["open", "high", "low", "close", "volume", "vwap"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.sort_values("timestamp").reset_index(drop=True)


def _weekly(daily: pd.DataFrame) -> pd.DataFrame:
    """Daily bars as weekly ones, each stamped at its Monday's midnight in New York, the week in
    progress included: the shape the weekly bars had while they came from Yahoo (to 2027-01-01)."""

    if daily.empty:
        return daily
    days = daily["timestamp"].dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    monday = days - pd.to_timedelta(days.dt.dayofweek, unit="D")
    weeks = (
        daily.assign(timestamp=monday.dt.tz_localize("America/New_York").dt.tz_convert("UTC"))
        .groupby("timestamp", as_index=False)
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    )
    return weeks.sort_values("timestamp").reset_index(drop=True)


def _signed_qty(position: Any) -> float:
    """A position's quantity, negative for a short (Alpaca reports ``side`` "short"; its ``qty``
    is negative too, but a positive one is never read as a long)."""

    qty = _to_float(getattr(position, "qty", 0.0))
    side = _enum_value(getattr(position, "side", "")).lower()
    return -abs(qty) if side == "short" else qty


def _execution_record(
    order: Any,
    *,
    paper: bool,
    request: Any,
) -> ExecutionRecord:
    order_id = str(getattr(order, "id", "") or "")
    client_order_id = getattr(order, "client_order_id", getattr(request, "client_order_id", None))
    legs = [
        {
            "broker_order_id": str(getattr(leg, "id", "") or ""),
            "client_order_id": str(getattr(leg, "client_order_id", "") or ""),
            "symbol": str(getattr(leg, "symbol", "") or "").upper(),
            "side": _enum_value(getattr(leg, "side", "")),
            "type": _enum_value(getattr(leg, "type", "")),
            "status": _enum_value(getattr(leg, "status", "")),
            "qty": _to_float(getattr(leg, "qty", 0.0)),
            "filled_qty": _to_float(getattr(leg, "filled_qty", 0.0)),
            "filled_avg_price": _optional_float(getattr(leg, "filled_avg_price", None)),
            "limit_price": _optional_float(getattr(leg, "limit_price", None)),
            "stop_price": _optional_float(getattr(leg, "stop_price", None)),
            "created_at": _iso_timestamp(getattr(leg, "created_at", None)),
            "updated_at": _iso_timestamp(getattr(leg, "updated_at", None)),
            "filled_at": _iso_timestamp(getattr(leg, "filled_at", None)),
            "canceled_at": _iso_timestamp(getattr(leg, "canceled_at", None)),
        }
        for leg in list(getattr(order, "legs", None) or [])
    ]
    payload = {
        "broker_order_id": order_id,
        "client_order_id": client_order_id,
        "symbol": str(getattr(order, "symbol", getattr(request, "symbol", ""))).upper(),
        "side": _enum_value(getattr(order, "side", getattr(request, "side", ""))),
        "qty": _to_float(getattr(order, "qty", getattr(request, "qty", 0.0))),
        "status": _enum_value(getattr(order, "status", "submitted")),
        "submitted_at": _iso_timestamp(getattr(order, "submitted_at", None)),
        "filled_qty": _to_float(getattr(order, "filled_qty", 0.0)),
        "filled_avg_price": _optional_float(getattr(order, "filled_avg_price", None)),
        "order_class": _enum_value(getattr(order, "order_class", "")),
        "legs": legs,
        "created_at": _iso_timestamp(getattr(order, "created_at", None)),
        "updated_at": _iso_timestamp(getattr(order, "updated_at", None)),
        "filled_at": _iso_timestamp(getattr(order, "filled_at", None)),
        "canceled_at": _iso_timestamp(getattr(order, "canceled_at", None)),
    }
    return ExecutionRecord(
        proposal_id=f"alpaca:{client_order_id or order_id}",
        status=payload["status"],
        mode="alpaca_paper" if paper else "alpaca_live",
        broker_order_id=order_id,
        request_payload=_model_payload(request),
        response_payload=payload,
    )


def _model_payload(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if hasattr(value, "dict"):
        return value.dict()
    if isinstance(value, dict):
        return dict(value)
    return {
        key: item
        for key, item in vars(value).items()
        if not key.startswith("_")
    }


def _order_log_fields(
    *,
    symbol: str | None = None,
    side: str | None = None,
    qty: float | None = None,
    client_order_id: str | None = None,
    broker_order_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "client_order_id": client_order_id,
        "broker_order_id": broker_order_id,
        "status": status,
    }


def _to_float(value: Any) -> float:
    optional = _optional_float(value)
    return optional if optional is not None else 0.0


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iso_timestamp(value: Any) -> str | None:
    if value in (None, ""):
        return None
    ts = pd.Timestamp(value)
    ts = ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)
    return ts.isoformat()


def _data_age_seconds(value: Any) -> float | None:
    if value in (None, ""):
        return None
    ts = pd.Timestamp(value)
    ts = ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)
    return max(0.0, (datetime.now(UTC) - ts.to_pydatetime()).total_seconds())


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _sdk_base_url(value: str) -> str:
    """Return the base URL expected by alpaca-py before it appends /v2."""

    normalized = str(value or "").rstrip("/")
    if normalized.endswith("/v2"):
        return normalized[:-3]
    return normalized
