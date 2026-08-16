# Usage guide

## Install

```bash
# from a clone
pip install -e ".[dev]"

# entry points
youtube-bulk-uploader --help
ytbulk --help   # short alias
```

## Typical workflow

```bash
# 1) OAuth once
ytbulk auth --expect-channel UCxxxxxxxx

# 2) Inventory channel + match local files
ytbulk --db .youtube_bulk_uploader/state.db inventory \
  --dir ./videos \
  --channel-id UCxxxxxxxx

# 3) Check queue
ytbulk --db .youtube_bulk_uploader/state.db status -v

# 4) Continuous multi-day run (recommended)
caffeinate -i ytbulk --db .youtube_bulk_uploader/state.db \
  --token token.json \
  --speaker "Your Name" \
  --kind shorts \
  run \
  --dir ./videos \
  --channel-id UCxxxxxxxx \
  --privacy public \
  --pause 2 \
  --quota-cooldown-hours 12
```

`Ctrl-C` is safe: finished uploads are already in SQLite.

## Commands

| Command | Purpose |
|---------|---------|
| `auth` | Browser OAuth; optional `--expect-channel` |
| `scan` | Index local `*.mp4` only (offline) |
| `inventory` | List channel uploads + match local files |
| `status` | Progress counts (`-v` shows next pending) |
| `upload` | One pass until API limit or queue empty |
| `run` | Inventory → match → loop with cooldown |
| `export` | Dump DB rows as JSONL |

## Global flags

| Flag | Default | Meaning |
|------|---------|---------|
| `--db` | `.youtube_bulk_uploader/upload_state.db` | SQLite state |
| `--token` | `./token.json` | OAuth token path |
| `--speaker` | `Speaker` | Credit line in titles/descriptions |
| `--kind` | `shorts` | `shorts` adds `#Shorts` tags; `long` does not |

## Upload behavior

1. **Oldest first** — sort by date embedded in filename, then part number.
2. **Title cleaning** — strips leading dates, weekdays, AM/PM, list prefixes like `1 - `.
3. **Idempotent** — inventory match by normalized title skips already-uploaded videos.
4. **No artificial daily cap** — API is the throttle (`--daily-limit` optional for tests).
5. **On quota/rate-limit** — sleep N hours from that moment (`--quota-cooldown-hours`, default 12), then resume.
6. **Resumable uploads** — 8 MiB chunks with retry/backoff on 5xx/network errors.

## Multiple channels in parallel

Run two processes with **separate** `--token` and `--db` paths (and different channel ids).  
Note: they may still share the same Google Cloud **project** upload quota.

## Privacy tip

Smoke-test with `--privacy unlisted --max-uploads 3` before a public multi-day `run`.
