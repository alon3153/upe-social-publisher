"""Content loader — finds day-N content JSON + matching branded image."""

import os
import json
import glob
import re
from datetime import date
from typing import Optional, Iterable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT_DAYS_DIR = os.environ.get("CONTENT_DAYS_DIR", os.path.join(ROOT, "content", "days"))
CONTENT_IMAGES_DIR = os.environ.get("CONTENT_IMAGES_DIR", os.path.join(ROOT, "content", "images"))
IMAGE_BASE_URL = os.environ.get("IMAGE_BASE_URL", "").rstrip("/")


def is_do_not_publish(data) -> bool:
    """True when a day file carries the opt-out flag `do_not_publish: true`
    (Alon decision 2026-12-12: unpublished viral_adapted posts)."""
    return isinstance(data, dict) and data.get("do_not_publish") is True


def do_not_publish_days(days_dir: Optional[str] = None) -> set:
    """Day numbers where ANY language file is flagged do_not_publish. One flagged
    file blocks the whole day, so a missing flag on a sibling language cannot let
    the day through. Single source for every day-selection path."""
    days_dir = days_dir or CONTENT_DAYS_DIR
    out = set()
    for f in glob.glob(os.path.join(days_dir, "*.json")):
        try:
            data = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if not is_do_not_publish(data):
            continue
        day = data.get("day")
        if day is None:
            m = re.search(r"day(\d+)", os.path.basename(f))
            day = m.group(1) if m else None
        if day is not None:
            out.add(int(day))
    return out


_LANG_PRIORITY = {"-en.": 0, "-es.": 1, "-he.": 99}


def _file_priority(filepath: str) -> int:
    """Lower = preferred. Hebrew files are de-prioritized so EN wins for auto-publishing."""
    name = os.path.basename(filepath)
    for suffix, prio in _LANG_PRIORITY.items():
        if suffix in name:
            return prio
    return 50


def load_all_content() -> dict:
    """Load all day files. When multiple language versions exist for the same day,
    prefer EN over ES over HE (Hebrew is manually-posted-only and excluded from auto-pipeline).
    """
    candidates = {}  # day → list of (priority, filepath, data)
    blocked = do_not_publish_days()
    for f in sorted(glob.glob(os.path.join(CONTENT_DAYS_DIR, "*.json"))):
        try:
            data = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        day = data.get("day")
        if day is None:
            m = re.search(r"day(\d+)", os.path.basename(f))
            day = int(m.group(1)) if m else None
        if day is None:
            continue
        # Skip Hebrew files entirely — they're for manual posting only
        if "-he." in os.path.basename(f):
            continue
        if int(day) in blocked:
            continue  # do_not_publish: never selectable (publish.py, get_day, catch-up)
        candidates.setdefault(int(day), []).append((_file_priority(f), f, data))

    result = {}
    for day, items in candidates.items():
        items.sort(key=lambda t: (t[0], t[1]))  # lowest priority + alphabetical
        _, picked_f, picked_data = items[0]
        result[day] = {"file": picked_f, "data": picked_data}
    return dict(sorted(result.items()))


def get_day(day: int) -> Optional[dict]:
    return load_all_content().get(day)


def get_today_day(today: Optional[date] = None) -> Optional[int]:
    today = today or date.today()
    for day_num, entry in load_all_content().items():
        if entry["data"].get("date") == today.isoformat():
            return day_num
    return None


def _resolve_explicit_image(data: Optional[dict]) -> Optional[str]:
    """Prefer the explicit real-archive image_file declared in the day JSON.

    The real-photo campaign (PR #30) writes a repo-relative `image_file`
    (e.g. "content/images/one_convo_real.jpg") plus `image_source: real_archive`.
    Honor it so the publisher serves the real photo instead of falling back to
    the legacy AI-generated `day{N}_*_branded.png` glob.
    """
    if not data:
        return None
    rel = data.get("image_file")
    if not rel:
        return None
    path = rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    return path if os.path.isfile(path) else None


def find_image_path(day: int, data: Optional[dict] = None) -> Optional[str]:
    explicit = _resolve_explicit_image(data)
    if explicit:
        return explicit
    if not os.path.isdir(CONTENT_IMAGES_DIR):
        return None
    for pat in (f"day{day}_*.png", f"day{day}_*.jpg", f"day{day}_*.jpeg"):
        matches = sorted(glob.glob(os.path.join(CONTENT_IMAGES_DIR, pat)))
        if matches:
            return matches[0]
    return None


def find_image_url(day: int, data: Optional[dict] = None) -> Optional[str]:
    """Public URL for the day's image — required by Instagram Graph API."""
    if not IMAGE_BASE_URL:
        return None
    path = find_image_path(day, data)
    if not path:
        return None
    return f"{IMAGE_BASE_URL}/content/images/{os.path.basename(path)}"


def get_next_pending_day(content: dict, published_per_account: dict, account: str) -> Optional[int]:
    """Lowest day number that has not been successfully published to this account."""
    published = published_per_account.get(account, set())
    for day in content.keys():
        if day not in published:
            return day
    return None


def extract_text(day_data: dict, platform: str) -> Optional[str]:
    block = day_data.get(platform)
    if isinstance(block, dict):
        return block.get("text")
    if isinstance(block, str):
        return block
    return None


def days_with_image(content: dict) -> list:
    return [d for d in content if find_image_path(d) or find_carousel_paths(d)]


def find_carousel_paths(day: int) -> Optional[list]:
    """Return list of carousel slide paths if day's content has carousel field, else None."""
    entry = get_day(day) if isinstance(day, int) else None
    if not entry:
        return None
    return _carousel_paths_from_data(entry["data"])


def _carousel_paths_from_data(data: dict) -> Optional[list]:
    carousel = data.get("carousel")
    if not carousel:
        return None
    img_dir = carousel.get("image_dir", "")
    slides = carousel.get("slides", [])
    if not slides:
        return None
    paths = []
    for s in slides:
        path = os.path.join(CONTENT_IMAGES_DIR, img_dir, s) if img_dir else os.path.join(CONTENT_IMAGES_DIR, s)
        if not os.path.exists(path):
            return None
        paths.append(path)
    return paths


def find_carousel_urls(data: dict) -> Optional[list]:
    """Return list of public URLs for carousel slides."""
    if not IMAGE_BASE_URL:
        return None
    carousel = data.get("carousel")
    if not carousel:
        return None
    img_dir = carousel.get("image_dir", "")
    slides = carousel.get("slides", [])
    if not slides:
        return None
    base = f"{IMAGE_BASE_URL}/content/images"
    if img_dir:
        return [f"{base}/{img_dir}/{s}" for s in slides]
    return [f"{base}/{s}" for s in slides]


def get_carousel_paths_for_data(data: dict) -> Optional[list]:
    """Public: get carousel paths directly from day data dict."""
    return _carousel_paths_from_data(data)
