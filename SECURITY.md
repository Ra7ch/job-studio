# Security & Responsible Automation Policy

- **Credentials & Personal Data:** Never commit `.env`, Gmail App Passwords, IMAP passwords, CVs, transcripts, or persistent browser profiles. All personal data lives under gitignored `data/`, `.env`, and `chrome-profile/`.
- **Human-in-the-Loop Guarantees:**
  - Outreach defaults strictly to **Drafts only** (Gmail IMAP Drafts, Generic IMAP Drafts, or local `.eml` files) — emails are never auto-sent.
  - Web application forms default to **Safe Halt / Review Tabs** so you inspect answers before clicking Submit.
  - CAPTCHAs, Cloudflare Turnstile, hCaptcha, reCAPTCHA, email verification codes, and employer anti-AI policies are **never bypassed**.
- **Reporting Security Issues:** Open a private security advisory on GitHub or report via maintainers without posting live credentials or personal PII.
