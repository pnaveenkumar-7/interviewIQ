# Contributing to InterviewIQ

Thanks for your interest. This project started as a BCA final-year project and
is maintained on a best-effort basis.

## Before you start

- Check existing issues and pull requests to avoid duplicate work.
- For a substantial change, open an issue first so we can agree on the approach.
- Do not include real student data, API keys, SMTP credentials, `.env` files,
  databases, transcripts, recordings, or screenshots containing personal data.
  Use simulated data with `@example.com` addresses.

## Development setup

```bash
python -m venv venv
# Windows: .\venv\Scripts\Activate.ps1
# Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python seed_admin.py
python -m pytest
```

No real Gemini key is required for the test suite; tests use an in-memory SQLite
database and mocked services.

## Pull requests

1. Fork the repository and create a topic branch.
2. Keep changes focused and consistent with the existing code style.
3. Add or update tests for behaviour changes.
4. Run `python -m pytest` and make sure it passes.
5. Update documentation when configuration, setup, or user-facing behaviour
   changes.
6. Write a clear description of the change, the problem it solves, and any
   security or privacy impact.

By submitting a pull request you agree that your contribution is licensed under
the project's MIT License.

## Reporting bugs and security issues

- Use the GitHub issue templates for ordinary bugs and feature requests.
- **Do not open a public issue for a security vulnerability.** Follow
  [`SECURITY.md`](SECURITY.md).
- Never paste real API keys, passwords, student data, or transcripts into an
  issue. Mask or redact anything sensitive.
