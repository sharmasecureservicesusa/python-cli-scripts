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
        PowerShell wrapper function for the Intelligent Async Playwright Media Scraper.

    .DESCRIPTION
        Dot-source this script into your PowerShell profile ($PROFILE) to make the
        'Invoke-ImgScrape' (or 'invoke-imgscrape') function available in any session.
        Downloads maximum resolution images and media across any specified website domain into
        a clean, well-organized local directory.

        Features:
          - Domain & Scope: strict domain bounding, robots.txt compliance (-IgnoreRobots override), CDN allowlisting (-AllowMediaHosts)
          - Authentication:
              * Pop open visible GUI browser to establish cookies (-PopBrowser / -GuiCookies)
              * Direct cookie extraction from Firefox profiles/containers (-FirefoxProfile "Shopping")
              * Interactive login flow (-Login), Playwright session state (-StorageState)
              * Netscape/JSON cookies files (-CookiesFile), custom HTTP headers (-CustomHeaders)
          - Media: extracts images, videos, JSON-LD, and records DRM/HLS (m3u8/MPD) stream playlists into manifest.json
          - Infinite Scroll: incremental step scrolling, "Load more" button auto-clicking, network/DOM idle termination
          - Video: skips large videos (-MaxVideoMb, default 50MB), converts videos to WebM format
          - Output: dual manifest reporting (manifest.csv & manifest.json), resumable deduplication

    .PARAMETER Url
        The website URL to scrape. Defaults to 'https://hotnessrater.com/list-all-celebrities'.

    .PARAMETER Output
        Custom output directory for downloaded media and manifest.
        Defaults to: $env:USERPROFILE\Downloads\pyscrape\<sitetitle>
        where <sitetitle> contains only alphanumeric characters (no spaces).

    .PARAMETER Crawl
        Switch flag to crawl and scrape linked same-domain galleries or articles.

    .PARAMETER AllowCrossDomain
        Switch flag to allow crawling links pointing to external domains.

    .PARAMETER AllowMediaHosts
        Comma-separated list of additional media/CDN hosts allowed for downloads.

    .PARAMETER IgnoreRobots
        Switch flag to override and ignore robots.txt restrictions (authorized runs only).

    .PARAMETER DryRun
        Switch flag to preview discovered links and media counts without writing files.

    .PARAMETER Fresh
        Switch flag to reset resume logs, hashes, and session state before scraping.

    .PARAMETER PopBrowser
        Switch flag to pop open a visible GUI browser window to browse, sign in, or establish cookies before scraping.
        Aliases: -GuiCookies, -PopOpen

    .PARAMETER FirefoxProfile
        Name of the Firefox profile or Multi-Account Container to extract cookies from (e.g. "Shopping").
        Aliases: -FirefoxCookies

    .PARAMETER FirefoxContainer
        Specific Firefox container name to filter by (e.g. "Shopping", "Personal").

    .PARAMETER Login
        Switch flag to launch an interactive visible browser window to log in or solve Captchas.

    .PARAMETER LoginUrl
        Specific login URL to open if different from start URL.

    .PARAMETER StorageState
        Path to a Playwright storage_state.json file.

    .PARAMETER CookiesFile
        Path to a Netscape cookies.txt or JSON cookies file to import into the browser session.

    .PARAMETER CustomHeaders
        JSON string or Key:Value pairs of custom HTTP headers to pass with requests.

    .PARAMETER UserAgent
        Custom User-Agent string for requests.

    .PARAMETER NoEndlessScroll
        Switch flag to disable endless scrolling down to the bottom.

    .PARAMETER MaxScrollSteps
        Maximum number of scroll steps for endless scrolling (default: scrolls until bottom).

    .PARAMETER MaxVideoMb
        Maximum video file size in MB; larger videos will be skipped (default: 50MB).

    .PARAMETER NoConvertWebm
        Switch flag to save videos in their original format without converting to WebM.

    .PARAMETER VideosOnly
        Switch flag to only download videos (skip images).

    .PARAMETER ImagesOnly
        Switch flag to only download images (skip videos).

    .PARAMETER ExtraArgs
        Any additional arguments to pass directly to playright.py.

    .EXAMPLE
        # Dot-source into current session:
        . C:\LSPATH\pyscripts\scraper\Invoke-ImgScrape.ps1

    .EXAMPLE
        # Pop open GUI browser to establish cookies:
        Invoke-ImgScrape -Url "https://example.com" -PopBrowser

    .EXAMPLE
        # Extract cookies from Firefox profile / container "Shopping":
        Invoke-ImgScrape -Url "https://example.com" -FirefoxProfile "Shopping"

    .EXAMPLE
        # Scrape endless scroll gallery (Scrolller test URL):
        Invoke-ImgScrape -Url "https://scrolller.com/r/Ifyouhadtochoosejust1"

    .EXAMPLE
        # Interactive login for protected sites:
        Invoke-ImgScrape -Url "https://example.com/feed" -Login

    .EXAMPLE
        # Import existing cookies file:
        Invoke-ImgScrape -Url "https://example.com" -CookiesFile "C:\Users\lucky\cookies.txt"

    .EXAMPLE
        # Preview media counts without downloading (dry run):
        Invoke-ImgScrape -Url "https://scrolller.com/r/Ifyouhadtochoosejust1" -DryRun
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
        [switch]$AllowCrossDomain,

        [Parameter(Mandatory = $false)]
        [string]$AllowMediaHosts,

        [Parameter(Mandatory = $false)]
        [switch]$IgnoreRobots,

        [Parameter(Mandatory = $false)]
        [switch]$DryRun,

        [Parameter(Mandatory = $false)]
        [switch]$Fresh,

        [Parameter(Mandatory = $false)]
        [Alias('GuiCookies', 'PopOpen')]
        [switch]$PopBrowser,

        [Parameter(Mandatory = $false)]
        [Alias('FirefoxCookies')]
        [string]$FirefoxProfile,

        [Parameter(Mandatory = $false)]
        [string]$FirefoxContainer,

        [Parameter(Mandatory = $false)]
        [switch]$Login,

        [Parameter(Mandatory = $false)]
        [string]$LoginUrl,

        [Parameter(Mandatory = $false)]
        [string]$StorageState,

        [Parameter(Mandatory = $false)]
        [string]$CookiesFile,

        [Parameter(Mandatory = $false)]
        [string]$CustomHeaders,

        [Parameter(Mandatory = $false)]
        [string]$UserAgent,

        [Parameter(Mandatory = $false)]
        [switch]$NoEndlessScroll,

        [Parameter(Mandatory = $false)]
        [int]$MaxScrollSteps,

        [Parameter(Mandatory = $false)]
        [double]$MaxVideoMb = 50.0,

        [Parameter(Mandatory = $false)]
        [switch]$NoConvertWebm,

        [Parameter(Mandatory = $false)]
        [switch]$VideosOnly,

        [Parameter(Mandatory = $false)]
        [switch]$ImagesOnly,

        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$ExtraArgs
    )

    process {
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

        if ($Url -match '^-{1,2}') {
            $ExtraArgs = @($Url) + $ExtraArgs
            $Url = "https://hotnessrater.com/list-all-celebrities"
        }

        $targetUrl = $Url.Trim().Trim('"').Trim("'")
        if (-not ($targetUrl -match '^https?://')) {
            $targetUrl = "https://$targetUrl"
        }

        if ([string]::IsNullOrWhiteSpace($Output)) {
            $siteRaw = "site"
            try {
                $uri = [System.Uri]$targetUrl
                $hostName = $uri.Host.ToLower()
                if ($hostName.StartsWith("www.")) {
                    $hostName = $hostName.Substring(4)
                }

                $dotParts = $hostName.Split('.')
                if ($dotParts.Count -gt 1 -and -not [string]::IsNullOrWhiteSpace($dotParts[0])) {
                    $siteRaw = $dotParts[0]
                } else {
                    $siteRaw = $hostName
                }
            } catch {
                $siteRaw = "site"
            }

            $siteTitle = ($siteRaw -replace '[^a-zA-Z0-9]', '')
            if ([string]::IsNullOrWhiteSpace($siteTitle)) {
                $siteTitle = "site"
            }

            $Output = Join-Path $env:USERPROFILE "Downloads\pyscrape\$siteTitle"
        }

        if (-not (Test-Path -Path $Output)) {
            try {
                New-Item -ItemType Directory -Path $Output -Force | Out-Null
            } catch {
                Write-Warning "[*] Could not pre-create directory '$Output': $_"
            }
        }

        $pythonCmd = (Get-Command python.exe, python, py.exe, py -ErrorAction SilentlyContinue |
            Select-Object -First 1 -ExpandProperty Source)
        if (-not $pythonCmd) {
            $pythonCmd = "python"
        }

        $pyArgs = @(
            $pyPath,
            "-url", $targetUrl,
            "-output", $Output
        )

        if ($Crawl) {
            $pyArgs += "--crawl"
        }
        if ($AllowCrossDomain) {
            $pyArgs += "--allow-cross-domain"
        }
        if (-not [string]::IsNullOrWhiteSpace($AllowMediaHosts)) {
            $pyArgs += @("--allow-media-hosts", $AllowMediaHosts)
        }
        if ($IgnoreRobots) {
            $pyArgs += "--ignore-robots"
        }
        if ($DryRun) {
            $pyArgs += "--dry-run"
        }
        if ($Fresh) {
            $pyArgs += "--fresh"
        }
        if ($PopBrowser) {
            $pyArgs += "--pop-browser"
        }
        if (-not [string]::IsNullOrWhiteSpace($FirefoxProfile)) {
            $pyArgs += @("--firefox-profile", $FirefoxProfile)
        }
        if (-not [string]::IsNullOrWhiteSpace($FirefoxContainer)) {
            $pyArgs += @("--firefox-container", $FirefoxContainer)
        }
        if ($Login) {
            $pyArgs += "--login"
        }
        if (-not [string]::IsNullOrWhiteSpace($LoginUrl)) {
            $pyArgs += @("--login-url", $LoginUrl)
        }
        if (-not [string]::IsNullOrWhiteSpace($StorageState)) {
            $pyArgs += @("--storage-state", $StorageState)
        }
        if (-not [string]::IsNullOrWhiteSpace($CookiesFile)) {
            $pyArgs += @("--cookies-file", $CookiesFile)
        }
        if (-not [string]::IsNullOrWhiteSpace($CustomHeaders)) {
            $pyArgs += @("--custom-headers", $CustomHeaders)
        }
        if (-not [string]::IsNullOrWhiteSpace($UserAgent)) {
            $pyArgs += @("--user-agent", $UserAgent)
        }
        if ($NoEndlessScroll) {
            $pyArgs += "--no-endless-scroll"
        }
        if ($MaxScrollSteps -gt 0) {
            $pyArgs += @("--max-scroll-steps", $MaxScrollSteps.ToString())
        }
        if ($MaxVideoMb -gt 0 -and $MaxVideoMb -ne 50.0) {
            $pyArgs += @("--max-video-mb", $MaxVideoMb.ToString())
        }
        if ($NoConvertWebm) {
            $pyArgs += "--no-convert-webm"
        }
        if ($VideosOnly) {
            $pyArgs += "--videos-only"
        }
        if ($ImagesOnly) {
            $pyArgs += "--images-only"
        }
        if ($ExtraArgs) {
            $pyArgs += $ExtraArgs
        }

        Write-Host "============================================================" -ForegroundColor Cyan
        Write-Host "  Invoke-ImgScrape (Media Scraper)" -ForegroundColor Green
        Write-Host "  URL:    $targetUrl" -ForegroundColor Yellow
        Write-Host "  Output: $Output" -ForegroundColor Yellow
        Write-Host "============================================================" -ForegroundColor Cyan

        & $pythonCmd $pyArgs
    }
}
