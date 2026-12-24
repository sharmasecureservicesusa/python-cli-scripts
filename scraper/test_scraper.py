"""
Unit test suite for the Intelligent Async Playwright Web Scraper.
Tests covering:
  1. Srcset descriptor parsing and resolution (highest resolution first)
  2. Pagination normalization, loop prevention, and trap URL filtering
  3. Scroll termination and idle stall detection logic
  4. Canonical URL deduplication
  5. Domain and CDN allowlist scope control
  6. Sensitive credential and header redaction
  7. Auth wall and session expiration detection
  8. Firefox profile / container cookie extraction (e.g. "Shopping")
  9. CLI options for GUI browser popup and Firefox profile
"""

import sys
import unittest
from pathlib import Path

# Add directory containing scraper script to sys.path
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

# Import functions from scraper
from playright import (
    detect_auth_wall,
    extract_firefox_cookies,
    get_canonical_image_key,
    is_allowed_media_host,
    is_trap_url,
    normalize_pagination_url,
    parse_args,
    parse_srcset_string,
    redact_sensitive_dict,
)


class TestSrcsetResolution(unittest.TestCase):
    """Verifies that srcset descriptors are parsed and ordered by maximum resolution descending."""

    def test_width_descriptors(self):
        srcset = "https://example.com/pic-320.jpg 320w, https://example.com/pic-1280.jpg 1280w, https://example.com/pic-640.jpg 640w"
        candidates = parse_srcset_string(srcset)
        self.assertEqual(len(candidates), 3)
        self.assertEqual(candidates[0], "https://example.com/pic-1280.jpg")
        self.assertEqual(candidates[1], "https://example.com/pic-640.jpg")
        self.assertEqual(candidates[2], "https://example.com/pic-320.jpg")

    def test_pixel_density_descriptors(self):
        srcset = "https://example.com/pic-1x.jpg 1x, https://example.com/pic-3x.jpg 3x, https://example.com/pic-2x.jpg 2x"
        candidates = parse_srcset_string(srcset)
        self.assertEqual(len(candidates), 3)
        self.assertEqual(candidates[0], "https://example.com/pic-3x.jpg")
        self.assertEqual(candidates[1], "https://example.com/pic-2x.jpg")
        self.assertEqual(candidates[2], "https://example.com/pic-1x.jpg")

    def test_mixed_and_empty_descriptors(self):
        srcset = "https://example.com/fallback.jpg, https://example.com/hd.jpg 2000w"
        candidates = parse_srcset_string(srcset)
        self.assertEqual(candidates[0], "https://example.com/hd.jpg")
        self.assertEqual(candidates[1], "https://example.com/fallback.jpg")

    def test_empty_string(self):
        self.assertEqual(parse_srcset_string(""), [])
        self.assertEqual(parse_srcset_string(None), [])


class TestPaginationLoopAndTrapPrevention(unittest.TestCase):
    """Verifies normalization, cycle prevention, and filtering of trap/calendar URLs."""

    def test_tracking_parameter_stripping(self):
        url1 = "https://example.com/gallery?page=2&utm_source=twitter&ref=feed"
        url2 = "https://example.com/gallery?ref=direct&page=2"
        norm1 = normalize_pagination_url(url1)
        norm2 = normalize_pagination_url(url2)
        self.assertEqual(norm1, "https://example.com/gallery?page=2")
        self.assertEqual(norm1, norm2)

    def test_calendar_and_sort_traps(self):
        base = "https://example.com/gallery"
        self.assertTrue(is_trap_url("https://example.com/gallery?sort=popularity", base))
        self.assertTrue(is_trap_url("https://example.com/gallery?orderby=date", base))
        self.assertTrue(is_trap_url("https://example.com/calendar/2026/12/20/", base))
        self.assertTrue(is_trap_url("https://example.com/archive/2024/", base))
        self.assertTrue(is_trap_url("https://external-domain.com/gallery?page=2", base))

    def test_valid_pagination_url(self):
        base = "https://example.com/gallery"
        self.assertFalse(is_trap_url("https://example.com/gallery/page/2", base))
        self.assertFalse(is_trap_url("https://example.com/gallery?page=2", base))
        self.assertFalse(is_trap_url("https://example.com/gallery?p=3", base))


class TestScrollTerminationLogic(unittest.TestCase):
    """Verifies termination conditions when neither scroll height nor item counts grow."""

    def test_idle_counter_termination(self):
        max_idle_checks = 4
        idle_count = 0
        last_item_count = 50
        last_scroll_height = 8000

        step_results = [
            (50, 8000),  # Step 1: idle
            (50, 8000),  # Step 2: idle
            (50, 8000),  # Step 3: idle
            (50, 8000),  # Step 4: idle -> should terminate
        ]

        terminated = False
        for current_count, current_height in step_results:
            if current_count == last_item_count and current_height <= last_scroll_height:
                idle_count += 1
                if idle_count >= max_idle_checks:
                    terminated = True
                    break
            else:
                idle_count = 0
            last_item_count = current_count
            last_scroll_height = current_height

        self.assertTrue(terminated)
        self.assertEqual(idle_count, 4)

    def test_growth_resets_idle_counter(self):
        max_idle_checks = 4
        idle_count = 0
        last_item_count = 50
        last_scroll_height = 8000

        step_results = [
            (50, 8000),   # Step 1: idle (count = 1)
            (50, 8000),   # Step 2: idle (count = 2)
            (65, 12000),  # Step 3: new items and height! resets idle
            (65, 12000),  # Step 4: idle (count = 1)
        ]

        terminated = False
        for current_count, current_height in step_results:
            if current_count == last_item_count and current_height <= last_scroll_height:
                idle_count += 1
                if idle_count >= max_idle_checks:
                    terminated = True
                    break
            else:
                idle_count = 0
            last_item_count = current_count
            last_scroll_height = current_height

        self.assertFalse(terminated)
        self.assertEqual(idle_count, 1)


