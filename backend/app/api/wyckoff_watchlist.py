"""HTTP access to the persistent Wyckoff observation list."""

from __future__ import annotations

import math

from fastapi import APIRouter, HTTPException, Query, Request

from app.services import wyckoff_watchlist

router = APIRouter(prefix="/api/wyckoff/watchlist", tags=["wyckoff-watchlist"])


@router.get("")
def list_watchlist(request: Request, include_removed: bool = Query(False)):
    rows = wyckoff_watchlist.list_rows(request.app.state.repo.store.data_dir)
    if not include_removed:
        rows = [row for row in rows if row.get("status") == "active"]
    repo = request.app.state.repo
    enriched, as_of = repo.get_enriched_latest()
    by_symbol = (
        {str(row["symbol"]): row for row in enriched.iter_rows(named=True)}
        if not enriched.is_empty() and "symbol" in enriched.columns else {}
    )
    output = []
    for row in rows:
        quote = by_symbol.get(row["stock_code"], {})
        current_price = quote.get("raw_close")
        if not isinstance(current_price, (int, float)) or not math.isfinite(current_price):
            current_price = None
        change_pct = quote.get("change_pct")
        if not isinstance(change_pct, (int, float)) or not math.isfinite(change_pct):
            change_pct = None
        signal_price = row.get("signal_price")
        output.append({
            **{key: value for key, value in row.items() if key != "events"},
            "stock_name": quote.get("name") or row.get("stock_name") or "",
            "current_price": current_price,
            "change_pct": change_pct,
            "signal_return_pct": (
                (float(current_price) / float(signal_price) - 1) * 100
                if current_price is not None and signal_price and float(signal_price) > 0 else None
            ),
        })
    return {"as_of": str(as_of) if as_of else None, "rows": output}


@router.delete("/{symbol}")
def remove_watchlist(symbol: str, request: Request):
    if not wyckoff_watchlist.remove(request.app.state.repo.store.data_dir, symbol):
        raise HTTPException(status_code=404, detail="观察池中没有该股票")
    return {"removed": symbol}
