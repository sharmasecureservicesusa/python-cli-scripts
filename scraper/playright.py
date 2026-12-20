"""
Intelligent Async Playwright Web Scraper & Max-Resolution Image Downloader.

Features:
  - Accepts any website URL via CLI positional argument, --url flag, or interactive prompt.
  - Intelligently extracts images from:
      * <img> elements, lazy-load attributes, and srcset / data-srcset (highest resolution first)
      * Enclosing <a> links pointing to full-res / lightbox images
      * <picture> <source> tags with responsive candidates
      * Background images (CSS style and data-bg attributes)
      * OpenGraph and Twitter meta tags
  - Intelligent de-sizing heuristics:
      * WordPress dimension suffixes (-300x200), -scaled, -thumb, -medium, -large
      * Dynamic query-string resize/crop parameters (?w=, ?h=, ?resize=, ?fit=, etc.)
      * Platform-specific rules: Blogger (/s0/), Shopify (_master), Twitter (name=orig),
        Reddit (i.redd.it), Flickr (_o/_k), Wikimedia (full-res), Cloudinary, Tumblr (_raw), AliExpress
  - Evaluates and downloads the maximum size image for each image found.
  - SHA-256 and canonical-key deduplication prevents downloading multiple sizes of the same image.
  - Incremental smooth scrolling triggers IntersectionObservers and lazy loaders.
  - Automatic smart pagination detection (rel="next", pagination links, page queries).
  - Optional --crawl mode for directory / index pages to scrape linked subpages.
  - Resumable: state tracked in links.txt, visited_links.txt, manifest.csv, downloaded_hashes.txt.
"""

import argparse
import asyncio
import csv
import hashlib
import io
import mimetypes
import os
import random
import re
import signal
import struct
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

# Optional enhancements (script works with zero extra dependencies if absent)
try:
    import pillow_avif  # noqa: F401 - registers AVIF decoder/encoder with Pillow if installed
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

MULTI_PART_TLDS = (
    ".co.uk", ".org.uk", ".ac.uk", ".com.au",
    ".net.au", ".co.jp", ".com.br", ".co.nz",
)

WP_THUMB_RE = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp|gif|avif)$)", re.IGNORECASE)

MANIFEST_FIELDS = [
    "timestamp_utc",
    "profile_url",
    "image_url",
    "saved_path",
    "width",
    "height",
    "size_kb",
    "sha256",
]


@dataclass
class ScraperConfig:
    start_url: str = DEFAULT_START_URL
    female_xpath: str | None = None
    crawl: bool = False
    same_domain_only: bool = True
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


def log(msg: str):
    """Prints without breaking tqdm progress bars when tqdm is active."""
    if HAS_TQDM:
        tqdm.write(msg)
    else:
        print(msg)


