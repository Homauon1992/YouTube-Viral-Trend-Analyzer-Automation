"""
Social Media Trend Finder (YouTube Explore/Trending)

Requirements (install):
  pip install -U undetected-chromedriver selenium loguru

Notes:
- This script targets YouTube because it's publicly accessible without login.
- Instagram public hashtag pages often rate-limit or require login; adding it would
  require extra handling and is intentionally omitted for stability/simplicity.
"""

from __future__ import annotations

import argparse
import csv
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import undetected_chromedriver as uc
from loguru import logger
from selenium.common.exceptions import (
    NoSuchElementException,
    NoSuchWindowException,
    SessionNotCreatedException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver import Chrome
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


YOUTUBE_EXPLORE_URL = "https://www.youtube.com/feed/explore"
YOUTUBE_TRENDING_URL = "https://www.youtube.com/feed/trending"


def _patch_uc_deallocator_noise() -> None:
    """
    undetected-chromedriver (on Windows) can raise noisy WinError 6 from __del__
    even after a clean quit(). This keeps terminal output clean.
    """
    try:
        original = uc.Chrome.__del__
    except Exception:
        return

    def _safe_del(self) -> None:  # noqa: ANN001 (3rd party signature)
        try:
            original(self)
        except OSError:
            pass
        except Exception:
            pass

    try:
        uc.Chrome.__del__ = _safe_del  # type: ignore[assignment]
    except Exception:
        pass


def _rand_sleep(min_s: float = 0.8, max_s: float = 2.2) -> None:
    """Random delay to reduce bot-like behavior."""
    time.sleep(random.uniform(min_s, max_s))


def _safe_text(el) -> str:
    try:
        return (el.text or "").strip()
    except Exception:
        return ""


def _parse_compact_number(s: str) -> Optional[int]:
    """
    Parse numbers like:
      "1,234" -> 1234
      "1.2M" -> 1200000
      "987K" -> 987000
    """
    s = (s or "").strip()
    if not s:
        return None

    s = s.replace(",", "").replace(" ", "")

    m = re.search(r"([0-9]*\.?[0-9]+)\s*([KMB])?", s, re.IGNORECASE)
    if not m:
        return None

    base = float(m.group(1))
    suffix = (m.group(2) or "").upper()
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(suffix, 1)
    return int(base * mult)


def _parse_int_loose(value) -> Optional[int]:
    """
    Parse ints that might arrive as int/float/"123"/"123,456".
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        v = value.strip().replace(",", "")
        if v.isdigit():
            try:
                return int(v)
            except ValueError:
                return None
        # Try compact parsing as last resort
        return _parse_compact_number(v)
    return None


def _parse_view_count(text: str) -> Optional[int]:
    """
    Accepts strings like:
      "1,234,567 views"
      "1.2M views"
      "No views"
    """
    t = (text or "").strip().lower()
    if not t or "no views" in t:
        return 0

    # Extract the first number-ish token and parse it
    m = re.search(r"([0-9][0-9,]*\.?[0-9]*\s*[kmb]?)", t, re.IGNORECASE)
    if not m:
        return None
    return _parse_compact_number(m.group(1))


def _parse_date_published_iso(iso: str) -> Optional[datetime]:
    iso = (iso or "").strip()
    if not iso:
        return None
    try:
        # YouTube datePublished is usually "2025-01-31"
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _score_from_views_and_age(views: Optional[int], published_at: Optional[datetime]) -> float:
    """Compute a simple growth-like score (views/hour). Falls back to views."""
    # If view counts are unavailable/withheld (common under some YouTube states),
    # fall back to a recency-based score so ranking is still meaningful.
    if views is None or views <= 0:
        if not published_at:
            return 0.0
        now = datetime.now(timezone.utc)
        age_hours = max((now - published_at).total_seconds() / 3600.0, 1.0)
        return 1.0 / age_hours

    if not published_at:
        return float(views)

    now = datetime.now(timezone.utc)
    age_hours = max((now - published_at).total_seconds() / 3600.0, 1.0)
    return float(views) / age_hours


def _setup_logger(verbose: bool) -> None:
    logger.remove()
    logger.add(
        sys.stderr,
        colorize=True,
        level="DEBUG" if verbose else "INFO",
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | {message}",
    )


def _extract_major_from_text(text: str) -> Optional[int]:
    m = re.search(r"\b(\d+)\.", text or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _detect_chrome_major_version() -> Optional[int]:
    """
    Best-effort detection of installed Chrome major version on Windows/macOS/Linux.
    On Windows, Chrome is often not on PATH, so we try common locations.
    """
    candidates: List[str] = []

    try:
        chrome_path = uc.find_chrome_executable()
        if chrome_path:
            candidates.append(chrome_path)
    except Exception:
        pass

    # Windows common install locations
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    lad = os.environ.get("LocalAppData", "")
    candidates.extend(
        [
            os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(pfx86, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(lad, r"Google\Chrome\Application\chrome.exe"),
        ]
    )

    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        try:
            out = subprocess.check_output([path, "--version"], stderr=subprocess.STDOUT, text=True)
            # Example: "Google Chrome 144.0.7559.133"
            major = _extract_major_from_text(out)
            if major:
                return major
        except Exception:
            continue

    # Last resort: try "chrome --version" if Chrome is on PATH.
    try:
        out = subprocess.check_output(["chrome", "--version"], stderr=subprocess.STDOUT, text=True)
        major = _extract_major_from_text(out)
        if major:
            return major
    except Exception:
        return None

    return None


def _make_chrome_options(headless: bool) -> uc.ChromeOptions:
    """
    IMPORTANT: undetected-chromedriver does not allow reusing the same ChromeOptions
    instance across multiple driver startups (e.g., retry on mismatch), so this
    returns a new object each time.
    """
    options = uc.ChromeOptions()

    # Headless can be more bot-suspicious; keep it optional.
    if headless:
        options.add_argument("--headless=new")

    options.add_argument("--lang=en-US")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-gpu")

    # A realistic window size helps rendering/layout.
    w = random.choice([1280, 1366, 1440, 1536, 1600, 1680, 1920])
    h = random.choice([720, 768, 800, 900, 1080])
    options.add_argument(f"--window-size={w},{h}")

    # Light UA randomization (keep simple; uc also helps).
    ua_pool = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    ]
    options.add_argument(f"--user-agent={random.choice(ua_pool)}")

    return options


def _build_driver(
    headless: bool,
    chrome_major: Optional[int] = None,
    user_data_dir: Optional[str] = None,
) -> Chrome:

    detected_major = chrome_major or _detect_chrome_major_version()
    if detected_major:
        logger.info(f"Detected Chrome major version: {detected_major}")
    else:
        logger.warning("Could not detect local Chrome version; continuing without version pinning")

    def _start(version_main: Optional[int]) -> Chrome:
        kwargs = {"options": _make_chrome_options(headless=headless), "patcher_force_close": True}
        if version_main:
            kwargs["version_main"] = version_main
        if user_data_dir:
            kwargs["user_data_dir"] = user_data_dir
        try:
            return uc.Chrome(**kwargs, use_subprocess=True)
        except TypeError:
            # Some uc versions don't support use_subprocess
            return uc.Chrome(**kwargs)

    try:
        driver: Chrome = _start(detected_major)
    except SessionNotCreatedException as e:
        # Typical mismatch:
        # "This version of ChromeDriver only supports Chrome version 145
        #  Current browser version is 144.0.x"
        msg = str(e)
        current_major = None
        m = re.search(r"Current browser version is\s+(\d+)\.", msg)
        if m:
            try:
                current_major = int(m.group(1))
            except ValueError:
                current_major = None

        if current_major and current_major != detected_major:
            logger.warning(
                f"Chrome/ChromeDriver mismatch. Retrying with version_main={current_major} (was {detected_major})"
            )
            driver = _start(current_major)
        else:
            raise

    driver.set_page_load_timeout(60)
    return driver


def _maybe_accept_youtube_consent(driver: Chrome, timeout_s: int = 4) -> None:
    """
    Best-effort consent handling (varies by region).
    We avoid hard-failing if the dialog isn't present.
    """
    try:
        WebDriverWait(driver, timeout_s).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
    except TimeoutException:
        return
    except NoSuchWindowException:
        return

    # Common consent button labels
    candidates = [
        # Google/YouTube common IDs (vary by region/layout)
        (By.CSS_SELECTOR, "#introAgreeButton"),
        (By.CSS_SELECTOR, "button#introAgreeButton"),
        (By.CSS_SELECTOR, "#L2AGLb"),
        (By.CSS_SELECTOR, "button#L2AGLb"),
        (By.XPATH, "//button//*[contains(translate(., 'ACEIPTGR', 'aceiptgr'), 'accept')]/.."),
        (By.XPATH, "//button//*[contains(translate(., 'AGREE', 'agree'), 'agree')]/.."),
        (By.XPATH, "//button//*[contains(translate(., 'I AGREE', 'i agree'), 'i agree')]/.."),
        # Consent pages sometimes wrap button text in <span>
        (By.XPATH, "//button[.//span[contains(translate(., 'ACEIPT', 'aceipt'), 'accept')]]"),
        (By.XPATH, "//button[.//span[contains(translate(., 'AGREE', 'agree'), 'agree')]]"),
    ]
    for by, sel in candidates:
        try:
            btn = driver.find_element(by, sel)
            if btn and btn.is_displayed():
                btn.click()
                _rand_sleep(0.8, 1.6)
                return
        except NoSuchElementException:
            continue
        except NoSuchWindowException:
            return
        except WebDriverException:
            continue


def _dump_debug_page(driver: Chrome, out_dir: Path) -> None:
    """
    Save minimal artifacts to help diagnose consent/CAPTCHA/layout issues.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        html = driver.page_source or ""
        (out_dir / "debug_youtube_page.html").write_text(html, encoding="utf-8", errors="ignore")
    except Exception:
        pass
    try:
        driver.get_screenshot_as_file(str(out_dir / "debug_youtube_page.png"))
    except Exception:
        pass


def _scroll_to_load(driver: Chrome, scrolls: int) -> None:
    for _ in range(scrolls):
        driver.execute_script("window.scrollBy(0, Math.floor(window.innerHeight * 0.9));")
        _rand_sleep(0.7, 1.8)


def _extract_video_urls_from_feed(driver: Chrome, limit: int) -> List[str]:
    """
    Collect watch URLs from Explore/Trending feed. We intentionally avoid Shorts.
    """
    urls: List[str] = []
    seen: set[str] = set()

    def _normalize_href(href: str) -> str:
        href = (href or "").strip()
        if not href:
            return ""
        if href.startswith("/"):
            href = "https://www.youtube.com" + href
        href = re.sub(r"&.*$", "", href)  # drop playlist/time params
        return href

    def _add_url(href: str) -> None:
        href = _normalize_href(href)
        if not href:
            return
        if "watch?v=" not in href:
            return
        if "/shorts/" in href:
            return
        if href in seen:
            return
        seen.add(href)
        urls.append(href)

    css_candidates = [
        "a[href*='watch?v=']",
        "a#thumbnail[href^='/watch?v=']",
        "ytd-thumbnail a[href^='/watch?v=']",
        "a#video-title-link[href*='watch?v=']",
    ]

    def _collect_video_ids(node) -> Iterable[str]:
        """
        Recursively walk arbitrary JSON-ish structures returned from ytInitialData
        and yield videoId values.
        """
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "videoId" and isinstance(v, str) and len(v) == 11:
                    yield v
                else:
                    yield from _collect_video_ids(v)
        elif isinstance(node, list):
            for it in node:
                yield from _collect_video_ids(it)

    for _ in range(12):
        _maybe_accept_youtube_consent(driver)

        for sel in css_candidates:
            try:
                anchors = driver.find_elements(By.CSS_SELECTOR, sel)
            except WebDriverException:
                anchors = []
            for a in anchors:
                _add_url(a.get_attribute("href") or "")
                if len(urls) >= limit:
                    return urls[:limit]

        # Fallback A: Ask the page directly for ytInitialData (more reliable than HTML parsing).
        if not urls:
            try:
                data = driver.execute_script("return window.ytInitialData || null;")
            except WebDriverException:
                data = None
            if data:
                for vid in _collect_video_ids(data):
                    _add_url(f"https://www.youtube.com/watch?v={vid}")
                    if len(urls) >= limit:
                        return urls[:limit]

        # Fallback B: parse the feed HTML for videoIds when DOM selectors fail.
        if not urls:
            try:
                html = driver.page_source or ""
            except WebDriverException:
                html = ""
            # YouTube video IDs are typically 11 chars [A-Za-z0-9_-]
            for vid in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', html):
                _add_url(f"https://www.youtube.com/watch?v={vid}")
                if len(urls) >= limit:
                    return urls[:limit]

        _scroll_to_load(driver, scrolls=1)

    return urls[:limit]


def _get_meta_content(driver: Chrome, name: str) -> Optional[str]:
    try:
        el = driver.find_element(By.CSS_SELECTOR, f"meta[name='{name}']")
        return el.get_attribute("content")
    except NoSuchElementException:
        return None


def _get_meta_itemprop(driver: Chrome, itemprop: str) -> Optional[str]:
    try:
        el = driver.find_element(By.CSS_SELECTOR, f"meta[itemprop='{itemprop}']")
        return el.get_attribute("content")
    except NoSuchElementException:
        return None


def _extract_tags_from_video_page(driver: Chrome) -> List[str]:
    """
    Tags sources:
    - <meta name="keywords" content="tag1,tag2,...">
    - Hashtags in description header (often clickable)
    """
    tags: List[str] = []

    keywords = _get_meta_content(driver, "keywords")
    if keywords:
        for t in keywords.split(","):
            t = t.strip()
            if t:
                tags.append(t)

    # Hashtags in the top description area
    try:
        hashtag_els = driver.find_elements(
            By.CSS_SELECTOR,
            "a[href^='/hashtag/']",
        )
        for el in hashtag_els:
            t = _safe_text(el)
            if t.startswith("#") and len(t) > 1:
                tags.append(t)
    except WebDriverException:
        pass

    # Normalize: dedupe (case-insensitive) but keep original-ish text.
    out: List[str] = []
    seen: set[str] = set()
    for t in tags:
        norm = t.strip()
        if not norm:
            continue
        # Keep tags reasonably short to avoid garbage keywords
        if len(norm) > 60:
            continue
        key = norm.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def _extract_views_and_published(driver: Chrome) -> Tuple[Optional[int], Optional[datetime]]:
    """
    Try multiple ways to extract view count and publish time.
    """
    views: Optional[int] = None
    published_at: Optional[datetime] = None

    # Most reliable: read from YouTube's initial player response.
    try:
        pr = driver.execute_script("return window.ytInitialPlayerResponse || null;")
    except WebDriverException:
        pr = None
    if isinstance(pr, dict):
        vd = pr.get("videoDetails") or {}
        if isinstance(vd, dict):
            vc = vd.get("viewCount")
            parsed = _parse_int_loose(vc)
            if parsed is not None:
                views = parsed

        micro = pr.get("microformat") or {}
        if isinstance(micro, dict):
            pm = micro.get("playerMicroformatRenderer") or {}
            if isinstance(pm, dict):
                # Often "YYYY-MM-DD"
                dp = pm.get("publishDate") or pm.get("uploadDate")
                if isinstance(dp, str):
                    published_at = _parse_date_published_iso(dp)
                # Sometimes view count is present here too
                if views is None:
                    views = _parse_int_loose(pm.get("viewCount") or pm.get("interactionCount"))

    # Fallback: parse from ytInitialData viewCountText/viewCount structures.
    def _find_view_count_in_initial_data(node) -> Optional[int]:
        if isinstance(node, dict):
            # Common shapes:
            # {"viewCountText":{"simpleText":"1,234 views"}}
            # {"viewCount":{"simpleText":"1,234 views"}}
            for key in ("viewCountText", "viewCount"):
                if key in node:
                    v = node.get(key)
                    if isinstance(v, dict):
                        st = v.get("simpleText")
                        if isinstance(st, str):
                            parsed = _parse_view_count(st)
                            if parsed is not None and parsed > 0:
                                return parsed
                        runs = v.get("runs")
                        if isinstance(runs, list) and runs:
                            txt = "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict))
                            parsed = _parse_view_count(txt)
                            if parsed is not None and parsed > 0:
                                return parsed
                    elif isinstance(v, str):
                        parsed = _parse_view_count(v)
                        if parsed is not None and parsed > 0:
                            return parsed

            for v in node.values():
                found = _find_view_count_in_initial_data(v)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for it in node:
                found = _find_view_count_in_initial_data(it)
                if found is not None:
                    return found
        return None

    if views in (None, 0):
        try:
            data = driver.execute_script("return window.ytInitialData || null;")
        except WebDriverException:
            data = None
        if data:
            found = _find_view_count_in_initial_data(data)
            if found is not None:
                views = found

    # View count from visible UI (varies)
    candidates = [
        (By.CSS_SELECTOR, "span.view-count"),
        (By.CSS_SELECTOR, "#info #count .view-count"),
        (By.CSS_SELECTOR, "#count yt-formatted-string"),
    ]
    for by, sel in candidates:
        try:
            el = driver.find_element(by, sel)
            txt = _safe_text(el)
            parsed = _parse_view_count(txt)
            if parsed is not None:
                views = parsed
                break
        except NoSuchElementException:
            continue
        except WebDriverException:
            continue

    # More reliable: meta interactionCount
    if views is None:
        meta_views = _get_meta_itemprop(driver, "interactionCount")
        if meta_views:
            try:
                views = int(meta_views)
            except ValueError:
                pass

    # Publish date: meta itemprop=datePublished
    dp = _get_meta_itemprop(driver, "datePublished")
    if dp:
        published_at = _parse_date_published_iso(dp)

    return views, published_at


@dataclass(frozen=True)
class TagStat:
    tag: str
    trend_score: float


def _write_csv(path: Path, rows: Sequence[TagStat]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Rank", "Tag_Name", "Trend_Score"])
        for i, r in enumerate(rows, start=1):
            w.writerow([i, r.tag, f"{r.trend_score:.4f}"])


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Social Media Trend Finder (YouTube Trending)")
    p.add_argument("--videos", type=int, default=18, help="How many trending videos to sample")
    p.add_argument("--top-tags", type=int, default=20, help="How many tags to output")
    p.add_argument("--headless", action="store_true", help="Run Chrome headless (less stealthy)")
    p.add_argument(
        "--chrome-major",
        type=int,
        default=None,
        help="Force Chrome major version (useful if ChromeDriver mismatch happens, e.g. 144)",
    )
    p.add_argument(
        "--user-data-dir",
        type=str,
        default=None,
        help="Chrome profile dir to persist cookies/consent (e.g. ./.chrome-profile)",
    )
    p.add_argument("--verbose", action="store_true", help="Verbose logging")
    p.add_argument(
        "--out",
        type=str,
        default=str(Path.cwd() / "viral_trends.csv"),
        help="Output CSV path",
    )
    args = p.parse_args(list(argv) if argv is not None else None)

    _setup_logger(verbose=bool(args.verbose))
    _patch_uc_deallocator_noise()

    videos_to_sample = max(5, min(int(args.videos), 50))
    top_tags = max(10, min(int(args.top_tags), 50))
    out_path = Path(args.out)

    user_data_dir: Optional[str] = None
    if args.user_data_dir:
        # Chrome is more reliable with an absolute profile path on Windows.
        udd = Path(args.user_data_dir).resolve()
        udd.mkdir(parents=True, exist_ok=True)
        user_data_dir = str(udd)

    logger.info(f"Launching browser (headless={bool(args.headless)})")
    driver = _build_driver(
        headless=bool(args.headless),
        chrome_major=args.chrome_major,
        user_data_dir=user_data_dir,
    )

    try:
        logger.info("Opening YouTube Explore/Trending")
        try:
            driver.get(YOUTUBE_TRENDING_URL)
        except WebDriverException:
            driver.get(YOUTUBE_EXPLORE_URL)
        _maybe_accept_youtube_consent(driver)
        _rand_sleep(1.2, 2.4)

        # If trending feed doesn't load (region/availability), fall back to explore.
        if "trending" not in driver.current_url:
            try:
                driver.get(YOUTUBE_TRENDING_URL)
                _maybe_accept_youtube_consent(driver)
                _rand_sleep(1.0, 2.0)
            except WebDriverException:
                pass

        logger.info(f"Collecting up to {videos_to_sample} video URLs from feed")
        video_urls = _extract_video_urls_from_feed(driver, limit=videos_to_sample)
        if not video_urls:
            # Some YouTube states (e.g. watch history off) can show an empty Home feed.
            # Fall back to a public search results page which consistently lists videos.
            logger.warning("No feed videos found; falling back to YouTube search results")
            try:
                driver.get("https://www.youtube.com/results?search_query=trending")
                _maybe_accept_youtube_consent(driver, timeout_s=6)
                _rand_sleep(1.0, 2.0)
                video_urls = _extract_video_urls_from_feed(driver, limit=videos_to_sample)
            except WebDriverException:
                video_urls = []

        if not video_urls:
            try:
                logger.error(f"Feed URL: {driver.current_url}")
                logger.error(f"Page title: {driver.title}")
            except Exception:
                pass
            _dump_debug_page(driver, out_dir=Path.cwd())
            logger.error("No video URLs found. YouTube may be blocking, or the page layout changed.")
            return 2

        logger.info(f"Found {len(video_urls)} videos; extracting tags + views")

        tag_scores: Dict[str, float] = {}
        tag_counts: Dict[str, int] = {}

        for idx, url in enumerate(video_urls, start=1):
            logger.info(f"[{idx}/{len(video_urls)}] Visiting {url}")
            try:
                driver.get(url)
            except NoSuchWindowException:
                logger.warning("Browser window was closed unexpectedly; stopping early")
                break
            except WebDriverException as e:
                logger.warning(f"Failed to load video page: {e}")
                continue

            _maybe_accept_youtube_consent(driver)
            _rand_sleep(1.0, 2.4)

            # Wait for player data to be available (more reliable than specific DOM selectors).
            try:
                WebDriverWait(driver, 15).until(
                    lambda d: d.execute_script(
                        "return (typeof window.ytInitialPlayerResponse !== 'undefined') && (window.ytInitialPlayerResponse !== null);"
                    )
                )
            except TimeoutException:
                logger.warning("Timed out waiting for video page to be ready")
                continue

            views, published_at = _extract_views_and_published(driver)
            if args.verbose:
                logger.debug(f"Views={views} PublishedAt={published_at}")
            score = _score_from_views_and_age(views, published_at)

            tags = _extract_tags_from_video_page(driver)
            if not tags:
                # Still continue; some videos lack keywords/hashtags.
                logger.debug("No tags found on this video page")
                continue

            # Light random behavior between videos
            if random.random() < 0.25:
                driver.execute_script("window.scrollBy(0, 400);")
                _rand_sleep(0.4, 1.1)

            for t in tags:
                key = t.strip()
                tag_scores[key] = tag_scores.get(key, 0.0) + score
                tag_counts[key] = tag_counts.get(key, 0) + 1

            _rand_sleep(1.0, 2.6)

        if not tag_scores:
            logger.error("No tags collected from videos. Try increasing --videos or running non-headless.")
            return 3

        # Sort by score (desc), then occurrences (desc), then name
        ranked = sorted(
            tag_scores.items(),
            key=lambda kv: (kv[1], tag_counts.get(kv[0], 0), kv[0].lower()),
            reverse=True,
        )
        ranked = ranked[:top_tags]
        rows = [TagStat(tag=k, trend_score=v) for k, v in ranked]

        # Highlight top growth tags in terminal
        logger.info("")
        logger.info("Top discovered tags (higher Trend_Score ~= faster growth):")
        top_n = min(5, len(rows))
        for i, r in enumerate(rows, start=1):
            count = tag_counts.get(r.tag, 0)
            if i <= top_n:
                logger.info(f"<green>#{i:02d}</green> <bold>{r.tag}</bold> | score={r.trend_score:.4f} | seen_in={count}")
            else:
                logger.info(f"#{i:02d} {r.tag} | score={r.trend_score:.4f} | seen_in={count}")

        _write_csv(out_path, rows)
        logger.info("")
        logger.info(f"Saved CSV: {out_path.resolve()}")
        return 0

    finally:
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
