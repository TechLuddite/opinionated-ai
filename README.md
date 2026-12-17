# Opinionated AI

Opinionated AI provides a dual-database skill and router runtime, a standalone Qt 6 Quick desktop application, and a companion Omarchy shell plugin for managing curated troubleshooting knowledge packs alongside local overrides.

## Layout

- `skillpack/`: product-agnostic skill, router, and dual-DB (`upstream.db` plus `local.db`) generator, builder, and standalone stdlib Python CLI.
- `schema/`: JSON Schemas (`skill-pack.schema.json` and `corpus-record.schema.json`).
- `app/`: C++ and Qt 6 Quick desktop interface with Markdown rendering and syntax-highlighted code blocks.
- `plugin/`: Omarchy shell bar widget and status backend (`registry.db`).
- `tests/`: Python unittest suites (`tests/test_skillpack.py` and `tests/test_opinionated_plugin.py`).

## Tests

Run the Python test suite:

```bash
bash tests/run.sh
```

Build and run the Qt 6 desktop app and C++ test suite:

```bash
cd app && ./bin/test
```
