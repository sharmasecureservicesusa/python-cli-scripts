# python-cli-scripts

An internal suite of automation CLI tools and dot-sourceable PowerShell wrappers for high-resolution web media scraping and Tencent Cloud COS image uploading with automated collage harvesting.

Maintained by **Sharma Secure Services USA** (`sharmasecureservicesusa`).

---

## Table of Contents

- [Repository Overview](#repository-overview)
- [Prerequisites and Setup](#prerequisites-and-setup)
- [Application 1: Playwright Media & Image Scraper (`scraper/`)](#application-1-playwright-media--image-scraper-scraper)
  - [Key Capabilities](#key-capabilities)
  - [Python CLI Usage (`playright.py`)](#python-cli-usage-playrightpy)
  - [Command-Line Options Reference](#command-line-options-reference)
  - [PowerShell Wrapper (`Invoke-ImgScrape.ps1`)](#powershell-wrapper-invoke-imgscrapeps1)
  - [Running Unit Tests](#running-unit-tests)
- [Application 2: Tencent Cloud COS Uploader & Harvester (`tencosup/`)](#application-2-tencent-cloud-cos-uploader--harvester-tencosup)
  - [Key Capabilities](#key-capabilities-1)
  - [Image Validation Rules](#image-validation-rules)
  - [Credentials Resolution](#credentials-resolution)
  - [Python CLI Usage (`upload_images.py`)](#python-cli-usage-upload_imagespy)
  - [Command-Line Options Reference](#command-line-options-reference-1)
  - [PowerShell Wrapper (`Invoke-Tencosup.ps1`)](#powershell-wrapper-invoke-tencosupps1)
  - [Running Self-Tests](#running-self-tests)
- [Contributing & Development Guidelines](#contributing--development-guidelines)

---

## Repository Overview

```text
python-cli-scripts/
├── .gitignore
├── requirements.txt
├── README.md
├── scraper/
│   ├── playright.py            # Async Playwright media and image scraper
│   ├── Invoke-ImgScrape.ps1    # PowerShell wrapper function and CLI alias
│   └── test_scraper.py         # Unit tests (srcset, pagination, traps, auth, cookies)
└── tencosup/
    ├── upload_images.py        # Tencent Cloud COS uploader and collage downloader
    └── Invoke-Tencosup.ps1     # PowerShell wrapper with Windows Scheduled Task automation
```

---

## Prerequisites and Setup

1. **Python**: Python 3.10 or higher.
2. **Virtual Environment & Dependencies**:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. **Playwright Browser Binaries**:
   ```powershell
   playwright install chromium
   ```
4. **Optional Tools**:
   - `ffmpeg`: Required for automatic video conversion to WebM format (`--no-convert-webm` disables conversion).

---

## Application 1: Playwright Media & Image Scraper (`scraper/`)

The media scraper is located in `scraper/playright.py`. It is an asynchronous Playwright crawler engineered to download maximum-resolution images and videos across any target domain while strictly respecting domain boundaries and site policies.

### Key Capabilities

- **Maximum Resolution Discovery**: Parses HTML `srcset` descriptors (width and pixel-density) and orders candidates descending by resolution to guarantee the highest-fidelity version is downloaded.
- **Endless Scrolling**: Automatically steps down the page, triggers `"Load more"` buttons, and detects network/DOM idle stalls to terminate cleanly.
- **Video & Stream Support**:
  - Automatically identifies video candidates.
  - Skips oversized files with `--max-video-mb` (default: 50MB).
  - Automatically converts videos to WebM using `ffmpeg` (or retains original with `--no-convert-webm`).
  - Intercepts XHR/Fetch payloads for DRM/HLS streaming playlists (`.m3u8`, `.mpd`) and records them in `manifest.json`.
- **Domain Scoping & Robots.txt**: Strict domain bounding by default, CDN host allowlisting (`--allow-media-hosts`), and automatic `robots.txt` verification with an `--ignore-robots` bypass flag for authorized runs.
- **Session & Authentication**:
  - `--pop-browser` / `--gui-cookies`: Spawns a visible browser window allowing manual sign-in or CAPTCHA completion before scraping.
  - `--firefox-profile`: Directly extracts active session cookies from Firefox profiles and Multi-Account Containers (e.g. `"Shopping"`).
  - `--login`: Interactive login flow saving reusable Playwright `storage_state.json`.
  - `--cookies-file`: Imports Netscape `cookies.txt` or JSON cookie files.
  - `--custom-headers`: Supports JSON or `Key:Value` custom HTTP headers.
- **Audit & Resumability**: Generates dual audit reports (`manifest.csv` and structured `manifest.json`) and tracks downloaded SHA-256 hashes to prevent re-downloading duplicate files across runs.

---

### Python CLI Usage (`playright.py`)

#### 1. Basic Scrape
```powershell
python scraper/playright.py https://example.com/gallery
```

#### 2. Crawl Domain with Custom Output
```powershell
python scraper/playright.py -u https://example.com/gallery -o C:\Images\TargetSite --crawl
```

#### 3. Establish Cookies via Visible GUI Window
```powershell
python scraper/playright.py -u https://example.com --pop-browser
```

#### 4. Import Cookies from Firefox Profile/Container
```powershell
python scraper/playright.py -u https://example.com --firefox-profile "Shopping"
```

#### 5. Scrape Videos Only with Size Filter
```powershell
python scraper/playright.py -u https://example.com/videos --videos-only --max-video-mb 100
```

#### 6. Dry Run (Preview Discovered Links and Counts)
```powershell
python scraper/playright.py -u https://example.com --dry-run
```

---

### Command-Line Options Reference

| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `site_url` / `-u`, `--url` | String | *Default URL* | Target website URL to scrape. |
| `-o`, `--output` | Path | `~/Downloads/pyscrape/<domain>` | Custom output directory for downloaded media and manifests. |
| `--crawl` | Flag | `False` | Follow same-domain gallery/article links found on start page. |
| `--allow-cross-domain` | Flag | `False` | Allow crawling links pointing to external domains. |
| `--allow-media-hosts` | String | `""` | Comma-separated list of additional media/CDN hosts allowed. |
| `--ignore-robots` | Flag | `False` | Override and ignore `robots.txt` restrictions (authorized runs only). |
| `--pop-browser`, `--gui-cookies` | Flag | `False` | Open a visible browser window to establish cookies before scraping. |
| `--firefox-profile` | String | `None` | Extract cookies from Firefox profile/container (default when set: `"Shopping"`). |
| `--firefox-container` | String | `None` | Filter Firefox cookies by specific container name. |
| `--login` | Flag | `False` | Launch interactive browser to perform initial sign-in. |
| `--login-url` | String | `None` | Specific login URL if different from start page. |
| `--storage-state` | Path | `None` | Path to Playwright `storage_state.json` file. |
| `--cookies-file` | Path | `None` | Path to Netscape `cookies.txt` or JSON cookie file. |
| `--custom-headers` | String | `None` | Custom HTTP headers as a JSON dictionary or `Key:Value` lines. |
| `--user-agent` | String | *Auto* | Custom User-Agent string. |
| `--no-endless-scroll` | Flag | `False` | Disable endless scrolling down to the bottom. |
| `--max-scroll-steps` | Integer | `None` | Maximum scroll steps before terminating (default: until bottom). |
| `--scroll-delay` | Float | `1.5` | Seconds to pause between scroll steps for DOM rendering. |
| `--max-video-mb` | Float | `50.0` | Maximum video size in MB; larger videos will be skipped. |
| `--no-convert-webm` | Flag | `False` | Retain videos in original format instead of converting to WebM. |
| `--videos-only` | Flag | `False` | Download only videos (skip images). |
| `--images-only` | Flag | `False` | Download only images (skip videos). |
| `--max-pages` | Integer | `None` | Maximum profile or article pages to crawl. |
| `--max-gallery-pages` | Integer | `10` | Maximum pagination depth per gallery. |
| `--max-images` | Integer | `None` | Maximum media items to download per gallery. |
| `--min-kb` | Float | `10.0` | Minimum file size in KB to accept. |
| `--min-width` | Integer | `150` | Minimum image width in pixels. |
| `--min-height` | Integer | `150` | Minimum image height in pixels. |
| `--page-concurrency` | Integer | `3` | Maximum simultaneous page tabs. |
| `--media-concurrency`| Integer | `8` | Maximum simultaneous media downloads. |
| `--proxy` | String | `None` | Proxy server URL (`http://example.com` or `socks5://example.com`). |
| `--proxy-file` | Path | `None` | File with one proxy URL per line for rotation. |
| `--headed` | Flag | `False` | Launch visible browser for inspection and debugging. |
| `--dry-run` | Flag | `False` | Preview discovered links without writing files to disk. |
| `--fresh` | Flag | `False` | Reset resume logs, hashes, and session state before scraping. |

---

### PowerShell Wrapper (`Invoke-ImgScrape.ps1`)

Dot-source `Invoke-ImgScrape.ps1` into your PowerShell session or profile (`$PROFILE`) to expose the `Invoke-ImgScrape` function (and alias `invoke-imgscrape`).

```powershell
# Dot-source the script
. C:\LSPATH\pyscripts\scraper\Invoke-ImgScrape.ps1
```

#### Example Invocations

```powershell
# 1. Pop open GUI browser to sign in or accept cookies:
Invoke-ImgScrape -Url "https://example.com" -PopBrowser

# 2. Extract cookies from Firefox container "Shopping":
Invoke-ImgScrape -Url "https://example.com" -FirefoxProfile "Shopping"

# 3. Scrape endless scroll gallery:
Invoke-ImgScrape -Url "https://example.com/r/Ifyouhadtochoosejust1"

# 4. Crawl full gallery with custom output folder:
Invoke-ImgScrape -Url "https://example.com/gallery" -Output "C:\Images\Example" -Crawl

# 5. Download videos only (under 75 MB):
Invoke-ImgScrape -Url "https://example.com" -VideosOnly -MaxVideoMb 75

# 6. Preview discovered items without downloading:
Invoke-ImgScrape -Url "https://example.com" -DryRun
```

---

### Running Unit Tests

The test suite in `scraper/test_scraper.py` validates srcset resolution, pagination cycle prevention, trap URL identification, scroll stall heuristics, and sensitive data redaction:

```powershell
python -m unittest scraper/test_scraper.py
```

---

## Application 2: Tencent Cloud COS Uploader & Harvester (`tencosup/`)

Located in `tencosup/upload_images.py`, this utility validates local images using Pillow against blank/black/corrupt image filters, uploads them to Tencent Cloud COS, logs the first upload timestamp, and coordinates with `Invoke-Tencosup.ps1` to schedule collage downloads and bucket cleanup.

### Key Capabilities

- **Pillow Image Quality Protection**: Pre-upload inspection guarantees that corrupt, truncated, blank, zero-variance, or transparent images are never uploaded.
- **COS Bucket Integration**: Uploads validated images to Tencent Cloud COS (`photos/` prefix by default) and downloads stitched collages (`stitched_collage/` prefix).
- **First Upload Timestamp Tracking**: Captures the exact UTC timestamp of the first uploaded file and optionally writes it to `--first-upload-file` for downstream pipeline coordination.
- **Automated Windows Scheduled Task**: The PowerShell wrapper registers a one-time scheduled task (default 6 hours post-upload) to download finished collages and delete them from the cloud bucket.
- **Standalone Download Mode**: Direct download of available collages with optional remote deletion (`--delete-after`).
- **Integrated Self-Test**: Automated unit testing using in-memory generated test images (`--test`).

---

### Image Validation Rules

Every image must pass the following criteria before upload:

1. **File Sanity**: Must be a regular file with a valid extension (`.jpg`, `.jpeg`, `.png`, `.webp`) and non-zero bytes.
2. **Minimum Resolution**: Default minimum `80x80` pixels.
3. **Alpha Transparency**: Rejects 100% transparent images and images with less than 5% visible pixels.
4. **Luminance Thresholds**:
   - Rejects solid black or near-black frames where maximum luminance $\le 10$ (out of 255).
   - Rejects solid white or near-white frames where minimum luminance $\ge 245$ (out of 255).
5. **Zero-Variance / Uniform Color**: Rejects uniform flat-color frames where luminance standard deviation $< 1.0$.

---

### Credentials Resolution

Credentials are automatically resolved in the following priority:
1. CLI flags: `--secret-id` and `--secret-key`.
2. Environment variables: `TENCENTCLOUD_SECRETID` / `TENCENTCLOUD_SECRETKEY` (or `COS_SECRET_ID` / `COS_SECRET_KEY`).
3. Windows Encrypted XML: Automatically reads encrypted credentials from `~/.tencent/cos_cred.xml` via PowerShell DPAPI export.

---

### Python CLI Usage (`upload_images.py`)

#### 1. Run Automated Validation Self-Tests
```powershell
python tencosup/upload_images.py --test
```

#### 2. Validate and Upload Images from a Directory
```powershell
python tencosup/upload_images.py C:\Photos\ToStitch\
```

#### 3. Upload with Custom Bucket and Region
```powershell
python tencosup/upload_images.py C:\Photos\ --bucket pics4stitchdev-1457646262 --region na-siliconvalley
```

#### 4. Dry Run (Test Validation Rules without Uploading)
```powershell
python tencosup/upload_images.py C:\Photos\ --dry-run
```

#### 5. Download Finished Collages and Clean Up Cloud Storage
```powershell
python tencosup/upload_images.py --download --dest-dir C:\FinishedCollages\ --delete-after
```

---

### Command-Line Options Reference

| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `paths` | Positional | `[]` | One or more image file paths or directories to scan and upload. |
| `--dir`, `-d` | Path | `None` | Alternative directory path containing images to upload. |
| `--bucket` | String | `pics4stitchdev-1457646262` | Target Tencent Cloud COS bucket name. |
| `--region` | String | `na-siliconvalley` | Tencent Cloud COS region. |
| `--prefix` | String | `photos/` | COS object key prefix for uploaded images. |
| `--collage-prefix` | String | `stitched_collage/` | COS object key prefix for completed collages. |
| `--secret-id` | String | *Auto* | Tencent Cloud SecretId (overrides environment and credentials file). |
| `--secret-key` | String | *Auto* | Tencent Cloud SecretKey (overrides environment and credentials file). |
| `--download` | Flag | `False` | Harvest finished collages from COS bucket. |
| `--dest-dir` | Path | `~/Downloads/collages` | Local directory to save downloaded collages. |
| `--delete-after` | Flag | `False` | Delete collages from cloud storage after successful local download. |
| `--first-upload-file` | Path | `None` | File path to write the ISO timestamp of the first uploaded image. |
| `--dry-run` | Flag | `False` | Perform file inspection and simulation without uploading or deleting. |
| `--test` | Flag | `False` | Run self-tests on Pillow validation rules and exit. |

---

### PowerShell Wrapper (`Invoke-Tencosup.ps1`)

Dot-source `Invoke-Tencosup.ps1` to expose `Invoke-Tencosup` (and aliases `tencosup`, `upload-images`, `Receive-TencoCollages`).

```powershell
# Dot-source the script
. C:\LSPATH\pyscripts\tencosup\Invoke-Tencosup.ps1
```

#### Example Invocations

```powershell
# 1. Upload images from directory and schedule collage download 6 hours later:
Invoke-Tencosup -UploadDir "C:\Photos\ToStitch"

# 2. Custom destination folder and 4-hour delay:
Invoke-Tencosup -UploadDir "C:\Photos\Batch1" -DownloadDir "C:\Collages" -DelayHours 4

# 3. Upload images without scheduling a harvest task:
Invoke-Tencosup -UploadDir "C:\Photos\ToStitch" -NoSchedule

# 4. Harvest finished collages immediately:
Invoke-Tencosup -DownloadNow -DownloadDir "C:\Collages"

# 5. Run validation self-tests:
Invoke-Tencosup -Test

# 6. Dry run simulation:
Invoke-Tencosup -UploadDir "C:\Photos\ToStitch" -DryRun
```

---

### Running Self-Tests

```powershell
python tencosup/upload_images.py --test
```

Output preview:
```text
Running self-test on image validation rules...
  [PASS] pure_black.jpg       -> Valid=0     (Expected=0    ) | Reason: Solid black image (max luminance: 0/10)
  [PASS] near_black.jpg       -> Valid=0     (Expected=0    ) | Reason: Solid black image (max luminance: 3/10)
  [PASS] pure_white.jpg       -> Valid=0     (Expected=0    ) | Reason: Solid white image (min luminance: 255/245)
  [PASS] flat_gray.jpg        -> Valid=0     (Expected=0    ) | Reason: Solid uniform color / zero variance (max stddev: 0.00)
  [PASS] flat_cyan.png        -> Valid=0     (Expected=0    ) | Reason: Solid uniform color / zero variance (max stddev: 0.00)
  [PASS] transparent.png      -> Valid=0     (Expected=0    ) | Reason: Blank image: 100% transparent
  [PASS] gradient_valid.jpg   -> Valid=1     (Expected=1    ) | Reason: Passed quality checks

All self-test validation assertions PASSED successfully!
```

---

## Contributing & Development Guidelines

1. **Commit Hygiene**: Ensure no secrets, credentials (`.xml`, `.secret`, `.token`), or compiled Python bytecode (`__pycache__/`, `*.pyc`) are committed.
2. **Testing**: Always run both test suites before pushing changes:
   ```powershell
   python -m unittest scraper/test_scraper.py
   python tencosup/upload_images.py --test
   ```
3. **Repository Sync**:
   - Remote URL: `https://example.com/sharmasecureservicesusa/python-cli-scripts`
   - Visibility: Internal
