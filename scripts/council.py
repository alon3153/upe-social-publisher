#!/usr/bin/env python3
"""
UPE Marketing Council — daily cross-channel audit + automatic improvement loop.

Runs every day in the background. Pipeline:
  1. PULL    real results from every channel (Metricool: IG/FB/TikTok/LI/YT)
             + previous period for trend.
  2. SCORE   deterministic scorecard vs KPI targets (kpi_targets.json):
             impressions growth, engagement rate, reach, cadence, 10-leads/mo.
  3. REVIEW  a multi-lens Claude council (with live web_search for what's working
             RIGHT NOW in B2B/MICE organic growth) returns: what worked / failed,
             SAFE auto-fixes, gated recommendations, and a follower-growth plan.
  4. APPLY   safe auto-fixes automatically (content angles/cadence directives →
             state/council_directives.json, consumed by the next content run).
             Anything touching live publishing / spend / client-facing copy stays
             GATED for Alon's approval (iron rule: review ALL content before publish).
  5. REPORT  write reports/council/YYYY-MM-DD.md + email Alon an RTL Hebrew digest.

Failed delivery or persistence must be visible to the scheduler.

Usage:
  python3 scripts/council.py                 # full run, save report, no email
  python3 scripts/council.py --send-email    # explicit report delivery
  python3 scripts/council.py --dry-run       # no email, no file writes, print report
  python3 scripts/council.py --no-llm        # scorecard only (skip Claude) — cheap smoke test
"""
import os, sys, json, re, argparse, datetime, urllib.request, urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import metricool_analytics as ma
import leads_source
import seo_geo_source
import site_inventory
import council_source_evidence

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("COUNCIL_MODEL") or "claude-sonnet-4-6"
TARGETS = json.loads((ROOT / "scripts" / "kpi_targets.json").read_text())
REPORT_DIR = ROOT / "reports" / "council"
METRICS_DIR = ROOT / "reports" / "metrics"
STATE_DIR = ROOT / "state"
DIRECTIVES = STATE_DIR / "council_directives.json"
MIN_GROWTH_BASE_IMPRESSIONS = 100  # below this, week-over-week % is not comparable

AEO_ENGINE_NAMES = {"chatgpt": "ChatGPT", "gemini": "Gemini", "claude": "Claude"}


def _today():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d")


def digital_attributed_leads(leads, digital_sources):
    """Count website and other non-ambiguous digital LeadSource values.

    The scorecard labels this component "Website leads (not paid)". Ambiguous
    defaults, including Advertisement when Salesforce did not mark it paid, are
    excluded. This is source attribution, not a conversion rate."""
    by_source = (leads or {}).get("by_source") or {}
    wanted = {s.lower() for s in digital_sources}
    ambiguous = {s.lower() for s in (leads or {}).get("ambiguous_sources", [])}
    return sum(n for src, n in by_source.items() if str(src).lower() in wanted
               and str(src).lower() not in ambiguous)


def _day(value):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        datetime.date.fromisoformat(value[:10])
    except ValueError:
        return None
    return value[:10]


def _lead_window(leads, snapshot_date):
    """Salesforce LAST_N_DAYS is inclusive of the snapshot date."""
    end = _day(snapshot_date)
    days = (leads or {}).get("period_days")
    if not end or isinstance(days, bool) or not isinstance(days, int) or days < 1:
        return None, None
    start = (datetime.date.fromisoformat(end) - datetime.timedelta(days=days - 1)).isoformat()
    return start, end


def weighted_score(components, weights):
    """Deterministic 0-100. components[k] is a fraction-of-target in [0,1] or None
    (unavailable). Unavailable components are dropped and their weight is renormalized
    over what IS available, so a missing data source lowers confidence, not the score."""
    avail = {k: max(0.0, min(1.0, v)) for k, v in components.items() if v is not None}
    wsum = sum(weights[k] for k in avail)
    if not wsum:
        return 0
    return round(sum(weights[k] * avail[k] for k in avail) / wsum * 100)


