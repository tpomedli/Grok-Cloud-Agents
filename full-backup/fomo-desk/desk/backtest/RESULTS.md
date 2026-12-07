# FOMO desk offline backtest (Nov 28 2026, ~4:40 AM CT)
Read-only with respect to the live desk. Data: backup copy desk_copy.db + public GeckoTerminal 1-minute candles (ohlcv_cache.json).

Rerun: `python3 fetch_ohlcv.py` (only when there are new candidates) -> `python3 backtest.py` (full grid -> results.csv, about 12 min)
-> `venv-bt/bin/python analyze.py` (report.json, trades_named.csv, charts/) -> `python3 sensitivity.py` (sensitivity.json).

Files: backtest.py (simulator), results.csv (294,912 variants), report.json, trades_named.csv, sensitivity.json,
charts/1_equity_curves.png, charts/2_pnl_by_variant.png, charts/3_real_fill_paths.png.

Main points:
- The replay matches the 4 real fills exactly: -96/-23/-56/-82%, -$273.60 at the real sizes.
- Under the CURRENT rules the desk takes 0 trades. The 4:18 AM CT re-check ("fell >=15% vs Analyst") blocks every dip entry, because the dip rule needs the price >=15% under high10.
- No dip-entry variant made money. The variants that made money all buy 1 minute after the pass, take 100% profit at +50%, and use a 15% stop.
- The best result (+$513, 20 trades) mostly comes from rejected coins and from on-chain 1-minute prices. On the desk's own DexScreener feed it is +$143. With passed coins only it is +$73. With intrabar wicks it is +$30. It is a hypothesis to test, not proven.
