# Quick test of the whole pipeline on a small data sample (PowerShell version of quickstart.sh).
# Fetches up to -Limit messages from each channel, builds the link graph
# and looks for new channels - to check everything works before you start
# a full download (which can take hours).
#
# Usage:
#   .\quickstart.ps1                                   # defaults: channels\channels-pl.txt, limit 20
#   .\quickstart.ps1 -ChannelsFile channels\channels-ru.txt -Limit 10

param(
    [string]$ChannelsFile = "channels\channels-pl.txt",
    [int]$Limit = 20
)

$ErrorActionPreference = "Stop"
$OutDir = "data_demo"

Write-Host "=== Quickstart: fetch_raw.py -> link_graph.py -> discover_channels.py ==="
Write-Host "Channel list     : $ChannelsFile"
Write-Host "Limit per channel: $Limit messages"
Write-Host "Output directory : $OutDir"
Write-Host ""

if (-not (Test-Path ".env")) {
    Write-Host "ERROR: no .env file. Copy .env.example to .env and fill in API_ID/API_HASH:"
    Write-Host "  Copy-Item .env.example .env"
    exit 1
}

if (-not (Test-Path $ChannelsFile)) {
    Write-Host "ERROR: file not found: $ChannelsFile"
    exit 1
}

# fetch_raw.py runs link_graph.py and discover_channels.py itself at the end,
# so one call covers the whole pipeline.
python fetch_raw.py --channels $ChannelsFile --out-dir $OutDir --limit $Limit
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "=== Done. Contents of ${OutDir}: ==="
Get-ChildItem $OutDir | Format-Table Name, Length -AutoSize

Write-Host "=== Preview of channel_links.csv (if created - needs >=1 mention/forward): ==="
$links = Join-Path $OutDir "channel_links.csv"
if (Test-Path $links) {
    Import-Csv $links | Select-Object -First 10 | Format-Table -AutoSize
} else {
    Write-Host "(none - with such a small limit the sample may contain no mentions/forwards)"
}

Write-Host "=== Preview of discovered_channels.csv: ==="
$discovered = Join-Path $OutDir "discovered_channels.csv"
if (Test-Path $discovered) {
    Import-Csv $discovered | Select-Object -First 10 | Format-Table -AutoSize
} else {
    Write-Host "(no file)"
}

Write-Host ""
Write-Host "If everything looks fine, delete $OutDir (it was only a test) and run"
Write-Host "the full download without --limit:"
Write-Host "  Remove-Item -Recurse -Force $OutDir"
Write-Host "  python fetch_raw.py --channels $ChannelsFile --out-dir data"
