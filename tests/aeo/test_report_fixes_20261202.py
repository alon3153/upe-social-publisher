"""02.12.2026: redirect-aware verify, source classification, recorded audits unlock updates."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import json
import aeo_intents as ai
import aeo_probe
import aeo_recommendations as rec

OLD = "https://upe.co.il/en/how-to-choose-global-corporate-event-conference-production-company/"
NEW = "https://upe.co.il/en/choosing-global-corporate-event-conference-production-company/"


def test_verify_repoints_redirected_intent(tmp_path):
    p = tmp_path / "intents.json"
    p.write_text(json.dumps({"intents": {"cmp": {"url": OLD, "live": True}}}))
    ai.verify("2026-12-02", path=str(p), opener=lambda u: 200, resolver=lambda u: NEW)
    e = json.loads(p.read_text())["intents"]["cmp"]
    assert e["url"] == NEW and e["redirected_from"] == OLD


def test_verify_keeps_url_when_no_redirect(tmp_path):
    p = tmp_path / "intents.json"
    p.write_text(json.dumps({"intents": {"x": {"url": NEW}}}))
    ai.verify("2026-12-02", path=str(p), opener=lambda u: 200, resolver=lambda u: NEW.rstrip("/"))
    e = json.loads(p.read_text())["intents"]["x"]
    assert e["url"] == NEW and "redirected_from" not in e


def test_classification_of_domains_cited_on_02_12():
    k = aeo_probe.citation_kind
    assert k("en.wikipedia.org") == "reference"
    assert k("maritz.com") == "competitor"
    assert k("overseasevents.co.il") == "competitor"
    assert k("dmc.travel") == "directory"
    assert k("eventex.com") == "awards"


def test_reference_is_never_an_outreach_target():
    items = []
    acts = [{"text": "draft pitch", "kind": "outreach_draft", "target_url": "https://en.wikipedia.org/wiki/X"}]
    assert rec.filter_actions(acts, items) == []


def test_recorded_audit_unlocks_update():
    url = "https://upe.co.il/en/israel-mice-event-production-agencies/"
    items = [{"url": url, "cooldown": False, "audit": {"completed_at": "2026-12-02", "update_required": True, "evidence": "no table"}}]
    acts = [{"text": "Add a comparison table", "kind": "update", "target_url": url}]
    assert rec.filter_actions(acts, items) == ["Add a comparison table"]
    # and an audited page is no longer re-proposed for audit
    assert rec.filter_actions([{"text": "observe", "kind": "observe", "target_url": url}],
                              [dict(items[0], audit={"completed_at": "2026-12-02"})]) == []
