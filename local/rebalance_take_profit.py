#!/usr/bin/env python3
"""
rebalance_take_profit.py
Automated Rebalancing & Take-Profit Script for TCEX 20 Accounts.
Sells excess BTC accumulated (keeping target 0.04 BTC) at current market bid
to realize profits and replenish VND cash to ~75M - 85M VND per account.
"""

import argparse
import json
import os
import sys
import time
from tabulate import tabulate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from engine.account_manager import AccountManager
from exchange.market_data import MarketDataManager
from monitoring.logger import setup_logger, get_logger

logger = setup_logger("rebalance_take_profit")


def rebalance_accounts(
    target_btc: float = 0.04,
    min_sell_qty: float = 0.01,
    dry_run: bool = False,
):
    config_file = os.path.join(BASE_DIR, "config.json")
    with open(config_file, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    session_key = cfg.get("system", {}).get("session_key", "dc1tpbu76rkff8gccfug")
    base_url = cfg.get("system", {}).get("base_url", "https://simulation.the20.sg")

    csv_candidates = [
        os.path.join(BASE_DIR, "accounts.csv"),
        "/app/local/accounts.csv",
        os.path.join(BASE_DIR, "new-temp-accounts-global (1).csv"),
        os.path.join(os.path.dirname(BASE_DIR), "new-temp-accounts-global (1).csv"),
    ]
    csv_file = next((c for c in csv_candidates if os.path.isfile(c)), csv_candidates[-1])

    account_mgr = AccountManager(csv_path=csv_file, base_url=base_url, session_key=session_key)
    account_mgr.load_accounts()

    first_adapter = account_mgr.get_adapter("ACC-01")
    md = MarketDataManager(spot_client=first_adapter.client, session_key=session_key)
    md.refresh()
    best_bid, best_ask = md.get_best_bid_ask()
    mid = md.get_mid_price() or 1550000000.0

    sell_price = best_bid or mid
    print("=" * 80)
    print(f"TCEX TAKE-PROFIT & CAPITAL REBALANCE TOOL")
    print(f"Market Price   : Best Bid = {best_bid:,.2f} VND | Best Ask = {best_ask:,.2f} VND")
    print(f"Execution Price: {sell_price:,.2f} VND (LIMIT SELL at Best Bid)")
    print(f"Target Hold BTC: {target_btc:.4f} BTC per account")
    print(f"Mode           : {'[SIMULATION / DRY-RUN]' if dry_run else '[LIVE EXECUTION]'}")
    print("=" * 80)

    rows = []
    total_btc_sold = 0.0
    total_vnd_received = 0.0

    for acc_id in sorted(account_mgr.accounts.keys()):
        adapter = account_mgr.get_adapter(acc_id)
        if not adapter:
            continue

        bals = adapter.get_balances()
        vnd_before = bals.get("VND", 0.0)
        btc_before = bals.get("BTC", 0.0)

        excess_btc = round(btc_before - target_btc, 2)
        if excess_btc < min_sell_qty:
            rows.append([acc_id, f"{vnd_before:,.2f}", f"{btc_before:.4f}", "0.0000", "SKIPPED (Balance <= target)", f"{vnd_before:,.2f}", f"{btc_before:.4f}"])
            continue

        sell_qty = excess_btc
        notional_est = sell_qty * sell_price

        if dry_run:
            rows.append([acc_id, f"{vnd_before:,.2f}", f"{btc_before:.4f}", f"{sell_qty:.4f}", f"DRY-RUN SELL {sell_qty:.4f} BTC", f"{vnd_before + notional_est:,.2f}", f"{btc_before - sell_qty:.4f}"])
            total_btc_sold += sell_qty
            total_vnd_received += notional_est
            continue

        # Execute Live SELL
        cl_oid = f"REBALANCE_TP_{acc_id}_{int(time.time()*1000)}"
        status_msg = "SUCCESS"
        try:
            res = adapter.place_limit_order(
                symbol="BTC_VND",
                side="SELL",
                quantity=sell_qty,
                price=sell_price,
                client_order_id=cl_oid,
                strategy_name="REBALANCE_TP",
            )
            time.sleep(0.3)
            # Recheck balance
            bals_after = adapter.get_balances()
            vnd_after = bals_after.get("VND", vnd_before)
            btc_after = bals_after.get("BTC", btc_before)
            total_btc_sold += (btc_before - btc_after)
            total_vnd_received += (vnd_after - vnd_before)
            rows.append([acc_id, f"{vnd_before:,.2f}", f"{btc_before:.4f}", f"{sell_qty:.4f}", "ORDER_SUBMITTED", f"{vnd_after:,.2f}", f"{btc_after:.4f}"])
        except Exception as e:
            rows.append([acc_id, f"{vnd_before:,.2f}", f"{btc_before:.4f}", f"{sell_qty:.4f}", f"ERROR: {str(e)[:30]}", f"{vnd_before:,.2f}", f"{btc_before:.4f}"])

    headers = ["Account", "VND Before", "BTC Before", "Sell Qty", "Action", "VND After", "BTC After"]
    print(tabulate(rows, headers=headers, tablefmt="grid"))
    print("\n" + "=" * 80)
    print(f"REBALANCE SUMMARY:")
    print(f"Total BTC Sold      : {total_btc_sold:.4f} BTC")
    print(f"Total Cash Received : {total_vnd_received:,.2f} VND")
    print("=" * 80)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rebalance TCEX Accounts & Take Profit")
    parser.add_argument("--target-btc", type=float, default=0.04, help="Target BTC balance to retain per account (default: 0.04)")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without placing orders")
    args = parser.parse_args()

    rebalance_accounts(target_btc=args.target_btc, dry_run=args.dry_run)