# ---------------------------------------------------------------- scorecard ----
def build_scorecard(cur, prev, leads, seo_geo=None):
    """Deterministic weighted 0-100 scorecard. cur/prev are snapshot dicts.

    Five scored components (qualified_leads, digital_leads, organic, aeo,
    social_presence) feed weighted_score(). Engagement and impressions-growth
    move to context_rows (informational, not scored). Keeps rows/passed/total
    for backward compat (rows = scored_rows + context_rows; passed/total count
    scored_rows only)."""
    leads = leads or {}
    t = TARGETS["effectiveness_targets"]
    W = TARGETS["scorecard_weights"]
    org_t = TARGETS["organic_targets"]
    lead_target = TARGETS["primary_kpi"]["qualified_leads_per_month"]
    ct, pt = cur["totals"], prev["totals"]
    scored, context, warnings = [], [], []

    def row(bucket, label, value, target, ok, unit="", window_from=None, window_to=None,
            snapshot_date=None, **fields):
        item = {"metric": label, "value": value, "target": target, "unit": unit,
                "status": "—" if ok is None else ("✅" if ok else "❌"),
                "window_from": window_from, "window_to": window_to,
                "snapshot_date": snapshot_date}
        item.update(fields)
        bucket.append(item)

    comp = {}
    snap = _day(cur.get("generated_at"))
    social_from, social_to = _day(cur.get("period_start")), _day(cur.get("period_end"))
    lead_from, lead_to = _lead_window(leads, snap)
    seo_snap = week_from = week_to = month_from = month_to = None
    if seo_geo and seo_geo.get("ok"):
        seo_snap = _day(seo_geo.get("gsc_generated_at") or seo_geo.get("generated_at"))
        week_from, week_to = seo_geo_source.measurement_window(seo_geo, "weekly")
        month_from, month_to = seo_geo_source.measurement_window(seo_geo, "current")

    # 1) qualified leads (scored)
    if leads.get("ok"):
        ql = leads.get("qualified_leads") or 0
        comp["qualified_leads"] = ql / lead_target if lead_target else None
        row(scored, "לידים לפי ההגדרה התפעולית (30 ימים)", ql, lead_target, ql >= lead_target,
            window_from=lead_from, window_to=lead_to, snapshot_date=snap)
        if leads.get("definition"):
            warnings.append("ספירת הלידים כוללת הזדמנויות ופניות טופס שלא סומנו כלא מתאימות; אינה הוכחה שכל פנייה הוסמכה במכירות.")
    else:
        comp["qualified_leads"] = None
        row(scored, "לידים/חודש", "לא נמדד", lead_target, None,
            window_from=lead_from, window_to=lead_to, snapshot_date=snap)

    # 2) Website leads (not paid). The weight key stays digital_leads; the 26.09
    # count is Web + Google Organic. Paid-marked sources are not this number.
    dig_target = max(1, round(lead_target * 0.3))
    if leads.get("ok"):
        dl = digital_attributed_leads(leads, TARGETS["digital_lead_sources"])
        comp["digital_leads"] = dl / dig_target
        row(scored, "Website leads (not paid)", dl, dig_target, dl >= dig_target,
            window_from=lead_from, window_to=lead_to, snapshot_date=snap)
    else:
        comp["digital_leads"] = None
        row(scored, "Website leads (not paid)", "לא נמדד", dig_target, None,
            window_from=lead_from, window_to=lead_to, snapshot_date=snap)

    # 3) organic — scored 7-day clicks, plus tracked top3 when the keyword list exists.
    # The all-query top3 count and the 28-day weekly average are context only.
    if seo_geo and seo_geo.get("ok"):
        clicks = seo_geo.get("weekly_clicks")
        parts = seo_geo_source.split_top3(seo_geo)
        top3 = parts["tracked"]
        all_queries = parts["all_queries"]
        avg_28 = seo_geo_source.weekly_average_28d(seo_geo)
        clicks_frac = (min(1.0, clicks / org_t["weekly_clicks_min"])
                       if isinstance(clicks, (int, float)) and not isinstance(clicks, bool) else None)
        top3_frac = (min(1.0, top3 / org_t["top3_keywords_min"])
                     if isinstance(top3, (int, float)) and not isinstance(top3, bool) else None)
        # Missing tracked keywords must not be filled with the all-query count, and
        # must not drop organic out of the weighted score (that would raise it).
        if clicks_frac is None and top3_frac is None:
            comp["organic"] = None
        elif top3_frac is None:
            comp["organic"] = clicks_frac
        elif clicks_frac is None:
            comp["organic"] = top3_frac
        else:
            comp["organic"] = (clicks_frac + top3_frac) / 2
        row(scored, "קליקים אורגניים/שבוע", clicks if clicks_frac is not None else "לא נמדד",
            org_t["weekly_clicks_min"],
            clicks >= org_t["weekly_clicks_min"] if clicks_frac is not None else None,
            window_from=week_from, window_to=week_to, snapshot_date=seo_snap,
            weekly_avg_28d=avg_28)
        row(context, "ממוצע קליקים שבועי מ-28 יום (מידע)",
            avg_28 if avg_28 is not None else "לא נמדד", org_t["weekly_clicks_min"], None,
            window_from=month_from, window_to=month_to, snapshot_date=seo_snap)
        row(scored, "מונחי מעקב ב-Top-3", top3 if top3 is not None else "לא נמדד",
            org_t["top3_keywords_min"],
            top3 >= org_t["top3_keywords_min"] if top3 is not None else None,
            window_from=month_from, window_to=month_to, snapshot_date=seo_snap,
            tracked_terms=parts["matched"])
        row(context, "מונחי Top-3 בכל השאילתות (מידע)",
            all_queries if all_queries is not None else "לא נמדד", None, None,
            window_from=month_from, window_to=month_to, snapshot_date=seo_snap)
        if top3 is None:
            shown = all_queries if all_queries is not None else "לא ידוע"
            if clicks_frac is not None:
                organic_note = "הציון האורגני משתמש בקליקים של 7 הימים בלבד."
            else:
                organic_note = "קליקים של 7 הימים גם הם לא נמדדו, ולכן הרכיב האורגני אינו בציון."
            warnings.append(
                "מונחי Top-3 מכל שאילתות Search Console (" + str(shown) + ") אינם נכנסים לציון, "
                "כולל שאלות ארוכות עם 0 קליקים. הספירה לציון היא רק רשימת מילות המפתח של "
                "Organic SEO Weekly, והרשימה אינה במאגר הזה. " + organic_note)
    else:
        comp["organic"] = None
        row(scored, "אורגני (GSC)", "לא נמדד", org_t["weekly_clicks_min"], None,
            window_from=None, window_to=None, snapshot_date=seo_snap)

    # 4) AEO — engines checked, not mentions. Mention rate is context only.
    evidence = (seo_geo or {}).get("aeo_engine_evidence") if seo_geo else None
    evidence_date = _day(evidence.get("date")) if isinstance(evidence, dict) else None
    engines_known = (isinstance(evidence, dict) and isinstance(evidence.get("measured_engines"), int)
                     and not isinstance(evidence.get("measured_engines"), bool))
    if seo_geo and seo_geo.get("ok") and (engines_known or seo_geo.get("aeo_cited_engines") is not None):
        checked = evidence["measured_engines"] if engines_known else (seo_geo.get("aeo_cited_engines") or 0)
        # Snapshots written before the Mon/Wed/Fri gate have no expected_engines
        # and still mean "all three". A skipped_schedule day lowers the target
        # to the engines that were supposed to run, so ChatGPT's day off is not a miss.
        expected_engines = 3
        declared = evidence.get("expected_engines") if isinstance(evidence, dict) else None
        if isinstance(declared, int) and not isinstance(declared, bool) and declared > 0:
            expected_engines = declared
        comp["aeo"] = min(1.0, checked / expected_engines)
        failed = (evidence.get("failed_engines") or {}) if isinstance(evidence, dict) else {}
        engine_note = " · ".join(f"{AEO_ENGINE_NAMES.get(n, n)}: {why}" for n, why in failed.items())
        row(scored, "מנועי AI שנבדקו (לא אזכורים)", checked, expected_engines,
            checked >= expected_engines,
            window_from=evidence_date or seo_snap, window_to=evidence_date or seo_snap,
            snapshot_date=evidence_date or seo_snap,
            failed_engines=failed, note=(engine_note + " — נדרש אלון") if failed else "")
        if failed:
            warnings.append("מנועי AI שלא נמדדו הם תקלת חשבון/מפתח, לא פער שיווקי (" + engine_note +
                            "). מנוע שנמדד עם 0 ציטוטים מופיע כנמדד.")
    else:
        comp["aeo"] = None
        row(scored, "מנועי AI שנבדקו (לא אזכורים)", "לא נמדד", 3, None,
            window_from=evidence_date or seo_snap, window_to=evidence_date or seo_snap,
            snapshot_date=evidence_date or seo_snap)
    if evidence_date:
        mention = council_source_evidence.unbranded_mention_rates(date=evidence_date)
        if mention:
            detail = ", ".join(f"{name} {rate}" for name, rate in mention["by_engine"].items())
            row(context, "שיעור אזכור לא-ממותג (מידע)", mention["pooled_pct"], None, None, "%",
                window_from=mention["date"], window_to=mention["date"], snapshot_date=mention["date"],
                by_engine=mention["by_engine"], engines_detail=detail)
    if seo_geo and seo_geo.get("aeo_engine_evidence"):
        ev = seo_geo["aeo_engine_evidence"]
        note = ("מדידת מנועי AI מתאריך " + str(ev.get("date", "לא זמין")) +
                ": ציטוטי כתובת או תווית דומיין ממקור חיפוש, בשאלות לא ממותגות; אינה מדידת מקום ראשון.")
        skipped = ev.get("skipped_schedule") or []
        if skipped:
            note += " ChatGPT not scheduled (skipped_schedule) — לא תקלה."
        warnings.append(note)
    if seo_geo and seo_geo.get("aeo_cited_questions") is not None:
        row(context, "שאלות עם ציטוט במנוע Perplexity (מדידה נפרדת)",
            seo_geo["aeo_cited_questions"], seo_geo.get("aeo_measured_questions"), None,
            window_from=seo_snap, window_to=seo_snap, snapshot_date=seo_snap)

    # Product-search prominence is display only. It does not enter comp["aeo"]
    # (the 15-point engines-checked component) or the weighted headline.
    ps_target = TARGETS["aeo_targets"]["per_dimension_min"]["product_search"]
    ps_entry = council_source_evidence.latest_product_search()
    ps_label = f"ציון בולטות AI (יעד {ps_target})"
    if ps_entry:
        row(context, ps_label, council_source_evidence.format_product_search(ps_entry),
            ps_target, None, window_from=ps_entry["date"], window_to=ps_entry["date"],
            snapshot_date=ps_entry["date"], product_search=ps_entry["scores"],
            product_search_source=ps_entry.get("product_search_source") or ps_entry.get("source"))
    else:
        row(context, ps_label, council_source_evidence.PRODUCT_SEARCH_MISSING, ps_target, None,
            window_from=None, window_to=None, snapshot_date=None)

    # 5) social presence floor (scored) — cadence met, NOT growth
    posts_week = round(ct["posts"] / (cur["period_days"] / 7.0), 1) if cur["period_days"] else 0
    floor_ok = posts_week >= t["posts_per_week_min"]
    comp["social_presence"] = 1.0 if floor_ok else min(1.0, posts_week / t["posts_per_week_min"])
    row(scored, "נוכחות סושיאל (רצפה)", posts_week, t["posts_per_week_min"], floor_ok,
        window_from=social_from, window_to=social_to, snapshot_date=snap)

    # CONTEXT (not scored): engagement + impressions growth
    # 14.11.2026: prior week 76 impressions → one 52k TikTok post read as "+70167% ✅".
    # A % change on a near-zero base is noise, not growth.
    prev_imp = pt.get("impressions") or 0
    small_base = prev_imp < MIN_GROWTH_BASE_IMPRESSIONS
    imp_growth = None if small_base else round((ct["impressions"] - prev_imp) / prev_imp * 100, 1)
    if cur.get("unavailable_networks") or prev.get("unavailable_networks"):
        row(context, "צמיחת חשיפות", "נתונים חלקיים", t["weekly_impressions_growth_pct"], False,
            window_from=social_from, window_to=social_to, snapshot_date=snap)
    elif small_base:
        row(context, "צמיחת חשיפות", "בסיס קטן מדי — לא בר השוואה", t["weekly_impressions_growth_pct"],
            None, window_from=social_from, window_to=social_to, snapshot_date=snap,
            previous_impressions=prev_imp)
    else:
        row(context, "צמיחת חשיפות", imp_growth, t["weekly_impressions_growth_pct"],
            imp_growth >= t["weekly_impressions_growth_pct"], "%",
            window_from=social_from, window_to=social_to, snapshot_date=snap)
    row(context, "Engagement rate", ct["engagement_rate_pct"], t["min_avg_engagement_rate_pct"],
        ct["engagement_rate_pct"] >= t["min_avg_engagement_rate_pct"], "%",
        window_from=social_from, window_to=social_to, snapshot_date=snap)
    row(context, "חשיפות (תקופה)", ct["impressions"], "↑", ct["impressions"] > 0,
        window_from=social_from, window_to=social_to, snapshot_date=snap)

    # Snapshot age (context): the council scored a 19-day-old GSC snapshot on
    # 05.09.2026 without saying so — one 403 property had killed the weekly job.
    if seo_geo and seo_geo.get("ok") and (seo_geo.get("gsc_generated_at") or seo_geo.get("generated_at")):
        try:
            stamp = seo_geo.get("gsc_generated_at") or seo_geo["generated_at"]
            age = (datetime.date.today() - datetime.date.fromisoformat(stamp[:10])).days
            row(context, "עדכניות snapshot אורגני (ימים)", age, "≤8", age <= 8,
                window_from=seo_snap, window_to=seo_snap, snapshot_date=seo_snap)
        except Exception:
            pass

    # attribution note (kept from old scorecard) as a context row
    if leads.get("ok") and leads.get("dominant_source"):
        if leads.get("attribution_gap"):
            row(context, "ייחוס לידים", "לא-מיוחס", "מקור אמיתי", False,
                window_from=lead_from, window_to=lead_to, snapshot_date=snap)
        else:
            row(context, f"חלק מקור הלידים ({leads['dominant_source']})",
                leads.get("dominant_share_pct", 0), "הקשר בלבד", None, "%",
                window_from=lead_from, window_to=lead_to, snapshot_date=snap)

    weighted = weighted_score(comp, W)
    # Leads are the PRIMARY definition of winning (55% of intended weight). If BOTH
    # lead components are unavailable (Salesforce dark), the headline cannot honestly
    # read as a "winning" score no matter how the floor renormalizes — cap it so a
    # data outage never emails Alon a false green. (final review 2026-08-02)
    if comp.get("qualified_leads") is None and comp.get("digital_leads") is None:
        weighted = min(weighted, 40)
    passed = sum(1 for r in scored if r["status"] == "✅")
    coverage = sum(W[k] for k, v in comp.items() if v is not None)
    if coverage < sum(W.values()):
        warnings.append(f"הציון חלקי: כיסוי {coverage}% ממשקל המדדים; נתון חסר אינו אפס או הצלחה.")
    return {"rows": scored + context, "scored_rows": scored, "context_rows": context,
            "coverage_percent": coverage, "warnings": warnings,
            "components": comp, "weighted": weighted,
            "passed": passed, "total": len(scored),
            "impressions_growth_pct": imp_growth, "posts_per_week": posts_week,
            "lead_attribution": {"by_source": leads.get("by_source", {}),
                                 "dominant_source": leads.get("dominant_source"),
                                 "dominant_share_pct": leads.get("dominant_share_pct", 0),
                                 "attribution_gap": leads.get("attribution_gap", False),
                                 "note": leads.get("attribution_note", "")}}


