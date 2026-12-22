# Run Polybot

Complete the [setup](SETUP.md) first. In a new shell, change to the repository root and activate the environment with `source .venv/bin/activate`.

## Commands

| Command | Behavior |
| --- | --- |
| `python bot.py --once --stake 25` | Wait for one minute-three check in paper mode, then exit. This may take five minutes. |
| `python bot.py` | Continuous paper mode with a $5 cap. |
| `python bot.py --stake 25` | Continuous paper mode with a $25 cap. |
| `python bot.py --accuracy` | Show the local win rate separately for paper signals and filled live orders. |
| `python bot.py --pnl` | Use private exchange executions and recorded outcomes to calculate live profit after commissions, before account rebates. |
| `python bot.py --live --stake 25` | **Submit real orders** continuously, up to $25 per eligible five-minute window. |

Only `--live` enables real orders. It defaults to a $25 cap and rejects larger values. The cap applies to each order, so losses can accumulate across markets. Stop the process with Ctrl+C. An order that has already filled remains open until settlement.

## Check the ETH quote guard

Both paper and live mode apply the guard automatically. The startup line includes `ETH quote guard: skip drops >= 1 cent at RMS >= 15 bps`.

For example, if the favorite falls from 90¢ to 89¢ and recent ETH volatility is 15 basis points, the bot logs `skipped | ETH quote guard | 0.90 to 0.89 at 15.00 bps RMS`. It records the reason in `favorite_minute3_checks.skip_reason` before any order is reserved. At 14 basis points, the same price drop passes this check. An unchanged quote also passes. All other entry checks still apply.

## Keep the ledger across restarts

The default file is `orders-us.sqlite3` next to `bot.py`. Use `--state /absolute/path/to/orders-us.sqlite3` on every command to select a different file. The ledger records paper and live checks separately. Run one live process per account and preserve its ledger. A fresh ledger cannot detect orders placed by a different installation.

For an existing VM, stop the old process before switching versions. Keep the private `.env` and original live database on the VM. Start the new version against that same database. The previous ETH flags `--favorite-3m --assets eth` and `--volatility-3m` still work. No strategy-selection flag is needed.

For example, to inspect a VM ledger at a different path without sending orders, run

```sh
python bot.py --accuracy --state /absolute/path/to/orders-us.sqlite3
python bot.py --pnl --state /absolute/path/to/orders-us.sqlite3
```

## Reading the results

Paper trades are eligible quotes and assume the displayed size fills. Live results count any positive fill once, including a partially filled order whose remainder expired. Zero fills are excluded. Results use the [official settlement](https://docs.polymarket.us/api-reference/markets/get-market-settlement).

The running bot refreshes pending settlements after each check. `--accuracy` reads only local data, so the most recent trade may be pending. `--pnl` reads [account activity](https://docs.polymarket.us/api-reference/portfolio/get-activities) and uses actual prices, quantities and fees for matched live orders in this ledger. It reports pending and unfilled orders separately. The report covers all recorded ETH volatility trades across stake sizes. It assumes positions are held until settlement.

## Before a restart

- Stop the current instance before opening the live ledger from another process.
- If a submission was unconfirmed, check the exchange order history. Keep the existing reservation in the ledger.
- Use the same API account and absolute database path on restart.

[Project overview](../README.md) · [Setup](SETUP.md)
