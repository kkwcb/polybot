# Polybot

A Python bot for Polymarket US five-minute ETH Up/Down markets. It checks the favorite three minutes into each market, filters trades against recent ETH volatility and records decisions in SQLite.

**Paper mode is the default.** Only `--live` submits real orders. The live cap is $25 per market.

[Set up Python and API credentials](docs/SETUP.md) · [Run, monitor and restart](docs/RUNNING.md)

## Try it locally

From the repository root on macOS or Linux with Python 3.11 or newer, run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests
python bot.py --help
```

The tests need no API credentials. For market data, create a private `.env` from [the blank example](.env.example) and supply `POLYMARKET_KEY_ID` and `POLYMARKET_SECRET_KEY` from the [Polymarket US developer portal](https://polymarket.us/developer). Both paper and live modes use an authenticated market-data stream.

Verify the connection, run a single paper check, then inspect the local results.

```sh
python bot.py --check-auth
python bot.py --once --stake 25
python bot.py --accuracy
```

## Entry rule

1. Open the ETH order-book stream five seconds before minute three. At minute three, take the midpoint of the best bid and offer. Above 50¢ favors Up, below 50¢ favors Down. Skip ties.
2. Average the ten complete one-second ETH reference prices immediately before the check. Compare that average to the opening price. The move must agree with the favorite and reach at least half the root mean square of the last 24 adjacent five-minute opening returns. Require at least 12 valid returns.
3. Size the order at the initial quote, allowing for fees. After at least one second, require a newer book and enough size at the same price or better. Skip missing, stale or inconsistent data.
4. **Skip a falling quote in high volatility.** If the favorite gets at least 1¢ cheaper during confirmation and the recent root mean square (RMS) return from step 2 is at least 15 basis points (0.15%), skip the order. For Up, compare the best asks. For Down, compare $1 minus the best bid at each snapshot.
5. In live mode, check buying power and reserve the market in SQLite before sending a single immediate-or-cancel limit order within the three-second submission window. An uncertain response blocks a second submission. Inspect the exchange directly if a submission remains unconfirmed.

## Repository layout

- `bot.py` handles the command line and selects paper or live mode.
- `eth_bot/strategy.py` discovers markets and checks signals, price and depth.
- `eth_bot/trading.py` schedules checks and verifies order fills.
- `eth_bot/api.py` and `eth_bot/book.py` handle signed API requests and the order-book stream.
- `eth_bot/ledger.py` and `eth_bot/report.py` manage local state and reporting.
- `tests/` contains offline tests.

The repository includes a blank `.env.example`. Keep credentials, SQLite files, logs and trade exports private. Review `git status --short` before sharing changes.

## License

[MIT](LICENSE)
