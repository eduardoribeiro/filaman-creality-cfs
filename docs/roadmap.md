# Roadmap / improvement ideas

## Correctness & robustness
1. `_book_consumption_mm` does DB I/O while `_poll_once` holds `self._lock` – move booking outside the lock.
2. `_pending_mm` is zeroed before booking; a failed booking loses consumption – restore on failure.
3. Consumption is attributed to the slot active *at poll time*; tool changes between polls (5 s) can be misattributed. Subscribe to Moonraker's WebSocket (`notify_status_update`) and attribute per tool change.
4. Purge/flush waste on colour changes isn't modelled (optional grams-per-change setting).
5. Material map has 9 codes; unknown codes pass through raw – make extensible, add more Creality types.
6. WS write-back opens a socket per push, no retry or ack check, plaintext `ws://` – add retry/backoff and verify the reply.
7. No Moonraker auth (API key/JWT) – add an optional `api_key` field.
8. Add poll-failure backoff and a `last_error` in `health()`.

## Features
9. Read CFS RFID tag data / remaining length per slot (`has_rfid` is `false` today) to auto-create/match spools and sync remaining weight.
10. Implement real auto-match (`supports_auto_match`) by material + colour.
11. More telemetry: print progress/ETA, temperatures, humidity alerts.
12. Validate more models (K2 Plus, multi-box setups).

## Quality
13. Fake Moonraker/WS server fixtures for integration tests; type-check (mypy/pyright); split `driver.py` into protocol/parsing, consumption and slot-model modules.
14. Stricter config schema (URL pattern/format validation).
