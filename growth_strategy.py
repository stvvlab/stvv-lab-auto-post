"""STVV LAB editorial prioritization inspired by X's public For You code.

This is a local heuristic, not X's personalized prediction or a publication
authorization. It cannot alter captions, images, approvals or the ledger.
"""
import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median

SOURCE = "https://github.com/xai-org/x-algorithm"
VERSION = "2026-12-24-v1"
DIMENSIONS = ("read_through", "discussion_value", "follow_value", "visual_value")
WINDOW_DAYS = 21
MIN_POSTS_PER_COHORT = 5
MIN_IMPRESSIONS = 20
MIN_AGE = timedelta(hours=48)
MAX_AGE_SPREAD = timedelta(hours=48)
URL = re.compile(r"https?://\S+")
TAG = re.compile(r"#[^\s]+")
METRICS = ("impressions", "reactions", "comments", "reposts", "clicks",
           "profileVisits", "follows", "dwellTime")
GUIDANCE = [
    "冒頭で選手・対戦相手・見どころを明示し、読み進める理由を作る。",
    "公式の事実に、確認できた独自の戦術的な視点や比較を加える。推測は区別する。",
    "読者にとって有益な問いや共有したくなる図を選ぶ。無関係な反応要求は避ける。",
    "本文と画像は同じ主題。スマホで読める戦術図・比較図を使い、人物・顔・ユニフォームは使わない。",
    "フォローする理由は継続した有益な情報。重複や定型のあおり、無差別返信は避ける。",
]


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def _body(text):
    return TAG.sub("", URL.sub("", text)).strip()


def _shingles(text):
    text = re.sub(r"[^\w]", "", _body(text).casefold())
    return {text[i:i+3] for i in range(max(0, len(text)-2))}


