"""Days flagged `do_not_publish: true` (Alon decision 2026-12-12) must never be
selected by any day-selection path: approval email, direct publish, Publish Approved."""
import glob
import importlib.util
import json
import os
import re

import pytest

from publishers import content
from scripts import publish_approved

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


daily = _load_script("daily_email")


def _write(dirpath, day, lang="en", flagged=False, cat="viral_adapted"):
    d = {"day": day, "category": cat, "language": lang, "theme": f"t{day}",
         "image_file": "content/images/x.jpg"}
    if flagged:
        d["do_not_publish"] = True
        d["do_not_publish_reason"] = "Alon decision 2026-12-12"
    with open(os.path.join(dirpath, f"day{day}-{cat}-{lang}.json"), "w", encoding="utf-8") as f:
        json.dump(d, f)


@pytest.fixture
def bank(tmp_path, monkeypatch):
    days = tmp_path / "content" / "days"
    days.mkdir(parents=True)
    _write(days, 1, "en")
    _write(days, 2, "en", flagged=True)
    _write(days, 2, "es")            # sibling language NOT flagged: the day is still blocked
    _write(days, 3, "en")
    monkeypatch.setattr(content, "CONTENT_DAYS_DIR", str(days))
    monkeypatch.setattr(daily, "ROOT", str(tmp_path))
    return days


def test_flag_blocks_whole_day(bank):
    assert content.do_not_publish_days() == {2}


def test_load_all_content_and_get_day_skip_flagged(bank):
    assert list(content.load_all_content().keys()) == [1, 3]
    assert content.get_day(2) is None      # direct publish of a flagged day finds no content


def test_bank_days_excludes_flagged(bank):
    assert daily.bank_days() == [1, 3]


def test_pick_next_day_never_returns_flagged_day(bank, monkeypatch):
    monkeypatch.setattr(daily, "load_state", lambda: {})
    monkeypatch.setattr(daily, "get_published_days", lambda s, a: set())
    monkeypatch.setattr(daily.queue, "published_days", lambda: {1})   # 1 published; 2 is next numerically
    monkeypatch.setattr(daily.queue, "day_awaiting", lambda d: False)
    monkeypatch.setattr(daily, "find_image_path", lambda d, data: "x.jpg")
    monkeypatch.setattr(daily, "load_day_lang", lambda d, l: {})
    assert daily.pick_next_day() == 3


def test_pick_next_day_returns_none_when_only_flagged_remain(bank, monkeypatch):
    monkeypatch.setattr(daily, "load_state", lambda: {})
    monkeypatch.setattr(daily, "get_published_days", lambda s, a: set())
    monkeypatch.setattr(daily.queue, "published_days", lambda: {1, 3})
    monkeypatch.setattr(daily.queue, "day_awaiting", lambda d: False)
    monkeypatch.setattr(daily, "find_image_path", lambda d, data: "x.jpg")
    monkeypatch.setattr(daily, "load_day_lang", lambda d, l: {})
    assert daily.pick_next_day() is None


def test_publish_approved_skips_flagged_day(bank, monkeypatch, capsys):
    rows = [{"id": "a", "day": 2, "network": "facebook", "account": "uproductionevents",
             "caption": "x", "scheduled_date": "2020-01-01"},
            {"id": "b", "day": 3, "network": "facebook", "account": "uproductionevents",
             "caption": "x", "scheduled_date": "2020-01-01"}]
    published, marks = [], []
    monkeypatch.setattr(publish_approved.queue, "list_approved_unpublished", lambda: rows)
    monkeypatch.setattr(publish_approved, "_recover_linkedin_auth_failures", lambda c: 0)
    monkeypatch.setattr(publish_approved, "_retry_transient_failures", lambda: 0)
    monkeypatch.setattr(publish_approved, "_personal_published_today", lambda: {})
    monkeypatch.setattr(publish_approved, "publish_row",
                        lambda r, linkedin_target=None: published.append(r["day"]) or {"success": True, "post_id": "1"})
    monkeypatch.setattr(publish_approved.queue, "mark", lambda i, **f: marks.append((i, f)))
    monkeypatch.setattr("sys.argv", ["publish_approved.py"])
    publish_approved.main()
    assert published == [3]                              # flagged day 2 never published
    assert [m[0] for m in marks] == ["b"]                # and its row was left untouched
    assert "SKIP day2" in capsys.readouterr().out


def test_repo_flags_exactly_the_unpublished_viral_days():
    """Real bank: every viral_adapted file outside days 136-143 is flagged; 136-143 untouched."""
    viral = glob.glob(os.path.join(ROOT, "content", "days", "*viral_adapted*.json"))
    assert len(viral) == 231
    flagged, unflagged = set(), set()
    for f in viral:
        data = json.load(open(f, encoding="utf-8"))
        day = int(re.search(r"day(\d+)-", f).group(1))
        if data.get("do_not_publish") is True:
            assert data.get("do_not_publish_reason") == "Alon decision 2026-12-12"
            flagged.add(day)
        else:
            assert "do_not_publish" not in data
            unflagged.add(day)
    assert unflagged == set(range(136, 144))
    assert len(flagged) == 69 and not (flagged & unflagged)
    assert content.do_not_publish_days() == flagged
