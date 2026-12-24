"""
Intelligent Async Playwright Web Scraper & Max-Resolution Media Downloader.

Architecture: Python + Playwright.
Stack: Python 3.14+, Playwright, Pillow (optional), ffmpeg / ffprobe (optional).

Features:
  - Domain & Scope Control:
      * Strict crawling bounded to target domain
      * Asset downloads validated against target domain and discovered/allowlisted CDN hosts
      * Robots.txt parsing by default with --ignore-robots authorization override
      * Rate limiting with AdaptiveLimiter (AIMD), polite User-Agent, and exponential backoff
  - Authentication & Session/Cookie Handling:
      * Interactive headed login mode (--login) with automatic session save to storage_state.json
      * Browser/Playwright storage state JSON import (--storage-state or PYSCRAPE_STORAGE_STATE)
      * Netscape cookies.txt and JSON cookie import (--cookies-file or PYSCRAPE_COOKIES_FILE)
      * Custom HTTP header injection (--custom-headers or PYSCRAPE_HEADERS)
      * Sensitive credential, header, and cookie redaction from all console logs and manifests
      * Auth wall & session expiration detection (HTTP 401/403 or login redirects) with loud recovery instructions
  - Maximum-Resolution Image & Media Extraction:
      * DOM elements: <img> (src, srcset, data-src), <picture>/<source>, CSS background images,
        <video>/<audio>/<source>/poster, OpenGraph, Twitter cards, JSON-LD structured data
      * Intercepted XHR/Fetch JSON media responses scanned automatically
      * Signed URLs and DRM/HLS (m3u8) / DASH (MPD) streaming manifests recorded into manifest.json
      * Highest-resolution srcset resolver (compares natural/explicit width & pixel density descriptors)
      * De-sizing heuristics for 11+ platforms and responsive CDN query string transformers
      * Lightbox & modal gallery link inspection
  - Infinite Scroll & Endless Galleries:
      * Incremental step-scrolling with synthetic scroll events to window and scrollable containers
      * Automatic clicking of "Load more" / "Show more" / "View more" buttons
      * Network idle, DOM expansion, and media decode settlement waits
      * Idle detection across both scroll height and new item yield
  - Intelligent Multi-Page Gallery Traversal:
      * Pagination detection via rel="next", numbered pages, and query templates (?page=, ?p=, ?offset=)
      * Cycle detection and trap URL filtering (calendar, archive, filter, sort traps)
      * Combined per-page infinite scroll exhaustion for hybrid galleries
  - Output, Resumability & Verification:
      * Saves both structured manifest.csv and detailed manifest.json (including stream playlists)
      * Full resumability skipping already-verified downloads; --dry-run mode for audit preview
"""

import argparse
import asyncio
import csv
import hashlib
import io
import json
import mimetypes
import os
import random
import re
import signal
import struct
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

# Optional enhancements
try:
    import pillow_avif  # noqa: F401 - registers AVIF decoder/encoder if installed
    HAS_AVIF_PLUGIN = True
except ImportError:
    HAS_AVIF_PLUGIN = False

try:
    from PIL import Image
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False

try:
    from tqdm import tqdm
    HAS_TQDM = True
except ImportError:
    HAS_TQDM = False

# --- Default Configuration ---
DEFAULT_START_URL = "https://hotnessrater.com/list-all-celebrities"
DEFAULT_FEMALE_XPATH = "/html/body/div[2]/div/div[5]/div[2]/div[1]/h2"

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp",
}

VIDEO_EXTENSIONS = {
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".ts", ".flv", ".3gp", ".ogv",
}

STREAM_EXTENSIONS = {
    ".m3u8", ".mpd",
}

MULTI_PART_TLDS = (
    ".co.uk", ".org.uk", ".ac.uk", ".com.au",
    ".net.au", ".co.jp", ".com.br", ".co.nz",
)

WP_THUMB_RE = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp|gif|avif)$)", re.IGNORECASE)

MANIFEST_FIELDS = [
    "timestamp_utc",
    "profile_url",
    "media_type",
    "image_url",
    "saved_path",
    "width",
    "height",
    "size_kb",
    "sha256",
    "status",
]

SENSITIVE_KEYS = {
    "authorization", "cookie", "set-cookie", "x-auth-token",
    "token", "password", "api_key", "apikey", "secret", "bearer",
}

AUTH_URL_PATTERNS = re.compile(
    r"/(?:login|signin|sign-in|auth|authenticate|checkpoint|verify-age|session/expired|account/login)",
    re.IGNORECASE,
)

TRAP_URL_PATTERNS = re.compile(
    r"(?:/(?:calendar|archive|date|tag|category|author)/|\b(?:sort|orderby|direction|filter|view|order|limit)=)",
    re.IGNORECASE,
)


@dataclass
class ScraperConfig:
    start_url: str = DEFAULT_START_URL
    female_xpath: str | None = None
    crawl: bool = False
    same_domain_only: bool = True
    allow_media_hosts: set[str] = field(default_factory=set)
    ignore_robots: bool = False
    fresh: bool = False
    force_rescrape_index: bool = False
    retry_failed: bool = False
    dry_run: bool = False
    flatten_subpath: bool = False
    prefer_fullres_wp: bool = True
    convert_jpg: bool = False
    max_pages: int | None = None
    max_gallery_pages: int = 10
    max_images: int | None = None
    output_dir: Path | None = None
    min_file_bytes: int = 10 * 1024
    min_image_width: int = 150
    min_image_height: int = 150
    page_concurrency: int = 3
    media_concurrency: int = 8
    max_retries: int = 3
    proxy: str | None = None
    proxy_file: Path | None = None
    headless: bool = True
    user_agent: str | None = None
    custom_headers: dict[str, str] = field(default_factory=dict)
    storage_state_file: Path | None = None
    cookies_file: Path | None = None
    login: bool = False
    login_url: str | None = None
    pop_browser: bool = False
    firefox_profile: str | None = None
    firefox_container: str | None = None
    endless_scroll: bool = True
    max_scroll_steps: int | None = None
    scroll_delay: float = 1.5
    scroll_stall_timeout: float = 10.0
    max_video_mb: float = 50.0
    convert_video_webm: bool = True
    videos_only: bool = False
    images_only: bool = False


def log(msg: str):
    """Prints without breaking tqdm progress bars when active."""
    if HAS_TQDM:
        tqdm.write(msg)
    else:
        print(msg)


def redact_sensitive_dict(d: dict) -> dict:
    """Redacts sensitive credentials, cookies, and tokens from dicts before printing or saving."""
    redacted = {}
    for k, v in d.items():
        if any(s in str(k).lower() for s in SENSITIVE_KEYS):
            redacted[k] = "[REDACTED]"
        elif isinstance(v, dict):
            redacted[k] = redact_sensitive_dict(v)
        else:
            redacted[k] = v
    return redacted


def is_allowed_media_host(url: str, target_domain: str, allowlisted_hosts: set[str] | None = None) -> bool:
    """
    Checks if a media URL belongs to the target domain, its subdomains,
    or explicitly allowlisted media/CDN hosts.
    """
    p = urlparse(url)
    host = p.netloc.lower()
    if not host:
        return False
    # Target domain or subdomain
    if host == target_domain or host.endswith(f".{target_domain}"):
        return True
    # Explicit allowlist
    if allowlisted_hosts:
        for allowed in allowlisted_hosts:
            allowed = allowed.lower().strip()
            if host == allowed or host.endswith(f".{allowed}"):
                return True
    # Trusted public media CDNs
    trusted_cdns = (
        "scrolller.com", "redd.it", "twimg.com", "staticflickr.com",
        "flickr.com", "wikimedia.org", "wikipedia.org", "shopify.com",
        "cloudinary.com", "tumblr.com", "wp.com", "pinimg.com",
        "imgur.com", "ytimg.com", "ggpht.com", "googleusercontent.com",
    )
    if any(host == cdn or host.endswith(f".{cdn}") for cdn in trusted_cdns):
        return True
    return False


class RobotsChecker:
    """Fetches and checks robots.txt rules for polite crawling."""

    def __init__(self, start_url: str, user_agent: str = "*", ignore_robots: bool = False):
        self.ignore_robots = ignore_robots
        self.user_agent = user_agent or "*"
        self.rp = urllib.robotparser.RobotFileParser()
        parsed = urlparse(start_url)
        self.robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        self._loaded = False

    def load(self):
        if self.ignore_robots:
            return
        try:
            req_ua = self.user_agent if self.user_agent != "*" else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            req = urllib.request.Request(self.robots_url, headers={"User-Agent": req_ua})
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    content = resp.read().decode("utf-8", errors="ignore")
                    self.rp.parse(content.splitlines())
                    self._loaded = True
                    log(f"[*] Loaded and respected robots.txt from {self.robots_url}")
        except Exception as exc:
            log(f"[*] Note: robots.txt check ({exc}); proceeding with polite rate-limiting.")
            self._loaded = False

    def is_allowed(self, url: str) -> bool:
        if self.ignore_robots or not self._loaded:
            return True
        try:
            return self.rp.can_fetch(self.user_agent, url)
        except Exception:
            return True


def detect_auth_wall(response_status: int | None, current_url: str, original_url: str) -> tuple[bool, str]:
    """
    Detects if an HTTP status code or URL redirect indicates an auth wall or session expiration.
    Returns (is_auth_wall, explanation).
    """
    if response_status == 401:
        return True, "HTTP 401 Unauthorized"
    if response_status == 403:
        return True, "HTTP 403 Forbidden"

    curr_path = urlparse(current_url).path.lower()
    orig_path = urlparse(original_url).path.lower()
    if AUTH_URL_PATTERNS.search(curr_path) and not AUTH_URL_PATTERNS.search(orig_path):
        return True, f"Redirected to authentication endpoint: {current_url}"

    return False, ""


def normalize_pagination_url(url: str) -> str:
    """Normalizes pagination URLs to prevent cycles caused by tracking parameters or fragment identifiers."""
    p = urlparse(url)
    clean_path = p.path.rstrip("/")
    if not clean_path:
        clean_path = "/"

    # Filter tracking and session parameters
    tracking_params = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "fbclid", "sessionid", "sid"}
    qs = parse_qs(p.query, keep_blank_values=False)
    filtered_qs = {k: v for k, v in qs.items() if k.lower() not in tracking_params}
    sorted_query = urlencode(sorted(filtered_qs.items()), doseq=True)

    normalized = f"{p.scheme}://{p.netloc}{clean_path}"
    if sorted_query:
        normalized += f"?{sorted_query}"
    return normalized


def is_trap_url(url: str, base_url: str) -> bool:
    """Identifies trap URLs such as sort orders, calendars, archives, and external navigation loops."""
    p = urlparse(url)
    base_p = urlparse(base_url)

    if p.netloc.lower() != base_p.netloc.lower():
        return True

    if TRAP_URL_PATTERNS.search(p.path) or TRAP_URL_PATTERNS.search(p.query):
        return True

    return False


