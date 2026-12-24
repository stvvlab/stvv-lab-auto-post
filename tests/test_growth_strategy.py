import copy
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import growth_strategy as g
import prepared_media
from reservation_preview import plan
from stvv_post import JST

NOW = datetime(2026, 12, 24, 18, tzinfo=JST)


def make_card(n, body, **attrs):
    url = f"https://stvv.jp/news/team/20261224_{n}/"
    return {"reviewed": True, "status": "ready", "date_jst": "2026-12-24",
            "slots": ["news"], "source_url": url, "text": body+"\n公式："+url,
            "asset_path": f"generated/{n}.png", "sha256": str(n)*64, **attrs}


def history():
    return {"news": [], "used_posts": [], "pending_posts": {},
            "reserved_posts": {}, "publication_log": []}


class GrowthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/"manifest.json"
        patcher = patch.object(prepared_media, "MANIFEST", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, *cards):
        self.path.write_text(json.dumps({"enabled": True, "cards": cards}), encoding="utf-8")

    def rank(self, h=None, feedback=None, now=NOW):
        return g.ranked_candidates(prepared_media.prepared_candidates("news", now),
                                  "news", h or history(), now, feedback=feedback or {})

    def test_fixed_time_wins_without_adding_unapproved_candidates(self):
        a = make_card(1, "新しい視点で伝える試合分析\n独自の詳細を掲載。")
        b = make_card(2, "公式発表。", publish_due_jst=NOW.isoformat())
        c = make_card(3, "未確認情報", reviewed=False)
        self.write(a, b, c)
        result = self.rank()
        self.assertEqual([p[1] for p in result], [b["source_url"], a["source_url"]])
        self.assertTrue(result[0][2]["fixed_time"])

    def test_distinct_text_prioritized_without_rewriting(self):
        a = make_card(1, "試合を振り返るサッカーの戦術分析\n同じ試合を振り返るポイント。")
        b = make_card(2, "日本人選手の新しいトピック\n現地公式の情報を掲載。")
        h = history()
        h["publication_log"] = [{"text": a["text"]}]
        self.write(a, b)
        before = copy.deepcopy(h)
        result = self.rank(h)
        self.assertEqual(result[0][0], b["text"])
        self.assertEqual(h, before)

    def test_review_requires_immutable_identity_and_complete_ratings(self):
        a = make_card(1, "選手の新しいトピック\n見どころを掲載。")
        a["growth_review"] = {"identity": g.review_hash(a),
                              "ratings": dict.fromkeys(g.DIMENSIONS, .9)}
        rep = g.metrics_report(history(), {}, NOW)
        self.assertEqual(g.score(a, "news", history(), NOW, rep)["review_status"], "reviewed")
        a["text"] += "変更"
        self.assertEqual(g.score(a, "news", history(), NOW, rep)["review_status"], "not_assessed_neutral")

    def test_missing_metrics_are_not_zeros_or_clicks_following(self):
        h, f = history(), {"settings": {"feedback_enabled": True, "auto_improvement_enabled": True},
                           "metrics": []}
        submitted = NOW-timedelta(days=4)
        for n in range(10):
            h["publication_log"].append({"key": str(n), "buffer_id": f"id{n}", "slot": "news",
                                         "submitted_at": submitted.isoformat(),
                                         "image_url": "mock" if n < 5 else None})
            f["metrics"].append({"post_key": str(n), "buffer_id": f"id{n}", "status": "sent",
                                 "metrics_updated_at": (submitted+timedelta(hours=60)).isoformat(),
                                 "values": {"impressions": 100, "clicks": 12}})
        report = g.metrics_report(h, f, NOW)
        self.assertEqual(report["eligible_recent_posts"], 10)
        self.assertEqual(report["metric_coverage"]["clicks"], 10)
        self.assertEqual(report["metric_coverage"]["follows"], 0)
        self.assertIsNone(report["optimization_metric"])
        self.assertEqual(g._cohort_points(make_card(1, "本文"), "news", report)[0], 5)
        for n, row in enumerate(f["metrics"]):
            row["values"]["follows"] = 4 if n < 5 else 1
        report = g.metrics_report(h, f, NOW)
        self.assertEqual(report["optimization_metric"], "follows")
        self.assertEqual(g._cohort_points(make_card(1, "本文"), "news", report)[0], 10)
        f["metrics"][0]["buffer_id"] = "incorrect"
        report = g.metrics_report(h, f, NOW)
        self.assertEqual(report["eligible_recent_posts"], 9)
        self.assertEqual(g._cohort_points(make_card(1, "本文"), "news", report)[0], 5)

    def test_reservation_entry_point_ranks_new_candidate_but_skips_duplicate(self):
        a = make_card(1, "試合を振り返るサッカーの戦術分析\n見どころを説明。")
        b = make_card(2, "日本人選手の新しいトピック\n現地公式の情報を掲載。")
        h = history()
        h["publication_log"] = [{"text": a["text"], "source": a["source_url"]}]
        self.write(a,b)
        before = copy.deepcopy(h)
        result = plan(h, NOW-timedelta(hours=1))
        self.assertEqual(result["proposals"][0]["source_url"], b["source_url"])
        self.assertIn("growth_priority", result["proposals"][0])
        self.assertFalse(result["can_publish"])
        self.assertEqual(h, before)

    def test_scheduled_publisher_uses_ranking_without_changing_exact_copy(self):
        import stvv_post as p
        a = make_card(1, "試合を振り返るサッカーの戦術分析\n同じ試合の見どころ。")
        b = make_card(2, "日本人選手の新しいトピック\n現地公式の情報を掲載。")
        a["growth_review"] = {"identity": g.review_hash(a),
                              "ratings": dict.fromkeys(g.DIMENSIONS, .1)}
        b["growth_review"] = {"identity": g.review_hash(b),
                              "ratings": dict.fromkeys(g.DIMENSIONS, .9)}
        self.write(a, b)
        h = history()
        with patch.object(p, "load", return_value=h), \
                patch.object(p, "load_feedback", return_value=[]), \
                patch.object(p, "auto_feedback_scores", return_value={}), \
                patch.object(p, "slot_for_run", return_value=("news", "2026-12-24")), \
                patch.object(prepared_media, "prepared_candidates", return_value=[
                    (a["text"], a["source_url"]), (b["text"], b["source_url"])]), \
                patch.object(p, "content_card_media", return_value="https://example.test/card"), \
                patch.object(p, "publish", return_value=True) as publisher, \
                patch.object(p, "run_result") as outcome, \
                patch.dict("os.environ", {"STVV_ADVANCE_RESERVATIONS": "false"}):
            p.main()
        self.assertEqual(publisher.call_args.args[2], b["text"]+p.HASHTAGS)
        self.assertEqual(publisher.call_args.args[4], b["source_url"])
        outcome.assert_called_once()
        self.assertEqual(h, history())

    def test_source_priority_is_research_only(self):
        body = "クラブの公式本文"
        good = {"source_url": "verified", "date_jst": "2026-12-24",
                "official_heading": "新情報", "status": "needs_editorial_review",
                "source_body": body, "body_sha256": hashlib.sha256(body.encode()).hexdigest()}
        bad = {**good, "source_url": "unverified", "body_sha256": "wrong"}
        ranked = g.prioritize_sources([bad, good], history(), NOW)
        self.assertEqual([r["source_url"] for r in ranked], ["verified", "unverified"])
        self.assertTrue(ranked[0]["body_verified_for_research"])
        self.assertFalse(any(r["approved"] for r in ranked))

    def test_report_has_no_publish_authority(self):
        result = g.preparation_report(history(), NOW, [{"status": "needs_editorial_review"}], {})
        self.assertFalse(result["auto_publish"])
        self.assertTrue(result["approval_required"])
        self.assertEqual(result["candidate_count"], 1)


if __name__ == "__main__":
    unittest.main()
