#!/usr/bin/env python3
"""Export Scalable Capital transactions via the official `sc` CLI into Wealth CSVs.

Requires `sc` (https://github.com/ScalableCapital/scalable-cli) with an active
session (`sc login --local-read-only` or `sc login`).

Produces UTF-8 (with BOM), semicolon-delimited CSVs matching Wealth's
`ScalableCapitalParser` format (`docs/scalable-capital-csv.md`), tagged with
`account=broker` or `account=savings` so Wealth validates the target account.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
from decimal import Decimal
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

CSV_HEADER = [
    "date",
    "status",
    "type",
    "sub_type",
    "side",
    "isin",
    "description",
    "quantity",
    "amount",
    "currency",
    "is_cancellation",
    "account",
]

MAX_PAGES = 500

# Scalable's Overnight Savings API returns unsigned positive magnitudes for
# outflows (unlike the Broker API, which already returns signed amounts).
# Mirrors Scalable's own frontend sign normalization so Wealth's
# ScalableCapitalParser sees the expected signed amounts (negative = outflow).
SAVINGS_OUTFLOW_SUBTYPES = frozenset(
    {
        "WITHDRAWAL",
        "CASH_TRANSFER_OUT",
        "FEE",
        "TAX",
        "CARD_WITHDRAWAL",
        "PURCHASE",
    }
)


class ScError(RuntimeError):
    pass


def run_sc(sc_bin: str, args: list[str]) -> dict[str, Any]:
    cmd = [sc_bin, *args, "--json"]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise ScError(
            f"Could not find `{sc_bin}` on PATH. Install scalable-cli first: "
            "https://github.com/ScalableCapital/scalable-cli"
        ) from exc

    raw = proc.stdout.strip()
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ScError(
                f"`{' '.join(cmd)}` returned non-JSON output (exit {proc.returncode}): {raw[:300]}"
            ) from exc
    else:
        err_out = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise ScError(f"`{' '.join(cmd)}` failed: {err_out}")

    if not payload.get("ok"):
        err = payload.get("error") or {}
        code = err.get("code") or "error"
        msg = err.get("message") or proc.stderr.strip() or "unknown error"
        hints = payload.get("hints") or []
        hint_txt = f" ({'; '.join(hints)})" if hints else ""
        raise ScError(f"sc {code}: {msg}{hint_txt}")

    return payload


def format_decimal(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return ""
        d = Decimal(str(value))
    else:
        d = Decimal(str(value).strip())
    # Fixed-point without scientific notation; strip unnecessary trailing zeros.
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s == "-0":
        return "0"
    return s


def sanitize_description(value: Any) -> str:
    if value is None:
        return ""
    # Replace semicolons so Wealth's delimiter auto-detection always sees ';'
    # unambiguously and hash compatibility with previous exports is preserved.
    return " ".join(str(value).splitlines()).replace(";", ",").strip()


def normalize_date_bound(value: str | None, end_of_day: bool = False) -> str | None:
    if not value:
        return None
    v = value.strip()
    if "T" in v:
        return v
    return f"{v}T23:59:59Z" if end_of_day else f"{v}T00:00:00Z"


def item_to_row(item: dict[str, Any], account_kind: str) -> list[str]:
    dt_raw = item.get("last_event_datetime") or item.get("lastEventDateTime") or ""
    date_str = str(dt_raw)[:10]

    status = str(item.get("status") or "").strip()
    tx_type = str(item.get("type") or "").strip()
    sub_type = str(
        item.get("security_transaction_type")
        or item.get("cash_transaction_type")
        or item.get("non_trade_security_transaction_type")
        or item.get("sub_type")
        or ""
    ).strip()
    side = str(item.get("side") or "").strip()
    isin = str(item.get("isin") or item.get("related_isin") or "").strip()
    description = sanitize_description(item.get("description"))

    qty_val = item.get("quantity")
    if qty_val is None:
        qty_val = item.get("eltif_quantity")
    quantity = format_decimal(qty_val)

    raw_amount = item.get("amount")
    is_cancel_bool = item.get("is_cancellation") is True
    if (
        account_kind == "savings"
        and not is_cancel_bool
        and sub_type.upper() in SAVINGS_OUTFLOW_SUBTYPES
        and isinstance(raw_amount, (int, float))
        and not isinstance(raw_amount, bool)
        and raw_amount > 0
    ):
        raw_amount = -raw_amount

    amount = format_decimal(raw_amount)
    currency = str(item.get("currency") or "EUR").strip() or "EUR"
    is_cancel = "true" if is_cancel_bool else "false"

    return [
        date_str,
        status,
        tx_type,
        sub_type,
        side,
        isin,
        description,
        quantity,
        amount,
        currency,
        is_cancel,
        account_kind,
    ]


def fetch_broker_transactions(
    sc_bin: str,
    portfolio_id: str,
    page_size: int,
    from_time: str | None,
    to_time: str | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor: str | None = None
    crypto_cursor: str | None = None
    fetch_main = True
    fetch_crypto = True

    for page in range(1, MAX_PAGES + 1):
        args = [
            "broker",
            "transactions",
            "--portfolio-id",
            portfolio_id,
            "--page-size",
            str(page_size),
            "--include-reinvestment-subtypes",
        ]
        if from_time:
            args += ["--from-time", from_time]
        if to_time:
            args += ["--to-time", to_time]
        if cursor:
            args += ["--cursor", cursor]
        if crypto_cursor:
            args += ["--crypto-cursor", crypto_cursor]

        payload = run_sc(sc_bin, args)
        result = (payload.get("data") or {}).get("result") or {}

        added = 0
        if fetch_main:
            for item in result.get("items") or []:
                item_id = item.get("id")
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                items.append(item)
                added += 1

        crypto = result.get("crypto") or {}
        if fetch_crypto:
            for item in crypto.get("items") or []:
                item_id = item.get("id")
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                items.append(item)
                added += 1

        next_cursor = result.get("cursor") if fetch_main else None
        next_crypto = crypto.get("cursor") if fetch_crypto else None

        if not next_cursor or next_cursor == cursor:
            fetch_main = False
            next_cursor = None
        if not next_crypto or next_crypto == crypto_cursor:
            fetch_crypto = False
            next_crypto = None

        print(
            f"  [broker {portfolio_id}] page {page}: +{added} items (total {len(items)})",
            file=sys.stderr,
        )

        if not fetch_main and not fetch_crypto:
            break
        cursor = next_cursor
        crypto_cursor = next_crypto
    else:
        print(
            f"  [broker {portfolio_id}] warning: reached MAX_PAGES={MAX_PAGES}, export may be truncated",
            file=sys.stderr,
        )

    return items


def fetch_overnight_transactions(
    sc_bin: str,
    savings_account_id: str | None,
    page_size: int,
    from_time: str | None,
    to_time: str | None,
) -> tuple[str, str, list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor: str | None = None
    resolved_id = savings_account_id or ""
    display_name = "savings"

    for page in range(1, MAX_PAGES + 1):
        args = ["overnight", "transactions", "--page-size", str(page_size)]
        if savings_account_id:
            args += ["--savings-account-id", savings_account_id]
        if from_time:
            args += ["--from-time", from_time]
        if to_time:
            args += ["--to-time", to_time]
        if cursor:
            args += ["--cursor", cursor]

        payload = run_sc(sc_bin, args)
        data = payload.get("data") or {}
        if not resolved_id:
            resolved_id = str(data.get("savings_account_id") or "")
        acct = data.get("account") or {}
        if acct.get("display_name"):
            display_name = str(acct["display_name"])

        result = data.get("result") or {}
        added = 0
        for item in result.get("items") or []:
            item_id = item.get("id")
            if item_id and item_id in seen_ids:
                continue
            if item_id:
                seen_ids.add(item_id)
            items.append(item)
            added += 1

        next_cursor = result.get("cursor")
        print(
            f"  [savings {resolved_id or display_name}] page {page}: +{added} items (total {len(items)})",
            file=sys.stderr,
        )
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    else:
        print(
            f"  [savings {resolved_id}] warning: reached MAX_PAGES={MAX_PAGES}, export may be truncated",
            file=sys.stderr,
        )

    return resolved_id, display_name, items


def write_csv(
    path: Path,
    items: list[dict[str, Any]],
    account_kind: str,
    include_unsettled: bool,
) -> tuple[int, int]:
    rows: list[list[str]] = []
    skipped = 0
    for item in items:
        status = str(item.get("status") or "").strip().upper()
        if not include_unsettled and status and status != "SETTLED":
            skipped += 1
            continue
        if item.get("unknown_summary_type"):
            print(
                f"  warning: transaction {item.get('id')!r} has unknown summary type ({item.get('summary_type')!r})",
                file=sys.stderr,
            )
        rows.append(item_to_row(item, account_kind))

    if not rows:
        return 0, skipped

    path.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 with BOM matches docs/scalable-capital-csv.md and opens cleanly in Excel.
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(CSV_HEADER)
        writer.writerows(rows)

    return len(rows), skipped


def discover_broker_portfolios(sc_bin: str, explicit_id: str | None) -> list[str]:
    if explicit_id:
        return [explicit_id]
    payload = run_sc(sc_bin, ["broker", "portfolios"])
    portfolios = (payload.get("data") or {}).get("portfolios") or []
    ids = [str(p["portfolio_id"]) for p in portfolios if p.get("portfolio_id")]
    if not ids:
        auto_id = ((payload.get("data") or {}).get("resolution") or {}).get("auto_resolved_portfolio_id")
        if auto_id:
            ids = [str(auto_id)]
    return ids


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export Scalable Capital transactions via `sc` CLI into Wealth CSV files.",
    )
    parser.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        default=Path("exports/scalable"),
        help="Output directory for generated CSV files (default: exports/scalable)",
    )
    parser.add_argument(
        "--only",
        choices=["broker", "savings"],
        default=None,
        help="Export only broker or only overnight savings transactions (default: both)",
    )
    parser.add_argument(
        "--portfolio-id",
        default=None,
        help="Export only a specific broker portfolio ID (default: all accessible portfolios)",
    )
    parser.add_argument(
        "--savings-account-id",
        default=None,
        help="Overnight savings account ID override (default: auto-resolved by sc)",
    )
    parser.add_argument(
        "--from",
        dest="from_date",
        default=None,
        help="Include transactions from this date/timestamp (YYYY-MM-DD or ISO-8601)",
    )
    parser.add_argument(
        "--to",
        dest="to_date",
        default=None,
        help="Include transactions up to this date/timestamp (YYYY-MM-DD or ISO-8601)",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=100,
        help="Items per API page, 1..100 (default: 100)",
    )
    parser.add_argument(
        "--include-unsettled",
        action="store_true",
        help="Include CANCELLED/REJECTED/PENDING rows (default: only SETTLED rows)",
    )
    parser.add_argument(
        "--sc-bin",
        default="sc",
        help="Path to the `sc` CLI binary (default: sc)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if not (1 <= args.page_size <= 100):
        print("Error: --page-size must be between 1 and 100", file=sys.stderr)
        return 2

    if shutil.which(args.sc_bin) is None and not Path(args.sc_bin).is_file():
        print(
            f"Error: `{args.sc_bin}` not found. Install scalable-cli and run `sc login --local-read-only`.",
            file=sys.stderr,
        )
        return 1

    from_time = normalize_date_bound(args.from_date, end_of_day=False)
    to_time = normalize_date_bound(args.to_date, end_of_day=True)
    today = dt.date.today().isoformat()

    written: list[tuple[Path, int, int]] = []

    try:
        if args.only in (None, "broker"):
            portfolio_ids = discover_broker_portfolios(args.sc_bin, args.portfolio_id)
            if not portfolio_ids:
                print("Warning: no broker portfolios found.", file=sys.stderr)
            for pid in portfolio_ids:
                items = fetch_broker_transactions(
                    args.sc_bin, pid, args.page_size, from_time, to_time
                )
                suffix = f"-{pid}" if len(portfolio_ids) > 1 or args.portfolio_id else ""
                out_path = args.out_dir / f"scalable-broker{suffix}-{today}.csv"
                count, skipped = write_csv(out_path, items, "broker", args.include_unsettled)
                if count:
                    written.append((out_path, count, skipped))
                else:
                    print(
                        f"  [broker {pid}] 0 settled rows ({skipped} non-settled skipped); not writing empty CSV.",
                        file=sys.stderr,
                    )

        if args.only in (None, "savings"):
            try:
                sid, _name, items = fetch_overnight_transactions(
                    args.sc_bin,
                    args.savings_account_id,
                    args.page_size,
                    from_time,
                    to_time,
                )
            except ScError as exc:
                if args.only == "savings":
                    raise
                print(f"Note: skipping overnight savings ({exc})", file=sys.stderr)
            else:
                suffix = f"-{sid}" if args.savings_account_id else ""
                out_path = args.out_dir / f"scalable-savings{suffix}-{today}.csv"
                count, skipped = write_csv(out_path, items, "savings", args.include_unsettled)
                if count:
                    written.append((out_path, count, skipped))
                else:
                    print(
                        f"  [savings {sid}] 0 settled rows ({skipped} non-settled skipped); not writing empty CSV.",
                        file=sys.stderr,
                    )
    except ScError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not written:
        print("No transactions exported.", file=sys.stderr)
        return 0

    print("\nExported:")
    for path, count, skipped in written:
        skip_note = f" ({skipped} non-settled skipped)" if skipped else ""
        print(f"  {path}  ({count} rows{skip_note})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
