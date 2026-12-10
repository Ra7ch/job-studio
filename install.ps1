<#
.SYNOPSIS
Zero-friction Windows installer for Local Browser Agent.
Checks & installs missing dependencies (Python >= 3.10, venv, pip packages,
Playwright browser if no Chrome/Edge/Brave is found, Ollama + hardware-matched model),
writes an auto-tuned .env + start.ps1 launcher, and runs doctor verification.

Usage:
  .\install.ps1          # Interactive prompts before installing Ollama / pulling multi-GB models
  .\install.ps1 -Yes     # Unattended install (accepts defaults)
#>

param(
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoDir

Write-Host "=== Local Browser Agent — Windows Installer ===" -ForegroundColor Cyan

# 1. Check Python >= 3.10
function Find-GoodPython {
    $candidates = @("py -3.12", "py -3.11", "py -3.10", "python")
    foreach ($cand in $candidates) {
        try {
            $parts = $cand -split " "
            $exe = $parts[0]
            $extraArgs = @()
            if ($parts.Length -gt 1) { $extraArgs = $parts[1..($parts.Length - 1)] }
            $ver = & $exe @extraArgs -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver) {
                $segs = $ver.Split(".")
                if ([int]$segs[0] -eq 3 -and [int]$segs[1] -ge 10) {
                    $fullExe = & $exe @extraArgs -c "import sys; print(sys.executable)"
                    return $fullExe.Trim()
                }
            }
        } catch {}
    }
    return $null
}

$PyExe = Find-GoodPython
if (-not $PyExe) {
    Write-Host "[!] Python 3.10+ not found." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        $doPy = $Yes -or ((Read-Host "Install Python 3.12 via winget? [Y/n]") -notmatch "^n")
        if ($doPy) {
            winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
            $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
            $PyExe = Find-GoodPython
        }
    }
    if (-not $PyExe) {
        Write-Host "[ERROR] Please install Python 3.10+ from https://www.python.org/downloads/ and re-run .\install.ps1" -ForegroundColor Red
        exit 1
    }
}
Write-Host "[OK] Using Python: $PyExe" -ForegroundColor Green

# 2. Create .venv and install package dependencies
$VenvPy = Join-Path $RepoDir ".venv\Scripts\python.exe"
$VenvPip = Join-Path $RepoDir ".venv\Scripts\pip.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[*] Creating virtual environment in .venv..."
    & $PyExe -m venv .venv
}
Write-Host "[*] Installing Python dependencies (playwright, pypdf)..."
& $VenvPy -m pip install --upgrade pip --quiet
& $VenvPip install -e . --quiet

# 3. Check system Chrome / Edge / Brave — only download Chromium (~350MB) if none exist!
$SysBrowsers = @(
    "C:\Program Files\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"
) | Where-Object { Test-Path $_ }

if ($SysBrowsers.Count -gt 0) {
    Write-Host "[OK] Found system Chromium browser ($($SysBrowsers[0])) — skipping duplicate 350 MB Playwright download." -ForegroundColor Green
} else {
    Write-Host "[*] No system Chrome/Edge/Brave found; installing Playwright Chromium..."
    & $VenvPy -m playwright install chromium
}

# 4. Probe Hardware Tier (stdlib-only)
$HwJson = & $VenvPy (Join-Path $RepoDir "hardware_probe.py") | Out-String
$Hw = $HwJson | ConvertFrom-Json
Write-Host "[OK] Detected $($Hw.tier_label) | GPU: $($Hw.gpu_name)" -ForegroundColor Cyan

# 5. Check Ollama (install if user agrees) & pull recommended model if needed
$HasOllama = [bool](Get-Command ollama -ErrorAction SilentlyContinue)
if (-not $HasOllama) {
    Write-Host "[!] Ollama CLI not found." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        $doOl = $Yes -or ((Read-Host "Install Ollama locally via winget? (or press 'n' if using LM Studio / vLLM) [Y/n]") -notmatch "^n")
        if ($doOl) {
            winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
            $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
            $HasOllama = [bool](Get-Command ollama -ErrorAction SilentlyContinue)
        }
    } else {
        Write-Host "    Download Ollama from https://ollama.com/download/windows (or configure another OpenAI-compatible server in .env)."
    }
}

if ($HasOllama) {
    try {
        $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2 -ErrorAction Stop
        $modelList = @($tags.models | ForEach-Object { $_.name })
    } catch {
        Write-Host "[*] Starting Ollama service in background..."
        Start-Process "ollama" -ArgumentList "serve" -WindowStyle Hidden
        Start-Sleep -Seconds 3
        $modelList = @()
        try {
            $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3 -ErrorAction SilentlyContinue
            $modelList = @($tags.models | ForEach-Object { $_.name })
        } catch {}
    }

    $recModel = $Hw.recommended_pull_model
    if ($modelList.Count -eq 0 -or ($modelList -notcontains $recModel)) {
        $doPull = $Yes -or ((Read-Host "Pull hardware-recommended local model '$recModel'? [Y/n]") -notmatch "^n")
        if ($doPull) {
            Write-Host "[*] Pulling $recModel (this runs once and stays cached locally)..."
            ollama pull $recModel
        }
    } else {
        Write-Host "[OK] Recommended model '$recModel' is already present in Ollama." -ForegroundColor Green
    }
}

# 6. Auto-generate hardware-tuned .env if absent (never overwrite user config!)
$EnvPath = Join-Path $RepoDir ".env"
if (-not (Test-Path $EnvPath)) {
    $envLines = @(
        "# Auto-generated for $($Hw.tier_label)",
        "LLM_BASE_URL=http://localhost:11434/v1",
        "LLM_MODEL_MODE=$($Hw.recommended_mode)",
        "LLM_STRUCT_MODEL=$($Hw.recommended_struct_model)",
        "LLM_WRITER_MODEL=$($Hw.recommended_writer_model)",
        "LLM_MODEL=$($Hw.recommended_struct_model)",
        "LLM_API_KEY=ollama",
        "LLM_NUM_CTX=$($Hw.recommended_num_ctx)",
        "LLM_TIMEOUT=420",
        "DAILY_OUTREACH_LIMIT=40",
        "WEB_PORT=8765"
    )
    [System.IO.File]::WriteAllLines($EnvPath, $envLines, [System.Text.UTF8Encoding]::new($false))
    Write-Host "[OK] Created auto-tuned .env for $($Hw.tier_label)." -ForegroundColor Green
} else {
    Write-Host "[OK] Existing .env preserved."
}

# 7. Write 1-click start.ps1 launcher
$StartScript = Join-Path $RepoDir "start.ps1"
@"
Set-Location `$PSScriptRoot
& "`$PSScriptRoot\.venv\Scripts\python.exe" server.py
"@ | Set-Content -Path $StartScript -Encoding UTF8

Write-Host "`n[*] Running diagnostics (scripts/doctor.py)..."
& $VenvPy (Join-Path $RepoDir "scripts\doctor.py")

Write-Host "`n=== Setup Finished! ===" -ForegroundColor Cyan
Write-Host "Launch anytime with:  .\start.ps1   (then open http://127.0.0.1:8765)" -ForegroundColor Green
