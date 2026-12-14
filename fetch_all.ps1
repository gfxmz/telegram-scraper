# Run all fetching steps in order: crawl -> snapshots -> media -> network analysis.
# Start from the project directory:   .\fetch_all.ps1 -Seeds channels\start.txt
#
# The script can be interrupted (Ctrl+C) and re-run: finished steps are
# skipped, interrupted ones resume.  Nothing outside the date window is
# fetched.  It shows what is already there at the beginning and at the end.

param(
    [Parameter(Mandatory = $true)]
    [string]$Seeds,                          # e.g. channels\start.txt
    [string]$OutDir = "data-crawl",          # common crawl directory
    [string]$Since = "",                     # e.g. 2022-01-01 ("" = full history)
    [string]$Until = "",                     # e.g. 2024-12-31 ("" = up to today)
    [string]$Lang = "",                      # e.g. pl - extra language-focused crawl
    [string]$LangSeeds = "",                 # extra focus seeds file
    [int]$Depth = 2,
    [int]$SnapshotDays = 60
)

$ErrorActionPreference = "Continue"
$env:PYTHONIOENCODING = "utf-8"
Set-Location $PSScriptRoot
$failed = @()

# Two fetches at once corrupt the session file and append to the same files.
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match '(crawl|fetch_\w+)\.py' }
if ($running) {
    Write-Host "A fetch is already running in another window. Wait for it to finish." -ForegroundColor Red
    exit 1
}

function Run-Step($name, [string[]]$cmd) {
    Write-Host ""
    Write-Host "=== $name ===" -ForegroundColor Cyan
    & python @cmd
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Step '$name' failed with exit code $LASTEXITCODE - continuing" -ForegroundColor Yellow
        $script:failed += $name
    }
}

# 1. New posts in known channels, pending channels, and the language-focused
#    search rounds (when -Lang is given).
$crawlArgs = @("crawl.py", "--seeds", $Seeds, "--depth", $Depth, "--refresh",
               "--refresh-max-age", "20", "--out-dir", $OutDir)
if ($Since) { $crawlArgs += @("--since", $Since) }
if ($Until) { $crawlArgs += @("--until", $Until) }
if ($Lang) {
    $crawlArgs += @("--focus-lang", $Lang, "--focus-since", $Since)
    if ($LangSeeds) { $crawlArgs += @("--focus-seeds", $LangSeeds) }
}
Run-Step "1/4 posts and new channels" $crawlArgs

# 2. Re-read the fetched channels: which posts were deleted or edited.
$snapArgs = @("scripts\fetch_snapshot.py", "--all-crawl", "--days", $SnapshotDays,
              "--max-age-days", "7", "--out-dir", $OutDir)
if ($Since) { $snapArgs += @("--since", $Since) }
if ($Until) { $snapArgs += @("--until", $Until) }
Run-Step "2/4 deleted and edited posts" $snapArgs

# 3. Image sample: N per channel and month.
$mediaArgs = @("scripts\fetch_media.py", "--all-crawl", "--per-month", "10", "--out-dir", $OutDir)
if ($Since) { $mediaArgs += @("--since", $Since) }
if ($Until) { $mediaArgs += @("--until", $Until) }
Run-Step "3/4 images" $mediaArgs

# 4. Network analysis on fresh data (no connection to Telegram).
Run-Step "4/4 network analysis" @("scripts\analyze_network.py", "--out-dir", $OutDir)

Write-Host ""
if ($failed) {
    Write-Host ("Failed steps: " + ($failed -join ", ") + ". Re-run the script.") -ForegroundColor Yellow
} else {
    Write-Host "Done. If something is still pending, run the script again." -ForegroundColor Green
}
