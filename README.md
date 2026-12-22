# DPoS Monitoring Tool for Delegates Across Multiple Chains

## Installation

Basic install:
```sh
git clone https://github.com/geopsllc/delegate-check
cd delegate-check
bash install.sh
nano config.ini
```
- `install.sh` installs the dependencies and creates `config.ini` from `config.example.ini`
- in `config.ini`, list your delegate names per network; everything else is optional
- `config.ini` and `web/local.js` are git-ignored, so `git pull` never touches your settings; new options show up in `config.example.ini`
- optional: copy `web/local.example.js` to `web/local.js` to set a CoinGecko or LiveCoinWatch API key for the dashboard (without one, prices come from keyless CoinGecko)
- test the script in cli mode by running ```python3 delcheck.py```

Frontend setup:
- add a crontab entry (```crontab -e```) to run the script every minute:
```* * * * * cd $HOME/delegate-check && python3 delcheck.py > /dev/null 2>&1```
- install and setup a webserver (apache/nginx) to serve folder web

## General

This is a DPoS Monitoring Tool for Multiple Delegates Across Multiple Networks.
- Supports ARK Core v2+, Mainsail and IceRoot networks. Built in: `Ark`, `tArk` (Mainsail testnet) and `tRoot` (IceRoot testnet); add others, or your own node, under `[nodes]` in `config.ini`.
- What kind of network it is, the number of seats, the block time, the round sizes and the token are read from the network's API, so there is nothing to change when they do.
- "Missed" is the number of blocks a delegate missed in the last 24 hours, or "-" when it had no seat in that time. On IceRoot it is exact: the indexer records every missed turn. The other APIs don't, so there it is the number of completed rounds (those that take 24 hours) in which the delegate had a seat but no block; a miss goes unnoticed when the delegate forges on a second turn in the same round.
- Requires Python 3.7 or above - native on Ubuntu 20.04.
- The backend is async coded so most api calls are made almost simultaneously.
- You can use it in cli mode or bring up a web interface that refreshes every 30 seconds. The backend writes `web/status.json` with raw values; the dashboard formats them (for example, "last block" ages are computed live in the browser) and warns when the data stops updating.
- You can set a Discord webhook for notifications (with an optional @mention) when a delegate misses a block, stops forging, or its API checks keep failing, plus a message when it recovers. Networks whose name starts with t or d (test networks) don't send any; change that with `quiet` in `config.ini`.
- You can set a heartbeat address in `config.ini` (e.g. a healthchecks.io ping URL) to get alerted when the script itself stops running.

## Changelog
### 2.0

- added the Mainsail testnet (`tArk`) and the IceRoot testnet (`tRoot`); the ARK devnet is gone
- seats, block times, round sizes and tokens come from the API instead of the config (`db` is gone)
- new `config.ini`; an existing `config.py` is converted to it on the first run (without `DArk`) and is not used after that
- no Discord notifications for networks whose name starts with t or d (`quiet` in `config.ini`)
- "Missed" replaces the yield over 100 rounds (`missed` instead of `yield` in `status.json`); rounds without a seat don't count, and changes of the round size are handled
- "forging" means the delegate has a seat in the current round; a delegate that just got its seat is no longer reported as missing a block
- no price chips for test networks, whose coins have no price
- price chips appear at once with the last known prices (dimmed when older than 30 minutes) until fresh ones arrive; a failed price request is retried after 1, 2, 4, ... seconds, and with LiveCoinWatch, CoinGecko fills in while it is slow or failing
- fewer and smaller requests: connections are reused, and round members and blocks are cached in `cache.json` (safe to delete)

### 1.9

