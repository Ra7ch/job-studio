# Job Studio

A local workbench for finding engineering jobs, tailoring 1-page LaTeX resumes and cover letters, drafting emails, and filling browser application forms on Windows, macOS, and Linux. Built with Python and Playwright, it runs offline at $0 with Ollama, LM Studio, llama.cpp, or vLLM, or connects to Claude, OpenAI, Gemini, OpenRouter, or Groq with your own API keys.

Uploaded resumes, `.env` keys, GitHub project summaries, and the SQLite job database stay on your machine.

[Watch the walkthrough video](docs/job-studio-demo.mp4)

> **Safety defaults:** Outreach saves only to Drafts (`[Gmail]/Drafts`, any IMAP `Drafts` folder, or local `.eml` files) and never sends on its own. Browser application forms open in visible tabs and stop before Submit (`Auto-Submit` defaults to off). CAPTCHAs, Cloudflare Turnstile, hCaptcha, reCAPTCHA, email verification codes, and employer anti-AI gates are never bypassed.

---

## How it works

### Two-step model routing (`hardware_probe.py`, `model_router.py`, `llm_client.py`)
The startup probe checks CPU RAM, NVIDIA VRAM (`nvidia-smi`), Apple Silicon memory (`sysctl`), and Linux ROCm (`rocm-smi`), then picks a Tier 0–3 config so local models stay in memory.

- **Single model mode:** Uses one model across the whole run with no model reloads.
- **2-stage batched mode:** Runs a structured model in Step 1 for job scoring and form mapping, then switches to a writing model in Step 2 for resumes, cover letters, and emails.
- **Small and large models:** Small 1.5B–4B local models work offline at $0; larger local models or Claude, OpenAI, Gemini, OpenRouter, and Groq produce better essays and multi-field form answers.
- Includes JSON schema coercion with retries, Ollama `think` checks via `/api/show`, and `[THINK]` logs before form answers.

### Job search and criteria filtering (`sources/`, `job_hunter.py`, `storage.py`)
Pulls openings directly from 65+ Greenhouse, Lever, and Ashby company boards, SmartRecruiters country feeds (`country_to_iso2`), Hacker News Who is Hiring, Himalayas, Jobicy, WeWorkRemotely, RemoteOK, Remotive, Arbeitnow, Lobste.rs, Bing ATS queries, and optional Safe-Mode LinkedIn/Indeed sessions.

Every posting is deduplicated into SQLite (`jobs.db`) and checked against timezone/location rules, max years of experience, excluded titles, and skill overlap before any LLM call runs.

### Five live-previewed LaTeX CV templates (`latex_cv.py`, `templates/latex_cv/`, `ats_tailor.py`, `doc_generator.py`)
Choose from five `.tex` templates: `Jake's Resume`, `SB2Nov Engineering`, `ModernCV Banking`, `Engineering Clean`, and `Academic & Research`.

In **Files & Setup**, you can inspect any template live before generating files (A4 HTML preview, `.tex Source`, or compiled `Exact PDF` in a comparison modal) using either your saved profile or built-in sample data. When tailoring for a posting, the engine reorders verified projects and aligns summary keywords without adding unverified skills, then verifies 1-page PDF text parseability round-trip via `pypdf`. Native `.tex` compilation runs through Tectonic, `pdflatex`, or `xelatex` when available and falls back to Chromium HTML-to-PDF if no TeX binary is installed.

### Phrasing check and drafts-only outreach (`humanizer.py`, `humanize_rules.md`, `email_outreach.py`, `gmail_draft_tool.py`)
Emails, cover letters, and form essays run through a deterministic linter that flags AI clichés, em-dash overuse, trailing `-ing` phrasing, inflated years of experience, and timezone mismatches, rewriting flagged passages before saving. Target domains pass MX DNS checks, and drafts are written to `[Gmail]/Drafts`, generic IMAP Drafts, or `.eml` files with your tailored PDFs attached.

### Browser form filler (`form_filler.py`, `qa_bank.py`)
Handles Open Shadow DOM trees, multi-frame embeds (Greenhouse, Ashby, Lever, Recruitee, Workday), custom React-Select dropdowns, conditional inputs revealed mid-form, and multi-step wizards while ignoring honeypot traps (`bot-field`, `_gotcha`). Deterministic facts come from **Saved Answers** (`qa_bank.json`) and a live form context map before stopping at Submit.

