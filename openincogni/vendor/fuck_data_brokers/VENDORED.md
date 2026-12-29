# Vendored upstream engine

This directory contains the `fuck_data_brokers` engine from
<https://github.com/gary23w/f-ck_data_brokers>, copied at commit
`318ba86986f7d3f50374d10cd69e7e058eefa46e` (2026-12-29) and licensed under the
MIT License (see `LICENSE` in this directory).

Local modifications for OpenIncogni:

- `storage.py`: `home()` honours an optional `HOME_OVERRIDE` `ContextVar` (set by
  `openincogni.engine_ctx`) so several identities can run in one process without
  mutating environment variables.
- `README.md`, `pyproject.toml` and upstream tests/docs are not copied here; see
  the upstream repository for the original documentation and test suite.
