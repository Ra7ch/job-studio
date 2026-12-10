# Contributing to Local Browser Agent

Thank you for helping improve local-LLM job-search automation!

## Development Setup

```bash
# Windows
.\install.ps1

# macOS / Linux
./install.sh
```

Run the full automated test suite and diagnostics before opening a pull request:

```bash
python test_smoke.py
python scripts/doctor.py
```

## Guidelines
1. Keep runtime dependencies minimal (`playwright` and `pypdf` only — prefer Python stdlib for installers, networking, DNS, and IMAP).
2. **Never commit personal files** (`.env`, real CVs/PDFs, `data/`, `drafts_eml/`, `profile.md`). `test_smoke.py` enforces zero personal strings or hardcoded local drive paths in source files.
3. **Never add CAPTCHA / Cloudflare / anti-bot bypassing** or auto-send email defaults. Respect human verification gates (`Safe Halt` / `Drafts-only`).
4. Ensure all local-LLM prompts work cleanly within `num_ctx=2048-4096` for 3B–7B models.
