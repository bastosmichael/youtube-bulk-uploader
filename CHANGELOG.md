# Changelog

## 1.0.0 — 2026-08-16

Initial public packaging of the production bulk uploader used for multi-thousand sermon Shorts libraries.

- Commands: `auth`, `scan`, `inventory`, `status`, `upload`, `run`, `export`
- SQLite state with oldest-first queue and title normalization
- API-driven throttle with configurable cooldown (default 12h)
- Multi-channel support via `--token` / `--db`
- CI: ruff + pytest on Python 3.10–3.12
