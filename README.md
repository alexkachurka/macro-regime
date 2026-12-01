# Daily Macro Regime

**Live deployment:** [macro-regime-zihs.onrender.com](https://macro-regime-zihs.onrender.com)

Five daily market-risk signals: Brent, US 2Y, VIX/VIX3M, HY OAS, and RSP/SPY breadth (proxy). Condition + Momentum; S&P 500 overlay for context.

## VIX momentum

Condition retains the five-session VIX and VIX/VIX3M averages and the 20-session ratio change. Momentum compares the latest three-session averages with the three-session averages ending five trading sessions earlier. A decrease of more than 2 VIX points or 0.03 in the ratio is improving; an increase beyond either threshold is deteriorating; opposite directional triggers are mixed, otherwise stable. Momentum does not change the Condition vote or Credit Veto.

## Credit Veto

- **Risk On:** VIX and HY positive, ≥3 positive, ≤1 negative, ≥4 available.
- **Risk Off:** ≥3 negative and net ≤−2; simultaneous VIX/HY stress overrides immediately.
- **Unclear:** otherwise. Switches into Risk On/Off need 5 confirmations; into Unclear, 10. Normal dwell: 10 observed weekdays.
- **No HY:** four-factor provisional regime (VIX positive, ≥3 positive for Risk On); hatched history and coverage labels. FRED limits ICE OAS to a rolling three years. Optional authorized historical CSV: `HY_CSV_PATH` or `HY_CSV_URL` (date,value; ICE BAMLH0A0HYM2, percent).
- Retrospective 2024–26 comparison: 20-session downside ≥5% occurred on 7.6% of Risk On observations vs 18.0% outside Risk On (asymmetric confirmation; 29 switches vs 35 previously). Overlapping windows, revised data, short sample; not independent validation. Four-factor fallback was not tested in that comparison.

## Run

```sh
pip install -r requirements.txt
python -m unittest test_dashboard.py
python main.py
```

Render + Neon PostgreSQL (`DATABASE_URL`); GitHub Actions starts sync at 01:00 New York time and rechecks throughout the day. Failed sources retry independently (5/15/30/60-minute backoff); DB writes are idempotent. Full success is recorded only after all sources succeed. Optional `FRED_API_KEY`, `DASHBOARD_PASSWORD`, authorized `BREADTH_CSV_URL` or `BREADTH_CSV_PATH`. SQLite for local use only. Data: FRED, Stooq, Yahoo. Respect provider terms, especially ICE internal-use restrictions; restrict access unless redistribution is authorized. Never commit secrets or raw licensed data.
