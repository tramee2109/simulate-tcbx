"""
strategies/base.py
Base strategy abstract class for TCEX BTC/VND execution.
LIMIT-only order generation, inventory checks, performance tracking, and lifecycle management.
"""

import time
from typing import Any, Dict, List, Optional
from monitoring.logger import get_logger

logger = get_logger("strategy")


class BaseStrategy:
    """Base class for all TCEX BTC/VND trading strategies."""

    def __init__(
        self,
        strategy_id: str,
        name: str,
        family: str,
        account_id: str,
        role: str,
        allocated_capital_vnd: float,
        params: Optional[Dict[str, Any]] = None,
        status: str = "ACTIVE",
    ):
        self.strategy_id = strategy_id
        self.name = name
        self.family = family
        self.account_id = account_id
        self.role = role
        self.allocated_capital_vnd = allocated_capital_vnd
        self.params = params or {}
        self.status = status  # ACTIVE, REGISTERED, DISABLED_DATA_REQUIREMENT, PAPER_ONLY

        # Strategy runtime state
        self.open_orders: List[str] = []
        self.last_signal_time: float = 0.0
        self.signal_cooldown_sec: float = float(self.params.get("cooldown_sec", 10.0))

        # Minimum order size on TCEX (0.01 BTC)
        self.min_order_qty_btc = float(self.params.get("min_order_qty_btc", 0.01))
        self.order_size_btc = float(self.params.get("order_size_btc", 0.01))

        # Position tracking & TP / SL parameters
        self.position_btc: float = 0.0
        self.entry_price: float = 0.0
        self.peak_price: float = 0.0
        self.tp_pct: float = float(self.params.get("tp_pct", 0.020))  # Take-profit: +2.0%
        self.sl_pct: float = float(self.params.get("sl_pct", 0.025))  # Stop-loss: -2.5%
        self.trailing_trigger_pct: float = float(self.params.get("trailing_trigger_pct", 0.015))  # Activate trailing at +1.5%
        self.trailing_callback_pct: float = float(self.params.get("trailing_callback_pct", 0.008))  # Trail 0.8% from peak

    def check_tp_sl(self, market_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Evaluate built-in Take-Profit, Stop-Loss, Trailing-Stop, and Cash-Relief Inventory Balancing.
        Emits LIMIT SELL signals when conditions are satisfied.
        """
        account_btc = market_data.get("account_btc", 0.0)
        unreserved_btc = market_data.get("unreserved_btc", account_btc)
        account_vnd = market_data.get("account_vnd", 100_000_000.0)
        best_bid = market_data.get("best_bid")
        current_price = best_bid or market_data.get("mid_price")

        if not current_price or unreserved_btc < (self.min_order_qty_btc - 1e-6):
            return None

        # Determine reference entry price
        entry_price = self.entry_price
        if entry_price <= 0:
            entry_price = 1_520_000_000.0  # Conservative baseline for initial position

        pnl_pct = (current_price - entry_price) / entry_price

        # Update peak price for trailing stop
        if current_price > self.peak_price:
            self.peak_price = current_price

        # 1. Take-Profit (Target: +2.0%)
        if pnl_pct >= self.tp_pct:
            sell_price = round(best_bid, 2)
            logger.info(
                f"[{self.strategy_id}] Take-Profit triggered: Entry={entry_price:,.2f}, "
                f"Current={current_price:,.2f} (+{pnl_pct*100:.2f}%)"
            )
            return {"side": "SELL", "price": sell_price, "quantity": self.order_size_btc, "reason": "TAKE_PROFIT"}

        # 2. Trailing-Stop
        peak_gain = (self.peak_price - entry_price) / entry_price
        if peak_gain >= self.trailing_trigger_pct:
            pullback = (self.peak_price - current_price) / self.peak_price
            if pullback >= self.trailing_callback_pct:
                sell_price = round(best_bid, 2)
                logger.info(
                    f"[{self.strategy_id}] Trailing-Stop triggered: Peak={self.peak_price:,.2f}, "
                    f"Current={current_price:,.2f} (Pullback: {pullback*100:.2f}%)"
                )
                return {"side": "SELL", "price": sell_price, "quantity": self.order_size_btc, "reason": "TRAILING_STOP"}

        # 3. Stop-Loss (Target: -2.5%)
        if pnl_pct <= -self.sl_pct:
            sell_price = round(best_bid, 2)
            logger.warning(
                f"[{self.strategy_id}] Stop-Loss triggered: Entry={entry_price:,.2f}, "
                f"Current={current_price:,.2f} ({pnl_pct*100:.2f}%)"
            )
            return {"side": "SELL", "price": sell_price, "quantity": self.order_size_btc, "reason": "STOP_LOSS"}

        # 4. Cash-Relief Inventory Balancing:
        # If account cash is low (< 25M VND) and BTC >= 0.05, sell 0.01 BTC at near-par (>= -0.5%)
        # to restore liquidity for new market opportunities.
        if account_vnd < 25_000_000.0 and account_btc >= 0.05:
            if pnl_pct >= -0.005:
                sell_price = round(best_bid, 2)
                logger.info(
                    f"[{self.strategy_id}] Cash-Relief Inventory SELL: Cash={account_vnd:,.2f} VND, "
                    f"BTC={account_btc:.4f} -> restoring liquidity"
                )
                return {"side": "SELL", "price": sell_price, "quantity": self.order_size_btc, "reason": "CASH_RELIEF_REBALANCE"}

        return None

    def on_tick(self, market_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Evaluate market conditions on each tick.
        Prioritizes Take-Profit and Stop-Loss management before new entries.
        """
        if self.status not in ("ACTIVE", "REGISTERED", "PAPER_ONLY"):
            return None

        # Respect signal cooldown
        now = time.time()
        if (now - self.last_signal_time) < self.signal_cooldown_sec:
            return None

        # 1. Evaluate built-in TP / SL / Trailing Stop first
        tp_sl_signal = self.check_tp_sl(market_data)
        if tp_sl_signal:
            self.last_signal_time = now
            return tp_sl_signal

        # 2. Evaluate strategy alpha signal
        signal = self.generate_signal(market_data)
        if signal:
            side = signal.get("side", "").upper()
            if side == "BUY":
                unreserved_vnd = market_data.get("unreserved_vnd", market_data.get("account_vnd", 100_000_000.0))
                req_notional = float(signal.get("price", 0.0)) * float(signal.get("quantity", 0.0))
                if (req_notional - unreserved_vnd) > 1.0:
                    return None  # Insufficient unreserved cash, skip signal
            elif side == "SELL":
                unreserved_btc = market_data.get("unreserved_btc", market_data.get("account_btc", 0.0))
                req_qty = float(signal.get("quantity", 0.0))
                if (req_qty - unreserved_btc) > 1e-6:
                    return None  # Insufficient unreserved BTC, skip signal

            self.last_signal_time = now
        return signal

    def generate_signal(self, market_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """To be implemented by concrete strategy class."""
        raise NotImplementedError

    def on_order_submitted(self, client_order_id: str, side: str, price: float, quantity: float):
        self.open_orders.append(client_order_id)
        side_upper = side.upper()
        if side_upper == "BUY":
            if self.position_btc > 0:
                self.entry_price = (self.entry_price * self.position_btc + price * quantity) / (self.position_btc + quantity)
            else:
                self.entry_price = price
            self.position_btc += quantity
            self.peak_price = max(self.peak_price, price)
        elif side_upper == "SELL":
            self.position_btc = max(0.0, self.position_btc - quantity)
            if self.position_btc == 0.0:
                self.entry_price = 0.0
                self.peak_price = 0.0

    def on_order_filled(self, client_order_id: str):
        if client_order_id in self.open_orders:
            self.open_orders.remove(client_order_id)

    def on_order_canceled(self, client_order_id: str):
        if client_order_id in self.open_orders:
            self.open_orders.remove(client_order_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "family": self.family,
            "account_id": self.account_id,
            "role": self.role,
            "allocated_capital_vnd": self.allocated_capital_vnd,
            "status": self.status,
            "params": self.params,
        }