# ---------------------------------------------------------------- the council --
import council_evidence
from html import escape
from council_html import normalize_directions
import aeo_recommendations


COUNCIL_PROMPT = """You are the UPE Marketing Council — a panel of senior B2B/MICE growth strategists
auditing Uproduction Events' organic digital marketing. UPE is a B2B corporate-event production &
incentive-travel company (Israel-based, global ops). Audience = decision-makers (CMO/HR/CEO/event
leads) at companies in Israel and Europe that run events/conferences needing a production company
or local supplier.

GOALS (scored deterministically — do not invent your own overall number; the headline score
is computed from business outcomes, your "overall" is an advisory second opinion):
- PRIMARY: 10 real NEW qualified leads/month, of which >=3 are website leads (not paid).
  This component is website LeadSource values, not paid-ads results. This is what winning means.
- SECONDARY: Google-organic momentum uses last-7-days clicks plus tracked Top-3 keywords from
  the Organic SEO Weekly list. The all-query Top-3 count and the 28-day weekly click average
  are context only and do not enter the score.
- "מנועי AI שנבדקו" counts engines checked, not mentions. Unbranded mention rate is context only.
- CONTEXT ONLY — engagement/impressions are CONTEXT, not goals. A low engagement rate on
  Israeli-B2B social is EXPECTED and must NOT dominate your assessment or the overall score.
- Follower growth is exploratory context. There is no evidenced forecast, timetable or path to 500,000 followers. Propose measurable small experiments, not promises.

IMPROVEMENT POLICY:
- Canonical company facts ONLY: founded 2010; 1,500+ events; 130+ destinations;
  25,000+ participants. Never use 200+ events or 20+ destinations.
- Never change KPI targets/weights to improve the score. Rank work by closing actual
  failed scored metrics (qualified leads and organic clicks), before follower growth.
- At most FIVE recommendations. Each must include action_key (stable English slug,
  reuse for the same initiative), owner, success_metric, and evidence from input data.
  Reuse existing initiatives below; don't restart the same work under a new title.
- Separate a directive saved for later from a change actually applied to a website.
  No ranking/lead uplift guarantees, invented multipliers, or unverified benchmarks.
- Networks with ok=false have UNKNOWN activity, never zero. Do not change their
  cadence. Unreliable ER is not evidence for channel allocation. Attribute period
  changes per network; lifetime post statistics are NOT in-period traffic.
- Prepare drafts and technical patches for existing pages; keep publication gated.

HARD CONSTRAINTS (UPE iron rules) — respect these when classifying actions:
- Nothing publishes without human approval; all client-facing content is reviewed first.
- So: action.category "safe_auto" = ONLY content angles, hashtag/topic strategy, posting-cadence
  guidance, or analytics/SEO-technical notes that feed the (already approval-gated) content pipeline.
  Anything that publishes, spends money, or is client-facing copy = category "gated".

Here is this period's real data (Metricool). Note caveats: some networks under-report impressions
(FB engagement_rate flagged unreliable; TikTok reports reach not impressions).
METHODOLOGY CAVEAT — impressions growth: post metrics are LIFETIME values bucketed by publish date
(current 7d window vs the 7d before it). A single viral post rolling out of the current window
produces a mechanical cliff in "growth" that is NOT a real audience collapse. Before declaring a
systemic crash, check whether most of the delta comes from one network / one top post (typically
YouTube) and say so explicitly in the verdict.

EXISTING SITE ASSETS (LIVE on upe.co.il — treat as GROUND TRUTH):
{site_inventory}
CRITICAL: every page listed above already EXISTS. Do NOT recommend "create/build/write" a page,
service, Brand Hub, llms.txt, or FAQ that is already in this inventory — that produces a DUPLICATE
that splits ranking signal and pushes the original further from Top-3 (a hard UPE anti-pattern).
Existing pages are not evidence of missing H1/title/schema/word count. Do not recommend a rewrite,
fixed word quota or generic batch of 20 links. Read the recorded page audits and shipment dates.
On-site changes require target_url and a recorded open issue with update_required=true and evidence.
Completed audits and shipped fixes must not be proposed again. Never guess cooldown dates.
If inventory is unavailable (ok=false), verify the inventory first; do not suggest new pages.

DATA:
{data}

DETERMINISTIC SCORECARD:
{scorecard}

MEASUREMENT AND EVIDENCE:
- verdict_summary, what_worked and what_failed are derived by code from scorecard rows; do not add causal explanations to them.
- Recommendations are candidates, each requiring an evidence OBJECT with metric, value, target exactly matching one measured scorecard row. Do not invent data in evidence prose.
- Lead source shares are distribution, NOT conversion rates. 3 Web leads out of 9 is a 33% share,
  with no visitor denominator. Web does not prove Google Organic origin or channel profitability.
  Reclassifying an existing lead never increases the total lead count. Google alone does not distinguish paid traffic from Google Organic.
- Qualified leads use the reported operational CRM definition; do not assert independently verified
  qualification or predict that an SEO edit will close a missing lead.
- GSC impressions are this site's impressions in the stated period, NOT monthly market searches.
- AI citation counts refer to probe questions and named provider(s), NOT distinct AI engines.
- Current/previous post metrics are lifetime counts. A top post present in the current snapshot
  has not rolled out of it. Do not invent causality for period differences.
- Algorithm preferences, posting-time claims and benchmarks need an exact evidence_url from actual
  web-search results. If unsupported, omit the claim and propose an explicitly labelled experiment.
- Approval IDs identify initiatives; a script/playbook is not a finished video or publication approval.
- Stored directives and saved cadence are pending instructions. Do not claim execution, enforcement
  across all publishers, or a repaired website without an execution receipt.

channel_cadence is MANDATORY and is a safe_auto-class decision (posting-cadence guidance): for EVERY
network above, set the max posts/week the approval-gated pipeline should schedule, based on the
measured data (integers 0-14). Treat saved caps as proposed guidance until a publisher receipt confirms enforcement —
an over-posted weak network (e.g. Facebook) should get a LOW cap.

Use web_search to find what is working RIGHT NOW (2026) for B2B/MICE organic growth and for the
specific networks where UPE is weakest. Be concrete and brutally honest about the weak numbers.

Be concise to stay within limits: MAX 6 items per list, each item ≤ 2 sentences. Output ONLY the
json — no preamble, no prose after it.

Return ONE json object (and nothing after it) in a ```json fenced block, all human-facing strings
in HEBREW, with EXACTLY these keys:
{{
  "verdict_summary": "2-4 sentence honest verdict in Hebrew",
  "scores": {{"instagram": 0-100, "facebook": 0-100, "tiktok": 0-100, "linkedin": 0-100, "youtube": 0-100, "google_organic_geo": 0-100, "overall": 0-100}},
  "what_worked": ["..."],
  "what_failed": ["..."],
  "auto_fixes": [{{"category": "safe_auto", "action": "Hebrew proposed experiment", "detail": "proposal only; no causal claim", "channel": "instagram|...", "evidence": {{"metric": "exact scorecard row label", "value": "exact measured value with original JSON type", "target": "exact existing target with original JSON type"}}}}],
  "channel_cadence": {{"facebook": {{"max_posts_per_week": 2, "reason": "Hebrew"}}, "instagram": {{"max_posts_per_week": 7, "reason": "Hebrew"}}, "linkedin": {{"max_posts_per_week": 3, "reason": "Hebrew"}}, "tiktok": {{"max_posts_per_week": 3, "reason": "Hebrew"}}, "youtube": {{"max_posts_per_week": 2, "reason": "Hebrew"}}}},
  "recommendations": [{{"category": "gated", "priority": "P0|P1|P2", "action_key": "stable-existing-id-or-slug", "owner": "executor drafts; Alon approves", "success_metric": "metric baseline, target and review window", "evidence": {{"metric": "exact scorecard row label", "value": "exact measured value with original JSON type", "target": "exact existing target with original JSON type"}}, "evidence_url": "exact retrieved source URL if external", "target_url": "existing site URL for on-site work", "action": "Hebrew", "expected_impact": "Hebrew", "channel": "..."}}],
  "follower_growth_plan": ["small measurable Hebrew experiments; no follower forecasts"],
  "leads_actions": ["concrete Hebrew steps to hit 10 qualified leads/month, ordered"]
}}"""