### Resume, transcript, GitHub, and `.env` setup (`github_connector.py`, `profile_store.py`, `static/index.html`)
Upload `.pdf`, `.txt`, or `.md` files tagged as `Primary CV / Resume`, `Transcript`, or `Supporting Document`, import public or private GitHub repositories (manifests and README summaries) into your profile, and save optional OpenAI, Claude, Gemini, OpenRouter, Groq, Custom Server, GitHub, or Gmail App Password credentials to your local `.env` from **Files & Setup → Connections & API Keys**.

---

## Web UI tabs

- **Apply & Search:** Pick `Search Job Boards & Apply`, `Apply to One Job Link`, or `Browse a Career Site`; toggle sources, pick local or cloud models (`Single Model` or `2-Stage Batched`), and watch live `[THINK]` logs.
- **Pipeline:** Filter saved postings (`Active`, `Ready to Submit`, `Drafted`, `Applied`, `Skipped`), inspect match and humanize scores, open pre-filled forms, generate tailored CVs, or draft follow-ups.
- **Saved Answers:** Edit canonical work authorization, timezone, availability, flagship project summaries, job match filters, and custom company boards.
- **Files & Setup:** Upload resumes and transcripts, import GitHub repos, preview the five LaTeX CV templates live, run **Writing Check & Rewrite**, test Gmail drafts, and save API keys to `.env`.
- **Quick Guide:** View setup readiness status, quick-start steps, and CLI commands.

---

## Workflow modes

| Mode | Best for | Flow |
| :--- | :--- | :--- |
| **Search Job Boards & Apply** (`hunt`) | Scanning multiple feeds automatically | Collect feeds → SQLite dedupe & criteria gate → **Step 1** fit scoring & email lookup → **Step 2** tailored CVs, MX-checked drafts & browser review tabs |
| **Apply to One Job Link** (`fill_url`) | One specific posting URL | Scrape company/role/JD & emails → generate tailored CV PDF + cover letter PDF → save email draft if checked → fill application form if present |
| **Browse a Career Site** (`browse`) | Portals without a direct form URL | DOM observation loop with `ACTION_SCHEMA` (`thought` + `action`) and safe submit pauses |

---

## Quick start

### Prerequisites
- Python 3.10+ (`playwright` and `pypdf`)
- Ollama (or LM Studio, llama.cpp, vLLM) for $0 offline runs, or your own Cloud AI API key
- Optional: Tectonic (or `pdflatex` / `xelatex`) for native `.tex` compilation (Chromium HTML-to-PDF fallback runs automatically otherwise)
- Optional on Windows: GNU `make`, or run `.\start.ps1` / `python scripts/start_app.py`

### Windows (PowerShell)
```powershell
git clone https://github.com/Ra7ch/job-studio.git
cd job-studio
.\install.ps1
# Launch Web UI (or run: make)
.\start.ps1
```
Pass `.\install.ps1 -Yes` for unattended install.

### macOS and Linux (Bash)
```bash
git clone https://github.com/Ra7ch/job-studio.git
cd job-studio
chmod +x install.sh && ./install.sh
# Launch Web UI (or run: make)
./start.sh
```
Pass `./install.sh --yes` for unattended install.

Open `http://127.0.0.1:8765/` in your browser. You can test right away with [`examples/sample_cv.md`](examples/sample_cv.md) in **Files & Setup**, or read the **Quick Guide** tab.

---

## Local hardware tiers and cloud providers

| Tier | Detected hardware | Auto model(s) | Routing | Context (`num_ctx`) |
| :--- | :--- | :--- | :--- | :---: |
| **Tier 0** | CPU-only / `< 3.5 GB` VRAM | `qwen2.5:1.5b` (or `3b` if ≥12 GB RAM) | `single` | `2048` |
| **Tier 1** | `4–6 GB` Laptop GPU | `qwen2.5:3b` | `single` | `2560` |
| **Tier 2** | `8–12 GB` GPU / 16 GB Apple Silicon | `qwen2.5:7b` → `gemma3:4b` | `batched` | `4096` |
| **Tier 3** | `14+ GB` GPU / Workstation / vLLM | `qwen2.5:14b` → `gemma3:12b` | `batched` | `8192` |