class AdaptiveLimiter:
    """Dynamically scales concurrency down on HTTP 429/503 and recovers during clean streaks."""

    def __init__(self, initial_limit: int, min_limit: int = 1, name: str = "worker"):
        self.max_limit = max(1, initial_limit)
        self.limit = max(1, initial_limit)
        self.min_limit = max(1, min(min_limit, initial_limit))
        self.active = 0
        self.success_streak = 0
        self.cooldown_until = 0.0
        self.name = name
        self._cond = asyncio.Condition()

    async def __aenter__(self):
        async with self._cond:
            while True:
                now = asyncio.get_running_loop().time()
                if now < self.cooldown_until:
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=self.cooldown_until - now)
                    except asyncio.TimeoutError:
                        pass
                    continue
                if self.active < self.limit:
                    self.active += 1
                    return self
                await self._cond.wait()

    async def __aexit__(self, exc_type, exc, tb):
        async with self._cond:
            self.active = max(0, self.active - 1)
            self._cond.notify_all()

    async def throttle(self, delay: float):
        """Reduces concurrency limit and enforces a cooldown across all workers."""
        async with self._cond:
            old_limit = self.limit
            self.limit = max(self.min_limit, self.limit // 2)
            self.success_streak = 0
            self.cooldown_until = max(self.cooldown_until, asyncio.get_running_loop().time() + delay)
            log(f"  [!] Throttling [{self.name}]: reduced concurrency {old_limit} -> {self.limit} (cooldown: {delay:.1f}s)")
            self._cond.notify_all()

    async def record_success(self, recovery_threshold: int = 30):
        """Gradually restores concurrency limit after a sustained streak of successful requests."""
        async with self._cond:
            self.success_streak += 1
            if self.success_streak >= recovery_threshold and self.limit < self.max_limit:
                self.limit += 1
                self.success_streak = 0
                log(f"  [*] Recovered [{self.name}]: scaled concurrency up to {self.limit}/{self.max_limit}")
                self._cond.notify_all()


def sanitize_name(name: str, fallback: str = "item") -> str:
    """Sanitizes a single path segment for safe cross-platform folder and file names."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", unquote(name)).strip(" ._")
    return cleaned[:120] if cleaned else fallback


def get_site_root_folder(url: str) -> Path:
    """
    Extracts root folder name without 'https://', 'www.', or TLD.
    Example: 'https://hotnessrater.com/list-all-celebrities' -> Path('hotnessrater')
    """
    host = (urlparse(url).hostname or "site").lower()
    if host.startswith("www."):
        host = host[4:]

    for suffix in MULTI_PART_TLDS:
        if host.endswith(suffix):
            host = host[: -len(suffix)]
            break
    else:
        if "." in host and not re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
            host = host.rsplit(".", 1)[0]

    return Path(sanitize_name(host, fallback="site"))


def get_link_subfolder(root_dir: Path, link_url: str, flatten: bool = False) -> Path:
    """
    Builds subfolder inside root_dir based on the URL path past the FQDN.
    Example: 'https://hotnessrater.com/celebrity/jane-doe' -> Path('hotnessrater/celebrity/jane-doe')
    """
    parsed = urlparse(link_url)
    segments = [sanitize_name(seg) for seg in parsed.path.split("/") if seg.strip()]

    if parsed.query:
        query_slug = sanitize_name(parsed.query)
        if segments:
            segments[-1] = sanitize_name(f"{segments[-1]}_{query_slug}")
        else:
            segments.append(query_slug)

    if not segments:
        segments = ["index"]

    if flatten:
        return root_dir / sanitize_name("_".join(segments))

    return root_dir.joinpath(*segments)


def load_lines(path: Path) -> list[str]:
    """Reads non-empty lines from a UTF-8 text file if present."""
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_failed_map(path: Path) -> dict[str, str]:
    """Loads failed_links.txt into a deduplicated {url: error_reason} mapping."""
    failed: dict[str, str] = {}
    for line in load_lines(path):
        parts = line.split("\t", 1)
        url = parts[0].strip()
        reason = parts[1].strip() if len(parts) > 1 else "Unknown error"
        if url:
            failed[url] = reason
    return failed


def save_failed_map(path: Path, failed_map: dict[str, str]):
    """Writes the deduplicated failed_links.txt file (or removes it when empty)."""
    if not failed_map:
        if path.exists():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{url}\t{reason}" for url, reason in sorted(failed_map.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def pick_proxy(cfg: ScraperConfig) -> str | None:
    """Selects a proxy from --proxy or randomly from --proxy-file (one URL per line)."""
    if cfg.proxy:
        return cfg.proxy
    if cfg.proxy_file and cfg.proxy_file.exists():
        proxies = [
            line for line in load_lines(cfg.proxy_file)
            if not line.startswith("#")
        ]
        if proxies:
            chosen = random.choice(proxies)
            log(f"[*] Selected proxy from {cfg.proxy_file}: {chosen}")
            return chosen
    return None


def inspect_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Reads pixel (width, height) using Pillow or zero-dependency binary parsers (PNG/GIF/WebP/JPEG/AVIF)."""
    if HAS_PILLOW:
        try:
            with Image.open(io.BytesIO(data)) as img:
                return img.size
        except Exception:
            pass

    size = len(data)
    # PNG
    if size >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    # GIF
    if size >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    # WebP (VP8 / VP8L / VP8X)
    if size >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L" and data[20] == 0x2F:
            b0, b1, b2, b3 = data[21:25]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return w, h
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
    # AVIF / HEIF (ISO BMFF 'ftyp' container + 'ispe' image spatial extents box)
    if size >= 24 and data[4:8] == b"ftyp" and any(b in data[8:32] for b in (b"avif", b"avis", b"mif1", b"heic")):
        search_pos = 0
        while True:
            idx = data.find(b"ispe", search_pos)
            if idx == -1 or idx + 16 > size:
                break
            if idx >= 4:
                box_size = struct.unpack(">I", data[idx - 4 : idx])[0]
                if box_size == 20:
                    w, h = struct.unpack(">II", data[idx + 8 : idx + 16])
                    if 0 < w <= 65536 and 0 < h <= 65536:
                        return w, h
            search_pos = idx + 4
    # JPEG
    if size >= 4 and data[:2] == b"\xff\xd8":
        idx = 2
        while idx + 4 < size:
            if data[idx] != 0xFF:
                idx += 1
                continue
            while idx < size and data[idx] == 0xFF:
                idx += 1
            if idx >= size:
                break
            marker = data[idx]
            idx += 1
            if marker in {0xD8, 0xD9, 0x01} or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > size:
                break
            seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > size:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                if idx + 7 <= size:
                    h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
                    return w, h
                break
            idx += seg_len

    return None


def maybe_convert_to_jpg(data: bytes, ext: str, enable_convert: bool) -> tuple[bytes, str]:
    """Optionally converts WebP/AVIF/PNG/BMP images to high-quality JPEG when Pillow is installed."""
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
    """
    Strips dimension suffixes, scaled tags, and query sizing params to produce
    a normalized identity for an image.
    Example:
    'https://site.com/uploads/2024/pic-300x200.jpg?w=300' and
    'https://site.com/uploads/2024/pic.jpg' -> 'https://site.com/uploads/2024/pic.jpg'
    """
    p = urlparse(url)
    clean_path = WP_THUMB_RE.sub("", p.path)
    clean_path = re.sub(r"-scaled(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)
    clean_path = re.sub(r"[-_](?:thumb(?:nail)?|small|medium|preview)(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)
    return f"{p.scheme}://{p.netloc}{clean_path}".lower()


def generate_max_size_candidates(img_url: str) -> list[str]:
    """
    Intelligently generates maximum-resolution / uncompressed / master candidate URLs
    from any image URL by stripping thumbnail suffixes, responsive query modifiers,
    and CDN transform segments.

    Supported patterns:
      - WordPress: strips -300x200, -scaled, -thumb, -medium, -large
      - Query resizers: strips ?w=, ?width=, ?h=, ?height=, ?resize=, ?fit=, ?crop=, ?size=
      - Blogger / Google Photos: replaces /s320/, /s640/, /s1600-c/ with /s0/ (full resolution)
      - Shopify: replaces _pico, _small, _medium, _large, _1024x1024 with _master (or empty)
      - Twitter / X: replaces name=small/medium/large/900x900 with name=orig
      - Reddit: replaces preview.redd.it with i.redd.it
      - Flickr: replaces _s/_q/_t/_m/_n/_z/_c/_b with _o (original) and _k (2048px)
      - Wikimedia: strips /thumb/.../NNpx-filename.jpg to master filename
      - Tumblr: replaces _500/_1280 with _raw
      - E-commerce (AliExpress/Taobao): strips _300x300.jpg and .jpg_.webp
      - Cloudinary: strips scale/crop transforms between /upload/ and /v...
    """
    candidates = []

    def add(u: str):
        u = u.strip()
        if u and u.startswith(("http://", "https://")) and u not in candidates:
            candidates.append(u)

    p = urlparse(img_url)
    path = p.path
    query = p.query

    # 1. Reddit preview -> direct i.redd.it
    if "preview.redd.it" in p.netloc:
        reddit_url = f"https://i.redd.it{path}"
        add(reddit_url)

    # 2. Twitter / X name=orig
    if "twimg.com" in p.netloc and query:
        orig_query = re.sub(r"name=(?:thumb|small|medium|large|900x900|\d+x\d+)", "name=orig", query)
        if orig_query != query:
            add(f"{p.scheme}://{p.netloc}{path}?{orig_query}")
        large_query = re.sub(r"name=(?:thumb|small|medium|large|900x900|\d+x\d+)", "name=large", query)
        if large_query != query:
            add(f"{p.scheme}://{p.netloc}{path}?{large_query}")

    # 3. Blogger / Google Photos / Blogspot / Googleusercontent (/s320/ -> /s0/)
    if re.search(r"/(?:s\d+(-c)?|w\d+-h\d+(-c)?)/", path):
        s0_path = re.sub(r"/(?:s\d+(-c)?|w\d+-h\d+(-c)?)/", "/s0/", path)
        add(f"{p.scheme}://{p.netloc}{s0_path}")
        s1600_path = re.sub(r"/(?:s\d+(-c)?|w\d+-h\d+(-c)?)/", "/s1600/", path)
        add(f"{p.scheme}://{p.netloc}{s1600_path}")

    # 4. Wikimedia / Wikipedia (/thumb/a/b/file.jpg/800px-file.jpg -> /a/b/file.jpg)
    if "wikimedia.org" in p.netloc or "wikipedia.org" in p.netloc:
        if "/thumb/" in path:
            wiki_orig = re.sub(r"/thumb(/.*?)/[^/]+$", r"\1", path)
            if wiki_orig != path:
                add(f"{p.scheme}://{p.netloc}{wiki_orig}")

    # 5. Flickr (_m.jpg -> _o.jpg, _k.jpg, _b.jpg)
    if "staticflickr.com" in p.netloc or "flickr.com" in p.netloc:
        for fl_suffix in ("_o", "_k", "_b", "_h"):
            fl_path = re.sub(r"_[sqtmnzcboh]\.(jpe?g|png)", f"{fl_suffix}.\\1", path, flags=re.I)
            if fl_path != path:
                add(f"{p.scheme}://{p.netloc}{fl_path}")

    # 6. Shopify (_medium.jpg -> _master.jpg or .jpg)
    if "cdn.shopify.com" in p.netloc or re.search(r"_(?:pico|icon|thumb|small|compact|medium|large|grande|1024x1024|2048x2048)\.(?:jpe?g|png|webp)", path, flags=re.I):
        shop_master = re.sub(r"_(?:pico|icon|thumb|small|compact|medium|large|grande|1024x1024|2048x2048)(?=\.(?:jpe?g|png|webp))", "_master", path, flags=re.I)
        if shop_master != path:
            add(f"{p.scheme}://{p.netloc}{shop_master}")
        shop_bare = re.sub(r"_(?:pico|icon|thumb|small|compact|medium|large|grande|1024x1024|2048x2048)(?=\.(?:jpe?g|png|webp))", "", path, flags=re.I)
        if shop_bare != path:
            add(f"{p.scheme}://{p.netloc}{shop_bare}")

    # 7. Cloudinary (/upload/.../v... -> /upload/v...)
    if "cloudinary.com" in p.netloc or "/upload/" in path:
        cloud_clean = re.sub(r"/upload/(?:[a-z]_[a-z0-9_,]+,?)*/", "/upload/", path)
        if cloud_clean != path:
            add(f"{p.scheme}://{p.netloc}{cloud_clean}")

    # 8. Tumblr (_500.jpg -> _raw.jpg, _1280.jpg)
    if "tumblr.com" in p.netloc or re.search(r"_\d{2,4}\.(?:jpe?g|png|webp)", path, flags=re.I):
        for t_suf in ("_raw", "_1280"):
            t_path = re.sub(r"_\d{2,4}\.(jpe?g|png|webp)", f"{t_suf}.\\1", path, flags=re.I)
            if t_path != path:
                add(f"{p.scheme}://{p.netloc}{t_path}")

    # 9. Taobao / AliExpress / E-commerce (_300x300.jpg / .jpg_.webp)
    ali_path = re.sub(r"_\d+x\d+\.(jpe?g|png|webp)", r".\1", path, flags=re.I)
    ali_path = re.sub(r"\.(jpe?g|png|webp)_\.webp$", r".\1", ali_path, flags=re.I)
    if ali_path != path:
        add(f"{p.scheme}://{p.netloc}{ali_path}")

    # 10. WordPress & generic dimensions / scaled / thumb removal
    clean_path = WP_THUMB_RE.sub("", path)
    clean_path = re.sub(r"-scaled(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)
    clean_path = re.sub(r"[-_](?:thumb(?:nail)?|small|medium(?:_large)?|preview)(?=\.(?:jpe?g|png|webp|gif|avif)$)", "", clean_path, flags=re.I)

    # 11. Query string resizer stripping
    has_resize_query = False
    if query:
        resize_param_re = re.compile(r"(?:^|[?&])(?:w|width|h|height|resize|fit|crop|quality|q|maxwidth|maxheight|size|scale)=\d+", re.I)
        has_resize_query = bool(resize_param_re.search(query))

    # Master candidate: clean path without dimensions and without resize query
    if clean_path != path or has_resize_query:
        add(f"{p.scheme}://{p.netloc}{clean_path}")

    # Clean path with original query (if query had security token/signature)
    if clean_path != path and query:
        add(f"{p.scheme}://{p.netloc}{clean_path}?{query}")

    # Original path with query stripped
    if has_resize_query:
        add(f"{p.scheme}://{p.netloc}{path}")

    # Finally, add the URL as originally found
    add(img_url)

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
    """
    Clears state on --fresh, or reconciles manifest.csv against disk so deleting a profile's
    folder/files automatically re-queues missing pictures on the next run.
    Also restores seen canonical keys to avoid downloading smaller thumbnail variants.
    """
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
                writer = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS)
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
        log(
            f"[*] Disk sync: detected deleted local files for {len(profiles_with_missing_files)} "
            f"page(s); re-queued them automatically."
        )

    return visited_set, seen_hashes, failed_map, seen_canonical_keys


async def block_heavy_index_assets(route):
    try:
        if route.request.resource_type in {"image", "font", "media"}:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass


async def block_fonts_and_video(route):
    try:
        if route.request.resource_type in {"font", "media"}:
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
    timeout: int = 30000,
):
    """Navigates with exponential backoff and global adaptive throttling on 429/503."""
    last_err = None
    for attempt in range(1, max_retries + 1):
        if stop_event.is_set():
            raise asyncio.CancelledError("Shutdown requested")
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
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
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_err = exc
            if attempt < max_retries and not stop_event.is_set():
                await asyncio.sleep((2 ** attempt) + random.uniform(0.5, 1.5))
    raise last_err or PlaywrightTimeoutError(f"Failed to load {url}")


async def scroll_page(page, stop_event: asyncio.Event, steps: int = 6, pause_ms=(400, 800)):
    """Incrementally scrolls down the page to trigger IntersectionObservers and lazy-loaded images."""
    try:
        viewport_height = await page.evaluate("window.innerHeight || 800")
        total_height = await page.evaluate("document.body.scrollHeight")
        current_scroll = 0

        for _ in range(steps):
            if stop_event.is_set():
                break
            current_scroll += int(viewport_height * 1.5)
            await page.evaluate(
                f"window.scrollTo(0, {current_scroll}); window.dispatchEvent(new Event('scroll'));"
            )
            await page.wait_for_timeout(random.randint(*pause_ms))
            total_height = await page.evaluate("document.body.scrollHeight")
            if current_scroll >= total_height:
                break

        await page.evaluate("window.scrollTo(0, document.body.scrollHeight); window.dispatchEvent(new Event('scroll'));")
        await page.wait_for_timeout(400)
    except Exception:
        pass


async def discover_target_links(
    context,
    cfg: ScraperConfig,
    target_domain: str,
    links_file: Path,
    page_limiter: AdaptiveLimiter,
    stop_event: asyncio.Event,
) -> list[str]:
    """
    Discovers target URLs:
      - If --xpath is given (or default on hotnessrater), extracts links under that heading.
      - If --crawl is given, discovers same-domain gallery/article links on the start page.
      - Otherwise, returns the start URL directly to scrape images on that page.
    """
    # If not crawling and no explicit xpath is provided (and not hotnessrater default), scrape start_url directly
    if not cfg.crawl and not cfg.female_xpath:
        log(f"[*] Targeting direct page: {cfg.start_url}")
        clean_links = [cfg.start_url.rstrip("/")]
        if not cfg.dry_run:
            links_file.parent.mkdir(parents=True, exist_ok=True)
            links_file.write_text("\n".join(clean_links) + "\n", encoding="utf-8")
        return clean_links

    index_page = await context.new_page()
    await index_page.route("**/*", block_heavy_index_assets)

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

            if (xpath) {
                let heading = document.evaluate(
                    xpath,
                    document,
                    null,
                    XPathResult.FIRST_ORDERED_NODE_TYPE,
                    null
                ).singleNodeValue;

                if (!heading) {
                    heading = Array.from(document.querySelectorAll('h2, h1, h3')).find(
                        h => /\bfemale\b|\bwomen\b|\bactress|\bgallery|\balbum|\bcategories/i.test(h.textContent || '')
                    ) || null;
                    usedFallback = Boolean(heading);
                }

                if (heading) {
                    headingText = (heading.textContent || '').trim();
                    const collectUntilNextHeading = (root) => {
                        const collected = [];
                        const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
                        let started = false;
                        let node = walker.nextNode();

                        while (node) {
                            if (node === heading) {
                                started = true;
                                node = walker.nextNode();
                                continue;
                            }
                            if (started && !heading.contains(node)) {
                                if (node.tagName === 'H1' || node.tagName === 'H2') {
                                    break;
                                }
                                if (node.tagName === 'A' && node.href) {
                                    collected.push(node.href);
                                }
                            }
                            node = walker.nextNode();
                        }
                        return collected;
                    };

                    const scope = heading.parentElement || document.body;
                    links = collectUntilNextHeading(scope);
                    if (links.length === 0 && scope.parentElement) {
                        links = collectUntilNextHeading(scope.parentElement);
                    }
                }
            }

            // If no XPath links were collected and crawlMode is active, collect all same-origin content links
            if (links.length === 0 && crawlMode) {
                const baseParsed = new URL(startUrl);
                const ignoredPatterns = [
                    /\/login/i, /\/signup/i, /\/register/i, /\/cart/i, /\/checkout/i,
                    /\/privacy/i, /\/terms/i, /\/feed/i, /\/wp-admin/i, /\/cdn-cgi/i,
                    /\.(?:pdf|zip|tar|gz|exe|apk|dmg|mp3|mp4|avi|mov)$/i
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
        link.split("#")[0].rstrip("/")
        for link in extraction["links"]
        if link.startswith(("http://", "https://"))
        and (not cfg.same_domain_only or urlparse(link).netloc == target_domain)
        and link.split("#")[0].rstrip("/") != cfg.start_url.rstrip("/")
    })

    if not clean_links:
        # Fallback to scraping the start_url directly
        log(f"[*] No separate sub-links found via index discovery; targeting start URL directly: {cfg.start_url}")
        clean_links = [cfg.start_url.rstrip("/")]

    if not cfg.dry_run:
        links_file.parent.mkdir(parents=True, exist_ok=True)
        links_file.write_text("\n".join(clean_links) + "\n", encoding="utf-8")
        log(f"[+] Saved {len(clean_links)} link(s) to {links_file.resolve()}")
    else:
        log(f"[DRY-RUN] Discovered {len(clean_links)} link(s) (skipped writing {links_file}).")

    return clean_links


async def extract_gallery_and_pages(page, base_profile_url: str, min_w: int, min_h: int) -> dict:
    """
    Intelligently extracts all image candidates and pagination links from the page.
    Captures full-resolution targets from enclosing <a> links, srcset descriptors,
    high-res data attributes, picture sources, and CSS background images.
    """
    return await page.evaluate(
        r"""({ imageExts, minW, minH, baseProfileUrl }) => {
            const imageItems = [];
            const seenCandidateKeys = new Set();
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

                // Skip tiny icons/emojis if natural dimensions are explicitly small (e.g. < 48px)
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

                // Check enclosing <a> link (lightbox or direct full-resolution file link)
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

                // Check high-res data attributes on <img>
                for (const attr of highResAttrs) {
                    addCand(img.getAttribute(attr));
                }

                // Check <picture> parent <source> srcset
                const parentPic = img.closest('picture');
                if (parentPic) {
                    parentPic.querySelectorAll('source').forEach(srcEl => {
                        const srcsetUrls = parseSrcset(srcEl.getAttribute('srcset') || srcEl.getAttribute('data-srcset'));
                        srcsetUrls.forEach(u => addCand(u));
                    });
                }

                // Check img srcset / data-srcset (ordered by weight descending)
                const srcsetUrls = parseSrcset(img.getAttribute('srcset') || img.getAttribute('data-srcset'));
                srcsetUrls.forEach(u => addCand(u));

                // Check standard fallback attributes
                for (const attr of standardAttrs) {
                    addCand(img[attr] || img.getAttribute(attr));
                }

                if (candidates.length > 0) {
                    const primaryKey = candidates[0];
                    if (!seenCandidateKeys.has(primaryKey)) {
                        seenCandidateKeys.add(primaryKey);
                        imageItems.push({
                            candidates,
                            elementWidth: img.naturalWidth || img.width || 0,
                            elementHeight: img.naturalHeight || img.height || 0,
                        });
                    }
                }
            });

            // 2. Standalone <a> image links not wrapping an <img>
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
                            imageItems.push({ candidates: [abs], elementWidth: 0, elementHeight: 0 });
                        }
                    }
                } catch {}
            });

            // 3. Background images (style="background-image: url(...)" or data-bg)
            document.querySelectorAll('[style*="background"], [data-bg], [data-background]').forEach(el => {
                if (isIgnored(el)) return;
                if (el.tagName === 'IMG' || el.tagName === 'PICTURE') return;
                const style = el.getAttribute('style') || '';
                const match = style.match(/url\(\s*['"]?([^'")]+)['"]?\s*\)/i);
                if (match && match[1]) {
                    const abs = toAbs(match[1]);
                    if (abs && !seenCandidateKeys.has(abs)) {
                        seenCandidateKeys.add(abs);
                        imageItems.push({ candidates: [abs], elementWidth: el.clientWidth || 0, elementHeight: el.clientHeight || 0 });
                    }
                }
                for (const attr of ['data-bg', 'data-background', 'data-bg-src', 'data-background-image']) {
                    const val = el.getAttribute(attr);
                    if (val) {
                        const abs = toAbs(val);
                        if (abs && !seenCandidateKeys.has(abs)) {
                            seenCandidateKeys.add(abs);
                            imageItems.push({ candidates: [abs], elementWidth: el.clientWidth || 0, elementHeight: el.clientHeight || 0 });
                        }
                    }
                }
            });

            // 4. OpenGraph and Twitter meta tags
            ['meta[property="og:image"]', 'meta[name="twitter:image"]', 'link[rel="image_src"]'].forEach(selector => {
                document.querySelectorAll(selector).forEach(meta => {
                    const content = meta.getAttribute('content') || meta.getAttribute('href');
                    const abs = toAbs(content);
                    if (abs && !seenCandidateKeys.has(abs)) {
                        seenCandidateKeys.add(abs);
                        imageItems.push({ candidates: [abs], elementWidth: 0, elementHeight: 0 });
                    }
                });
            });

            // 5. Intelligent pagination detection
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
                pagination: Array.from(nextPages),
            };
        }""",
        {
            "imageExts": list(IMAGE_EXTENSIONS),
            "minW": min_w,
            "minH": min_h,
            "baseProfileUrl": base_profile_url,
        },
    )


async def fetch_bytes_with_retry(
    api_request,
    url: str,
    referer: str,
    max_retries: int,
    media_limiter: AdaptiveLimiter,
    page_limiter: AdaptiveLimiter,
    stop_event: asyncio.Event,
) -> tuple[bytes | None, str]:
    """Fetches image bytes with backoff and triggers adaptive concurrency scaling on 429/503."""
    for attempt in range(1, max_retries + 1):
        if stop_event.is_set():
            return None, ""
        try:
            resp = await api_request.get(url, headers={"Referer": referer}, timeout=30000)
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
) -> bool:
    """
    Evaluates candidate URLs for an image in priority order (master / full-res candidates first),
    fetches the maximum available size, deduplicates by SHA-256 and canonical key, and saves to disk.
    """
    if stop_event.is_set() or not candidates:
        return False

    # Check canonical key: if we already have a high-resolution version of this image, skip early
    primary_canon = get_canonical_image_key(candidates[0])
    async with state_lock:
        if primary_canon in seen_canonical_keys:
            prev_w, prev_h, _ = seen_canonical_keys[primary_canon]
            if prev_w >= 1200 or prev_h >= 1200:
                return False

    async with media_limiter:
        if stop_event.is_set():
            return False

        # Expand all candidates using unscaling and de-sizing heuristics
        expanded_candidates: list[str] = []
        for cand in candidates:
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
                api_request, candidate, referer, cfg.max_retries, media_limiter, page_limiter, stop_event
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

            # Early exit: if we retrieved a verified high-resolution master image (>= 1920px or >= 2MP), accept it!
            if parsed_dims and (w >= 1920 or h >= 1440 or current_pixels >= 2_000_000):
                break

        if not best_data or not best_url:
            return False

        digest = hashlib.sha256(best_data).hexdigest()
        async with state_lock:
            if digest in seen_hashes:
                return False
            seen_hashes.add(digest)

        # Check canonical key upgrade: don't overwrite with an equal/smaller resolution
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
                writer = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS)
                if write_header:
                    writer.writeheader()
                writer.writerow({
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "profile_url": profile_url,
                    "image_url": best_url,
                    "saved_path": str(out_path),
                    "width": width,
                    "height": height,
                    "size_kb": size_kb,
                    "sha256": digest,
                })

        dim_label = f"{width}x{height}, " if width and height else ""
        log(f"  [+] Saved {out_path.name} ({dim_label}{size_kb} KB)")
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
    progress_bar=None,
) -> int:
    """Scans a page/gallery, extracts all images, downloads maximum-size versions, and logs progress."""
    if stop_event.is_set():
        return 0

    async with page_limiter:
        if stop_event.is_set():
            return 0

        dest_folder = get_link_subfolder(root_dir, link, flatten=cfg.flatten_subpath)
        log(f"\n[{idx}/{total}] Scanning: {link} -> {dest_folder}")

        page = await context.new_page()
        await page.route("**/*", block_fonts_and_video)

        downloaded_count = 0
        try:
            queue = [link]
            visited_subpages = set()
            collected_image_items: list[dict] = []

            while queue and len(visited_subpages) < cfg.max_gallery_pages and not stop_event.is_set():
                current_url = queue.pop(0)
                if current_url in visited_subpages:
                    continue
                visited_subpages.add(current_url)

                await goto_with_retry(page, current_url, cfg.max_retries, page_limiter, stop_event, timeout=30000)
                await page.wait_for_timeout(random.randint(800, 1600))
                await scroll_page(page, stop_event, steps=6, pause_ms=(400, 800))

                extracted = await extract_gallery_and_pages(
                    page,
                    base_profile_url=link,
                    min_w=cfg.min_image_width,
                    min_h=cfg.min_image_height,
                )
                collected_image_items.extend(extracted["images"])

                for next_url in extracted["pagination"]:
                    if next_url not in visited_subpages and next_url not in queue:
                        queue.append(next_url)

            if stop_event.is_set():
                return downloaded_count

            # Deduplicate image items by canonical key of primary candidate
            unique_items = []
            seen_item_keys = set()
            for item in collected_image_items:
                cands = item.get("candidates", [])
                if not cands:
                    continue
                c_key = get_canonical_image_key(cands[0])
                if c_key not in seen_item_keys:
                    seen_item_keys.add(c_key)
                    unique_items.append(item)

            if cfg.max_images:
                unique_items = unique_items[: cfg.max_images]

            pages_note = f" across {len(visited_subpages)} page(s)" if len(visited_subpages) > 1 else ""
            log(f"  [*] Found {len(unique_items)} unique image(s){pages_note}")

            if cfg.dry_run:
                log(f"  [DRY-RUN] Would download up to {len(unique_items)} picture(s) into {dest_folder}")
                return 0

            if unique_items:
                results = await asyncio.gather(*(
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
                    )
                    for item in unique_items
                ))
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
        description="Intelligent Async Playwright Image Scraper — Downloads maximum resolution images from any website",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("site_url", nargs="?", default=None, help="Website URL to scrape (or specify via --url or prompt)")
    parser.add_argument("-u", "--url", "-url", default=None, help="Website URL to scrape (alternative to positional argument)")
    parser.add_argument("-o", "--output", "-output", type=Path, default=None, help="Custom output directory for downloaded images and manifest")
    parser.add_argument("--crawl", action="store_true", help="Crawl same-domain gallery/article links found on the start page")
    parser.add_argument("--xpath", default=None, help="XPath heading to scope link discovery on directory index pages")
    parser.add_argument("--fresh", action="store_true", help="Clear resume logs, hashes, manifest, and cookies")
    parser.add_argument("--rescrape-index", action="store_true", help="Refresh links.txt while keeping downloaded state")
    parser.add_argument("--retry-failed", action="store_true", help="Process only URLs listed in failed_links.txt")
    parser.add_argument("--dry-run", action="store_true", help="Preview links and picture counts without writing files")
    parser.add_argument("--max-pages", type=int, default=None, help="Limit number of pages/galleries to process")
    parser.add_argument("--max-gallery-pages", type=int, default=10, help="Maximum pagination pages to follow per gallery")
    parser.add_argument("--max-images", type=int, default=None, help="Maximum number of images to download per gallery/page")
    parser.add_argument("--page-concurrency", type=int, default=3, help="Initial parallel page tabs")
    parser.add_argument("--media-concurrency", type=int, default=8, help="Initial parallel image downloads")
    parser.add_argument("--min-kb", type=int, default=10, help="Minimum file size in KB")
    parser.add_argument("--min-width", type=int, default=150, help="Minimum image width in px")
    parser.add_argument("--min-height", type=int, default=150, help="Minimum image height in px")
    parser.add_argument("--flatten", action="store_true", help="Flatten URL subpaths with underscores")
    parser.add_argument("--convert-jpg", action="store_true", help="Convert WebP/AVIF/PNG to JPG (requires Pillow)")
    parser.add_argument("--proxy", type=str, default=None, help="Single proxy URL (e.g., http://127.0.0.1:8080)")
    parser.add_argument("--proxy-file", type=Path, default=None, help="Path to text file with one proxy URL per line")
    parser.add_argument("--headed", action="store_true", help="Launch visible browser window for debugging")

    args = parser.parse_args()

    # Determine target URL from positional arg, --url option, or interactive prompt
    raw_url = args.site_url or args.url
    if not raw_url:
        prompt_msg = f"Enter website URL (or press Enter for default [{DEFAULT_START_URL}]): " if sys.stdin.isatty() else ""
        try:
            entered = input(prompt_msg).strip()
            raw_url = entered if entered else DEFAULT_START_URL
        except (EOFError, KeyboardInterrupt):
            raw_url = DEFAULT_START_URL

    raw_url = raw_url.strip().strip("'\"")
    if not raw_url.startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"

    # Determine XPath: default female celebrity heading only when targeting the default start URL
    xpath = args.xpath
    if xpath is None and raw_url == DEFAULT_START_URL:
        xpath = DEFAULT_FEMALE_XPATH

    if args.convert_jpg and not HAS_PILLOW:
        log("[!] Warning: --convert-jpg requested, but 'Pillow' is not installed (pip install Pillow). Keeping originals.")
    elif args.convert_jpg and not HAS_AVIF_PLUGIN:
        log("[*] Note: 'pillow-avif-plugin' not detected; AVIF conversion will rely on Pillow's built-in codec.")

    return ScraperConfig(
        start_url=raw_url,
        female_xpath=xpath,
        crawl=args.crawl,
        fresh=args.fresh,
        force_rescrape_index=args.rescrape_index or args.fresh,
        retry_failed=args.retry_failed,
        dry_run=args.dry_run,
        flatten_subpath=args.flatten,
        convert_jpg=args.convert_jpg,
        max_pages=args.max_pages,
        max_gallery_pages=args.max_gallery_pages,
        max_images=args.max_images,
        output_dir=args.output,
        min_file_bytes=args.min_kb * 1024,
        min_image_width=args.min_width,
        min_image_height=args.min_height,
        page_concurrency=args.page_concurrency,
        media_concurrency=args.media_concurrency,
        proxy=args.proxy,
        proxy_file=args.proxy_file,
        headless=not args.headed,
    )