def run_council(cur, prev, scorecard, inventory=None):
    if not API_KEY:
        return {"error": "ANTHROPIC_API_KEY not set"}
    inv = inventory if inventory is not None else {"ok": False, "reason": "not fetched"}
    blog_hint = inv.get("blog_article_count", 100) if inv.get("ok") else 100
    prompt = COUNCIL_PROMPT.format(
        data=json.dumps({"current": cur, "previous_totals": prev["totals"], "previous_networks": prev.get("networks", {})}, ensure_ascii=False),
        scorecard=json.dumps(scorecard, ensure_ascii=False),
        site_inventory=json.dumps(inv, ensure_ascii=False),
        blog_hint=blog_hint)
    try:
        backlog = json.loads((STATE_DIR / "initiatives.json").read_text())
        active = [{k: it.get(k) for k in ("id", "action_key", "title", "channel", "status", "revisions")}
                  for it in backlog.values() if it.get("status") in ("todo", "in_progress", "awaiting_approval")]
    except (OSError, ValueError, AttributeError):
        active = []
    evidence_state = council_evidence.load_state()
    shipped = aeo_recommendations.inventory(today=_today())
    prompt += "\nVERIFIED PAGE AUDITS:\n" + json.dumps(evidence_state, ensure_ascii=False)
    prompt += "\nEXACT SHIPMENT STATE:\n" + json.dumps(shipped, ensure_ascii=False)
    prompt += "\nEXISTING INITIATIVES (reuse action_key or id):\n" + json.dumps(active, ensure_ascii=False)
    body = {
        "model": MODEL,
        "max_tokens": 16000,
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}],
        "messages": [{"role": "user", "content": prompt}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode(),
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            resp = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"error": f"anthropic {e.code}: {e.read().decode()[:300]}"}
    except Exception as e:
        return {"error": f"anthropic {e}"}
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    parsed = _extract_json(text)
    if parsed:
        parsed.pop("verified_source_urls", None)  # provenance is assigned from provider citations only
        parsed["recommendations"] = parsed.get("recommendations", [])[:5]
        raw_cadence = parsed.get("channel_cadence") or {}
        parsed["channel_cadence"] = {n: c for n, c in raw_cadence.items()
                                     if cur.get("networks", {}).get(n, {}).get("ok") is not False}
        source_urls = {c.get('url') for block in resp.get('content', [])
                       for c in block.get('citations', []) if c.get('url')}
        completed_keys = [it.get('action_key') or it.get('id') for it in backlog.values()
                          if it.get('status') in ('done', 'completed', 'published')] if 'backlog' in locals() and isinstance(backlog, dict) else []
        return council_evidence.sanitize(parsed, state=evidence_state, shipped=shipped,
                                         completed_keys=completed_keys, source_urls=source_urls, scorecard=scorecard)
    sys.stderr.write(f"[council] parse fail. stop_reason={resp.get('stop_reason')} "
                     f"len={len(text)}\n--- tail ---\n{text[-1500:]}\n")
    return {"error": "could not parse council JSON", "raw": text[:800]}


