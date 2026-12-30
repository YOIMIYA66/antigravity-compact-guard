# Compact Guard Agent Guide

## Plugin display name
`Compact Guard` (use this exact name in release titles and docs).

## Release title convention
Regex: `^(Compact Guard) v\d+\.\d+\.\d+ — \S.*[^.\s]$` (em dash is U+2014).
- Format: `Compact Guard vMAJOR.MINOR.PATCH — Theme` (spaces around em dash).
- Theme must be non-empty, at least two characters, and must not end in `.` or whitespace.
- Required example: `Compact Guard v1.6.4 — Example Theme & Hardening`.
- Validate locally: `python scripts/check_release_title.py --title "..." --tag vX.Y.Z --plugin-json plugin.json`.

## Version locations to bump
Derive the full list with `git grep -n <current-version>` (currently `1.6.4`):
- `plugin.json`
- `VERSION` constants in `scripts/compact_guard.py` and `scripts/settings_mcp.py` (plus version-bearing docstrings/descriptions)
- `APP_VERSION` in `assets/settings-ui.html`
- `README.md` and `README_zh.md` headings/anchors
- `skills/compact-guard/SKILL.md`
- Version assertions in `tests/test_compact_guard.py` and `tests/test_settings_mcp.py`

## Test command
`python -X utf8 -m unittest discover -s tests -p "test_*.py"`

## Release steps
1. Run the full test command above and confirm it passes.
2. Validate the title: `python scripts/check_release_title.py --title "Compact Guard vX.Y.Z — Theme" --tag vX.Y.Z --plugin-json plugin.json`.
3. Create the release with notes from a file: `gh release create vX.Y.Z --title "Compact Guard vX.Y.Z — Theme" --notes-file <notes.md>`.
4. Read the release back (`gh release view vX.Y.Z`) to verify title, tag, and notes.

Cross-project conventions live in `~/.agents/git/release-conventions.md`.