async def main():
    cfg = parse_args()
    target_domain = urlparse(cfg.start_url).netloc
    root_dir = cfg.output_dir.resolve() if cfg.output_dir else get_site_root_folder(cfg.start_url)

    links_file = root_dir / "links.txt"
    visited_file = root_dir / "visited_links.txt"
    hashes_file = root_dir / "downloaded_hashes.txt"
    manifest_file = root_dir / "manifest.csv"
    failed_file = root_dir / "failed_links.txt"
    storage_state_file = root_dir / "storage_state.json"

    visited_set, seen_hashes, failed_map, seen_canonical_keys = reconcile_state_with_disk(
        visited_file,
        hashes_file,
        manifest_file,
        failed_file,
        storage_state_file,
        fresh=cfg.fresh,
        dry_run=cfg.dry_run,
    )

    # Graceful Ctrl+C shutdown (cross-platform, works on Windows & POSIX)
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

    async with async_playwright() as p:
        browser = await p.chromium.launch(**launch_kwargs)
        context = None

        try:
            user_agent = (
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
            if storage_state_file.exists() and not cfg.fresh:
                context_kwargs["storage_state"] = str(storage_state_file)
                log(f"[*] Restored saved browser session from {storage_state_file}")

            context = await browser.new_context(**context_kwargs)
            await context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
            """)

            # Determine target links (--retry-failed vs saved links.txt vs live scrape)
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
                    all_links = await discover_target_links(context, cfg, target_domain, links_file, page_limiter, stop_event)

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
                        progress_bar=progress_bar,
                    )
                    for i, lnk in enumerate(pending_links, start=1)
                ))
            finally:
                if progress_bar is not None:
                    progress_bar.close()

            status = "Stopped cleanly via Ctrl+C" if stop_event.is_set() else "Finished"
            log(
                f"\n[✓] {status}! Downloaded {sum(results)} unique picture(s) into '{root_dir}/'. "
                f"Audit log: '{manifest_file}'."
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
