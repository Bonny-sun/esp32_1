# Vendored from github.com/Bonny-sun/auto-stock-picker

These files (`config.py`, `modules/indicators.py`, `modules/data_fetcher.py`,
`modules/week_screener.py`, `modules/market_universe.py`,
`modules/combo_screener.py`) are unmodified copies taken from
auto-stock-picker's own repo root / `modules/` at commit
`d5f6effdc06c7e2575c12b887c810c126cceee4f`, for `worker/e_screener_push.py`
to import (see that file's own module docstring for why — same
"independent copy, not a shared import" reasoning as `worker/stock_alerts.py`,
since Render only builds this repo, not auto-stock-picker).

There is no automatic sync between the two repos. If `combo_screener.py` (or
anything it transitively depends on) changes upstream, re-copy the affected
file(s) here by hand and bump the commit hash above.

Only `config.py` and the five `modules/*.py` files above are kept — the rest
of auto-stock-picker (app.py, pages/, other modules/*.py, data/) isn't needed
for `run_combo_screener()` and was left out.
