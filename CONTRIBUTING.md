# Contributing to Perennote

Thank you for your interest in contributing to Perennote.

## Privacy and security rules

Perennote is a public repository. Contributors must never commit personal contact information, personal email addresses, phone numbers, handwritten signatures, private hostnames, local machine paths, credentials, or `.aw/workflow-artifacts/` scratch files. Keep personal data in a separate private data directory outside this repository.

## Development setup and tests

1. Use Python 3.11 or newer with `openpyxl` installed.
2. Run the test suite before opening a pull request:

   ```sh
   python3 -m unittest discover -s tests -v
   ```

3. If `pre-commit` is configured in your clone, run `pre-commit install` so secret and local-leak checks run before each commit.

## Agent contributors

Coding agents working in this repository must follow the workflow and records rules in `AGENTS.md`.

## License

By contributing to Perennote, you agree that your contributions are licensed under the GNU Affero General Public License v3.0 (see `LICENSE` and `NOTICE`).