- 502/503/504 gateway errors (the API's load balancer reaching a backend that is down) get up to 5 extra quick retries of their own (0.3, 1, 2, 3 and 5 seconds apart), a 429 waits out a short `Retry-After`, and no retry starts more than 45 seconds into a run, so runs never overlap

### 1.8

- price chips no longer include BTC by default; add BTC or any other coin (name + ticker) with `PRICE_COINS` in `web/local.js`
- prices are shown with about three significant digits (no decimals from $100 up, 3 for $0.10-1, 4 for $0.01-0.10, ...); a coin's `decimals` in `PRICE_COINS` overrides it

### 1.7

- the dashboard's price cards can use CoinGecko (default, works without a key) or LiveCoinWatch (free key, 10,000 requests a day); set `LCW_API_KEY` and/or `CG_API_KEY` in `web/local.js`, or force one with `PRICE_PROVIDER` (see `web/local.example.js`)
- LiveCoinWatch looks coins up by ticker: the network name uppercased is used by default, and `PRICE_SYMBOLS` in `web/local.js` overrides it for networks where that doesn't match
- prices are no longer fetched while the tab is hidden, which saves API calls
- prices refresh every 5 minutes with CoinGecko and every minute with LiveCoinWatch; `PRICE_REFRESH_SECS` in `web/local.js` overrides it

### 1.6

- ages ("last block", stale warning, cli output) are shown in minutes, hours or days, e.g. "1 minute ago", "3 hours ago", "2 days ago"
- larger, easier to read delegate cards on mobile: a title row (network, delegate, state) and a row of stats, so about three cards fit on one screen
- the "out" state gets a red badge like the other bad states

### 1.5

- `config.py` is no longer tracked: copy `config.example.py` to `config.py` (`install.sh` does it); the CoinGecko key moved from `web/index.html` to the optional, git-ignored `web/local.js` (see `web/local.example.js`); a `.gitignore` covers both plus the generated files
- upgrading from 1.4 or earlier: back up your `config.py` (and your CoinGecko key if you added it to `web/index.html`), run `git checkout -- config.py web/index.html`, `git pull`, then restore `config.py` and put the key in `web/local.js`

### 1.4

- API requests are retried (3 attempts, 10 second timeout each, 2 and 4 second waits in between) on timeouts, connection errors, 5xx/429 responses and invalid JSON; the settings are at the top of `delcheck.py`
- failure reasons are more specific (e.g. `HTTP 502`, `timeout`), and non-retryable HTTP errors such as 404 are reported as failed requests instead of an `unexpected KeyError`

### 1.3

- the backend now writes `web/status.json` (raw values, including the yield and an `updated_at` timestamp) instead of `state.csv`; the dashboard formats everything, computes "X min(s) ago" live and shows a warning when the data is stale
- optional `heartbeat_url` ping after every completed run
- `status.json` and `state.json` are written atomically, and a corrupt `state.json` no longer stops the script
- the node status is requested once per network instead of once per delegate, and a delegate's requests run concurrently
- Discord alerts: recovery message when a delegate is healthy again, and an alert after 3 consecutive failed runs of the API checks
- removed the pandas dependency (only python3-aiohttp is needed now)

### 1.2

- replaced AWS SNS SMS alerts with Discord webhook notifications (aioboto3 is no longer required)
- a delegate is only marked as notified after Discord accepts the message, so failed notifications are retried on the next run

### 1.1

- compatibility with current Python versions (asyncio.run, timezone-aware datetimes)
- delegates whose API calls fail now show up with an error state instead of disappearing; failures are logged to stderr
- fixed a possible division by zero in the yield calculation

### 1.0

- official release

### 0.2

- added productivity column

### 0.1

- initial release

## Security

If you discover a security vulnerability within this package, please open an issue. All security vulnerabilities will be promptly addressed.

## Credits

- [All Contributors](../../contributors)
- [galperins4](https://github.com/galperins4)
- [Georgi Stoyanov](https://github.com/geopsllc)

## License

- [MIT](LICENSE) © [galperins4](https://github.com/galperins4)
- [MIT](LICENSE) © [geopsllc](https://github.com/geopsllc)