_INVALID_ESCAPE = re.compile(r'\\(?!["\\/bfnrtu])')
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def _repair_json(blob):
    """Repair the JSON quirks Claude actually emits, then re-parse.

    Real failure, 24.07 + 26.07.2026: the council answered correctly and in full
    (stop_reason=end_turn, ~10.3k chars) but wrote Hebrew quotes as \\' inside
    strings — e.g. \\'האם יש לך קולגה...\\'. \\' is NOT a valid JSON escape
    (JSON allows only \\" \\\\ \\/ \\b \\f \\n \\r \\t \\uXXXX), so json.loads
    rejected the whole document and Alon got 'ציון —/100' with an empty verdict
    on an otherwise perfect run. Two wasted council days, no signal that
    anything had broken.

    Strips stray backslashes before non-escape characters and trailing commas.
    Returns None if it still will not parse."""
    try:
        return json.loads(_TRAILING_COMMA.sub(r"\1", _INVALID_ESCAPE.sub("", blob)))
    except json.JSONDecodeError:
        return None


def _extract_json(text):
    """Find the council's JSON. With web_search in the loop the reply is several
    text blocks and may contain interim/partial fenced blocks — the real answer
    is the LAST parseable one, so try fenced candidates last-first, then raw.
    Each candidate gets a strict parse first, then a repair pass."""
    candidates = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(.*?)```", text, re.S)]
    for c in reversed(candidates) if candidates else []:
        s, e = c.find("{"), c.rfind("}")
        if s != -1 and e != -1:
            blob = c[s:e + 1]
            try:
                return json.loads(blob)
            except json.JSONDecodeError:
                repaired = _repair_json(blob)
                if repaired is not None:
                    sys.stderr.write("[council] recovered fenced JSON via repair pass\n")
                    return repaired
    s, e = text.find("{"), text.rfind("}")
    if s == -1 or e == -1:
        return None
    blob = text[s:e + 1]
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        repaired = _repair_json(blob)
        if repaired is not None:
            sys.stderr.write("[council] recovered raw JSON via repair pass\n")
        return repaired


# --------------------------------------------------------------- apply fixes ---
CADENCE_NETWORKS = ("facebook", "instagram", "linkedin", "tiktok", "youtube")


def validate_cadence(raw):
    """Clamp the council's channel_cadence to known networks / sane ints (0-14).
    Anything malformed is dropped — a missing cap fails open downstream."""
    out = {}
    for net, cfg in (raw or {}).items():
        if net not in CADENCE_NETWORKS or not isinstance(cfg, dict):
            continue
        cap = cfg.get("max_posts_per_week")
        if isinstance(cap, bool) or not isinstance(cap, (int, float)):
            continue
        out[net] = {"max_posts_per_week": max(0, min(14, int(cap))),
                    "reason": str(cfg.get("reason", ""))[:200]}
    return out


def _previous_directives():
    try:
        value = json.loads(DIRECTIVES.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def apply_auto_fixes(verdict, dry_run):
    """Write safe auto-fix directives for the next content-generation run to consume.
    Does NOT publish — respects the approval gate. Returns (applied_fixes, cadence)."""
    if verdict.get("error"):
        return [], validate_cadence(_previous_directives().get("channel_cadence"))
    verdict["directive_save_status"] = "planned" if dry_run else "saved"
    fixes = [f for f in verdict.get("auto_fixes", []) if f.get("category") == "safe_auto"]
    cadence = validate_cadence(verdict.get("channel_cadence"))
    # Preserve omitted networks on partial responses, including failed data sources.
    previous = validate_cadence(_previous_directives().get("channel_cadence"))
    cadence = {**previous, **cadence}
    if (not fixes and not cadence) or dry_run:
        return fixes, cadence
    scores = verdict.get("scores", {})
    channel_priority = sorted((n for n in CADENCE_NETWORKS if n in scores),
                              key=lambda n: scores[n], reverse=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"updated_at": _today(),
               "source": "daily-council",
               "directives": fixes,
               # consumed by upe_council_directives.py (Mac bridge) → Metricool publisher caps
               "channel_cadence": cadence,
               "channel_priority": channel_priority,
               "channel_plan_basis": [f"{n}: {c['reason']}" for n, c in cadence.items() if c.get("reason")],
               "follower_growth_plan": verdict.get("follower_growth_plan", []),
               "leads_actions": verdict.get("leads_actions", [])}
    DIRECTIVES.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return fixes, cadence


# ------------------------------------------------------------------- report ----
def render_html(cur, scorecard, verdict, applied, cadence=None, report_date=None):
    d = report_date or _today()
    display_date = datetime.date.fromisoformat(d).strftime("%d.%m.%Y")
    verdict = council_evidence.sanitize(verdict, scorecard=scorecard)
    applied = council_evidence.sanitize({"auto_fixes": applied}, scorecard=scorecard, source_urls=verdict.get("verified_source_urls", ()))["auto_fixes"]
    cadence = council_evidence.sanitize({"channel_cadence": cadence or {}}, scorecard=scorecard)["channel_cadence"]
    sc = verdict.get("scores", {})
    def cell(value, unit=''):
        numeric = ((isinstance(value, (int, float)) and not isinstance(value, bool))
                   or bool(re.fullmatch(r'[≤≥<>]?\s*[\d.,]+%?', str(value))))
        direction = 'ltr' if numeric else 'rtl'
        return f"<td dir='{direction}'>{escape(str(value))}{escape(str(unit))}</td>"
    def chips(items):
        return "".join(f"<li>{escape(str(x))}</li>" for x in items) or "<li>—</li>"
    net_names = {"instagram": "אינסטגרם", "facebook": "פייסבוק", "linkedin": "לינקדאין", "tiktok": "טיקטוק", "youtube": "יוטיוב"}
    net_rows = ""
    for net, s in cur["networks"].items():
        label = escape(str(net_names.get(net, net)))
        if s.get("ok") is False:
            net_rows += f"<tr><td>{label}</td><td colspan='6'>נתונים לא זמינים — נדרשת בדיקת חיבור</td></tr>"
            continue
        reach_td = "<td>לא זמין</td>" if s.get("reach") is None else f"<td dir='ltr'>{s['reach']:,}</td>"
        cav = " <span dir='rtl' style='color:#b00'>(דיווח החשיפות חלקי; מדד המעורבות אינו אמין)</span>" if s.get("caveat") else ""
        net_rows += (f"<tr><td>{label}</td><td dir='ltr'>{s['posts']}</td><td dir='ltr'>{s['impressions']:,}</td>"
                     f"{reach_td}<td dir='ltr'>{s['interactions']:,}</td>"
                     f"<td>{str(s['engagement_rate_pct']) + '%' if not cav else 'לא אמין'}{cav}</td><td dir='ltr'>{sc.get(net,'—')}</td></tr>")
    def metric_row(r):
        window = (f"{r['window_from']} – {r['window_to']}"
                  if r.get("window_from") and r.get("window_to") else "—")
        snap = r.get("snapshot_date") or "—"
        note = (f"<br><span dir='rtl' style='color:#b00;font-size:12px;'>{escape(str(r['note']))}</span>"
                if r.get("note") else "")
        return (f"<tr><td>{escape(str(r['metric']).replace('Engagement rate', 'מעורבות'))}{note}</td>"
                f"{cell(r['value'], r['unit'])}"
                f"{'<td>—</td>' if r['target'] in (None, 'מידע') else cell(r['target'], r['unit'])}"
                f"<td dir='ltr'>{escape(window)}</td><td dir='ltr'>{escape(str(snap))}</td>"
                f"<td>{r['status']}</td></tr>")
    sb_rows = "".join(metric_row(r) for r in scorecard["scored_rows"])
    ctx_rows = "".join(metric_row(r) for r in scorecard.get("context_rows", []))
    recs = "".join(
        f"<li><b>[{escape(str(r.get('priority','')))}]</b> {escape(str(r.get('action','')))} "
        f"<span style='color:#555'>— {escape(str(r.get('expected_impact','')))}</span> "
        f"<span dir='ltr' style='color:#888'>({escape(str(r.get('channel','')))})</span></li>"
        for r in verdict.get("recommendations", []))
    applied_li = "".join(f"<li>{escape(str(f.get('action','')))} <span dir='ltr' style='color:#888'>({escape(str(f.get('channel','')))})</span></li>" for f in applied)
    # A failed LLM verdict used to render as a bare 'ציון —/100' with an empty
    # summary, which reads like a quiet day rather than a broken run (24.07,
    # 26.07.2026). Say so out loud instead — the scorecard below is still real.
    err_banner = ""
    if verdict.get("error"):
        err_banner = (
            "<p style=\"background:#fdecea;border-right:4px solid #c0392b;padding:10px;\">"
            "⚠️ <b>חוות דעת המודל נכשלה בריצה הזו; הסיכום להלן נגזר מהמדדים הזמינים בלבד.</b><br>"
            f"<span dir='ltr' style='color:#555;font-size:12px;'>{escape(str(verdict.get('error'))[:300])}</span><br>"
            "מקורות חסרים ומגבלות המדידה מוצגים בהערות להלן.</p>")
    replay_note = (f'<p>הדוח נוצר מחדש מהמדידות מיום <span dir="ltr">{display_date}</span>; לא נאספו נתונים חדשים.</p>' if verdict.get("replay_source_date") else "")
    return normalize_directions(f"""<html dir="rtl" lang="he"><head><meta charset="utf-8"></head>
<body dir="rtl" style="font-family:Arial,Helvetica,sans-serif;font-size:14px;direction:rtl;text-align:right;color:#111;">
<div dir="rtl" style="direction:rtl;text-align:right;max-width:680px;">
<h2 data-source-date="{d}">🏛️ מועצת השיווק — דוח יומי <span dir="ltr">{display_date}</span></h2>
{replay_note}
{err_banner}
<p style="font-size:16px;"><b>ציון כולל: {scorecard['weighted']}/100</b> · מדדים שהגיעו ליעד: {scorecard['passed']}/{scorecard['total']} · <span style="color:#888">הערכת המודל (דעה בלבד): {sc.get('overall','—')}/100</span></p>
<p style="background:#f6f6f6;padding:10px;border-right:3px solid #333;">{escape(verdict.get('verdict_summary','—'))}</p>

<h3>תוצאות לפי ערוץ ({cur['period_days']} ימים)</h3>
<table dir="rtl" border="0" cellpadding="6" style="border-collapse:collapse;width:100%;font-size:13px;">
<tr style="background:#222;color:#fff;"><th>ערוץ</th><th>פוסטים</th><th>חשיפות</th><th>חשיפה לאנשים</th><th>תגובות</th><th>מעורבות</th><th>ציון</th></tr>
{net_rows}</table>

<h3>מדדים מול יעדים</h3>
<table dir="rtl" border="0" cellpadding="6" style="border-collapse:collapse;width:100%;font-size:13px;">
<tr style="background:#222;color:#fff;"><th>מדד</th><th>ערך</th><th>יעד</th><th>חלון מדידה</th><th>תאריך המדידה</th><th></th></tr>
{sb_rows}</table>

<h3>הקשר (לא נספר בציון)</h3>
<table dir="rtl" border="0" cellpadding="6" style="border-collapse:collapse;width:100%;font-size:13px;color:#555;">
<tr style="background:#666;color:#fff;"><th>מדד</th><th>ערך</th><th>יעד</th><th>חלון מדידה</th><th>תאריך המדידה</th><th></th></tr>
{ctx_rows}</table>

<h3>הערות מדידה ובדיקת ראיות</h3><ul>{chips(scorecard.get('warnings', []) + verdict.get('evidence_notes', []))}</ul>
<h3>✅ מדדים שהגיעו ליעד</h3><ul>{chips(verdict.get('what_worked',[]))}</ul>
<h3>❌ פערים במדדים</h3><ul>{chips(verdict.get('what_failed',[]))}</ul>

<h3>⏱️ מכסות פרסום שנשמרו — אכיפה דורשת אימות</h3>
<ul>{"".join(f"<li>{escape(str(net_names.get(net, net)))}: עד {c['max_posts_per_week']}/שבוע <span style='color:#555'>— {escape(str(c.get('reason','')))}</span></li>" for net, c in (cadence or {}).items()) or '<li>—</li>'}</ul>

<h3>🤖 הנחיות {"מתוכננות — טרם נשמרו" if verdict.get("directive_save_status") == "planned" else "שנשמרו להמשך"} ({len(applied)})</h3>
<p style="color:#555;font-size:12px;">מיועדות לייצור התוכן הבא; שמירת הנחיות אינה הוכחה לביצוע שינוי או לאכיפת מכסה בכל ערוצי הפרסום.</p>
<ul>{applied_li or '<li>—</li>'}</ul>

<h3>📋 מועמדות לניסוי — דורשות בדיקה</h3><ul>{recs or '<li>—</li>'}</ul>

<h3>🎯 ניסויי צמיחה — ללא תחזית עוקבים</h3><ol>{chips(verdict.get('follower_growth_plan',[]))}</ol>
<h3>💼 פעולות מעקב וייחוס לידים</h3><ol>{chips(verdict.get('leads_actions',[]))}</ol>

<hr><p style="color:#888;font-size:11px;">UPE Marketing Council · אוטומטי · <span dir="ltr">{display_date}</span></p>
</div></body></html>""")


def render_md(cur, scorecard, verdict, applied, report_date=None):
    verdict = council_evidence.sanitize(verdict, scorecard=scorecard)
    applied = council_evidence.sanitize({"auto_fixes": applied}, scorecard=scorecard, source_urls=verdict.get("verified_source_urls", ()))["auto_fixes"]
    return (f"# UPE Marketing Council — {report_date or _today()}\n\n"
            f"Overall (weighted): {scorecard['weighted']}/100 · scorecard {scorecard['passed']}/{scorecard['total']} · LLM read {verdict.get('scores',{}).get('overall','—')}/100\n\n"
            f"## Verdict\n{verdict.get('verdict_summary','—')}\n\n"
            + "## Measurement notes\n" + "\n".join(f"- {n}" for n in scorecard.get("warnings", []) + verdict.get("evidence_notes", [])) + "\n\n" +
            f"## Totals\n```json\n{json.dumps(cur['totals'], ensure_ascii=False, indent=2)}\n```\n\n"
            f"## Directives saved — execution unverified\n" + "\n".join(f"- {f.get('action')} ({f.get('channel')})" for f in applied) +
            f"\n\n## Recommendations (gated)\n" +
            "\n".join(f"- [{r.get('priority')}] {r.get('action')} — {r.get('expected_impact')}"
                      for r in verdict.get("recommendations", [])) +
            f"\n\n## Follower plan\n" + "\n".join(f"{i+1}. {s}" for i, s in enumerate(verdict.get("follower_growth_plan", []))) +
            f"\n\n## Leads actions\n" + "\n".join(f"{i+1}. {s}" for i, s in enumerate(verdict.get("leads_actions", []))) + "\n")


def replay_report(report_path, snapshot_path, output_dir, *, write_state=False):
    """Revalidate saved evidence without fresh measurements, an LLM call or email transport."""
    report = json.loads(Path(report_path).read_text())
    cur = json.loads(Path(snapshot_path).read_text())
    report_date = report['date']
    datetime.date.fromisoformat(report_date)
    scorecard = report['scorecard']
    verdict = council_evidence.sanitize(report['verdict'], scorecard=scorecard,
                                        shipped=aeo_recommendations.inventory(today=report_date))
    verdict['replay_source_date'] = report_date
    cadence = validate_cadence(council_evidence.sanitize(
        {'channel_cadence': report.get('cadence', {})}, scorecard=scorecard)['channel_cadence'])
    applied = verdict.get('auto_fixes', [])
    if write_state:
        # Preserve metadata and surviving identifiers; never change initiative/approval state.
        payload = _previous_directives()
        payload.update({'directives': applied, 'channel_cadence': cadence,
                        'channel_plan_basis': [f"{n}: {c['reason']}" for n, c in cadence.items()],
                        'leads_actions': verdict['leads_actions'], 'follower_growth_plan': [],
                        'source_report_date': report_date, 'evidence_replayed': True})
        DIRECTIVES.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
        rec_path = STATE_DIR / 'council_recommendations.json'
        try:
            recs = json.loads(rec_path.read_text())
        except (OSError, ValueError):
            recs = {}
        recs.update({'recommendations': verdict['recommendations'], 'leads_actions': verdict['leads_actions'],
                     'follower_growth_plan': [], 'source_report_date': report_date, 'evidence_replayed': True})
        rec_path.write_text(json.dumps(recs, ensure_ascii=False, indent=2) + '\n')
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    result = dict(report, verdict=verdict, applied_directives=applied, cadence=cadence,
                  email_requested=False, replay={'source_report_date': report_date, 'new_measurements': False,
                                                'llm_called': False, 'state_written': write_state})
    (folder / 'report.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    (folder / 'report.html').write_text(render_html(cur, scorecard, verdict, applied, cadence, report_date=report_date), encoding='utf-8')
    (folder / 'report.md').write_text(render_md(cur, scorecard, verdict, applied, report_date=report_date), encoding='utf-8')
    print(f"Replayed source report {report_date}; no new measurements, LLM call or email.")
    return result


# --------------------------------------------------------------------- main ----
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--send-email", action="store_true", help="Explicitly enable report delivery")
    ap.add_argument("--replay-report", type=Path, help="Re-render saved report offline; requires --snapshot and --output-dir")
    ap.add_argument("--snapshot", type=Path)
    ap.add_argument("--output-dir", type=Path)
    ap.add_argument("--write-state", action="store_true", help="Persist validated replay recommendations/directives")
    ap.add_argument("--days", type=int, default=TARGETS.get("review_period_days", 7))
    a = ap.parse_args()

    if a.replay_report:
        if a.send_email:
            ap.error('--replay-report cannot be combined with --send-email')
        if not a.snapshot or not a.output_dir:
            ap.error('--replay-report requires --snapshot and --output-dir')
        replay_report(a.replay_report, a.snapshot, a.output_dir, write_state=a.write_state and not a.dry_run)
        return 0
    if a.snapshot or a.output_dir or a.write_state:
        ap.error('--snapshot, --output-dir and --write-state require --replay-report')
    days = a.days
    cur = ma.snapshot(days)
    prev = ma.snapshot(days, end=datetime.datetime.fromisoformat(cur["period_start"]))

    leads = leads_source.count(30)
    cur["leads"] = leads
    cur["seo_geo"] = seo_geo_source.fetch()
    cur["site_inventory"] = site_inventory.fetch()
    scorecard = build_scorecard(cur, prev, leads, cur.get("seo_geo"))

    if a.no_llm:
        verdict = {"verdict_summary": "(--no-llm) scorecard only", "scores": {}, "what_worked": [],
                   "what_failed": [], "auto_fixes": [], "recommendations": [],
                   "follower_growth_plan": [], "leads_actions": []}
    else:
        verdict = run_council(cur, prev, scorecard, cur.get("site_inventory"))
        if verdict.get("error"):
            print(f"council LLM error: {verdict['error']}", file=sys.stderr)

    verdict = council_evidence.sanitize(verdict, scorecard=scorecard)
    applied, cadence = apply_auto_fixes(verdict, a.dry_run)
    html = render_html(cur, scorecard, verdict, applied, cadence)
    md = render_md(cur, scorecard, verdict, applied)

    if a.dry_run:
        print(md)
        print(f"\n[dry-run] would email + write report. auto-fixes that would apply: {len(applied)}")
        return 0

    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (METRICS_DIR / f"{_today()}.json").write_text(json.dumps(cur, ensure_ascii=False, indent=2))
    (REPORT_DIR / f"{_today()}.md").write_text(md)
    (REPORT_DIR / f"{_today()}.html").write_text(html, encoding="utf-8")
    (REPORT_DIR / f"{_today()}.json").write_text(json.dumps({
        "date": _today(), "scorecard": scorecard, "verdict": verdict,
        "applied_directives": applied, "cadence": cadence,
        "email_requested": a.send_email,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # Persist gated recommendations for the executor agent-team to pick up & advance.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not a.no_llm and not verdict.get("error"):
        (STATE_DIR / "council_recommendations.json").write_text(json.dumps({
            "updated_at": _today(),
            "scores": verdict.get("scores", {}),
            "recommendations": verdict.get("recommendations", []),
            "follower_growth_plan": verdict.get("follower_growth_plan", []),
            "leads_actions": verdict.get("leads_actions", []),
        }, ensure_ascii=False, indent=2))

    if not a.send_email:
        print("Report and evidence saved; email delivery disabled.")
        return 0
    # Subject shows the formula score; the LLM opinion stays in the body, labelled as opinion.
    subj = (f"מועצת השיווק — דוח יומי {_today()} · "
            + ("⚠️ חוות הדעת נכשלה" if verdict.get("error")
               else f"ציון {scorecard['weighted']}/100"))
    try:
        from daily_email import send_graph_html
        ok, info = send_graph_html(subj, html)
        print(f"email: {ok} ({info})")
        if not ok:
            return 1
    except Exception as e:
        print(f"email failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
