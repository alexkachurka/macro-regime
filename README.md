# Macro Regime
A minimal daily market dashboard with a Python HTTP server, SQLite/Postgres, historical observations, five signals, synchronized charts and custom date ranges. No frontend build step.

## Local run
`python main.py` then open http://localhost:8000. The server checks the most recent due 01:00 America/New_York daily sync on startup and every minute while awake. A durable database claim prevents repeated collection. Missing series remain visibly unavailable. There is no manual refresh button.

## Replit
Import these project files into a Python Replit. Click Run. The included `.replit` sets the web port. For continuously available updates, publish to a Reserved VM (costs may apply); add persistent PostgreSQL via Replit Database or another provider and set `DATABASE_URL` as a secret. Install `requirements.txt` (`pip install -r requirements.txt`) if using Postgres. Otherwise SQLite is stored in `macro.sqlite3`; use a persistent volume or back up that file because deployment filesystems may be ephemeral. A public deployment exposes the dashboard's market data; use a private deployment/access control where appropriate and check provider redistribution terms before publishing publicly.

## Sources
- FRED daily CSV: DCOILBRENTEU (Brent spot), DGS2 (2Y yield), VIXCLS and VXVCLS (30D and 3M implied volatility; proxy for futures curve), BAMLH0A0HYM2 (HY OAS), SP500 (benchmark). Set optional `FRED_API_KEY` for official API. Backfills available history since 2000; coverage varies by series and provider retention policies.
- Stooq daily ETF closes, Yahoo chart fallback: RSP and SPY. Ratio is a proxy for relative breadth, not A/D line. Both data endpoints are best-effort and may block requests or require credentials.
- Actual A/D line: set `BREADTH_CSV_URL` to a licensed/authorized CSV feed, or `BREADTH_CSV_PATH` to a local file. CSV must have `date,value` columns with ISO dates and cumulative A/D values. Once actual history is loaded, it replaces the proxy and is tracked separately; configure an ongoing source, otherwise stale data is excluded. Prefer an S&P 500 A/D line for benchmark alignment. Use provider data only with permission.

## Signal method
Hover over a chart or its ? button for the applicable signal rule and decision explanation; see `signals()` and `RULES` in `main.py`. Five votes; risk on requires at least four available, at least three positive and no negative. Risk off requires at least four available, at least three negative and net ≤−2, or immediate dual VIX/HY stress override. Ordinary transitions require five confirmations and ten observed weekdays of dwell. Historical calculations use observation dates and latest revised values, not point-in-time publication vintages. Rules are heuristic, not validated. No dummy data is used in production. The app stores observations keyed by source and date; refreshes upsert corrections and preserve older rows that disappear from provider windows. No trade advice or automatic trading.

## Checks
`python -m unittest test_dashboard.py` runs offline synthetic tests. No real network data is embedded. External network and deployed runtime must be checked after import.

## Free hosting (Render + Neon)
1. Create a free PostgreSQL project at https://console.neon.tech/ and copy its connection string (including SSL parameters).
2. At https://dashboard.render.com/ select New > Blueprint, connect this repository and apply render.yaml. Supply DATABASE_URL when prompted. Set DASHBOARD_PASSWORD to a strong secret if restricting access to personal use; login with username macro.
3. Open the assigned onrender.com URL. First backfill may take several minutes. Render free instances sleep when idle; history remains in Neon.
4. GitHub Actions wakes the deployed Render service every day at 01:00 America/New_York and waits for its daily sync status. DST is handled by GitHub and Python zoneinfo. The job requires no database secret because the server already has DATABASE_URL. A startup after a missed run catches up on the latest due day. The schedule is best effort; GitHub may delay runs or disable schedules on inactive public repos. If the deployment URL changes, update STATUS_URL in the workflow.
5. Do not commit credentials or market data to the repository. Check provider terms for storage/redistribution (notably the ICE high-yield series); keep the dashboard private if required. Only use an authorized breadth feed.

Render's free local filesystem is ephemeral; do not rely on SQLite there. The app requires DATABASE_URL on Render. Free plans have quotas and may change. The web service and database are external services; this repository does not itself provision Neon.

## Neon CLI setup
Run locally in the repository root with Node.js and Python 3.11+ installed:
```sh
npm i -g neon@latest
neon init -y --org-id org-wandering-fire-98535263 --project-id restless-butterfly-39393909 --branch production --services postgres
neon deploy
python3 -m pip install -r requirements.txt
npm run build
npm run test:neon
npm start
```
If global installation is unavailable, use `npx neon@latest` instead of `neon`. Complete browser login if prompted. The CLI links your existing project, generates neon.ts, and supplies DATABASE_URL in .env.local or .env. The Python app loads both files without overriding environment variables. Do not commit .env files. The smoke test refuses to use SQLite by default; it checks actual PostgreSQL connectivity, creates/upserts/reads a temporary observation, starts the app's HTTP handler and verifies /api/data, and removes the temporary rows. For offline testing only: `npm run test:sqlite`. The build command compiles Python and runs unit tests; the frontend is static HTML and has no bundler.

## Context charts
S&P 500 (FRED SP500, approximately ten years of daily source history) and ICE DXY (Yahoo Finance DX-Y.NYB daily close, both query hosts tried) are context only and do not contribute votes. S&P 500 drawdown is calculated against the maximum close in stored history. Both use a 200-session moving average and 20-session return in their contextual classifications; chart overlays are hidden. A one-time DXY backfill runs on first deployment if no DXY observations exist; subsequent collection uses the regular daily sync. Historical hover tooltips report the selected observation's classification and reason. Source availability and provider terms apply.

## Regime model v2
Condition uses levels and smoothed 20-session changes; momentum separately describes improvement or deterioration. The dashboard explains all three color criteria on hover. Ordinary regime transitions require five consecutive observed weekdays and ten observed weekdays since the last switch. Simultaneous volatility and credit stress immediately overrides to risk off; insufficient coverage clears the verdict unless those two signals remain available and negative. Sparse series cannot masquerade as daily data. S&P 500 and DXY have contextual condition and momentum but never vote. Thresholds are heuristic and not backtested; historical classifications are recalculated from the latest stored observations, not immutable publication-time records.
