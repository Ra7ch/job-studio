# Local Browser Agent — Universal Makefile (Windows GNU Make, macOS, Linux)

ifeq ($(OS),Windows_NT)
  VENV_PY := .venv/Scripts/python.exe
  SYS_PY := python
else
  VENV_PY := .venv/bin/python
  SYS_PY := python3
endif

# Prefer repo .venv when present; fallback to system Python
ifneq ($(wildcard $(VENV_PY)),)
  PYTHON ?= $(VENV_PY)
else
  PYTHON ?= $(SYS_PY)
endif

PORT ?= 8765

.DEFAULT_GOAL := all
.PHONY: all start restart ui web run server ollama install setup login review check doctor followups test clean help

all: start

# One-command launch: ensures .venv + deps, starts Ollama daemon if needed, starts server.py, and opens Web UI
start: _ensure_venv
	$(PYTHON) scripts/start_app.py --port $(PORT)

restart: _ensure_venv
	$(PYTHON) scripts/start_app.py --port $(PORT) --restart

ui: start
run: start
web: start

server: _ensure_venv
	$(PYTHON) scripts/start_app.py --port $(PORT) --no-browser

ollama: _ensure_venv
	$(PYTHON) -c "import sys; sys.path.insert(0,'.'); from profile_store import load_env_file; load_env_file(); from scripts.start_app import _ensure_ollama; p=_ensure_ollama('http://localhost:11434/v1'); p and p.wait()"

_ensure_venv:
ifeq ($(wildcard $(VENV_PY)),)
	$(MAKE) setup
endif

setup:
	$(SYS_PY) -m venv .venv
	$(VENV_PY) -m pip install -e .
	@$(VENV_PY) -c "print('Setup complete. Run: make   (or: make start)')"

install:
ifeq ($(OS),Windows_NT)
	powershell -ExecutionPolicy Bypass -File install.ps1
else
	bash install.sh
endif

login: _ensure_venv
	$(PYTHON) run.py --login

review: _ensure_venv
	$(PYTHON) open_review_tabs.py

check: doctor

doctor: _ensure_venv
	$(PYTHON) scripts/doctor.py

followups: _ensure_venv
	$(PYTHON) run.py --followups

test: _ensure_venv
	$(PYTHON) test_smoke.py

clean:
	$(SYS_PY) -c "import shutil, pathlib; [shutil.rmtree(p, ignore_errors=True) for p in pathlib.Path('.').rglob('__pycache__')]"

help:
	@$(SYS_PY) -c "print('\n'.join(['Local Browser Agent - Makefile Commands:', '  make           - Auto-setup .venv if needed, start Ollama + server.py, and open Web UI', '  make start     - Alias for default target (make ui / make web / make run)', '  make server    - Start Ollama + backend server only (no auto-open browser tab)', '  make setup     - Create .venv and install Python dependencies', '  make install   - Run full cross-platform installer (install.ps1 / install.sh)', '  make login     - Open persistent Chrome profile to log into LinkedIn / Indeed', '  make review    - Open visible pre-filled browser tabs for queued ATS applications', '  make doctor    - Run hardware, LLM, browser, DNS MX, and SQLite diagnostics', '  make followups - Draft humanized Day-5/Day-10 follow-ups (Drafts only)', '  make test      - Run automated smoke and Playwright form tests', '  make clean     - Remove Python __pycache__ directories']))"