class AdaptiveLimiter:
    """
    Dynamic concurrency semaphore with exponential backoff and AIMD recovery.
    Scales down concurrency immediately on 429/503 and gradually recovers on sustained success.
    """

    def __init__(self, initial_limit: int, min_limit: int = 1, name: str = "worker"):
        self.max_limit = initial_limit
        self.min_limit = min_limit
        self.current_limit = initial_limit
        self.name = name
        self._sem = asyncio.Semaphore(initial_limit)
        self._lock = asyncio.Lock()
        self._consecutive_successes = 0
        self._cooldown_until = 0.0

    async def __aenter__(self):
        await self._sem.acquire()
        loop = asyncio.get_running_loop()
        now = loop.time()
        if now < self._cooldown_until:
            wait_time = self._cooldown_until - now
            await asyncio.sleep(wait_time)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._sem.release()

    async def throttle(self, delay: float):
        async with self._lock:
            loop = asyncio.get_running_loop()
            self._cooldown_until = loop.time() + delay
            self._consecutive_successes = 0
            if self.current_limit > self.min_limit:
                self.current_limit = max(self.min_limit, self.current_limit // 2)
                log(f"  [!] Throttled {self.name} concurrency down to {self.current_limit} for {delay:.1f}s")

    async def record_success(self, recovery_threshold: int = 30):
        async with self._lock:
            self._consecutive_successes += 1
            if self._consecutive_successes >= recovery_threshold:
                self._consecutive_successes = 0
                if self.current_limit < self.max_limit:
                    self.current_limit += 1
                    log(f"  [*] Sustained success: recovered {self.name} concurrency up to {self.current_limit}")


def sanitize_name(name: str, fallback: str = "item") -> str:
    """Strips query strings, slashes, and non-alphanumeric chars to create a safe filename stem."""
    name = name.split("?")[0].split("#")[0].strip()
    clean = re.sub(r'[\\/*?:"<>|]', "", name).strip(" .")
    return clean if clean else fallback


def get_site_root_folder(url: str) -> Path:
    """Derives a clean root directory path from a target URL."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    parts = host.split(".")
    domain_label = parts[0]
    for multi in MULTI_PART_TLDS:
        if host.endswith(multi):
            subparts = host[:-len(multi)].split(".")
            domain_label = subparts[-1] if subparts else parts[0]
            break
    else:
        if len(parts) >= 2:
            domain_label = parts[-2]

    folder_name = re.sub(r"[^a-zA-Z0-9]", "", domain_label) or "site"
    return Path.home() / "Downloads" / "pyscrape" / folder_name


def get_link_subfolder(root_dir: Path, link_url: str, flatten: bool = False) -> Path:
    """Returns the appropriate destination folder for a given profile/article link."""
    if flatten:
        return root_dir

    p = urlparse(link_url)
    segments = [s for s in p.path.strip("/").split("/") if s]

    if segments:
        last_seg = unquote(segments[-1])
        folder_name = re.sub(r"[^a-zA-Z0-9_-]", "", last_seg).strip("-_")
        if folder_name:
            return root_dir / folder_name

    if p.query:
        query_label = re.sub(r"[^a-zA-Z0-9_-]", "_", unquote(p.query)).strip("_")
        if query_label:
            return root_dir / query_label[:50]

    return root_dir / "gallery"


def load_lines(path: Path) -> list[str]:
    """Loads non-empty, stripped lines from a text file, ignoring comments."""
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]


def load_failed_map(path: Path) -> dict[str, str]:
    """Loads failed URLs and error descriptions from failed_links.txt."""
    if not path.exists():
        return {}
    failures = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t", 1)
        failures[parts[0]] = parts[1] if len(parts) > 1 else "Unknown error"
    return failures


def save_failed_map(path: Path, failed_map: dict[str, str]):
    """Atomically saves the failed links map to disk."""
    if not failed_map:
        if path.exists():
            path.unlink()
        return
    lines = [f"{url}\t{err}" for url, err in sorted(failed_map.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def pick_proxy(cfg: ScraperConfig) -> str | None:
    """Returns a proxy server address from CLI flag or random line in proxy file."""
    if cfg.proxy:
        return cfg.proxy
    if cfg.proxy_file and cfg.proxy_file.exists():
        proxies = load_lines(cfg.proxy_file)
        if proxies:
            chosen = random.choice(proxies)
            if not chosen.startswith(("http://", "https://", "socks5://")):
                chosen = f"http://{chosen}"
            return chosen
    return None


def parse_netscape_cookies(text: str) -> list[dict]:
    """Parses Netscape / cookies.txt format into Playwright cookie objects."""
    cookies = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            parts = re.split(r"\s+", line)
        if len(parts) >= 7:
            domain, flag, path, secure, expires, name, value = parts[:7]
            try:
                expires_int = int(expires)
            except ValueError:
                expires_int = -1
            cookie_obj = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": secure.upper() == "TRUE",
            }
            if expires_int > 0:
                cookie_obj["expires"] = expires_int
            cookies.append(cookie_obj)
    return cookies


async def load_cookies_into_context(context, cookies_path: Path):
    """Imports cookies from Netscape cookies.txt or JSON format into the Playwright context."""
    if not cookies_path.exists():
        log(f"[!] Warning: Cookies file '{cookies_path}' does not exist.")
        return
    try:
        content = cookies_path.read_text(encoding="utf-8").strip()
        cookies = []
        if content.startswith("[") or content.startswith("{"):
            data = json.loads(content)
            if isinstance(data, dict) and "cookies" in data:
                cookies = data["cookies"]
            elif isinstance(data, list):
                cookies = data
        else:
            cookies = parse_netscape_cookies(content)

        if cookies:
            await context.add_cookies(cookies)
            log(f"[+] Loaded {len(cookies)} cookie(s) from {cookies_path.resolve()} into browser session.")
        else:
            log(f"[!] No valid cookies found in {cookies_path.resolve()}.")
    except Exception as exc:
        log(f"[!] Error loading cookies file '{cookies_path}': {exc}")



def extract_firefox_cookies(
    profile_name: str = "Shopping",
    container_name: str | None = None,
    target_domain: str | None = None,
) -> list[dict]:
    """
    Extracts cookies directly from Mozilla Firefox profiles and Multi-Account Containers (e.g. 'Shopping').
    Safely copies cookies.sqlite to a temp database to prevent locks if Firefox is running.
    """
    app_data = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox"
    profiles_ini = app_data / "profiles.ini"
    if not profiles_ini.exists():
        log(f"[*] Note: Firefox profiles.ini not found at {profiles_ini}")
        return []

    candidate_profiles = []
    current = {}
    for line in profiles_ini.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            if "Path" in current:
                candidate_profiles.append(current)
            current = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    if "Path" in current:
        candidate_profiles.append(current)

    all_cookies = []
    seen_keys = set()

    for p in candidate_profiles:
        p_name = p.get("Name", "")
        p_path = p.get("Path", "")
        is_rel = p.get("IsRelative", "1") == "1"
        p_dir = (app_data / p_path) if is_rel else Path(p_path)
        cookies_db = p_dir / "cookies.sqlite"
        if not cookies_db.exists():
            continue

        is_named_profile = profile_name and (
            p_name.lower() == profile_name.lower() or profile_name.lower() in p_path.lower()
        )

        user_context_id = None
        c_json = p_dir / "containers.json"
        if c_json.exists():
            try:
                c_data = json.loads(c_json.read_text(encoding="utf-8"))
                for ident in c_data.get("identities", []):
                    i_name = ident.get("name", "")
                    if container_name and i_name.lower() == container_name.lower():
                        user_context_id = ident.get("userContextId")
                        break
                    elif (profile_name and i_name.lower() == profile_name.lower()) or (
                        profile_name and profile_name.lower() == "shopping" and ident.get("userContextId") == 4
                    ):
                        user_context_id = ident.get("userContextId")
                        break
            except Exception:
                pass

        if not is_named_profile and user_context_id is None and profile_name.lower() not in {"all", "any"}:
            continue

        tmp_db = Path(tempfile.gettempdir()) / f"ff_extract_{os.getpid()}_{p_dir.name}.sqlite"
        try:
            shutil.copy2(cookies_db, tmp_db)
            conn = sqlite3.connect(tmp_db)
            cur = conn.cursor()
            query = "SELECT host, name, value, path, expiry, isSecure, isHttpOnly, sameSite, originAttributes FROM moz_cookies"
            conditions = []
            params = []

            if user_context_id is not None:
                conditions.append("originAttributes LIKE ?")
                params.append(f"%userContextId={user_context_id}%")

            if target_domain:
                conditions.append("(host = ? OR host LIKE ?)")
                params.extend([target_domain, f"%.{target_domain}"])

            if conditions:
                query += " WHERE " + " AND ".join(conditions)

            cur.execute(query, params)
            rows = cur.fetchall()

            for host, name, val, path, expiry, secure, http_only, same_site, origin_attr in rows:
                key = (host, name, path or "/")
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                c = {
                    "name": name,
                    "value": val,
                    "domain": host,
                    "path": path or "/",
                    "secure": bool(secure),
                    "httpOnly": bool(http_only),
                }
                if expiry and expiry > 0:
                    exp = int(expiry)
                    if exp > 10_000_000_000:
                        exp = exp // 1_000_000
                    c["expires"] = exp

                same_site_map = {0: "None", 1: "Lax", 2: "Strict"}
                if same_site in same_site_map:
                    c["sameSite"] = same_site_map[same_site]

                all_cookies.append(c)
            conn.close()
        except Exception as exc:
            log(f"[*] Note: Could not read cookies from Firefox profile '{p_dir.name}': {exc}")
        finally:
            if tmp_db.exists():
                try:
                    tmp_db.unlink()
                except Exception:
                    pass

    return all_cookies


async def pop_gui_browser_for_cookies(p, cfg: ScraperConfig, storage_state_file: Path) -> list[dict]:
    """
    Pops open a visible GUI browser window for the user to establish cookies/session,
    and captures all cookies and storage state to storage_state.json upon confirmation.
    """
    log("=" * 80)
    log("[*] GUI BROWSER POPPED OPEN TO ESTABLISH COOKIES")
    log("[*] A visible browser window is now open.")
    target_url = cfg.login_url or cfg.start_url
    log(f"[*] Navigating to: {target_url}")
    log("[*] Browse, sign in, accept cookies, or solve any verification in the window.")
    log("[*] When ready, return here and press [Enter] to capture all cookies and continue...")
    log("=" * 80)

    gui_browser = await p.chromium.launch(
        headless=False,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context_kwargs = {
        "viewport": {"width": 1280, "height": 850},
        "user_agent": cfg.user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    if storage_state_file.exists():
        context_kwargs["storage_state"] = str(storage_state_file)

    gui_ctx = await gui_browser.new_context(**context_kwargs)
    page = await gui_ctx.new_page()

    try:
        await page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:
        log(f"[*] Note: {e}")

    await asyncio.to_thread(input, "\n[?] Press [Enter] when you have finished establishing cookies in the GUI browser: ")

    storage_state_file.parent.mkdir(parents=True, exist_ok=True)
    await gui_ctx.storage_state(path=str(storage_state_file))
    cookies = await gui_ctx.cookies()
    log(f"[✓] Captured {len(cookies)} cookie(s) from GUI browser and saved to {storage_state_file.resolve()}")
    await gui_browser.close()
    return cookies


async def perform_interactive_login(p, cfg: ScraperConfig, storage_state_file: Path):
    """Launches headed browser for interactive login, then saves session to storage_state.json."""
    log("================================================================================")
    log("[*] INTERACTIVE LOGIN MODE ACTIVATED")
    log("[*] A visible browser window will open.")
    log("[*] Please navigate, enter your credentials, and solve any 2FA/Captchas/Age Gates.")
    log("================================================================================")

    login_browser = await p.chromium.launch(
        headless=False,
        args=["--disable-blink-features=AutomationControlled"]
    )
    context_kwargs = {
        "viewport": {"width": 1280, "height": 800},
        "user_agent": cfg.user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    if storage_state_file.exists():
        context_kwargs["storage_state"] = str(storage_state_file)

    login_ctx = await login_browser.new_context(**context_kwargs)
    page = await login_ctx.new_page()
    target_url = cfg.login_url or cfg.start_url
    log(f"[*] Navigating to: {target_url}")
    try:
        await page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:
        log(f"[*] Navigation note: {e}")

    log("[*] Complete login in the browser window, then return here and press [Enter]...")
    await asyncio.to_thread(input, "Press [Enter] when login is complete: ")

    storage_state_file.parent.mkdir(parents=True, exist_ok=True)
    await login_ctx.storage_state(path=str(storage_state_file))
    cookies = await login_ctx.cookies()
    log(f"[✓] Login session saved ({len(cookies)} cookies) to {storage_state_file.resolve()}")
    await login_browser.close()


async def dismiss_popups_and_modals(page):
    """Automatically dismisses age gates, cookie consent dialogs, and anti-adblock modals."""
    try:
        await page.evaluate(r"""() => {
            // Close buttons
            const closeSelectors = [
                'button.popup__close', '.popup__close', '[aria-label="close" i]',
                '[aria-label="Close" i]', '[data-testid="close-button"]', 'button.close',
                '.modal-close', '.overlay-close'
            ];
            for (const sel of closeSelectors) {
                document.querySelectorAll(sel).forEach(el => {
                    try { el.click(); } catch {}
                });
            }

            const allClickables = Array.from(document.querySelectorAll('button, div[role="button"], span[role="button"], a[role="button"]'));
            for (const el of allClickables) {
                const txt = (el.innerText || el.textContent || '').trim();
                if (txt === '✕' || txt === '×' || txt.toLowerCase() === 'close') {
                    try { el.click(); } catch {}
                }
            }

            // Age verification & cookie acceptance
            const acceptPatterns = [
                'yes. i am over 18', 'i am 18 or older', 'i am over 18', 'over 18', '18+',
                'enter site', 'yes, enter', 'agree and proceed', 'i agree',
                'accept all cookies', 'accept all', 'accept cookies', 'allow all cookies',
                'allow all', 'i accept', 'agree & continue'
            ];

            const buttons = Array.from(document.querySelectorAll('button, a, input[type="button"], input[type="submit"]'));
            for (const b of buttons) {
                const text = (b.innerText || b.value || b.textContent || '').trim().toLowerCase();
                if (acceptPatterns.some(pattern => text.includes(pattern))) {
                    try { b.click(); } catch {}
                }
            }

            // Click "Load more" / "Show more" button if present
            const loadMoreBtn = Array.from(document.querySelectorAll('button, a, div[role="button"]')).find(b => {
                const txt = (b.innerText || b.textContent || '').trim().toLowerCase();
                return /^(?:load\s*more|show\s*more|view\s*more|more\s*items|see\s*more)(?:\s*.*)?$/i.test(txt);
            });
            if (loadMoreBtn && loadMoreBtn.offsetParent !== null) {
                try { loadMoreBtn.click(); } catch {}
            }
        }""")
    except Exception:
        pass


def inspect_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Fast binary header parser for image dimensions."""
    if len(data) < 24:
        return None

    # PNG
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return w, h

    # GIF
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return w, h

    # BMP
    if data.startswith(b"BM") and len(data) >= 26:
        w, h = struct.unpack("<ii", data[18:26])
        return abs(w), abs(h)

    # WebP
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        fourcc = data[12:16]
        if fourcc == b"VP8 " and len(data) >= 30:
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return w, h
        elif fourcc == b"VP8L" and len(data) >= 25:
            b0, b1, b2, b3 = data[21:25]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return w, h
        elif fourcc == b"VP8X" and len(data) >= 30:
            w = 1 + struct.unpack("<I", data[24:27] + b"\x00")[0]
            h = 1 + struct.unpack("<I", data[27:30] + b"\x00")[0]
            return w, h

    # JPEG
    if data.startswith(b"\xff\xd8"):
        offset = 2
        data_len = len(data)
        while offset < data_len - 8:
            if data[offset] != 0xFF:
                offset += 1
                continue
            marker = data[offset + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[offset + 5:offset + 9])
                return w, h
            length = struct.unpack(">H", data[offset + 2:offset + 4])[0]
            offset += 2 + length

    if HAS_PILLOW:
        try:
            with Image.open(io.BytesIO(data)) as img:
                return img.size
        except Exception:
            return None

    return None


def inspect_video_dimensions(path: Path) -> tuple[int, int]:
    """Inspects video width and height using ffprobe if available."""
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            str(path)
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split("x")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return (0, 0)


def convert_video_to_webm(in_path: Path, out_path: Path) -> bool:
    """Converts a video file to WebM format using ffmpeg."""
    try:
        cmd = [
            "ffmpeg", "-y", "-i", str(in_path),
            "-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0",
            "-deadline", "realtime", "-cpu-used", "4",
            "-c:a", "libopus",
            str(out_path)
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return True

        fallback_cmd = [
            "ffmpeg", "-y", "-i", str(in_path),
            "-c:v", "libvpx", "-crf", "12", "-b:v", "1M",
            "-c:a", "libvorbis",
            str(out_path)
        ]
        res2 = subprocess.run(fallback_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        return res2.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0
    except Exception:
        return False


def maybe_convert_to_jpg(data: bytes, ext: str, enable_convert: bool) -> tuple[bytes, str]:
    """Converts WebP/AVIF/PNG/BMP images to JPEG when Pillow is installed."""
    if not enable_convert or ext.lower() in {".jpg", ".jpeg", ".gif"} or not HAS_PILLOW:
        return data, ext
    try:
        with Image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92, optimize=True)
            return buf.getvalue(), ".jpg"
    except Exception:
        return data, ext


def get_canonical_image_key(url: str) -> str:
    """Strips dimension suffixes and query sizing params to produce a normalized identity."""
    p = urlparse(url)
    clean_path = WP_THUMB_RE.sub("", p.path)
    clean_path = re.sub(r"-scaled(?=\.(?:jpe?g|png|webp|gif|avif|mp4|webm)$)", "", clean_path, flags=re.I)
    clean_path = re.sub(r"[-_](?:thumb(?:nail)?|small|medium|preview)(?=\.(?:jpe?g|png|webp|gif|avif|mp4|webm)$)", "", clean_path, flags=re.I)
    return f"{p.scheme}://{p.netloc}{clean_path}".lower()


def parse_srcset_string(srcset_str: str) -> list[str]:
    """Parses srcset attribute descriptors and returns candidates ordered by resolution descending."""
    if not srcset_str or not isinstance(srcset_str, str):
        return []
    results = []
    parts = re.split(r",\s+", srcset_str.strip())
    for part in parts:
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0].strip()
        if not url:
            continue
        weight = 0.0
        if len(tokens) > 1:
            desc = tokens[1].lower().strip()
            if desc.endswith("w"):
                try:
                    weight = float(desc[:-1])
                except ValueError:
                    weight = 0.0
            elif desc.endswith("x"):
                try:
                    weight = float(desc[:-1]) * 1000.0
                except ValueError:
                    weight = 0.0
        results.append((url, weight))
    results.sort(key=lambda item: item[1], reverse=True)
    return [item[0] for item in results]


def generate_max_size_candidates(img_url: str) -> list[str]:
    """Intelligently generates maximum-resolution candidate URLs from any image URL."""
    candidates = []

    def add(u: str):
        u = u.strip()
        if u and u.startswith(("http://", "https://")) and u not in candidates:
            candidates.append(u)

    p = urlparse(img_url)
    path = p.path
    query = p.query

    # Reddit
    if "preview.redd.it" in p.netloc:
        add(f"https://i.redd.it{path}")

    # Twitter / X
    if "twimg.com" in p.netloc and query:
        orig_query = re.sub(r"name=(?:thumb|small|medium|large|900x900|\d+x\d+)", "name=orig", query)
        if orig_query != query:
            add(f"{p.scheme}://{p.netloc}{path}?{orig_query}")

    # Blogger / Google Photos
    if re.search(r"/(?:s\d+(-c)?|w\d+-h\d+(-c)?)/", path):
        s0_path = re.sub(r"/(?:s\d+(-c)?|w\d+-h\d+(-c)?)/", "/s0/", path)
        add(f"{p.scheme}://{p.netloc}{s0_path}")

    # Wikimedia
    if ("wikimedia.org" in p.netloc or "wikipedia.org" in p.netloc) and "/thumb/" in path:
        wiki_orig = re.sub(r"/thumb(/.*?)/[^/]+$", r"\1", path)
        if wiki_orig != path:
            add(f"{p.scheme}://{p.netloc}{wiki_orig}")

    # Flickr
    if "staticflickr.com" in p.netloc or "flickr.com" in p.netloc:
        for fl_suffix in ("_o", "_k", "_b", "_h"):
            fl_path = re.sub(r"_[sqtmnzcboh]\.(jpe?g|png)", f"{fl_suffix}.\\1", path, flags=re.I)
            if fl_path != path:
                add(f"{p.scheme}://{p.netloc}{fl_path}")

    # Shopify
    if "cdn.shopify.com" in p.netloc or re.search(r"_(?:pico|thumb|small|compact|medium|large|grande|1024x1024|2048x2048)\.(?:jpe?g|png|webp)", path, flags=re.I):
        shop_master = re.sub(r"_(?:pico|thumb|small|compact|medium|large|grande|1024x1024|2048x2048)(?=\.(?:jpe?g|png|webp))", "_master", path, flags=re.I)
        if shop_master != path:
            add(f"{p.scheme}://{p.netloc}{shop_master}")

    # Cloudinary
    if "cloudinary.com" in p.netloc or "/upload/" in path:
        cloud_clean = re.sub(r"/upload/(?:[a-z]_[a-z0-9_,]+,?)*/", "/upload/", path)
        if cloud_clean != path:
            add(f"{p.scheme}://{p.netloc}{cloud_clean}")

    # Tumblr
    if "tumblr.com" in p.netloc or re.search(r"_\d{2,4}\.(?:jpe?g|png|webp)", path, flags=re.I):
        for t_suf in ("_raw", "_1280"):
            t_path = re.sub(r"_\d{2,4}\.(jpe?g|png|webp)", f"{t_suf}.\\1", path, flags=re.I)
            if t_path != path:
                add(f"{p.scheme}://{p.netloc}{t_path}")

    # Generic dimensions and query resizers
    clean_path = WP_THUMB_RE.sub("", path)
    clean_path = re.sub(r"-scaled(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)
    clean_path = re.sub(r"[-_](?:thumb(?:nail)?|small|medium(?:_large)?|preview)(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)

    has_resize_query = False
    if query:
        resize_param_re = re.compile(r"(?:^|[?&])(?:w|width|h|height|resize|fit|crop|quality|q|maxwidth|maxheight|size|scale)=\d+", re.I)
        has_resize_query = bool(resize_param_re.search(query))

    if clean_path != path or has_resize_query:
        add(f"{p.scheme}://{p.netloc}{clean_path}")

    add(img_url)
    return candidates


def generate_max_size_video_candidates(vid_url: str) -> list[str]:
    """Generates higher-resolution / master video candidates."""
    candidates = []

    def add(u: str):
        u = u.strip()
        if u and u.startswith(("http://", "https://")) and u not in candidates:
            candidates.append(u)

    p = urlparse(vid_url)
    path = p.path

    # Scrolller
    if "preview_" in path:
        add(f"{p.scheme}://{p.netloc}{path.replace('preview_', 'video_')}")

    # Reddit DASH
    if "v.redd.it" in p.netloc:
        for q in ("DASH_1080.mp4", "DASH_720.mp4", "DASH_480.mp4"):
            add(f"{p.scheme}://{p.netloc}{path.rsplit('/', 1)[0]}/{q}")

    add(vid_url)
    return candidates


def reconcile_state_with_disk(
    visited_file: Path,
    hashes_file: Path,
    manifest_file: Path,
    failed_file: Path,
    storage_state_file: Path,
    fresh: bool,
    dry_run: bool,
) -> tuple[set[str], set[str], dict[str, str], dict[str, tuple[int, int, Path]]]:
    """Clears state on --fresh, or reconciles manifest.csv against disk."""
    if fresh and not dry_run:
        for f in (visited_file, hashes_file, manifest_file, failed_file, storage_state_file):
            if f.exists():
                f.unlink()
        log("[*] --fresh enabled: cleared resume logs, hashes, manifest, failures, and saved session.")
        return set(), set(), {}, {}

    visited_set = set(load_lines(visited_file))
    seen_hashes = set(load_lines(hashes_file))
    failed_map = load_failed_map(failed_file)
    seen_canonical_keys: dict[str, tuple[int, int, Path]] = {}

    if not manifest_file.exists():
        return visited_set, seen_hashes, failed_map, seen_canonical_keys

    valid_rows = []
    profiles_with_missing_files = set()

    with manifest_file.open("r", encoding="utf-8", newline="") as mf:
        reader = csv.DictReader(mf)
        for row in reader:
            saved_path = Path(row.get("saved_path", ""))
            if saved_path.is_file():
                valid_rows.append(row)
                img_url = row.get("image_url", "")
                if img_url:
                    w = int(row.get("width", 0) or 0)
                    h = int(row.get("height", 0) or 0)
                    canon = get_canonical_image_key(img_url)
                    seen_canonical_keys[canon] = (w, h, saved_path)
            elif row.get("profile_url"):
                profiles_with_missing_files.add(row["profile_url"])

    if profiles_with_missing_files:
        visited_set -= profiles_with_missing_files
        seen_hashes = {r["sha256"] for r in valid_rows if r.get("sha256")}

        if not dry_run:
            with manifest_file.open("w", encoding="utf-8", newline="") as mf:
                writer = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(valid_rows)

            hashes_file.write_text(
                ("\n".join(sorted(seen_hashes)) + "\n") if seen_hashes else "",
                encoding="utf-8",
            )
            visited_file.write_text(
                ("\n".join(sorted(visited_set)) + "\n") if visited_set else "",
                encoding="utf-8",
            )
        log(f"[*] Disk sync: re-queued {len(profiles_with_missing_files)} page(s) with missing local files.")

    return visited_set, seen_hashes, failed_map, seen_canonical_keys


def save_json_manifest(
    manifest_json_path: Path,
    site_url: str,
    manifest_csv_path: Path,
    streams: list[dict],
):
    """Saves structured JSON manifest mapping all downloaded assets and DRM/HLS stream playlists."""
    items = []
    if manifest_csv_path.exists():
        with manifest_csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for r in reader:
                items.append(r)

    manifest_data = {
        "site_url": site_url,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_media_items": len(items),
        "total_streams_recorded": len(streams),
        "media_items": items,
        "streams": streams,
    }

    manifest_json_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")


async def block_unneeded_assets(route, allow_media: bool):
    try:
        r_type = route.request.resource_type
        if r_type == "font" or (not allow_media and r_type == "media"):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass


async def goto_with_retry(
    page,
    url: str,
    max_retries: int,
    page_limiter: AdaptiveLimiter,
    stop_event: asyncio.Event,
    timeout: int = 35000,
):
    """Navigates with exponential backoff, adaptive throttling, and auth wall detection."""
    last_err = None
    for attempt in range(1, max_retries + 1):
        if stop_event.is_set():
            raise asyncio.CancelledError("Shutdown requested")
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            status = resp.status if resp else None

            # Check for auth wall / session expiration
            is_auth_wall, explanation = detect_auth_wall(status, page.url, url)
            if is_auth_wall:
                log("\n" + "=" * 80)
                log(f"[!] AUTH WALL / SESSION EXPIRED DETECTED: {explanation}")
                log(f"[!] Target: {url}")
                log("[!] Recovery: Run with '--login' to authenticate interactively,")
                log("              or supply '--cookies-file <path>' / '--storage-state <path>'.")
                log("=" * 80 + "\n")
                raise PermissionError(f"Auth wall detected: {explanation}")

            if resp and resp.status in {429, 500, 502, 503, 504}:
                retry_after = resp.headers.get("retry-after")
                delay = float(retry_after) if (retry_after and retry_after.isdigit()) else (2 ** attempt) + random.uniform(0.8, 2.0)
                if resp.status in {429, 503}:
                    await page_limiter.throttle(delay)
                else:
                    await asyncio.sleep(delay)
                continue

            await page_limiter.record_success()
            return resp
        except (asyncio.CancelledError, PermissionError):
            raise
        except Exception as exc:
            last_err = exc
            if attempt < max_retries and not stop_event.is_set():
                await asyncio.sleep((2 ** attempt) + random.uniform(0.5, 1.5))
    if last_err:
        raise last_err


async def scroll_page(page, stop_event: asyncio.Event, steps: int = 6, pause_ms=(400, 800)):
    """Incrementally scrolls down to trigger IntersectionObservers and lazy-loaded items."""
    for _ in range(steps):
        if stop_event.is_set():
            break
        await dismiss_popups_and_modals(page)
        await page.evaluate("""() => {
            const delta = Math.floor((window.innerHeight || 800) * 0.85);
            window.scrollBy(0, delta);
            window.dispatchEvent(new Event('scroll'));
        }""")
        await page.wait_for_timeout(random.randint(pause_ms[0], pause_ms[1]))


async def discover_target_links(
    context,
    cfg: ScraperConfig,
    target_domain: str,
    links_file: Path,
    page_limiter: AdaptiveLimiter,
    stop_event: asyncio.Event,
    robots: RobotsChecker,
) -> list[str]:
    """Discovers target URLs bounded to target_domain and respecting robots.txt."""
    if not cfg.crawl and not cfg.female_xpath:
        log(f"[*] Targeting direct page: {cfg.start_url}")
        clean_links = [cfg.start_url.rstrip("/")]
        if not cfg.dry_run:
            links_file.parent.mkdir(parents=True, exist_ok=True)
            links_file.write_text("\n".join(clean_links) + "\n", encoding="utf-8")
        return clean_links

    index_page = await context.new_page()
    await index_page.route("**/*", lambda route: block_unneeded_assets(route, allow_media=False))

    log(f"[*] Loading start page for link discovery: {cfg.start_url}")
    await goto_with_retry(index_page, cfg.start_url, cfg.max_retries, page_limiter, stop_event, timeout=30000)

    if cfg.female_xpath:
        try:
            await index_page.wait_for_selector(f"xpath={cfg.female_xpath}", timeout=8000)
        except PlaywrightTimeoutError:
            await index_page.wait_for_timeout(random.randint(1000, 2000))

    await scroll_page(index_page, stop_event, steps=4, pause_ms=(300, 700))

    extraction = await index_page.evaluate(
        r"""({ xpath, crawlMode, startUrl }) => {
            let links = [];
            let headingText = null;
            let usedFallback = false;

            if (xpath && !crawlMode) {
                try {
                    const result = document.evaluate(
                        xpath,
                        document,
                        null,
                        XPathResult.FIRST_ORDERED_NODE_TYPE,
                        null
                    );
                    const headingNode = result.singleNodeValue;
                    if (headingNode) {
                        headingText = (headingNode.textContent || '').trim();
                        let sibling = headingNode.nextElementSibling;
                        while (sibling && !['H1', 'H2', 'H3'].includes(sibling.tagName)) {
                            sibling.querySelectorAll('a[href]').forEach(a => {
                                const raw = a.getAttribute('href');
                                if (raw) {
                                    try {
                                        links.push(new URL(raw, document.baseURI).href);
                                    } catch {}
                                }
                            });
                            sibling = sibling.nextElementSibling;
                        }
                    }
                } catch {}
            }

            if (crawlMode || links.length === 0) {
                usedFallback = true;
                const baseParsed = new URL(startUrl);
                const ignoredPatterns = [
                    /\/login/i, /\/signup/i, /\/register/i, /\/cart/i, /\/checkout/i,
                    /\/privacy/i, /\/terms/i, /\/feed/i, /\/wp-admin/i, /\/cdn-cgi/i,
                    /\.(?:pdf|zip|tar|gz|exe|apk|dmg|mp3)$/i
                ];

                document.querySelectorAll('a[href]').forEach(a => {
                    try {
                        const parsed = new URL(a.href, document.baseURI);
                        if (parsed.origin === baseParsed.origin) {
                            const clean = parsed.origin + parsed.pathname.replace(/\/+$/, '') + (parsed.search ? parsed.search : '');
                            if (clean !== startUrl.replace(/\/+$/, '')) {
                                if (!ignoredPatterns.some(re => re.test(parsed.pathname))) {
                                    links.push(clean);
                                }
                            }
                        }
                    } catch {}
                });
            }

            return {
                found: links.length > 0,
                headingText,
                usedFallback,
                links,
            };
        }""",
        {
            "xpath": cfg.female_xpath,
            "crawlMode": cfg.crawl,
            "startUrl": cfg.start_url,
        },
    )
    await index_page.close()

    clean_links = sorted({
        normalize_pagination_url(link.split("#")[0].rstrip("/"))
        for link in extraction["links"]
        if link.startswith(("http://", "https://"))
        and (not cfg.same_domain_only or urlparse(link).netloc == target_domain)
        and link.split("#")[0].rstrip("/") != cfg.start_url.rstrip("/")
        and not is_trap_url(link, cfg.start_url)
        and robots.is_allowed(link)
    })

    if not clean_links:
        clean_links = [cfg.start_url.rstrip("/")]

    if not cfg.dry_run:
        links_file.parent.mkdir(parents=True, exist_ok=True)
        links_file.write_text("\n".join(clean_links) + "\n", encoding="utf-8")
        log(f"[+] Saved {len(clean_links)} link(s) to {links_file.resolve()}")
    else:
        log(f"[DRY-RUN] Discovered {len(clean_links)} link(s).")

    return clean_links


async def extract_gallery_and_pages(page, base_profile_url: str, min_w: int, min_h: int) -> dict:
    """
    Extracts all image, video, JSON-LD, stream playlist (m3u8/mpd), and pagination links from the DOM.
    """
    return await page.evaluate(
        r"""({ imageExts, videoExts, streamExts, minW, minH, baseProfileUrl }) => {
            const imageItems = [];
            const videoItems = [];
            const streamItems = [];
            const seenCandidateKeys = new Set();
            const seenVideoKeys = new Set();
            const nextPages = new Set();

            const toAbs = (raw) => {
                if (!raw || typeof raw !== 'string') return null;
                raw = raw.trim();
                if (!raw || raw.startsWith('data:') || raw.startsWith('blob:') || raw.startsWith('javascript:')) return null;
                try {
                    const abs = new URL(raw, document.baseURI).href;
                    if (!abs.startsWith('http://') && !abs.startsWith('https://')) return null;
                    if (new URL(abs).pathname.toLowerCase().endsWith('.svg')) return null;
                    return abs;
                } catch {
                    return null;
                }
            };

            const parseSrcset = (srcsetStr) => {
                if (!srcsetStr || typeof srcsetStr !== 'string') return [];
                const results = [];
                const parts = srcsetStr.split(/,\s+/);
                for (const part of parts) {
                    const tokens = part.trim().split(/\s+/);
                    if (!tokens[0]) continue;
                    const url = toAbs(tokens[0]);
                    if (!url) continue;
                    let weight = 0;
                    if (tokens[1]) {
                        const desc = tokens[1].toLowerCase();
                        if (desc.endsWith('w')) {
                            weight = parseFloat(desc) || 0;
                        } else if (desc.endsWith('x')) {
                            weight = (parseFloat(desc) || 1) * 1000;
                        } else {
                            weight = parseFloat(desc) || 0;
                        }
                    }
                    results.push({ url, weight });
                }
                results.sort((a, b) => b.weight - a.weight);
                return results.map(r => r.url);
            };

            const isIgnored = (el) => {
                let cur = el.parentElement;
                while (cur && cur !== document.body && cur !== document.documentElement) {
                    const tag = cur.tagName;
                    if (tag === 'HEADER' || tag === 'FOOTER' || tag === 'NAV') {
                        return true;
                    }
                    const role = (cur.getAttribute('role') || '').toLowerCase();
                    if (['navigation', 'banner', 'contentinfo'].includes(role)) {
                        return true;
                    }
                    const tokens = `${cur.id || ''} ${typeof cur.className === 'string' ? cur.className : ''}`.toLowerCase();
                    if (/(?:^|[\s_-])(advert|ad-banner|ad-slot|ad-container|cookie-banner|site-header|site-footer)(?:$|[\s_-])/.test(tokens)) {
                        return true;
                    }
                    cur = cur.parentElement;
                }
                return false;
            };

            const highResAttrs = [
                'data-full-url', 'data-full', 'data-zoom-image', 'data-zoom-src', 'data-zoom',
                'data-high-res-src', 'data-high-res', 'data-hi-res', 'data-large-file',
                'data-large_image', 'data-large-src', 'data-large', 'data-orig-file',
                'data-original', 'data-orig', 'data-master', 'data-src-full', 'data-desktop-src',
                'data-photo-url', 'data-lightbox-src'
            ];

            const standardAttrs = [
                'data-lazy-src', 'data-src', 'data-url', 'data-original-src', 'data-image', 'currentSrc', 'src'
            ];

            // 1. Process all <img> tags
            document.querySelectorAll('img').forEach(img => {
                if (isIgnored(img)) return;

                if (img.complete && img.naturalWidth > 0 && img.naturalHeight > 0) {
                    if (img.naturalWidth < 48 || img.naturalHeight < 48) return;
                }

                const candidates = [];
                const addCand = (u) => {
                    const abs = toAbs(u);
                    if (abs && !candidates.includes(abs)) {
                        candidates.push(abs);
                    }
                };

                const parentA = img.closest('a');
                if (parentA) {
                    for (const attr of highResAttrs) {
                        addCand(parentA.getAttribute(attr));
                    }
                    const href = parentA.getAttribute('href');
                    if (href) {
                        const absHref = toAbs(href);
                        if (absHref) {
                            try {
                                const lowerPath = new URL(absHref).pathname.toLowerCase();
                                if (imageExts.some(ext => lowerPath.endsWith(ext))) {
                                    addCand(absHref);
                                }
                            } catch {}
                        }
                    }
                }

                for (const attr of ['data-srcset', 'srcset']) {
                    const ss = img.getAttribute(attr);
                    if (ss) {
                        parseSrcset(ss).forEach(addCand);
                    }
                }

                const parentPic = img.closest('picture');
                if (parentPic) {
                    parentPic.querySelectorAll('source').forEach(srcEl => {
                        for (const attr of ['data-srcset', 'srcset']) {
                            const ss = srcEl.getAttribute(attr);
                            if (ss) {
                                parseSrcset(ss).forEach(addCand);
                            }
                        }
                        addCand(srcEl.getAttribute('data-src'));
                        addCand(srcEl.getAttribute('src'));
                    });
                }

                for (const attr of highResAttrs) {
                    addCand(img.getAttribute(attr));
                }
                for (const attr of standardAttrs) {
                    addCand(img.getAttribute(attr));
                }

                if (img.currentSrc) {
                    addCand(img.currentSrc);
                }
                if (img.src) {
                    addCand(img.src);
                }

                if (candidates.length > 0) {
                    const primaryKey = candidates[0];
                    if (!seenCandidateKeys.has(primaryKey)) {
                        seenCandidateKeys.add(primaryKey);
                        imageItems.push({
                            media_type: 'image',
                            candidates,
                            elementWidth: img.naturalWidth || img.width || 0,
                            elementHeight: img.naturalHeight || img.height || 0,
                        });
                    }
                }
            });

            // 2. Standalone <a> image links
            document.querySelectorAll('a[href]').forEach(a => {
                if (isIgnored(a)) return;
                if (a.querySelector('img')) return;
                const href = a.getAttribute('href');
                if (!href) return;
                const abs = toAbs(href);
                if (!abs) return;
                try {
                    const lowerPath = new URL(abs).pathname.toLowerCase();
                    if (imageExts.some(ext => lowerPath.endsWith(ext))) {
                        if (!seenCandidateKeys.has(abs)) {
                            seenCandidateKeys.add(abs);
                            imageItems.push({ media_type: 'image', candidates: [abs], elementWidth: 0, elementHeight: 0 });
                        }
                    }
                } catch {}
            });

            // 3. Background images
            document.querySelectorAll('[style*="background"], [data-bg], [data-background]').forEach(el => {
                if (isIgnored(el)) return;
                if (el.tagName === 'IMG' || el.tagName === 'PICTURE' || el.tagName === 'VIDEO') return;
                const style = el.getAttribute('style') || '';
                const match = style.match(/url\(\s*['"]?([^'")]+)['"]?\s*\)/i);
                if (match && match[1]) {
                    const abs = toAbs(match[1]);
                    if (abs && !seenCandidateKeys.has(abs)) {
                        seenCandidateKeys.add(abs);
                        imageItems.push({ media_type: 'image', candidates: [abs], elementWidth: el.clientWidth || 0, elementHeight: el.clientHeight || 0 });
                    }
                }
            });

            // 4. OpenGraph and Twitter meta tags
            ['meta[property="og:image"]', 'meta[name="twitter:image"]', 'link[rel="image_src"]'].forEach(sel => {
                document.querySelectorAll(sel).forEach(meta => {
                    const content = meta.getAttribute('content') || meta.getAttribute('href');
                    const abs = toAbs(content);
                    if (abs && !seenCandidateKeys.has(abs)) {
                        seenCandidateKeys.add(abs);
                        imageItems.push({ media_type: 'image', candidates: [abs], elementWidth: 0, elementHeight: 0 });
                    }
                });
            });

            // 5. JSON-LD structured data
            document.querySelectorAll('script[type="application/ld+json"]').forEach(script => {
                try {
                    const parsed = JSON.parse(script.textContent);
                    const scanObj = (obj) => {
                        if (!obj || typeof obj !== 'object') return;
                        if (Array.isArray(obj)) {
                            obj.forEach(scanObj);
                            return;
                        }
                        for (const k of Object.keys(obj)) {
                            const val = obj[k];
                            if (typeof val === 'string') {
                                const abs = toAbs(val);
                                if (abs) {
                                    const low = new URL(abs).pathname.toLowerCase();
                                    if (imageExts.some(ext => low.endsWith(ext))) {
                                        if (!seenCandidateKeys.has(abs)) {
                                            seenCandidateKeys.add(abs);
                                            imageItems.push({ media_type: 'image', candidates: [abs], elementWidth: 0, elementHeight: 0 });
                                        }
                                    } else if (videoExts.some(ext => low.endsWith(ext))) {
                                        if (!seenVideoKeys.has(abs)) {
                                            seenVideoKeys.add(abs);
                                            videoItems.push({ media_type: 'video', candidates: [abs], elementWidth: 0, elementHeight: 0 });
                                        }
                                    }
                                }
                            } else if (typeof val === 'object') {
                                scanObj(val);
                            }
                        }
                    };
                    scanObj(parsed);
                } catch {}
            });

            // 6. Process all <video> tags
            document.querySelectorAll('video').forEach(vid => {
                if (isIgnored(vid)) return;
                const candidates = [];
                const addVidCand = (u) => {
                    const abs = toAbs(u);
                    if (abs) {
                        const low = new URL(abs).pathname.toLowerCase();
                        if (streamExts.some(ext => low.endsWith(ext))) {
                            streamItems.push({ playlist_url: abs, stream_type: low.endsWith('.m3u8') ? 'HLS' : 'DASH' });
                        } else if (!candidates.includes(abs)) {
                            candidates.push(abs);
                        }
                    }
                };

                ['data-src', 'data-video', 'data-mp4', 'data-webm', 'data-url', 'data-full-url'].forEach(attr => {
                    addVidCand(vid.getAttribute(attr));
                });

                vid.querySelectorAll('source').forEach(srcEl => {
                    addVidCand(srcEl.getAttribute('src'));
                    addVidCand(srcEl.getAttribute('data-src'));
                });

                addVidCand(vid.currentSrc);
                addVidCand(vid.getAttribute('src'));
                addVidCand(vid.src);

                candidates.sort((a, b) => {
                    const aLow = a.toLowerCase();
                    const bLow = b.toLowerCase();
                    const aIsPrev = aLow.includes('preview') || aLow.includes('thumb');
                    const bIsPrev = bLow.includes('preview') || bLow.includes('thumb');
                    if (aIsPrev && !bIsPrev) return 1;
                    if (!aIsPrev && bIsPrev) return -1;
                    return 0;
                });

                if (candidates.length > 0) {
                    const primaryKey = candidates[0];
                    if (!seenVideoKeys.has(primaryKey)) {
                        seenVideoKeys.add(primaryKey);
                        videoItems.push({
                            media_type: 'video',
                            candidates,
                            elementWidth: vid.videoWidth || vid.width || 0,
                            elementHeight: vid.videoHeight || vid.height || 0,
                        });
                    }
                }
            });

            // 7. Standalone <a> video links
            document.querySelectorAll('a[href]').forEach(a => {
                if (isIgnored(a)) return;
                const href = a.getAttribute('href');
                if (!href) return;
                const abs = toAbs(href);
                if (!abs) return;
                try {
                    const lowerPath = new URL(abs).pathname.toLowerCase();
                    if (streamExts.some(ext => lowerPath.endsWith(ext))) {
                        streamItems.push({ playlist_url: abs, stream_type: lowerPath.endsWith('.m3u8') ? 'HLS' : 'DASH' });
                    } else if (videoExts.some(ext => lowerPath.endsWith(ext))) {
                        if (!seenVideoKeys.has(abs)) {
                            seenVideoKeys.add(abs);
                            videoItems.push({
                                media_type: 'video',
                                candidates: [abs],
                                elementWidth: 0,
                                elementHeight: 0,
                            });
                        }
                    }
                } catch {}
            });

            // 8. Pagination detection
            const baseParsed = new URL(baseProfileUrl);
            const basePath = baseParsed.pathname.replace(/\/+$/, '');

            document.querySelectorAll('a[href]').forEach(a => {
                if (isIgnored(a)) return;
                try {
                    const parsed = new URL(a.href, document.baseURI);
                    const cleanHref = parsed.origin + parsed.pathname.replace(/\/+$/, '') + parsed.search;

                    if (parsed.origin === baseParsed.origin) {
                        const trimmedPath = parsed.pathname.replace(/\/+$/, '');
                        const relSubpath = trimmedPath.startsWith(basePath + '/')
                            ? trimmedPath.slice(basePath.length + 1)
                            : '';
                        const isPagedSubpath = /^(?:page\/\d+|\d+|p\/\d+)$/i.test(relSubpath);
                        const isPagedQuery = trimmedPath === basePath && /[?&](?:page|pg|p|paged|start|offset)=\d+/i.test(parsed.search);

                        const rel = (a.getAttribute('rel') || '').toLowerCase();
                        const isRelNext = rel.includes('next');
                        const text = (a.textContent || '').trim();
                        const isNextText = /^(?:next(?:\s*(?:page|›|»|>))?|›|»|>)$/i.test(text);

                        if (isPagedSubpath || isPagedQuery || isRelNext || isNextText) {
                            nextPages.add(cleanHref);
                        }
                    }
                } catch {}
            });

            return {
                images: imageItems,
                videos: videoItems,
                streams: streamItems,
                pagination: Array.from(nextPages),
            };
        }""",
        {
            "imageExts": list(IMAGE_EXTENSIONS),
            "videoExts": list(VIDEO_EXTENSIONS),
            "streamExts": list(STREAM_EXTENSIONS),
            "minW": min_w,
            "minH": min_h,
            "baseProfileUrl": base_profile_url,
        },
    )


async def endless_scroll_and_collect(
    page,
    cfg: ScraperConfig,
    base_profile_url: str,
    stop_event: asyncio.Event,
    max_steps: int | None = None,
    scroll_delay: float = 1.5,
    max_idle_checks: int = 4,
) -> dict:
    """
    Performs continuous smooth scrolling down to the bottom of the gallery.
    Incrementally collects DOM media at each step to handle virtualized lists.
    Dismisses popups and triggers 'Load more' buttons continuously.
    """
    seen_candidate_keys = set()
    collected_images = []
    collected_videos = []
    collected_streams = []
    pagination_links = set()

    step = 0
    idle_count = 0
    last_item_count = 0
    last_scroll_height = 0

    log(f"  [*] Starting endless scroll on {base_profile_url}...")

    while not stop_event.is_set():
        step += 1
        if max_steps and step > max_steps:
            log(f"  [*] Reached maximum scroll steps limit ({max_steps}).")
            break

        await dismiss_popups_and_modals(page)

        extracted = await extract_gallery_and_pages(
            page,
            base_profile_url=base_profile_url,
            min_w=cfg.min_image_width,
            min_h=cfg.min_image_height,
        )

        for img in extracted["images"]:
            cands = img.get("candidates", [])
            if cands:
                key = get_canonical_image_key(cands[0])
                if key not in seen_candidate_keys:
                    seen_candidate_keys.add(key)
                    collected_images.append(img)

        for vid in extracted["videos"]:
            cands = vid.get("candidates", [])
            if cands:
                key = get_canonical_image_key(cands[0])
                if key not in seen_candidate_keys:
                    seen_candidate_keys.add(key)
                    collected_videos.append(vid)

        for stream in extracted.get("streams", []):
            p_url = stream.get("playlist_url")
            if p_url and p_url not in [s["playlist_url"] for s in collected_streams]:
                stream["page_url"] = base_profile_url
                stream["status"] = "stream_playlist"
                stream["headers"] = {"Referer": base_profile_url}
                collected_streams.append(stream)

        for p_link in extracted["pagination"]:
            norm = normalize_pagination_url(p_link)
            if not is_trap_url(norm, base_profile_url):
                pagination_links.add(norm)

        current_item_count = len(collected_images) + len(collected_videos)

        scroll_res = await page.evaluate("""() => {
            const prevY = window.scrollY;
            const viewH = window.innerHeight || 800;
            const scrollDelta = Math.floor(viewH * 1.3);

            window.scrollBy(0, scrollDelta);
            window.dispatchEvent(new Event('scroll'));

            document.querySelectorAll('*').forEach(el => {
                if (el.scrollHeight > el.clientHeight && el.clientHeight > 200 && el !== document.body && el !== document.documentElement) {
                    el.scrollTop += scrollDelta;
                    el.dispatchEvent(new Event('scroll'));
                }
            });

            const scrollY = window.scrollY;
            const scrollHeight = Math.max(
                document.body.scrollHeight,
                document.documentElement.scrollHeight,
                document.body.offsetHeight,
                document.documentElement.offsetHeight
            );
            const clientHeight = window.innerHeight || document.documentElement.clientHeight;
            const atBottom = (scrollY + clientHeight >= scrollHeight - 60);

            return { scrollY, scrollHeight, atBottom, prevY };
        }""")

        scroll_y = scroll_res.get("scrollY", 0)
        scroll_height = scroll_res.get("scrollHeight", 0)
        at_bottom = scroll_res.get("atBottom", False)

        if step % 3 == 0 or current_item_count != last_item_count:
            log(
                f"  [*] Scroll Step {step}: Discovered {len(collected_images)} images, "
                f"{len(collected_videos)} videos | Scroll: {scroll_y}/{scroll_height}px"
            )

        # Wait for dynamic network requests and lazy-loaded assets
        try:
            await page.wait_for_load_state("networkidle", timeout=int(scroll_delay * 1000))
        except Exception:
            await page.wait_for_timeout(int(scroll_delay * 1000))

        if current_item_count == last_item_count and scroll_height <= last_scroll_height:
            idle_count += 1
            if at_bottom or idle_count >= 2:
                try:
                    await page.keyboard.press("PageDown")
                    await page.wait_for_timeout(400)
                except Exception:
                    pass

            if idle_count >= max_idle_checks:
                log(f"  [✓] Reached bottom of gallery at step {step} ({current_item_count} unique media items found).")
                break
        else:
            idle_count = 0

        last_item_count = current_item_count
        last_scroll_height = scroll_height

    return {
        "images": collected_images,
        "videos": collected_videos,
        "streams": collected_streams,
        "pagination": list(pagination_links),
    }


async def fetch_bytes_with_retry(
    api_request,
    url: str,
    referer: str,
    max_retries: int,
    media_limiter: AdaptiveLimiter,
    page_limiter: AdaptiveLimiter,
    stop_event: asyncio.Event,
    extra_headers: dict | None = None,
) -> tuple[bytes | None, str]:
    """Fetches media bytes with backoff and triggers adaptive concurrency scaling on 429/503."""
    headers = {"Referer": referer}
    if extra_headers:
        headers.update(extra_headers)

    for attempt in range(1, max_retries + 1):
        if stop_event.is_set():
            return None, ""
        try:
            resp = await api_request.get(url, headers=headers, timeout=45000)
            if resp.status in {429, 500, 502, 503, 504} and attempt < max_retries:
                retry_after = resp.headers.get("retry-after")
                delay = float(retry_after) if (retry_after and retry_after.isdigit()) else (2 ** attempt) + random.uniform(0.4, 1.4)
                if resp.status in {429, 503}:
                    await media_limiter.throttle(delay)
                    await page_limiter.throttle(delay)
                else:
                    await asyncio.sleep(delay)
                continue
            if not resp.ok:
                return None, ""
            await media_limiter.record_success()
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            return await resp.body(), content_type
        except Exception:
            if attempt < max_retries and not stop_event.is_set():
                await asyncio.sleep((2 ** attempt) + random.uniform(0.3, 1.0))
    return None, ""


async def download_picture(
    api_request,
    cfg: ScraperConfig,
    page_limiter: AdaptiveLimiter,
    media_limiter: AdaptiveLimiter,
    state_lock: asyncio.Lock,
    file_lock: asyncio.Lock,
    seen_hashes: set[str],
    seen_canonical_keys: dict[str, tuple[int, int, Path]],
    hashes_file: Path,
    manifest_file: Path,
    stop_event: asyncio.Event,
    profile_url: str,
    candidates: list[str],
    referer: str,
    dest_folder: Path,
    target_domain: str,
) -> bool:
    """Evaluates candidates, validates scope against allowed CDN hosts, and saves max-res image."""
    if stop_event.is_set() or not candidates:
        return False

    primary_canon = get_canonical_image_key(candidates[0])
    async with state_lock:
        if primary_canon in seen_canonical_keys:
            prev_w, prev_h, _ = seen_canonical_keys[primary_canon]
            if prev_w >= 1200 or prev_h >= 1200:
                return False

    async with media_limiter:
        if stop_event.is_set():
            return False

        expanded_candidates: list[str] = []
        for cand in candidates:
            if is_allowed_media_host(cand, target_domain, cfg.allow_media_hosts):
                for gen_cand in generate_max_size_candidates(cand):
                    if gen_cand not in expanded_candidates:
                        expanded_candidates.append(gen_cand)

        best_data: bytes | None = None
        best_dims: tuple[int, int] | None = None
        best_url: str | None = None
        best_ctype: str = ""

        for candidate in expanded_candidates:
            if stop_event.is_set():
                break

            data, ctype = await fetch_bytes_with_retry(
                api_request, candidate, referer, cfg.max_retries, media_limiter, page_limiter, stop_event, cfg.custom_headers
            )
            if not data or len(data) < cfg.min_file_bytes:
                continue

            raw_ext = os.path.splitext(urlparse(candidate).path)[1].lower()
            is_image_mime = ctype.startswith("image/") and ctype != "image/svg+xml"
            is_binary_image = ctype in {"", "application/octet-stream"} and raw_ext in IMAGE_EXTENSIONS
            if not (is_image_mime or is_binary_image):
                continue

            parsed_dims = inspect_image_dimensions(data)
            if parsed_dims is not None:
                w, h = parsed_dims
                if w < cfg.min_image_width or h < cfg.min_image_height:
                    continue
            else:
                w, h = (0, 0)

            current_pixels = w * h
            best_pixels = (best_dims[0] * best_dims[1]) if best_dims else 0

            if best_data is None or current_pixels > best_pixels or (current_pixels == best_pixels and len(data) > len(best_data)):
                best_data = data
                best_dims = parsed_dims
                best_url = candidate
                best_ctype = ctype

            if parsed_dims and (w >= 1920 or h >= 1440 or current_pixels >= 2_000_000):
                break

        if not best_data or not best_url:
            return False

        digest = hashlib.sha256(best_data).hexdigest()
        async with state_lock:
            if digest in seen_hashes:
                return False
            seen_hashes.add(digest)

        canon_key = get_canonical_image_key(best_url)
        async with state_lock:
            if canon_key in seen_canonical_keys:
                prev_w, prev_h, _ = seen_canonical_keys[canon_key]
                cur_w, cur_h = best_dims if best_dims else (0, 0)
                if cur_w * cur_h <= prev_w * prev_h:
                    return False

        raw_name = os.path.basename(urlparse(best_url).path)
        stem, ext = os.path.splitext(raw_name)
        if ext.lower() not in IMAGE_EXTENSIONS:
            guessed_ext = mimetypes.guess_extension(best_ctype) or ".jpg"
            ext = ".jpg" if guessed_ext == ".jpe" else guessed_ext

        out_bytes, ext = await asyncio.to_thread(maybe_convert_to_jpg, best_data, ext, cfg.convert_jpg)
        safe_stem = sanitize_name(stem, fallback="photo")

        async with file_lock:
            dest_folder.mkdir(parents=True, exist_ok=True)
            out_path = dest_folder / f"{safe_stem}{ext}"
            counter = 1
            while out_path.exists():
                out_path = dest_folder / f"{safe_stem}_{counter}{ext}"
                counter += 1
            await asyncio.to_thread(out_path.write_bytes, out_bytes)

        width, height = best_dims if best_dims else (0, 0)
        size_kb = round(len(out_bytes) / 1024, 1)

        async with state_lock:
            seen_canonical_keys[canon_key] = (width, height, out_path)
            hashes_file.parent.mkdir(parents=True, exist_ok=True)
            with hashes_file.open("a", encoding="utf-8") as hf:
                hf.write(digest + "\n")

            write_header = not manifest_file.exists() or manifest_file.stat().st_size == 0
            with manifest_file.open("a", encoding="utf-8", newline="") as mf:
                writer = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                writer.writerow({
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "profile_url": profile_url,
                    "media_type": "image",
                    "image_url": best_url,
                    "saved_path": str(out_path),
                    "width": width,
                    "height": height,
                    "size_kb": size_kb,
                    "sha256": digest,
                    "status": "downloaded",
                })

        dim_label = f"{width}x{height}, " if width and height else ""
        log(f"  [+] Saved image {out_path.name} ({dim_label}{size_kb} KB)")
        return True


async def download_video(
    api_request,
    cfg: ScraperConfig,
    page_limiter: AdaptiveLimiter,
    media_limiter: AdaptiveLimiter,
    state_lock: asyncio.Lock,
    file_lock: asyncio.Lock,
    seen_hashes: set[str],
    seen_canonical_keys: dict[str, tuple[int, int, Path]],
    hashes_file: Path,
    manifest_file: Path,
    stop_event: asyncio.Event,
    profile_url: str,
    candidates: list[str],
    referer: str,
    dest_folder: Path,
    target_domain: str,
) -> bool:
    """Downloads video candidate, enforces max size threshold, and converts to WebM."""
    if stop_event.is_set() or not candidates:
        return False

    primary_canon = get_canonical_image_key(candidates[0])
    async with state_lock:
        if primary_canon in seen_canonical_keys:
            return False

    async with media_limiter:
        if stop_event.is_set():
            return False

        expanded_candidates: list[str] = []
        for cand in candidates:
            if is_allowed_media_host(cand, target_domain, cfg.allow_media_hosts):
                for g_cand in generate_max_size_video_candidates(cand):
                    if g_cand not in expanded_candidates:
                        expanded_candidates.append(g_cand)

        max_bytes = int(cfg.max_video_mb * 1024 * 1024)
        best_data: bytes | None = None
        best_url: str | None = None
        best_ctype: str = ""

        for candidate in expanded_candidates:
            if stop_event.is_set():
                break

            try:
                head_resp = await api_request.fetch(candidate, method="HEAD", headers={"Referer": referer}, timeout=15000)
                if head_resp.ok:
                    c_len = head_resp.headers.get("content-length")
                    if c_len and c_len.isdigit():
                        size_bytes = int(c_len)
                        if size_bytes > max_bytes:
                            size_mb = size_bytes / (1024 * 1024)
                            log(f"  [-] Skipped large video ({size_mb:.1f} MB exceeds {cfg.max_video_mb:.1f} MB limit): {candidate}")
                            continue
            except Exception:
                pass

            data, ctype = await fetch_bytes_with_retry(
                api_request, candidate, referer, cfg.max_retries, media_limiter, page_limiter, stop_event, cfg.custom_headers
            )
            if not data or len(data) < cfg.min_file_bytes:
                continue

            if len(data) > max_bytes:
                size_mb = len(data) / (1024 * 1024)
                log(f"  [-] Skipped large video ({size_mb:.1f} MB exceeds {cfg.max_video_mb:.1f} MB limit): {candidate}")
                continue

            raw_ext = os.path.splitext(urlparse(candidate).path)[1].lower()
            is_video_mime = ctype.startswith("video/")
            is_binary_video = ctype in {"", "application/octet-stream"} and raw_ext in VIDEO_EXTENSIONS
            if not (is_video_mime or is_binary_video or raw_ext in VIDEO_EXTENSIONS):
                continue

            best_data = data
            best_url = candidate
            best_ctype = ctype
            break

        if not best_data or not best_url:
            return False

        digest = hashlib.sha256(best_data).hexdigest()
        async with state_lock:
            if digest in seen_hashes:
                return False
            seen_hashes.add(digest)

        raw_name = os.path.basename(urlparse(best_url).path)
        stem, orig_ext = os.path.splitext(raw_name)
        if orig_ext.lower() not in VIDEO_EXTENSIONS:
            guessed_ext = mimetypes.guess_extension(best_ctype) or ".mp4"
            orig_ext = guessed_ext

        safe_stem = sanitize_name(stem, fallback="video")

        async with file_lock:
            dest_folder.mkdir(parents=True, exist_ok=True)

            if cfg.convert_video_webm and orig_ext.lower() != ".webm":
                temp_in = dest_folder / f".tmp_{safe_stem}_{digest[:8]}{orig_ext}"
                target_webm = dest_folder / f"{safe_stem}.webm"
                counter = 1
                while target_webm.exists():
                    target_webm = dest_folder / f"{safe_stem}_{counter}.webm"
                    counter += 1

                await asyncio.to_thread(temp_in.write_bytes, best_data)
                converted_ok = await asyncio.to_thread(convert_video_to_webm, temp_in, target_webm)
                try:
                    if temp_in.exists():
                        temp_in.unlink()
                except Exception:
                    pass

                if converted_ok and target_webm.exists() and target_webm.stat().st_size > 0:
                    out_path = target_webm
                    final_bytes_len = target_webm.stat().st_size
                else:
                    out_path = dest_folder / f"{safe_stem}{orig_ext}"
                    counter = 1
                    while out_path.exists():
                        out_path = dest_folder / f"{safe_stem}_{counter}{orig_ext}"
                        counter += 1
                    await asyncio.to_thread(out_path.write_bytes, best_data)
                    final_bytes_len = len(best_data)
            else:
                out_path = dest_folder / f"{safe_stem}{orig_ext}"
                counter = 1
                while out_path.exists():
                    out_path = dest_folder / f"{safe_stem}_{counter}{orig_ext}"
                    counter += 1
                await asyncio.to_thread(out_path.write_bytes, best_data)
                final_bytes_len = len(best_data)

        width, height = await asyncio.to_thread(inspect_video_dimensions, out_path)
        size_kb = round(final_bytes_len / 1024, 1)

        canon_key = get_canonical_image_key(best_url)
        async with state_lock:
            seen_canonical_keys[canon_key] = (width, height, out_path)
            hashes_file.parent.mkdir(parents=True, exist_ok=True)
            with hashes_file.open("a", encoding="utf-8") as hf:
                hf.write(digest + "\n")

            write_header = not manifest_file.exists() or manifest_file.stat().st_size == 0
            with manifest_file.open("a", encoding="utf-8", newline="") as mf:
                writer = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                writer.writerow({
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "profile_url": profile_url,
                    "media_type": "video",
                    "image_url": best_url,
                    "saved_path": str(out_path),
                    "width": width,
                    "height": height,
                    "size_kb": size_kb,
                    "sha256": digest,
                    "status": "downloaded",
                })

        dim_label = f"{width}x{height}, " if width and height else ""
        fmt_label = "WebM" if out_path.suffix.lower() == ".webm" else out_path.suffix.upper()
        log(f"  [+] Saved video {out_path.name} ({dim_label}{size_kb} KB, {fmt_label})")
        return True


async def process_link(
    idx: int,
    total: int,
    link: str,
    cfg: ScraperConfig,
    root_dir: Path,
    visited_file: Path,
    hashes_file: Path,
    manifest_file: Path,
    failed_file: Path,
    failed_map: dict[str, str],
    context,
    page_limiter: AdaptiveLimiter,
    media_limiter: AdaptiveLimiter,
    state_lock: asyncio.Lock,
    file_lock: asyncio.Lock,
    seen_hashes: set[str],
    seen_canonical_keys: dict[str, tuple[int, int, Path]],
    stop_event: asyncio.Event,
    robots: RobotsChecker,
    target_domain: str,
    all_streams: list[dict],
    progress_bar=None,
) -> int:
    """Scans a gallery/profile, extracts all media & streams, downloads files, and logs progress."""
    if stop_event.is_set():
        return 0
    if not robots.is_allowed(link):
        log(f"  [-] Skipped {link}: Disallowed by robots.txt (use '--ignore-robots' to override when authorized).")
        return 0

    async with page_limiter:
        if stop_event.is_set():
            return 0

        dest_folder = get_link_subfolder(root_dir, link, flatten=cfg.flatten_subpath)
        log(f"\n[{idx}/{total}] Scanning: {link} -> {dest_folder}")

        page = await context.new_page()

        # Intercept XHR/Fetch JSON responses to capture dynamic media payloads
        intercepted_media_urls = set()

        async def _handle_response(resp):
            try:
                ct = resp.headers.get("content-type", "").lower()
                if "application/json" in ct:
                    text = await resp.text()
                    # Scan for media extensions in json
                    for match in re.finditer(r'https?://[^\s"\'<>]+\.(?:jpe?g|png|webp|gif|mp4|webm|m3u8|mpd)', text, re.I):
                        intercepted_media_urls.add(match.group(0))
            except Exception:
                pass

        page.on("response", _handle_response)

        allow_media = not cfg.images_only
        await page.route("**/*", lambda route: block_unneeded_assets(route, allow_media=allow_media))

        downloaded_count = 0
        try:
            queue = [link]
            visited_subpages = set()
            collected_image_items: list[dict] = []
            collected_video_items: list[dict] = []

            while queue and len(visited_subpages) < cfg.max_gallery_pages and not stop_event.is_set():
                current_url = queue.pop(0)
                norm_curr = normalize_pagination_url(current_url)
                if norm_curr in visited_subpages:
                    continue
                visited_subpages.add(norm_curr)

                await goto_with_retry(page, current_url, cfg.max_retries, page_limiter, stop_event, timeout=35000)
                await page.wait_for_timeout(random.randint(1000, 1800))
                await dismiss_popups_and_modals(page)

                if cfg.endless_scroll:
                    scroll_data = await endless_scroll_and_collect(
                        page,
                        cfg=cfg,
                        base_profile_url=link,
                        stop_event=stop_event,
                        max_steps=cfg.max_scroll_steps,
                        scroll_delay=cfg.scroll_delay,
                    )
                    collected_image_items.extend(scroll_data["images"])
                    collected_video_items.extend(scroll_data["videos"])
                    for s in scroll_data.get("streams", []):
                        all_streams.append(s)
                    for next_url in scroll_data["pagination"]:
                        norm_next = normalize_pagination_url(next_url)
                        if norm_next not in visited_subpages and norm_next not in queue and not is_trap_url(norm_next, link):
                            queue.append(norm_next)
                else:
                    await scroll_page(page, stop_event, steps=6, pause_ms=(400, 800))
                    extracted = await extract_gallery_and_pages(
                        page,
                        base_profile_url=link,
                        min_w=cfg.min_image_width,
                        min_h=cfg.min_image_height,
                    )
                    collected_image_items.extend(extracted["images"])
                    collected_video_items.extend(extracted["videos"])
                    for s in extracted.get("streams", []):
                        all_streams.append(s)
                    for next_url in extracted["pagination"]:
                        norm_next = normalize_pagination_url(next_url)
                        if norm_next not in visited_subpages and norm_next not in queue and not is_trap_url(norm_next, link):
                            queue.append(norm_next)

            # Integrate intercepted XHR/Fetch media payloads
            for u in intercepted_media_urls:
                low = u.lower()
                if any(low.endswith(ext) for ext in IMAGE_EXTENSIONS):
                    collected_image_items.append({"media_type": "image", "candidates": [u], "elementWidth": 0, "elementHeight": 0})
                elif any(low.endswith(ext) for ext in VIDEO_EXTENSIONS):
                    collected_video_items.append({"media_type": "video", "candidates": [u], "elementWidth": 0, "elementHeight": 0})
                elif any(low.endswith(ext) for ext in STREAM_EXTENSIONS):
                    all_streams.append({
                        "playlist_url": u,
                        "stream_type": "HLS" if low.endswith(".m3u8") else "DASH",
                        "page_url": link,
                        "headers": {"Referer": link},
                        "status": "stream_playlist",
                    })

            if stop_event.is_set():
                return downloaded_count

            if cfg.videos_only:
                target_items = collected_video_items
            elif cfg.images_only:
                target_items = collected_image_items
            else:
                target_items = collected_image_items + collected_video_items

            unique_items = []
            seen_item_keys = set()
            for item in target_items:
                cands = item.get("candidates", [])
                if not cands:
                    continue
                c_key = get_canonical_image_key(cands[0])
                if c_key not in seen_item_keys:
                    seen_item_keys.add(c_key)
                    unique_items.append(item)

            if cfg.max_images:
                unique_items = unique_items[: cfg.max_images]

            num_images = sum(1 for it in unique_items if it.get("media_type") == "image")
            num_videos = sum(1 for it in unique_items if it.get("media_type") == "video")
            pages_note = f" across {len(visited_subpages)} page(s)" if len(visited_subpages) > 1 else ""
            log(f"  [*] Found {len(unique_items)} unique media items ({num_images} images, {num_videos} videos){pages_note}")

            if cfg.dry_run:
                log(f"  [DRY-RUN] Would download up to {len(unique_items)} item(s) into {dest_folder}")
                return 0

            download_tasks = []
            for item in unique_items:
                m_type = item.get("media_type", "image")
                if m_type == "video":
                    download_tasks.append(
                        download_video(
                            context.request,
                            cfg,
                            page_limiter,
                            media_limiter,
                            state_lock,
                            file_lock,
                            seen_hashes,
                            seen_canonical_keys,
                            hashes_file,
                            manifest_file,
                            stop_event,
                            profile_url=link,
                            candidates=item["candidates"],
                            referer=link,
                            dest_folder=dest_folder,
                            target_domain=target_domain,
                        )
                    )
                else:
                    download_tasks.append(
                        download_picture(
                            context.request,
                            cfg,
                            page_limiter,
                            media_limiter,
                            state_lock,
                            file_lock,
                            seen_hashes,
                            seen_canonical_keys,
                            hashes_file,
                            manifest_file,
                            stop_event,
                            profile_url=link,
                            candidates=item["candidates"],
                            referer=link,
                            dest_folder=dest_folder,
                            target_domain=target_domain,
                        )
                    )

            if download_tasks:
                results = await asyncio.gather(*download_tasks)
                downloaded_count += sum(1 for ok in results if ok)

            if not stop_event.is_set():
                async with state_lock:
                    with visited_file.open("a", encoding="utf-8") as vf:
                        vf.write(link + "\n")
                    if link in failed_map:
                        failed_map.pop(link, None)
                        save_failed_map(failed_file, failed_map)

        except asyncio.CancelledError:
            log(f"  [*] Interrupted {link} cleanly (left unvisited for next run).")
        except PermissionError as p_err:
            log(f"  [!] Skipped {link}: {p_err}")
            raise
        except Exception as exc:
            log(f"  [!] Failed scanning {link}: {exc} (recorded in {failed_file.name}; left unvisited)")
            if not cfg.dry_run:
                async with state_lock:
                    failed_map[link] = f"{type(exc).__name__}: {exc}"
                    save_failed_map(failed_file, failed_map)
        finally:
            await page.close()
            if progress_bar is not None:
                progress_bar.update(1)

        return downloaded_count


def parse_args() -> ScraperConfig:
    parser = argparse.ArgumentParser(
        description="Intelligent Async Playwright Media Scraper — Downloads maximum resolution images & videos across a target website domain",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("site_url", nargs="?", default=None, help="Website URL to scrape (or specify via --url or prompt)")
    parser.add_argument("-u", "--url", "-url", default=None, help="Website URL to scrape (alternative to positional argument)")
    parser.add_argument("-o", "--output", "-output", type=Path, default=None, help="Custom output directory for downloaded media and manifest")
    parser.add_argument("--crawl", action="store_true", help="Crawl same-domain gallery/article links found on the start page")
    parser.add_argument("--allow-cross-domain", action="store_true", help="Allow crawling links pointing to external domains")
    parser.add_argument("--allow-media-hosts", default="", help="Comma-separated additional media/CDN hosts allowed for downloads")
    parser.add_argument("--ignore-robots", action="store_true", help="Override and ignore robots.txt restrictions (authorized runs only)")
    parser.add_argument("--xpath", default=None, help="Specific XPath heading under which to discover target links")
    parser.add_argument("--fresh", action="store_true", help="Reset resume logs, hashes, and session state before scraping")
    parser.add_argument("--force-rescrape-index", action="store_true", help="Re-scan start page for links even if links.txt already exists")
    parser.add_argument("--retry-failed", action="store_true", help="Retry only previously failed links from failed_links.txt")
    parser.add_argument("--dry-run", action="store_true", help="Preview discovered links and media counts without writing files")
    parser.add_argument("--flatten-subpath", action="store_true", help="Save all downloaded media directly into root folder without subfolders")
    parser.add_argument("--convert-jpg", action="store_true", help="Convert WebP/AVIF/PNG images to high-quality JPEG (requires Pillow)")
    parser.add_argument("--max-pages", type=int, default=None, help="Maximum number of profile/article pages to scrape")
    parser.add_argument("--max-gallery-pages", type=int, default=10, help="Maximum pagination depth per gallery")
    parser.add_argument("--max-images", type=int, default=None, help="Maximum media items to download per profile/gallery")
    parser.add_argument("--min-kb", type=float, default=10.0, help="Minimum file size in KB to consider a media item valid")
    parser.add_argument("--min-width", type=int, default=150, help="Minimum image width in pixels to accept")
    parser.add_argument("--min-height", type=int, default=150, help="Minimum image height in pixels to accept")
    parser.add_argument("--page-concurrency", type=int, default=3, help="Maximum simultaneous page scans")
    parser.add_argument("--media-concurrency", type=int, default=8, help="Maximum simultaneous media downloads")
    parser.add_argument("--max-retries", type=int, default=3, help="Max HTTP retries per request")
    parser.add_argument("--proxy", default=None, help="Proxy server URL (e.g. http://127.0.0.1:8080 or socks5://...)")
    parser.add_argument("--proxy-file", type=Path, default=None, help="Path to text file with one proxy per line for rotation")
    parser.add_argument("--headed", action="store_true", help="Run browser in visible (headed) mode instead of headless")
    parser.add_argument("--user-agent", default=None, help="Custom User-Agent string for browser and requests")

    # Authentication & Session options
    parser.add_argument("--login", action="store_true", help="Launch interactive headed browser to perform initial login or solve verification")
    parser.add_argument("--login-url", default=None, help="Specific login URL if different from start URL")
    parser.add_argument("--pop-browser", "--gui-cookies", dest="pop_browser", action="store_true", help="Pop open a visible GUI browser window to establish cookies before scraping")
    parser.add_argument("--firefox-profile", nargs="?", const="Shopping", default=None, help="Extract cookies from a Firefox profile or container (e.g. 'Shopping', default: Shopping)")
    parser.add_argument("--firefox-container", default=None, help="Specific Firefox container name to filter by (e.g. 'Shopping', 'Personal')")
    parser.add_argument("--storage-state", type=Path, default=None, help="Path to Playwright storage_state.json file (or use PYSCRAPE_STORAGE_STATE)")
    parser.add_argument("--cookies-file", type=Path, default=None, help="Path to Netscape cookies.txt or JSON cookies file (or use PYSCRAPE_COOKIES_FILE)")
    parser.add_argument("--custom-headers", default=None, help="JSON dictionary or Key:Value string of custom HTTP headers (or use PYSCRAPE_HEADERS)")

    # Endless scroll options
    parser.add_argument("--no-endless-scroll", dest="endless_scroll", action="store_false", help="Disable endless scrolling down to the bottom")
    parser.add_argument("--endless-scroll", dest="endless_scroll", action="store_true", default=True, help="Enable endless scrolling until the bottom of the gallery")
    parser.add_argument("--max-scroll-steps", type=int, default=None, help="Maximum number of scroll steps (default: scroll until bottom)")
    parser.add_argument("--scroll-delay", type=float, default=1.5, help="Seconds to wait between scroll steps for dynamic content to load")

    # Video options
    parser.add_argument("--max-video-mb", type=float, default=50.0, help="Maximum video file size in MB; larger videos will be skipped")
    parser.add_argument("--no-convert-webm", dest="convert_video_webm", action="store_false", help="Keep videos in original format instead of converting to WebM")
    parser.add_argument("--videos-only", action="store_true", help="Only download videos (skip images)")
    parser.add_argument("--images-only", action="store_true", help="Only download images (skip videos)")

    args = parser.parse_args()

    raw_url = args.url or args.site_url
    if not raw_url:
        if sys.stdin.isatty():
            try:
                user_input = input(f"Enter website URL to scrape (default: {DEFAULT_START_URL}): ").strip()
                raw_url = user_input or DEFAULT_START_URL
            except (EOFError, KeyboardInterrupt):
                log("\n[!] Scraper cancelled by user.")
                sys.exit(0)
        else:
            raw_url = DEFAULT_START_URL

    raw_url = raw_url.strip().strip("'\"")
    if not raw_url.startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"

    xpath = args.xpath
    if not xpath and not args.crawl and "hotnessrater.com" in urlparse(raw_url).netloc:
        xpath = DEFAULT_FEMALE_XPATH

    # Allowlisted hosts
    allow_hosts = set()
    if args.allow_media_hosts:
        for h in args.allow_media_hosts.split(","):
            h = h.strip()
            if h:
                allow_hosts.add(h.lower())

    # Environment variable fallbacks for session/auth
    env_storage_state = os.environ.get("PYSCRAPE_STORAGE_STATE")
    storage_state_path = args.storage_state or (Path(env_storage_state) if env_storage_state else None)

    env_cookies_file = os.environ.get("PYSCRAPE_COOKIES_FILE")
    cookies_file_path = args.cookies_file or (Path(env_cookies_file) if env_cookies_file else None)

    custom_headers_dict = {}
    raw_headers = args.custom_headers or os.environ.get("PYSCRAPE_HEADERS")
    if raw_headers:
        raw_headers = raw_headers.strip()
        if raw_headers.startswith("{"):
            try:
                custom_headers_dict = json.loads(raw_headers)
            except Exception:
                pass
        elif ":" in raw_headers:
            for line in raw_headers.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    custom_headers_dict[k.strip()] = v.strip()

    return ScraperConfig(
        start_url=raw_url,
        female_xpath=xpath,
        crawl=args.crawl,
        same_domain_only=not args.allow_cross_domain,
        allow_media_hosts=allow_hosts,
        ignore_robots=args.ignore_robots,
        fresh=args.fresh,
        force_rescrape_index=args.force_rescrape_index,
        retry_failed=args.retry_failed,
        dry_run=args.dry_run,
        flatten_subpath=args.flatten_subpath,
        convert_jpg=args.convert_jpg,
        max_pages=args.max_pages,
        max_gallery_pages=args.max_gallery_pages,
        max_images=args.max_images,
        output_dir=args.output,
        min_file_bytes=int(args.min_kb * 1024),
        min_image_width=args.min_width,
        min_image_height=args.min_height,
        page_concurrency=max(1, args.page_concurrency),
        media_concurrency=max(1, args.media_concurrency),
        max_retries=max(1, args.max_retries),
        proxy=args.proxy,
        proxy_file=args.proxy_file,
        headless=not args.headed,
        user_agent=args.user_agent,
        custom_headers=custom_headers_dict,
        storage_state_file=storage_state_path,
        cookies_file=cookies_file_path,
        login=args.login,
        login_url=args.login_url,
        pop_browser=args.pop_browser,
        firefox_profile=args.firefox_profile or os.environ.get("PYSCRAPE_FIREFOX_PROFILE"),
        firefox_container=args.firefox_container,
        endless_scroll=args.endless_scroll,
        max_scroll_steps=args.max_scroll_steps,
        scroll_delay=args.scroll_delay,
        max_video_mb=args.max_video_mb,
        convert_video_webm=args.convert_video_webm,
        videos_only=args.videos_only,
        images_only=args.images_only,
    )


async def main():
    cfg = parse_args()
    target_domain = urlparse(cfg.start_url).netloc
    root_dir = cfg.output_dir.resolve() if cfg.output_dir else get_site_root_folder(cfg.start_url)

    links_file = root_dir / "links.txt"
    visited_file = root_dir / "visited_links.txt"
    hashes_file = root_dir / "downloaded_hashes.txt"
    manifest_file = root_dir / "manifest.csv"
    manifest_json_file = root_dir / "manifest.json"
    failed_file = root_dir / "failed_links.txt"
    storage_state_file = cfg.storage_state_file or (root_dir / "storage_state.json")

    visited_set, seen_hashes, failed_map, seen_canonical_keys = reconcile_state_with_disk(
        visited_file,
        hashes_file,
        manifest_file,
        failed_file,
        storage_state_file,
        fresh=cfg.fresh,
        dry_run=cfg.dry_run,
    )

    # Respect robots.txt by default
    robots = RobotsChecker(cfg.start_url, user_agent=cfg.user_agent or "*", ignore_robots=cfg.ignore_robots)
    robots.load()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigint(signum, frame):
        if not stop_event.is_set():
            log("\n[!] Ctrl+C detected: finishing in-flight writes and shutting down cleanly...")
            loop.call_soon_threadsafe(stop_event.set)
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_sigint)

    page_limiter = AdaptiveLimiter(cfg.page_concurrency, min_limit=1, name="page")
    media_limiter = AdaptiveLimiter(cfg.media_concurrency, min_limit=2, name="media")

    launch_kwargs = {
        "headless": cfg.headless,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    chosen_proxy = pick_proxy(cfg)
    if chosen_proxy:
        launch_kwargs["proxy"] = {"server": chosen_proxy}

    all_streams = []

    async with async_playwright() as p:
        if cfg.pop_browser or cfg.login:
            await pop_gui_browser_for_cookies(p, cfg, storage_state_file)

        browser = await p.chromium.launch(**launch_kwargs)
        context = None

        try:
            user_agent = cfg.user_agent or (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{browser.version} Safari/537.36"
            )

            context_kwargs = {
                "user_agent": user_agent,
                "viewport": {"width": 1920, "height": 1080},
                "locale": "en-US",
                "timezone_id": "America/New_York",
                "extra_http_headers": {
                    "Accept-Language": "en-US,en;q=0.9",
                    "Upgrade-Insecure-Requests": "1",
                },
            }
            if cfg.custom_headers:
                context_kwargs["extra_http_headers"].update(cfg.custom_headers)

            if storage_state_file.exists() and not cfg.fresh:
                context_kwargs["storage_state"] = str(storage_state_file)
                log(f"[*] Restored saved browser session from {storage_state_file}")

            context = await browser.new_context(**context_kwargs)
            await context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
            """)

            if cfg.cookies_file:
                await load_cookies_into_context(context, cfg.cookies_file)

            if cfg.firefox_profile:
                ff_cookies = extract_firefox_cookies(
                    profile_name=cfg.firefox_profile,
                    container_name=cfg.firefox_container,
                    target_domain=target_domain if cfg.same_domain_only else None,
                )
                if ff_cookies:
                    await context.add_cookies(ff_cookies)
                    log(f"[+] Loaded {len(ff_cookies)} cookie(s) from Firefox profile/container '{cfg.firefox_profile}' into browser session.")
                else:
                    log(f"[*] Note: No matching cookies found in Firefox profile/container '{cfg.firefox_profile}'.")

            if cfg.retry_failed:
                pending_links = sorted(failed_map.keys())
                if not pending_links:
                    log(f"[✓] No failed links found in '{failed_file}'.")
                    return
                log(f"[*] --retry-failed active: retrying {len(pending_links)} failed profile(s).")
            else:
                existing_links = load_lines(links_file) if not cfg.force_rescrape_index else []
                if existing_links:
                    all_links = existing_links
                    log(f"[*] Loaded {len(all_links)} saved link(s) from {links_file.resolve()}")
                else:
                    all_links = await discover_target_links(
                        context, cfg, target_domain, links_file, page_limiter, stop_event, robots
                    )

                pending_links = [lnk for lnk in all_links if lnk not in visited_set]
                if visited_set:
                    log(f"[*] Resume active: skipping {len(visited_set)} completed page(s) ({len(seen_hashes)} verified hashes).")

            if cfg.max_pages:
                pending_links = pending_links[: cfg.max_pages]

            if not pending_links:
                log("[✓] All links processed! Run with '--fresh' to reset state or '--retry-failed' for errors.")
                return

            state_lock = asyncio.Lock()
            file_lock = asyncio.Lock()

            progress_bar = (
                tqdm(total=len(pending_links), desc="Pages", unit="page")
                if HAS_TQDM
                else None
            )

            try:
                results = await asyncio.gather(*(
                    process_link(
                        idx=i,
                        total=len(pending_links),
                        link=lnk,
                        cfg=cfg,
                        root_dir=root_dir,
                        visited_file=visited_file,
                        hashes_file=hashes_file,
                        manifest_file=manifest_file,
                        failed_file=failed_file,
                        failed_map=failed_map,
                        context=context,
                        page_limiter=page_limiter,
                        media_limiter=media_limiter,
                        state_lock=state_lock,
                        file_lock=file_lock,
                        seen_hashes=seen_hashes,
                        seen_canonical_keys=seen_canonical_keys,
                        stop_event=stop_event,
                        robots=robots,
                        target_domain=target_domain,
                        all_streams=all_streams,
                        progress_bar=progress_bar,
                    )
                    for i, lnk in enumerate(pending_links, start=1)
                ))
            finally:
                if progress_bar is not None:
                    progress_bar.close()

            # Save structured JSON manifest
            if not cfg.dry_run:
                save_json_manifest(manifest_json_file, cfg.start_url, manifest_file, all_streams)

            status = "Stopped cleanly via Ctrl+C" if stop_event.is_set() else "Finished"
            log(
                f"\n[✓] {status}! Downloaded {sum(results)} unique media item(s) into '{root_dir}/'. "
                f"Audit logs: '{manifest_file}' and '{manifest_json_file}'."
            )

        finally:
            if context is not None and not cfg.dry_run:
                try:
                    storage_state_file.parent.mkdir(parents=True, exist_ok=True)
                    await context.storage_state(path=str(storage_state_file))
                except Exception:
                    pass
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
