# Contributing to Blissful

Contributions are welcome. Here is how to get started.

## Prerequisites

- Python 3.8+
- [`uv`](https://docs.astral.sh/uv/) (optional, for dependency management)
- FFmpeg (for audio processing)
- A Lidarr instance for testing

## Development Workflow

1. Fork this repository and clone your fork.
2. Create a feature branch from `master`:
   ```bash
   git checkout -b feature/your-feature
   ```
3. Install dependencies:
   ```bash
   python3 -m pip install -r requirements.txt
   ```
4. Make your changes.
5. Run the test suite:
   ```bash
   python3 -m pytest Blissful/tests -q
   ```
6. Commit and push to your fork, then open a pull request against `master`.

## Commit Style

Use conventional commit prefixes where helpful:
- `fix:` — bug fixes
- `feat:` — new features
- `docs:` — documentation changes
- `refactor:` — code restructure without behavior change
- `test:` — adding or updating tests

## Review

All pull requests are reviewed and merged by the maintainer. CI runs on every push to `main`; all checks must pass before merge.