class TestCanonicalDeduplication(unittest.TestCase):
    """Verifies that resized, cropped, or scaled image variants normalize to the same canonical key."""

    def test_canonical_key_resolution(self):
        url_thumb = "https://example.com/wp-content/uploads/2026/photo-300x200.jpg"
        url_medium = "https://example.com/wp-content/uploads/2026/photo-medium.jpg"
        url_scaled = "https://example.com/wp-content/uploads/2026/photo-scaled.jpg"
        url_query = "https://example.com/wp-content/uploads/2026/photo.jpg?w=800&fit=crop"
        url_original = "https://example.com/wp-content/uploads/2026/photo.jpg"

        k_thumb = get_canonical_image_key(url_thumb)
        k_medium = get_canonical_image_key(url_medium)
        k_scaled = get_canonical_image_key(url_scaled)
        k_query = get_canonical_image_key(url_query)
        k_orig = get_canonical_image_key(url_original)

        self.assertEqual(k_thumb, k_orig)
        self.assertEqual(k_medium, k_orig)
        self.assertEqual(k_scaled, k_orig)
        self.assertEqual(k_query, k_orig)


class TestDomainAndCdnScopeControl(unittest.TestCase):
    """Verifies target domain restrictions and allowlisted CDN validation."""

    def test_target_domain_and_subdomains(self):
        self.assertTrue(is_allowed_media_host("https://scrolller.com/img.jpg", "scrolller.com"))
        self.assertTrue(is_allowed_media_host("https://images.scrolller.com/img.jpg", "scrolller.com"))
        self.assertTrue(is_allowed_media_host("https://helios.scrolller.com/vid.mp4", "scrolller.com"))

    def test_custom_allowlist(self):
        allowlist = {"custom-cdn.net", "assets.partner.com"}
        self.assertTrue(is_allowed_media_host("https://custom-cdn.net/media/1.jpg", "target.com", allowlist))
        self.assertTrue(is_allowed_media_host("https://sub.custom-cdn.net/media/1.jpg", "target.com", allowlist))
        self.assertFalse(is_allowed_media_host("https://unauthorized-cdn.com/bad.jpg", "target.com", allowlist))


class TestSensitiveDataRedaction(unittest.TestCase):
    """Verifies that authentication tokens, cookies, and passwords are not leaked to manifests/logs."""

    def test_redaction(self):
        raw = {
            "Host": "example.com",
            "Authorization": "Bearer secret_jwt_token_12345",
            "Cookie": "session_id=abcdef123456; token=secret",
            "X-Auth-Token": "topsecret987",
            "User-Agent": "Mozilla/5.0",
        }
        redacted = redact_sensitive_dict(raw)
        self.assertEqual(redacted["Authorization"], "[REDACTED]")
        self.assertEqual(redacted["Cookie"], "[REDACTED]")
        self.assertEqual(redacted["X-Auth-Token"], "[REDACTED]")
        self.assertEqual(redacted["Host"], "example.com")
        self.assertEqual(redacted["User-Agent"], "Mozilla/5.0")


class TestAuthWallDetection(unittest.TestCase):
    """Verifies that HTTP 401/403 and login page redirects are detected as auth walls."""

    def test_http_status_codes(self):
        wall_401, _ = detect_auth_wall(401, "https://example.com/gallery", "https://example.com/gallery")
        wall_403, _ = detect_auth_wall(403, "https://example.com/gallery", "https://example.com/gallery")
        wall_200, _ = detect_auth_wall(200, "https://example.com/gallery", "https://example.com/gallery")
        self.assertTrue(wall_401)
        self.assertTrue(wall_403)
        self.assertFalse(wall_200)

    def test_redirect_to_login_page(self):
        wall_redirect, msg = detect_auth_wall(200, "https://example.com/login?redirect=/gallery", "https://example.com/gallery")
        self.assertTrue(wall_redirect)
        self.assertIn("login", msg)


class TestFirefoxAndGuiOptions(unittest.TestCase):
    """Verifies Firefox profile cookie extraction and GUI browser options."""

    def test_extract_firefox_cookies_shopping(self):
        cookies = extract_firefox_cookies(profile_name="Shopping")
        self.assertIsInstance(cookies, list)
        self.assertGreater(len(cookies), 0, "Should extract cookies from Firefox Shopping container")
        first = cookies[0]
        self.assertIn("name", first)
        self.assertIn("value", first)
        self.assertIn("domain", first)
        self.assertIn("path", first)

    def test_cli_parsing_gui_and_firefox(self):
        sys_argv_backup = sys.argv
        try:
            sys.argv = [
                "playright.py",
                "https://example.com",
                "--pop-browser",
                "--firefox-profile",
                "Shopping",
                "--firefox-container",
                "Shopping",
            ]
            cfg = parse_args()
            self.assertTrue(cfg.pop_browser)
            self.assertEqual(cfg.firefox_profile, "Shopping")
            self.assertEqual(cfg.firefox_container, "Shopping")
        finally:
            sys.argv = sys_argv_backup


if __name__ == "__main__":
    unittest.main(verbosity=2)
