# youtube-bulk-uploader

[![CI](https://github.com/bastosmichael/youtube-bulk-uploader/actions/workflows/ci.yml/badge.svg)](https://github.com/bastosmichael/youtube-bulk-uploader/actions/workflows/ci.yml)

Resumable **bulk YouTube uploader** CLI for large libraries of sermon clips / Shorts.

- Inventory existing channel videos
- Match local `*.mp4` files (skip duplicates)
- Upload oldest-first with clean titles
- No artificial daily cap — stop when the API rate-limits, wait, resume
- Separate OAuth token + SQLite state per channel

## Install

```bash
git clone git@github.com:bastosmichael/youtube-bulk-uploader.git
cd youtube-bulk-uploader
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Entry points:

```bash
youtube-bulk-uploader --help
ytbulk --help
```

## Quick start

1. **OAuth** — follow [docs/OAUTH.md](docs/OAUTH.md)  
   Save Desktop client JSON as `./client_secrets.json`.

2. **Authenticate**

```bash
ytbulk auth
```

3. **Inventory + continuous upload**

```bash
ytbulk --db .youtube_bulk_uploader/state.db \
  --speaker "Pastor Name" \
  --kind shorts \
  run \
  --dir /path/to/videos \
  --channel-id UCxxxxxxxx \
  --privacy public \
  --quota-cooldown-hours 12
```

Full command reference: [docs/USAGE.md](docs/USAGE.md).

## Features

| Feature | Detail |
|---------|--------|
| Matching | Normalized titles vs channel uploads playlist |
| Order | Filename date ascending, then part number |
| Titles | Strip dates / weekdays / `1 - ` prefixes |
| State | SQLite (`pending` / `matched` / `uploaded` / `failed`) |
| Quota | Push until API error → sleep 12h (configurable) → resume |
| Transport | Resumable `videos.insert`, 8 MiB chunks, exponential backoff |
| Multi-channel | Separate `--token` + `--db` per channel |

## Project layout

```
src/youtube_bulk_uploader/   # installable package
  core.py                    # CLI + upload engine
tests/                       # unit + CLI smoke tests
docs/                        # OAuth + usage guides
examples/                    # client_secrets.json.example
.github/workflows/ci.yml     # lint + test matrix
```

## Development

```bash
pip install -e ".[dev]"
ruff check src tests
pytest -q
```

CI runs on Python 3.10–3.12 (see `.github/workflows/ci.yml`).

## Security

- Never commit `client_secrets.json` or `token*.json`.
- Tokens grant upload rights to the authorized channel — treat them as secrets.
- Revoke access anytime under [Google Account → Third-party access](https://myaccount.google.com/permissions).

## License

MIT — see [LICENSE](LICENSE).
