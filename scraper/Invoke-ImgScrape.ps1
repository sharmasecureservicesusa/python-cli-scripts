# Capture the scraper directory when this script is loaded/dot-sourced
$script:ScraperDir = if ($PSScriptRoot) {
    $PSScriptRoot
} elseif ($MyInvocation.MyCommand.Path) {
    Split-Path -Parent $MyInvocation.MyCommand.Path
} else {
    "C:\LSPATH\pyscripts\scraper"
}

$script:PythonScriptPath = Join-Path $script:ScraperDir "playright.py"

function Invoke-ImgScrape {
    <#
    .SYNOPSIS
        PowerShell wrapper function for the Intelligent Async Playwright Image Scraper.

    .DESCRIPTION
        Dot-source this script into your PowerShell profile ($PROFILE) to make the
        'Invoke-ImgScrape' (or 'invoke-imgscrape') function available in any session.
        Downloads the maximum resolution images from any specified website into a clean,
        well-organized local directory.

    .PARAMETER Url
        The website URL to scrape. Defaults to 'https://hotnessrater.com/list-all-celebrities'.

    .PARAMETER Output
        Custom output directory for downloaded images and manifest.
        Defaults to: $env:USERPROFILE\Downloads\pyscrape\<sitetitle>
        where <sitetitle> contains only alphanumeric characters (no spaces).

    .PARAMETER Crawl
        Switch flag to crawl and scrape linked same-domain galleries or articles.

    .PARAMETER DryRun
        Switch flag to preview discovered links and image counts without writing files.

    .PARAMETER Fresh
        Switch flag to reset resume logs, hashes, and session state before scraping.

    .PARAMETER ExtraArgs
        Any additional arguments to pass directly to playright.py (e.g. --max-images 10, --min-kb 20).

    .EXAMPLE
        # Dot-source into your current session or $PROFILE:
        . C:\LSPATH\pyscripts\scraper\Invoke-ImgScrape.ps1

    .EXAMPLE
        # Run with default URL (hotnessrater directory):
        Invoke-ImgScrape

    .EXAMPLE
        # Scrape a specific website with default output directory ($HOME\Downloads\pyscrape\unsplash):
        Invoke-ImgScrape -Url "https://unsplash.com/wallpapers"

    .EXAMPLE
        # Scrape with custom output directory and dry run:
        Invoke-ImgScrape -Url "https://example.com/gallery" -Output "C:\Images\Example" -DryRun
    #>
    [CmdletBinding()]
    param(
        [Parameter(Position = 0, Mandatory = $false, ValueFromPipeline = $true)]
        [Alias('u', 'Website')]
        [string]$Url = "https://hotnessrater.com/list-all-celebrities",

        [Parameter(Mandatory = $false)]
        [Alias('o', 'OutputDir', 'Destination')]
        [string]$Output,

        [Parameter(Mandatory = $false)]
        [switch]$Crawl,

        [Parameter(Mandatory = $false)]
        [switch]$DryRun,

        [Parameter(Mandatory = $false)]
        [switch]$Fresh,

        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$ExtraArgs
    )

    process {
        # Ensure python script path is resolved
        $pyPath = $script:PythonScriptPath
        if (-not (Test-Path -Path $pyPath)) {
            $fallback = "C:\LSPATH\pyscripts\scraper\playright.py"
            if (Test-Path -Path $fallback) {
                $pyPath = $fallback
            } else {
                Write-Error "[!] Could not locate playright.py at: $pyPath"
                return
            }
        }

        # If a flag was accidentally bound to position 0 ($Url), treat it as an extra argument
        if ($Url -match '^-{1,2}') {
            $ExtraArgs = @($Url) + $ExtraArgs
            $Url = "https://hotnessrater.com/list-all-celebrities"
        }

        # Normalize URL scheme if missing
        $targetUrl = $Url.Trim().Trim('"').Trim("'")
        if (-not ($targetUrl -match '^https?://')) {
            $targetUrl = "https://$targetUrl"
        }

        # Calculate alphanumeric site title (no spaces) if output directory was not specified
        if ([string]::IsNullOrWhiteSpace($Output)) {
            $siteRaw = "site"
            try {
                $uri = [System.Uri]$targetUrl
                $hostName = $uri.Host.ToLower()
                if ($hostName.StartsWith("www.")) {
                    $hostName = $hostName.Substring(4)
                }

                # Extract primary domain segment without TLD
                $dotParts = $hostName.Split('.')
                if ($dotParts.Count -gt 1 -and -not [string]::IsNullOrWhiteSpace($dotParts[0])) {
                    $siteRaw = $dotParts[0]
                } else {
                    $siteRaw = $hostName
                }
            } catch {
                $siteRaw = "site"
            }

            # Strictly strip all non-alphanumeric characters and spaces
            $siteTitle = ($siteRaw -replace '[^a-zA-Z0-9]', '')
            if ([string]::IsNullOrWhiteSpace($siteTitle)) {
                $siteTitle = "site"
            }

            $Output = Join-Path $env:USERPROFILE "Downloads\pyscrape\$siteTitle"
        }

        # Ensure output directory exists
        if (-not (Test-Path -Path $Output)) {
            try {
                New-Item -ItemType Directory -Path $Output -Force | Out-Null
            } catch {
                Write-Warning "[*] Could not pre-create directory '$Output': $_"
            }
        }

        # Resolve python executable
        $pythonCmd = (Get-Command python.exe, python, py.exe, py -ErrorAction SilentlyContinue |
            Select-Object -First 1 -ExpandProperty Source)
        if (-not $pythonCmd) {
            $pythonCmd = "python"
        }

        # Build argument list passing -url and -output flags
        $pyArgs = @(
            $pyPath,
            "-url", $targetUrl,
            "-output", $Output
        )

        if ($Crawl) {
            $pyArgs += "--crawl"
        }
        if ($DryRun) {
            $pyArgs += "--dry-run"
        }
        if ($Fresh) {
            $pyArgs += "--fresh"
        }
        if ($ExtraArgs) {
            $pyArgs += $ExtraArgs
        }

        Write-Host "============================================================" -ForegroundColor Cyan
        Write-Host "  Invoke-ImgScrape" -ForegroundColor Green
        Write-Host "  URL:    $targetUrl" -ForegroundColor Yellow
        Write-Host "  Output: $Output" -ForegroundColor Yellow
        Write-Host "============================================================" -ForegroundColor Cyan

        # Execute python scraper
        & $pythonCmd $pyArgs
    }
}
