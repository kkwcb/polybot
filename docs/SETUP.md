# Set up Polybot

Use Python 3.11 or newer on macOS or Linux. Run these commands from the folder containing `bot.py`.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests
python bot.py --help
```

The tests run offline with synthetic data. They require no account or funds.

## Configure your own Polymarket US credentials

Both paper and live modes need API access for the [authenticated order book](https://docs.polymarket.us/api-reference/websocket/markets). Complete account verification, then sign in to the [Polymarket US developer portal](https://polymarket.us/developer) using your app sign-in method. Create an API key and save the secret when it appears. See the [official authentication guide](https://docs.polymarket.us/api-reference/authentication).

Create a private file next to `bot.py`. The first command preserves any existing file.

```sh
test -e .env || cp .env.example .env
chmod 600 .env
nano .env
```

| Variable | Value to enter |
| --- | --- |
| `POLYMARKET_KEY_ID` | Your API Key ID in UUID format |
| `POLYMARKET_SECRET_KEY` | The Base64-encoded Ed25519 secret from the same US API key |

The corresponding environment variables take precedence over `.env`. Never use a wallet seed phrase or wallet private key. Keep the real values out of source control, screenshots and shell commands. Keep the system clock synchronized for signed requests.

```sh
python bot.py --check-auth
```

This sends a read-only balance request and displays whether it succeeded. It does not display your balance.

## First paper check

```sh
python bot.py --once --stake 25
python bot.py --accuracy
```

A paper check waits for the next three-minute decision point. A skip is a valid result. The one-shot command exits before its market settles. Continuous mode updates outcomes on subsequent checks.

If authentication fails, confirm the system clock is synchronized, the Key ID and secret came from the same account, and an exported environment variable is not overriding the local file. If the secret was exposed, revoke it in the developer portal and replace it.

[Running and monitoring](RUNNING.md) · [Project overview](../README.md)