def _similarity(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def media_kind(post):
    return "image" if post.get("image_url") or post.get("asset_path") else "text"


def metrics_report(history, feedback, now):
    """Compare only measured snapshots of sent posts, joined by key AND id.

    Same-slot image/text cohorts require independently observed minimum samples.
    A recent snapshot must have been measured 48–96h after submission, to
    prevent comparing 2-day and 3-week cumulative values. No invented metrics.
    """
    if not isinstance(feedback, dict):
        feedback = {}
    enabled = feedback.get("settings", {})
    enabled = (isinstance(enabled, dict) and enabled.get("feedback_enabled") is True
               and enabled.get("auto_improvement_enabled") is True)
    entries = {p.get("key"): p for p in history.get("publication_log", [])
               if isinstance(p, dict) and isinstance(p.get("key"), str)}
    latest = {}
    for m in feedback.get("metrics", []):
        if not isinstance(m, dict) or not isinstance(m.get("post_key"), str):
            continue
        post = entries.get(m["post_key"])
        if (not post or not post.get("buffer_id") or m.get("buffer_id") != post["buffer_id"]
                or m.get("status") != "sent"):
            continue
        submitted = _stamp(post.get("due_at") or post.get("submitted_at"))
        measured = _stamp(m.get("metrics_updated_at"))
        if (not submitted or not measured or not MIN_AGE <= now-submitted <= timedelta(days=WINDOW_DAYS)
                or not MIN_AGE <= measured-submitted <= MIN_AGE+MAX_AGE_SPREAD
                or measured > now):
            continue
        vals = m.get("values")
        if not isinstance(vals, dict) or not _number(vals.get("impressions")) or vals["impressions"] < MIN_IMPRESSIONS:
            continue
        if m["post_key"] not in latest or measured > latest[m["post_key"]][0]:
            latest[m["post_key"]] = (measured, post, vals)
    groups = defaultdict(list)
    for _, post, vals in latest.values():
        groups[(post.get("slot") or "unknown", media_kind(post))].append(vals)
    # Prioritize directly attributable follows, then profile visits. If those
    # are unavailable, do not call engagement a follower conversion.
    metric = next((name for name in ("follows", "profileVisits")
                   if any(_number(v.get(name)) for _, _, v in latest.values())), None)
    cohorts = {}
    for (slot, media), vals in groups.items():
        usable = ([v[metric]/v["impressions"] for v in vals if _number(v.get(metric))]
                  if metric else [])
        cohorts[f"{slot}:{media}"] = {
            "sample": len(vals), "growth_metric_sample": len(usable),
            "median_impressions": median(v["impressions"] for v in vals),
            "median_growth_rate": median(usable) if len(usable) >= MIN_POSTS_PER_COHORT else None,
        }
    # Report coverage for all supplied metrics; they are NOT interchangeable.
    available = {k: sum(_number(v.get(k)) for _, _, v in latest.values()) for k in METRICS}
    return {"enabled": enabled, "eligible_recent_posts": len(latest),
            "window_days": WINDOW_DAYS, "measurement_age_hours": [48, 96],
            "metric_coverage": available, "optimization_metric": metric,
            "cohorts": cohorts,
            "note": "投稿ごとの実測値のみ。不明は欠損扱い。反応・クリックをフォロー数や閲覧時間と見なさない。"}


def review_hash(card):
    # Bind reviewed assessment to exact caption, source and approved media.
    key = [card.get("text"), card.get("source_url"), card.get("sha256"),
           card.get("source_body_sha256"), card.get("media_type")]
    return hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _review(card):
    review = card.get("growth_review")
    if not isinstance(review, dict) or review.get("identity") != review_hash(card):
        return None
    ratings = review.get("ratings")
    dims = DIMENSIONS if card.get("media_type") != "text_only" else DIMENSIONS[:-1]
    if (not isinstance(ratings, dict) or set(ratings) != set(dims)
            or not all(_number(v) and v <= 1 for v in ratings.values())):
        return None
    return sum(ratings.values()) / len(dims)


def _cohort_points(card, slot, report):
    """Bounded tie-break based on comparable cohorts, never infer missing values."""
    if not report.get("enabled") or not report.get("optimization_metric"):
        return 5.0, "insufficient_growth_metrics"
    pools = report.get("cohorts", {})
    a = pools.get(f"{slot}:image", {}).get("median_growth_rate")
    b = pools.get(f"{slot}:text", {}).get("median_growth_rate")
    if a is None or b is None or a == b:
        return 5.0, "insufficient_or_equal_comparable_samples"
    own, other = (a, b) if media_kind(card) == "image" else (b, a)
    # At most ±5 points; measured conversion cannot override source/media gates.
    return (10.0 if own > other else 0.0), "measured_cohort_preference"


def score(card, slot, history, now, report):
    """Explainable editorial proxy out of 100; not predicted X engagement."""
    body = _body(card["text"])
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    recent = [p for p in history.get("publication_log", []) if isinstance(p, dict)][-21:]
    recent += [p for field in ("pending_posts", "reserved_posts")
               for p in history.get(field, {}).values() if isinstance(p, dict)]
    similarity = max((_similarity(_shingles(body), _shingles(p.get("text") or ""))
                      for p in recent if isinstance(p.get("text"), str)), default=0)
    age = max(0, (now.date() - date.fromisoformat(card["date_jst"])).days)
    # Mechanical layout checks are limited to readability, not meaning.
    scanability = (5 if lines and len(lines[0]) <= 45 else 0)
    scanability += (5 if lines and all(len(line) <= 75 for line in lines) else 0)
    scanability += (5 if len(body) >= 20 and len(lines) >= 2 else 0)
    reviewer = _review(card)
    measured, basis = _cohort_points(card, slot, report)
    components = {
        "freshness": max(0, 20-2*age),
        "distinct_text": round(25*(1-similarity), 2),
        "scanability_proxy": scanability,
        "editor_review": round(30*reviewer, 2) if reviewer is not None else 15,
        "measured_growth": measured,
    }
    return {"score": round(sum(components.values()), 2), "components": components,
            "review_status": "reviewed" if reviewer is not None else "not_assessed_neutral",
            "measurement_basis": basis, "recent_text_similarity": round(similarity, 3),
            "fixed_time": bool(card.get("publish_due_jst")),
            "mode": "editorial_proxy_not_x_prediction", "version": VERSION}


def load_feedback(path=Path("feedback.json")):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def ranked_candidates(candidates, slot, history, now, *, feedback=None):
    """Rank existing exact reviewed cards only. Fixed due times take precedence.

    Return the original pair and diagnostics. Never write, insert, or approve a
    candidate. The caller MUST retain all existing safety and delivery checks.
    A ranking fault falls back to original order, not a new candidate.
    """
    from prepared_media import exact_card
    pairs = list(candidates)
    try:
        report = metrics_report(history, load_feedback() if feedback is None else feedback, now)
        ranked = []
        for index, (text, source) in enumerate(pairs):
            card = exact_card(slot, text, source)
            if card is None:
                ranked.append((index, text, source, None))
                continue
            ranked.append((index, text, source, score(card, slot, history, now, report)))
        ranked.sort(key=lambda v: (-(v[3] or {}).get("fixed_time", False),
                                   -(v[3] or {}).get("score", -1), v[0]))
        return [(text, source, result) for _, text, source, result in ranked]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return [(text, source, None) for text, source in pairs]


def prioritize_sources(candidates, history, now):
    """Order research opportunities, never turn a source heading into approved copy."""
    recent = [p for p in history.get("publication_log", []) if isinstance(p, dict)][-21:]
    ranked = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        body = candidate.get("source_body")
        verified = (candidate.get("status") == "needs_editorial_review"
                    and isinstance(body, str) and bool(body.strip())
                    and hashlib.sha256(body.encode()).hexdigest() == candidate.get("body_sha256"))
        try:
            age = (now.date()-date.fromisoformat(candidate["date_jst"])).days
        except (ValueError, TypeError, KeyError):
            age = 99
        title = candidate.get("official_heading")
        shingles = _shingles(title) if isinstance(title, str) else set()
        similarity = max((_similarity(shingles, _shingles(p["text"]))
                          for p in recent if isinstance(p.get("text"), str)), default=0)
        # A headline is evidence for research priority only, not a quality score.
        ready = verified and 0 <= age <= 7
        ranked.append(((not ready, age if 0 <= age <= 7 else 99, similarity),
                       {"source_url": candidate.get("source_url"),
                        "official_heading": title, "body_verified_for_research": ready,
                        "recent_heading_similarity": round(similarity, 3),
                        "next_step": ("原文を確認し、試合の見どころ・独自の根拠・図の価値を検討"
                                      if ready else "公式本文の取得・鮮度確認"),
                        "approved": False}))
    return [item for _, item in sorted(ranked, key=lambda x: x[0])]


def preparation_report(history, now, candidates, feedback=None):
    """Offline guidance for the existing official-source preparation workflow."""
    try:
        metrics = metrics_report(history, load_feedback() if feedback is None else feedback, now)
    except (ValueError, TypeError, AttributeError, OverflowError):
        metrics = {"eligible_recent_posts": 0, "note": "計測データ形式不明。自動学習を保留。"}
    return {"version": VERSION, "reference": SOURCE, "guidance": GUIDANCE,
            "candidate_count": len(candidates), "metrics": metrics,
            "prioritized_sources": prioritize_sources(candidates, history, now),
            "approval_required": True, "auto_publish": False,
            "note": "評価はSTVV LAB独自の目安。公式Xの配点・予測値ではない。"}