Smaller local models work offline at $0; larger local models or Claude, OpenAI, Gemini, OpenRouter, and Groq improve open-ended technical writing and multi-step form reasoning. Configure providers in **Files & Setup** or `.env` (see [`.env.example`](.env.example)).

---

## Project files

```text
job-studio/
├── docs/job-studio-demo.mp4 # Walkthrough video
├── server.py               # Stdlib ThreadingHTTPServer API and Web UI host
├── static/index.html       # 5-tab Web Studio (Apply & Search, Pipeline, Saved Answers, Files & Setup, Quick Guide)
├── agent_engine.py         # Orchestrates Hunt, Single Job Link, Browse, and Chrome review tabs
├── job_hunter.py           # 2-stage hunt pipeline, single-URL workflow, and eligibility gate
├── form_filler.py          # Shadow DOM / iframe inspector, QA pre-fill, and form mapper
├── latex_cv.py             # 5 LaTeX CV blueprints, escaping helpers, and compiler lookup
├── templates/latex_cv/     # .tex templates (jakes_resume, sb2nov, moderncv_banking, engineering_ats, academic_clean)
├── ats_tailor.py           # Keyword matcher, 1-page CV & cover letter tailoring, and pypdf audit
├── doc_generator.py        # Live blueprint previewer and TeX/PDF/HTML CV & cover letter builder
├── email_outreach.py       # Email classifier/ranker, DNS MX check, and follow-up drafts
├── gmail_draft_tool.py     # Drafts-only backend (Gmail IMAP / Generic IMAP / local .eml)
├── humanizer.py            # AI-tell linter, timezone/YoE checks, and rewrite loop
├── humanize_rules.md       # Phrasing rules loaded during rewrites
├── github_connector.py     # GitHub repo fetcher, manifest parser, and README summarizer
├── profile_store.py        # Portable profile.json, uploaded docs manifest, and .env manager
├── qa_bank.py              # Canonical candidate facts and option-bucket matching
├── storage.py              # Thread-safe SQLite jobs.db store, dedupe, and outreach caps
├── llm_client.py           # Ollama, Anthropic Messages, and OpenAI-compatible client
├── model_router.py         # Hardware-aware model lookup and 2-stage batch routing
├── hardware_probe.py       # Cross-platform GPU VRAM and system RAM probe
├── browser_launcher.py     # Chrome/Edge/Brave and Playwright persistent profile launcher
├── browser_tools.py        # DOM snapshot and browser action helpers
├── prompt_kit.py           # Compact candidate fact card and email slot templates
├── open_review_tabs.py     # Open queued applications in visible Chrome batches of 5
├── run.py                  # CLI entrypoint (local-job-agent)
├── sources/                # ATS boards, remote APIs, HN/Lobste.rs scrapers, and safe browser boards
├── scripts/                # start_app.py (launcher) and doctor.py (diagnostics & benchmark)
├── install.ps1 / .sh       # Cross-platform installers
├── Makefile                # Shortcut runner
└── test_smoke.py           # Unit, LaTeX/ATS, humanizer, SQLite, and Playwright form tests
```

---

## Commands

```bash
make            # Set up .venv if needed, start Ollama + server.py, open Web UI
make server     # Start Ollama + backend server without opening a browser tab
make doctor     # Check hardware, LLM, browser, DNS MX, LaTeX, and SQLite health
make review     # Open visible pre-filled browser tabs for queued applications (5/batch)
make followups  # Draft Day-5/Day-10 follow-up emails (Drafts only)
make test       # Run unit and Playwright tests
```

Or via Python / installed CLI (`pip install -e .`):
```bash
python scripts/doctor.py
python run.py --mode fill_url --start-url "https://jobs.ashbyhq.com/..." --target-email "jobs@company.com"
python test_smoke.py
```

---

## Privacy, security, and contributing

- Personal data (`data/`, `profile.md`, `.env`, `outputs/`, `drafts_eml/`, `chrome-profile/`) is listed in [`.gitignore`](.gitignore) so cloning or pushing never includes private files.
- `python test_smoke.py` checks that no personal strings or hardcoded machine paths sit in tracked source files.
- Read [`SECURITY.md`](SECURITY.md) before reporting vulnerabilities and [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a pull request.

## Contact

If you run into a bug, have a feature idea, or want to contribute something useful, email me at [rachidaitmoussa1999@gmail.com](mailto:rachidaitmoussa1999@gmail.com).

## License

[MIT](LICENSE)
