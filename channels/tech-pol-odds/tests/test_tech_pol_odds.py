from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

CHANNEL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import fetch_data
import generate_short
from shared import video_utils, youtube_upload

TORONTO_TZ = ZoneInfo("America/Toronto")


def _make_event(
    *,
    event_id: str,
    slug: str,
    title: str,
    tags: list[str],
    volume24hr: float = 1_500_000.0,
    outcomes: object = '["Yes", "No"]',
    outcome_prices: object = '["0.68", "0.32"]',
    one_day_change: object = 0.08,
    group_item_title: str = "",
    neg_risk: bool = False,
    markets: list[dict] | None = None,
) -> dict:
    if markets is None:
        markets = [
            {
                "id": f"m-{event_id}",
                "question": title,
                "groupItemTitle": group_item_title,
                "outcomes": outcomes,
                "outcomePrices": outcome_prices,
                "oneDayPriceChange": one_day_change,
                "volume24hr": volume24hr,
                "active": True,
                "closed": False,
            }
        ]
    return {
        "id": event_id,
        "slug": slug,
        "title": title,
        "volume24hr": volume24hr,
        "negRisk": neg_risk,
        "tags": [{"slug": t, "label": t} for t in tags],
        "markets": markets,
    }


def _sample_polymarket_batch() -> list[dict]:
    return [
        # Sports & entertainment traps that MUST be filtered out despite high volume
        _make_event(
            event_id="s-nba",
            slug="nba-lal-bos-2026-12-30",
            title="Lakers vs. Celtics",
            tags=["sports", "nba", "basketball"],
            volume24hr=9_800_000.0,
            outcomes='["Lakers", "Celtics"]',
            outcome_prices='["0.61", "0.39"]',
            one_day_change=0.22,
        ),
        _make_event(
            event_id="s-nfl",
            slug="pro-football-2027-champion",
            title="Pro Football: 2027 Champion",
            tags=["sports", "nfl", "super-bowl"],
            volume24hr=7_200_000.0,
        ),
        _make_event(
            event_id="s-nhl",
            slug="nhl-tor-mtl-2026-12-30",
            title="Maple Leafs vs. Canadiens",
            tags=["sports", "nhl", "hockey"],
            volume24hr=5_100_000.0,
        ),
        _make_event(
            event_id="s-ufc",
            slug="ufc-320-main-event",
            title="UFC 320 Main Event Winner",
            tags=["ufc", "mma"],
            volume24hr=4_500_000.0,
        ),
        _make_event(
            event_id="s-soccer",
            slug="epl-arsenal-chelsea",
            title="Arsenal vs Chelsea Premier League",
            tags=["soccer", "premier-league"],
            volume24hr=4_100_000.0,
        ),
        _make_event(
            event_id="s-tennis",
            slug="2027-mens-australian-open-winner",
            title="2027 Men's Australian Open Winner",
            tags=["tennis", "atp"],
            volume24hr=3_300_000.0,
        ),
        _make_event(
            event_id="s-cricket",
            slug="ipl-2027-cricket-winner",
            title="IPL Cricket Championship Winner",
            tags=["cricket"],
            volume24hr=2_900_000.0,
        ),
        _make_event(
            event_id="s-esports",
            slug="cs2-major-2027-winner",
            title="CS2 Esports Major Winner",
            tags=["esports", "cs2"],
            volume24hr=2_800_000.0,
        ),
        _make_event(
            event_id="e-tweets",
            slug="elon-musk-of-tweets-december-2026",
            title="Elon Musk # tweets December 28 - December 30, 2026?",
            tags=["pop-culture", "politics", "tweets-markets"],
            volume24hr=8_400_000.0,
        ),
        _make_event(
            event_id="e-movie",
            slug="highest-grossing-movie-in-2026",
            title="Highest grossing movie in 2026?",
            tags=["pop-culture", "movies"],
            volume24hr=3_600_000.0,
        ),
        _make_event(
            event_id="e-btc-price",
            slug="bitcoin-above-on-december-30-2026",
            title="Bitcoin above ___ on December 30?",
            tags=["crypto", "crypto-prices", "bitcoin"],
            volume24hr=6_200_000.0,
        ),
        # Genuine macro / Fed / AI / tariffs / geopolitics events
        _make_event(
            event_id="ev-fed",
            slug="fed-decision-in-january",
            title="Fed Decision in January?",
            tags=["fed", "fomc", "economy", "fed-rates"],
            volume24hr=12_400_000.0,
            neg_risk=True,
            markets=[
                {
                    "id": "m-fed-placeholder",
                    "question": "Will Person A decide?",
                    "groupItemTitle": "Person A",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": None,
                    "active": False,
                    "closed": False,
                    "volume24hr": 0,
                },
                {
                    "id": "m-fed-tail",
                    "question": "Will the Fed cut by 50+ bps?",
                    "groupItemTitle": "50+ bps decrease",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.004", "0.996"]',
                    "oneDayPriceChange": None,
                    "volume24hr": 9_000_000.0,
                    "active": True,
                    "closed": False,
                },
                {
                    "id": "m-fed-main",
                    "question": "Will the Fed decrease interest rates by 25 bps after January?",
                    "groupItemTitle": "25 bps decrease",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.68", "0.32"]',
                    "oneDayPriceChange": 0.14,
                    "volume24hr": 2_900_000.0,
                    "active": True,
                    "closed": False,
                },
            ],
        ),
        _make_event(
            event_id="ev-ai",
            slug="which-company-has-best-ai-model-end-of-2026",
            title="Which company has best AI model end of 2026?",
            tags=["tech", "ai", "openai", "anthropic"],
            volume24hr=4_800_000.0,
            neg_risk=True,
            markets=[
                {
                    "id": "m-ai-openai",
                    "question": "Will OpenAI have the best AI model at the end of 2026?",
                    "groupItemTitle": "OpenAI",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.82", "0.18"]',
                    "oneDayPriceChange": 0.06,
                    "volume24hr": 2_100_000.0,
                    "active": True,
                    "closed": False,
                },
                {
                    "id": "m-ai-google",
                    "question": "Will Google have the best AI model at the end of 2026?",
                    "groupItemTitle": "Google",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.15", "0.85"]',
                    "oneDayPriceChange": -0.05,
                    "volume24hr": 1_200_000.0,
                    "active": True,
                    "closed": False,
                },
            ],
        ),
        _make_event(
            event_id="ev-tariff",
            slug="will-trump-raise-tariffs-on-china",
            title="Will Trump raise tariffs on China in 2027?",
            tags=["tariffs", "trade", "china", "trump"],
            volume24hr=3_150_000.0,
            outcomes='["Yes", "No"]',
            outcome_prices='["0.44", "0.56"]',
            one_day_change=-0.08,
        ),
        _make_event(
            event_id="ev-iran",
            slug="us-iran-effective-ceasefire-continues-through",
            title="US-Iran effective ceasefire continues through...?",
            tags=["geopolitics", "iran", "diplomacy-ceasefire"],
            volume24hr=2_250_000.0,
            neg_risk=False,
            markets=[
                {
                    "id": "m-iran-expired",
                    "question": "US x Iran ceasefire through Dec 29?",
                    "groupItemTitle": "December 29, 2026",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.99", "0.01"]',
                    "oneDayPriceChange": 0.01,
                    "volume24hr": 1_500_000.0,
                    "active": True,
                    "closed": False,
                },
                {
                    "id": "m-iran-jan",
                    "question": "US x Iran ceasefire through January 31, 2027?",
                    "groupItemTitle": "January 31, 2027",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.57", "0.43"]',
                    "oneDayPriceChange": 0.09,
                    "volume24hr": 750_000.0,
                    "active": True,
                    "closed": False,
                },
            ],
        ),
        _make_event(
            event_id="ev-nvda",
            slug="nvidia-largest-company-market-cap-2027",
            title="Will Nvidia be the largest company by market cap in 2027?",
            tags=["tech", "nvidia", "stocks"],
            volume24hr=1_920_000.0,
            outcomes='["Yes", "No"]',
            outcome_prices='["0.51", "0.49"]',
            one_day_change=-0.03,
        ),
        _make_event(
            event_id="ev-france",
            slug="next-french-presidential-election",
            title="French Presidential Election Winner",
            tags=["politics", "elections", "france"],
            volume24hr=950_000.0,
            neg_risk=True,
            group_item_title="Marine Le Pen",
            outcomes='["Yes", "No"]',
            outcome_prices='["0.49", "0.51"]',
            one_day_change=0.005,
        ),
    ]


class PolymarketParsingAndFilteringTests(unittest.TestCase):
    def test_dec31_grok_board_and_fed_meeting_offline_payload(self):
        # Actual 12/31 contracts (three separate event IDs); two lower-ranked
        # distinct replacements model the upstream candidate pool, not new odds.
        specs = [
            ("689437", "Grok 5 released by...?", "Will Grok 5 be released by December 31, 2026?", "December 31", .697, .6945, 160890.34),
            ("1064297", "Next Grok Model (4.8+) released by...?", "Next Grok Model (4.8+) released by December 31, 2026?", "December 31", .679, .594, 117025.76),
            ("1492177", "Next Grok Model (4.8+) released on...?", "Will there be no next Grok model (4.8+) release by December 31, 2026?", "No release by December 31", .3045, -.5915, 103621.83),
            ("1535491", "Fed Decision in June?", "Will the Fed increase interest rates by 25 bps after the June 2027 meeting?", "25 bps increase", .455, .16, 68308.31),
        ]
        batch = []
        for eid, title, q, opt, prob, delta, volume in specs:
            ev = _make_event(event_id=eid, slug="slug-" + eid, title=title,
                             group_item_title=opt, tags=["tech" if "Grok" in title else "fed"],
                             outcome_prices=json.dumps([str(prob), str(1-prob)]),
                             one_day_change=delta, volume24hr=volume)
            ev["markets"][0]["question"] = q
            batch.append(ev)
        for i, title in enumerate(["Will Grok lead the benchmark?", "Will Claude 5 be released by December 31, 2026?",
                                   "Will Grok 5 be released by January 31, 2027?"]):
            batch.append(_make_event(event_id=str(i), slug="unique-"+str(i), title=title,
                                     tags=["tech"], volume24hr=5000, one_day_change=.04))
        for model_answer in ({}, {"1535491": "美联储会在2027年6月会议前加息25基点吗？"}):
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                    fetch_data.gemini_copy, "request_copy", return_value=model_answer) as call:
                payload = fetch_data.build_daily_payload(batch)
            generate_short.validate_input_data(payload)
            by_id = {item["id"]: item for item in payload["events"]}
            self.assertEqual(set(by_id), {"689437", "1535491", "0", "1", "2"})
            self.assertEqual(by_id["689437"]["probability_label"], "70%")
            self.assertEqual(by_id["1535491"]["probability_label"], "46%")
            self.assertEqual(by_id["1535491"]["title_zh"], "美联储会在2027年6月会议后加息25基点吗？")
            call.assert_called_once()
        # Even overflow and previously seen candidates may not refill the board
        # with a second version of the same story just to satisfy a quota.
        records = [fetch_data.build_event_record(ev, "AI科技") for ev in batch[:3]]
        for r in records:
            r["delta_24h_pp"] = 0
        recent = {r["id"]: {"meta": {"probability": r["probability"]}} for r in records[1:]}
        self.assertEqual(len(fetch_data.select_top_events(records, recent=recent)), 1)

    def test_gemini_real_board_preserves_yes_leg_date_and_percentages(self):
        board = json.loads((CHANNEL_DIR / "tests/fixtures/board_2026-12-30.json").read_text())
        events = board["events"]
        titles = dict(zip((e["id"] for e in events), [
            "以伊停火能持续到2027年1月5日吗？", "Grok 4.8+能在2027年1月4日前发布吗？",
            "俄乌高层能在2027年1月31日前再次会谈吗？", "截至2026年12月31日Grok 4.8+仍不会发布？",
            "欧盟成员国会在2026年底前指责俄方破坏吗？",
        ]))
        baseline = [{k:v for k,v in e.items() if k != 'title_zh'} for e in events]
        config = {"LLM_API_KEY":"mock-only", "LLM_BASE_URL": fetch_data.gemini_copy.BASE,
                  "LLM_MODEL":"gemini-helium", "LLM_REASONING_EFFORT":"medium"}
        response = {"choices":[{"message":{"content":json.dumps({"titles":titles})}}]}
        with mock.patch.dict(os.environ, config, clear=True), mock.patch.object(
            fetch_data.http_utils, "post_json", return_value=response) as post:
            result, used = fetch_data.maybe_polish_titles_with_llm(events)
        self.assertTrue(used)
        self.assertEqual([e["title_zh"] for e in result], list(titles.values()))
        self.assertEqual([e["probability_label"] for e in result], ["67%","27%","73%","91%","33%"])
        self.assertEqual([{k:v for k,v in e.items() if k != 'title_zh'} for e in events], baseline)
        post.assert_called_once()
        body=post.call_args.kwargs['json_body']
        self.assertEqual(body['reasoning_effort'], 'medium')
        self.assertEqual(body['max_tokens'], 4096)
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        self.assertEqual(post.call_args.kwargs['max_attempts'], 1)
        sent=json.loads(body['messages'][1]['content'])
        self.assertEqual(sent[3]['question'], events[3]['question_en'])
        self.assertEqual(sent[3]['option'], 'No release by December 31')
        self.assertFalse(fetch_data._preserves_conditions("12月31日Grok 4.8+将发布", sent[3]['question'], sent[3]['option']))
        self.assertFalse(fetch_data._preserves_conditions("次日俄乌会谈吗", sent[2]['question'], sent[2]['option']))


    def test_date_polarity_version_and_option_guards(self):
        accepts = fetch_data._preserves_conditions
        question = "Will the product launch by March 15th, 2027?"
        self.assertTrue(accepts("产品能在2027年3月15日前推出吗？", question, "Yes"))
        for bad in ("产品会推出吗？", "产品在2028年3月15日前推出吗？",
                    "产品在3月15日前推出吗？", "产品在2027年3月16日前推出吗？",
                    "产品在2027年3月15日后推出吗？"):
            self.assertFalse(accepts(bad, question, "Yes"), bad)

        q = "Will there be no next Grok model (4.8+) release by December 31, 2026?"
        self.assertTrue(accepts("截至2026年底Grok 4.8+仍未发布？", q, "No release by December 31"))
        for bad in ("截至2026年底Grok 4.8+会发布？", "截至2026年底Grok 4.80+未发布？",
                    "截至2026年底Grok 4.8未发布？", "截至2026年底Claude 4.8+未发布？",
                    "截至2026年底Grok 4.8+未发布，2027年1月4日前发布？"):
            self.assertFalse(accepts(bad, q, "No release by December 31"), bad)
        self.assertFalse(accepts("美联储加息25基点", "Fed cut rates by 25 bps?", "25 bps decrease"))
        self.assertFalse(accepts("美联储降息25%", "Fed cut rates by 25 bps?", "25 bps decrease"))
        self.assertFalse(accepts("美联储降息125基点", "Fed cut rates by 25 bps?", "25 bps decrease"))
        self.assertTrue(accepts("美联储降息25基点", "Fed cut rates by 25 bps?", "25 bps decrease"))
        self.assertFalse(accepts("Anthropic拿下2027年最佳模型？", "Will OpenAI have the best AI model in 2027?", "OpenAI"))

    def test_bad_grok_titles_use_complete_distinct_fallback(self):
        board = json.loads((CHANNEL_DIR / "tests/fixtures/board_2026-12-30.json").read_text())
        events = board["events"]
        before = [{k: v for k,v in e.items() if k != "title_zh"} for e in events]
        fake = {e["id"]: "" for e in events}
        fake[events[1]["id"]] = "Grok 4.8+会在2026年底前发布吗？"
        fake[events[3]["id"]] = "Grok 4.8+会在2027年1月4日前发布吗？"
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                fetch_data.gemini_copy, "request_copy", return_value=fake):
            items, polished = fetch_data.maybe_polish_titles_with_llm(events)
        self.assertFalse(polished)
        self.assertEqual([{k: v for k,v in e.items() if k != "title_zh"} for e in items], before)
        self.assertIn("2027年1月4日", items[1]["title_zh"])
        self.assertIn("2026年底", items[3]["title_zh"])
        self.assertIn("未发布", items[3]["title_zh"])
        self.assertNotEqual(items[1]["title_zh"], items[3]["title_zh"])
        self.assertNotIn("…", "".join(e["title_zh"] for e in items))
        self.assertEqual([items[1]["probability_label"], items[3]["probability_label"]], ["27%", "91%"])


    def test_failed_provider_or_unsafe_url_does_not_corrupt_cards(self):
        board=json.loads((CHANNEL_DIR / "tests/fixtures/board_2026-12-30.json").read_text())
        ids=[r['id'] for r in board['events']]
        config={"LLM_API_KEY":"mock-private", "LLM_MODEL":"gemini-helium", "LLM_BASE_URL":fetch_data.gemini_copy.BASE}
        for result in ({"choices":[]}, {"choices":[{"message":{"content":"INVALID"}}]},
                       {"choices":[{"message":{"content":json.dumps({"titles":{"wrong":"错位的标题"}})}}]},
                       {"choices":[{"finish_reason":"length","message":{"content":"{}"}}]}):
            with mock.patch.dict(os.environ,config,clear=True), mock.patch.object(fetch_data.http_utils,'post_json',return_value=result) as post:
                items,used=fetch_data.maybe_polish_titles_with_llm(board['events'])
                self.assertFalse(used)
                self.assertEqual([r['id'] for r in items],ids)
                post.assert_called_once()
        for base in ('https://api.openai.com/v1', fetch_data.gemini_copy.BASE+'@example.org',
                     'http://generativelanguage.googleapis.com/v1beta/openai', ''):
            with mock.patch.dict(os.environ,dict(config,LLM_BASE_URL=base),clear=True), mock.patch.object(fetch_data.http_utils,'post_json') as post:
                self.assertFalse(fetch_data.maybe_polish_titles_with_llm(board['events'])[1])
                post.assert_not_called()

    def test_demo_even_with_configuration_does_not_call_gemini(self):
        with mock.patch.object(fetch_data.gemini_copy, "request_copy") as gemini:
            fetch_data.build_daily_payload(_sample_polymarket_batch(),source_mode="demo")
            gemini.assert_not_called()


    def test_complement_and_tariff_priority(self):
        market = {"outcomes": ["Up", "Down"], "outcomePrices": [0.2, 0.8], "oneDayPriceChange": 0.12}
        self.assertEqual(fetch_data.parse_market_odds(market)["one_day_price_change"], -0.12)
        event = {"title": "US tariffs on chips?", "tags": ["economy", "ai", "china"]}
        self.assertEqual(fetch_data.classify_event_domain(event)[1], "关税贸易")

    def test_neutral_titles_and_tags(self):
        event = _make_event(event_id="test", slug="china-tariffs", title="Betting odds on China tariffs",
                            tags=["trade", "trade-war", "betting", "air-strikes", "押注"])
        record = fetch_data.build_event_record(event, "关税贸易")
        self.assertEqual(record["tags"], ["trade"])
        self.assertNotRegex(record["title_en"].lower(), "betting|odds")
        self.assertIn("关税", record["title_zh"])
        self.assertIn("下调对欧关税", fetch_data.build_rule_title_zh("Will the US cut EU tariffs?"))

    def test_non_us_tariffs_and_elections_preserve_actor_and_option(self):
        for original, actor in (
            ("Will Canada lower tariffs on US goods?", "加拿大"),
            ("Will China cut tariffs on the United States?", "中国"),
        ):
            title = fetch_data.build_rule_title_zh(original)
            self.assertIn(actor, title)
            self.assertNotIn("美国下调", title)
        for country, zh in (("Colombia", "哥伦比亚"), ("Peru", "秘鲁")):
            title = fetch_data.build_rule_title_zh(f"{country} Presidential Election Winner 2026", "Candidate A")
            self.assertIn(zh, title)
            self.assertNotIn("美国", title)
            self.assertIn("Candidate A", title)
        ambiguous = fetch_data.build_rule_title_zh("Will the US cut tariffs imposed by Canada?")
        self.assertNotIn("美国下调对加关税", ambiguous)
        uncertain = fetch_data.build_rule_title_zh("Presidential Election Winner 2026")
        self.assertNotIn("美国", uncertain)
        self.assertIn("美国", fetch_data.build_rule_title_zh("US Presidential Election Winner 2028"))

    def test_template_probability_not_betting_prompt(self):
        html = (CHANNEL_DIR / "templates" / "short.html").read_text(encoding="utf-8")
        self.assertIn("24h 概率变动", html)
        self.assertIn("你怎么看？", html)
        self.assertNotIn("24h 赔率变动", html)
        self.assertNotIn("你押哪一边", html)

    def test_noise_overrides_positive_tags_and_policy_survives(self):
        def keep(title):
            return fetch_data.classify_event_domain({"tags": ["politics", "tech"], "title": title})[0]

        for name in ("BTC", "ETH", "SOL", "XRP", "DOGE", "Solana", "Bitcoin", "Ethereum"):
            self.assertFalse(keep(f"Will {name} close above $500 today?"))
        for title in ("Up or down", "Price on Friday", "Elon Musk tweets this week",
                      "Trump # of tweets", "How many tweets?", "Truth Social posts",
                      "How many X posts by Elon Musk?"):
            self.assertFalse(keep(title), title)
        self.assertTrue(keep("Will the SEC approve an ETH ETF?"))
        self.assertTrue(keep("Will Congress pass a Bitcoin regulation bill?"))
        self.assertTrue(keep("Will the Netherlands hold an election?"))

    def test_market_selection_and_option(self):
        event = fetch_data.demo_raw_events()[1]
        hold, cut = event["markets"]
        cut.update(oneDayPriceChange=-0.15, outcomePrices=[0.05, 0.95])
        for invalid in ({"closed": True}, {"active": False}, {"active": None},
                        {"closed": None}, {"outcomePrices": "[0.5]"}):
            event["markets"].insert(0, dict(hold, oneDayPriceChange=0.8, **invalid))
        record = fetch_data.build_event_record(event, "宏观利率")
        self.assertEqual(record["market_id"], cut["id"])
        self.assertIn("降息25bp", record["title_zh"])
        cut.update(outcomePrices=[0.049, 0.951])
        self.assertEqual(fetch_data.select_primary_market(event)["market_id"], hold["id"])
        hold.update(outcomePrices=[0.02, 0.98])
        self.assertEqual(fetch_data.select_primary_market(event)["market_id"], cut["id"])
        headline = fetch_data.with_option("美国对华关税落地", "Tariffs on China?", "25%")
        self.assertTrue(headline.endswith(" · 25%"))
        self.assertEqual(fetch_data.with_option(headline, "Tariffs on China?", "25%"), headline)

    def test_cooldown_precision_expiry_and_minimum_volume_backfill(self):
        now = datetime(2026, 12, 30, 12, tzinfo=TORONTO_TZ)
        batch = [_make_event(event_id=str(i), slug=f"news-{i}", title=f"Election {i}",
                             tags=["politics"], one_day_change=0.02999,
                             volume24hr=1_000_000 * (6 - i)) for i in range(5)]
        entries = {}
        def rank():
            result = fetch_data.build_daily_payload(batch, now=now, history={"entries": entries})
            return [r["id"] for r in result["events"]]

        def seen(day, price):
            return {"recorded_at": f"2026-12-{day}T17:00:00Z", "meta": {"probability": price}}

        entries["0"] = seen(28, 0.65001)
        self.assertEqual(rank(), ["1", "2", "3", "4"])
        entries["1"] = seen(29, 0.68)
        self.assertEqual(rank(), ["2", "3", "4", "0"])
        entries.pop("1")
        for delta in (0.03, -0.03):
            batch[0]["markets"][0]["oneDayPriceChange"] = delta
            self.assertEqual(rank()[0], "0")
        batch[0]["markets"][0]["oneDayPriceChange"] = 0.01
        entries["0"] = seen(29, 0.65)
        self.assertIn("0", rank())
        entries["0"] = seen(27, 0.68)
        self.assertIn("0", rank())
        batch[:] = batch[:3] + [batch[0]]
        with self.assertRaisesRegex(RuntimeError, "Only 3 valid"):
            rank()

    @mock.patch.object(fetch_data.history_store.HistoryStore, "load")
    @mock.patch.object(fetch_data.history_store.HistoryStore, "record")
    def test_demo_ignores_history(self, record, load):
        with tempfile.TemporaryDirectory() as tmp:
            fetch_data.main(["--demo", "--output", str(Path(tmp) / "demo.json")])
        load.assert_not_called()
        record.assert_not_called()

    def test_parse_json_list_and_market_odds_handles_encoded_strings_and_errors(self) -> None:
        self.assertEqual(fetch_data.parse_json_list('["Yes", "No"]'), ["Yes", "No"])
        self.assertEqual(fetch_data.parse_json_list('["0.68","0.32"]'), ["0.68", "0.32"])
        self.assertEqual(fetch_data.parse_json_list(["0.5", "0.5"]), ["0.5", "0.5"])

        parsed = fetch_data.parse_market_odds(
            {
                "id": "m1",
                "question": "Will Fed cut?",
                "groupItemTitle": "25 bps decrease",
                "outcomes": '["Yes", "No"]',
                "outcomePrices": '["0.68", "0.32"]',
                "oneDayPriceChange": 0.14,
                "volume24hr": 12400000,
            }
        )
        self.assertAlmostEqual(parsed["probability"], 0.68)
        self.assertAlmostEqual(parsed["one_day_price_change"], 0.14)
        self.assertEqual(fetch_data.format_probability_pct(parsed["probability"]), "68%")
        self.assertEqual(fetch_data.format_delta_pct(0.14), (14.0, "+14%", "up"))
        self.assertEqual(fetch_data.format_delta_pct(-0.08), (-8.0, "-8%", "down"))
        self.assertEqual(fetch_data.format_delta_pct(None), (0.0, "0%", "flat"))
        self.assertEqual(fetch_data.format_volume_usd(12_400_000), "$12.4M")
        self.assertEqual(fetch_data.format_volume_usd(482_100), "$482K")

        # Malformed JSON strings and out-of-range prices must raise ValueError / JSONDecodeError
        with self.assertRaises(ValueError):
            fetch_data.parse_json_list("not-json")
        with self.assertRaises(ValueError):
            fetch_data.parse_market_odds(
                {"outcomes": '["Yes", "No"]', "outcomePrices": '["1.25", "-0.25"]'}
            )
        with self.assertRaises(ValueError):
            fetch_data.parse_market_odds(
                {"outcomes": '["Yes", "No"]', "outcomePrices": '["0.5"]'}
            )
        with self.assertRaises(ValueError):
            fetch_data.parse_market_odds(
                {"outcomes": '["Yes", "No"]', "outcomePrices": '["0.5", "0.5"]', "oneDayPriceChange": 2.5}
            )

    def test_domain_filter_excludes_sports_entertainment_tweets_and_crypto_price_bets(self) -> None:
        batch = _sample_polymarket_batch()
        kept_ids: list[str] = []
        excluded_ids: list[str] = []
        for ev in batch:
            keep, cat, _reason = fetch_data.classify_event_domain(ev)
            if keep:
                self.assertIn(cat, {"宏观利率", "AI科技", "关税贸易", "地缘政经"})
                kept_ids.append(ev["id"])
            else:
                excluded_ids.append(ev["id"])

        for bad_id in (
            "s-nba",
            "s-nfl",
            "s-nhl",
            "s-ufc",
            "s-soccer",
            "s-tennis",
            "s-cricket",
            "s-esports",
            "e-tweets",
            "e-movie",
            "e-btc-price",
        ):
            self.assertIn(bad_id, excluded_ids, f"Should have filtered out {bad_id}")
        self.assertEqual(
            set(kept_ids),
            {"ev-fed", "ev-ai", "ev-tariff", "ev-iran", "ev-nvda", "ev-france"},
        )

    def test_build_daily_payload_selects_primary_consensus_and_top5_without_llm_key(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"OPENAI_API_KEY", "LLM_API_KEY", "DISABLE_LLM_TITLES"}
        }
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                payload = fetch_data.build_daily_payload(_sample_polymarket_batch(), now=now)

        post_mock.assert_not_called()
        self.assertEqual(payload["channel"], "tech-pol-odds")
        self.assertEqual(payload["market_date"], "2026-12-30")
        self.assertFalse(payload["llm_polished"])
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(len(payload["events"]), 5)
        self.assertEqual(payload["summary"]["filtered_out_count"], 11)

        by_id = {e["id"]: e for e in payload["events"]}
        # Fed negRisk event must pick leading 25bps decrease (68%, +14%), not 0.4% tail or Person A placeholder
        self.assertEqual(by_id["ev-fed"]["probability_label"], "68%")
        self.assertEqual(by_id["ev-fed"]["delta_label"], "+14%")
        self.assertEqual(by_id["ev-fed"]["volume_label"], "$12.4M")
        self.assertIn("Fed", by_id["ev-fed"]["title_zh"])
        self.assertIn("降息25bp", by_id["ev-fed"]["title_zh"])
        # OpenAI leads best AI event
        self.assertIn("OpenAI", by_id["ev-ai"]["title_zh"])
        # US-Iran ceasefire picks contested Jan 31 rung (57%) over settled 99% Dec 29 rung
        self.assertEqual(by_id["ev-iran"]["probability_label"], "57%")
        self.assertEqual(by_id["ev-iran"]["delta_label"], "+9%")
        # Fed has top volume ($12.4M) AND largest delta (+14%), so it must rank #1
        self.assertEqual(payload["events"][0]["id"], "ev-fed")

    def test_optional_llm_polish_applies_valid_titles_and_falls_back_on_error(self) -> None:
        base_items = [
            {
                "id": "ev-1",
                "title_en": "Fed Decision in January?",
                "outcome_label": "25 bps decrease",
                "title_zh": "Fed 1月议息：降息25bp",
                "probability_label": "68%",
            }
        ]
        good_resp = {
            "choices": [
                {"message": {"content": json.dumps({"titles": {"ev-1": "美联储1月降息25基点"}})}}
            ]
        }
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "test-key", "LLM_BASE_URL": fetch_data.gemini_copy.BASE, "LLM_MODEL": "gemini-helium"}, clear=False):
            with mock.patch.object(fetch_data.http_utils, "post_json", return_value=good_resp):
                polished, used = fetch_data.maybe_polish_titles_with_llm([dict(base_items[0])])
        self.assertTrue(used)
        self.assertEqual(polished[0]["title_zh"], "美联储1月降息25基点")

        # Network error must fall back cleanly to deterministic rule title without raising
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "test-key", "LLM_BASE_URL": fetch_data.gemini_copy.BASE, "LLM_MODEL": "gemini-helium"}, clear=False):
            with mock.patch.object(
                fetch_data.http_utils, "post_json", side_effect=RuntimeError("llm timeout")
            ):
                fallback_items, used_err = fetch_data.maybe_polish_titles_with_llm([dict(base_items[0])])
        self.assertFalse(used_err)
        self.assertEqual(fallback_items[0]["title_zh"], "Fed 1月议息：降息25bp")

    def test_quality_gate_fails_closed_when_fewer_than_4_valid_events_or_corrupt_metrics(self) -> None:
        # Only 3 genuine events + sports -> MUST fail closed
        only_three = [ev for ev in _sample_polymarket_batch() if ev["id"].startswith(("s-", "e-"))] + [
            ev for ev in _sample_polymarket_batch() if ev["id"] in {"ev-fed", "ev-ai", "ev-tariff"}
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 3 valid"):
            fetch_data.build_daily_payload(only_three)

        # 4 domain events, but 1 has missing/zero volume -> only 3 valid -> MUST fail closed
        zero_vol = [
            _make_event(event_id="a", slug="fed-a", title="Fed Decision in May?", tags=["fed"], volume24hr=500_000),
            _make_event(event_id="b", slug="ai-b", title="Best AI model 2027?", tags=["ai"], volume24hr=400_000),
            _make_event(event_id="c", slug="tariff-c", title="Trump tariff on EU?", tags=["tariffs"], volume24hr=300_000),
            _make_event(event_id="d", slug="geo-d", title="US-Iran ceasefire?", tags=["geopolitics"], volume24hr=0),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.build_daily_payload(zero_vol)

        # 4 domain events, but 1 has broken outcomePrices string -> MUST fail closed
        bad_prob = [
            _make_event(event_id="a", slug="fed-a", title="Fed Decision in May?", tags=["fed"], volume24hr=500_000),
            _make_event(event_id="b", slug="ai-b", title="Best AI model 2027?", tags=["ai"], volume24hr=400_000),
            _make_event(event_id="c", slug="tariff-c", title="Trump tariff on EU?", tags=["tariffs"], volume24hr=300_000),
            _make_event(
                event_id="d",
                slug="geo-d",
                title="US-Iran ceasefire?",
                tags=["geopolitics"],
                volume24hr=250_000,
                outcome_prices='["not-a-number", "0.5"]',
            ),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.build_daily_payload(bad_prob)

        # Direct gate check rejects corrupted probability/volume even if len >= 4
        with self.assertRaisesRegex(RuntimeError, "invalid probability"):
            fetch_data.validate_quality_gate(
                [
                    {"slug": "a", "probability": 1.2, "volume_24hr": 100.0, "delta_24h_pp": 0.0, "title_zh": "A"},
                    {"slug": "b", "probability": 0.5, "volume_24hr": 100.0, "delta_24h_pp": 0.0, "title_zh": "B"},
                    {"slug": "c", "probability": 0.5, "volume_24hr": 100.0, "delta_24h_pp": 0.0, "title_zh": "C"},
                    {"slug": "d", "probability": 0.5, "volume_24hr": 100.0, "delta_24h_pp": 0.0, "title_zh": "D"},
                ]
            )

    @mock.patch.object(fetch_data.history_store.HistoryStore, "load", return_value={"entries": {}})
    def test_fetch_data_main_queries_exact_gamma_endpoint_and_writes_json(self, load) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "latest_data.json"
            with mock.patch.object(
                fetch_data.http_utils, "get_json", return_value=_sample_polymarket_batch()
            ) as get_mock:
                rc = fetch_data.main(["--output", str(out_file)])
            load.assert_called_once()
            self.assertEqual(rc, 0)
            self.assertTrue(out_file.is_file())
            get_mock.assert_called_once()
            self.assertEqual(get_mock.call_args.args[0], "https://gamma-api.polymarket.com/events")
            self.assertEqual(
                get_mock.call_args.kwargs["params"],
                {
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "limit": 100,
                },
            )
            saved = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["events"]), 5)
            self.assertEqual(saved["quality_gate"]["status"], "pass")


class RenderAndContractTests(unittest.TestCase):
    def _sample_payload(self, count: int = 5) -> dict:
        raw = fetch_data.demo_raw_events()
        payload = fetch_data.build_daily_payload(
            raw,
            now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ),
            source_mode="demo",
        )
        if count == 4:
            payload["events"] = payload["events"][:4]
            payload["summary"]["event_count"] = 4
        return payload

    def test_extreme_probability_comparisons_survive_metadata_and_template(self):
        from shared import youtube_metadata
        self.assertEqual(fetch_data.format_probability_pct(0.001), "＜1%")
        self.assertEqual(fetch_data.format_probability_pct(0.999), "＞99%")
        self.assertEqual(fetch_data.format_probability_pct(0.995), "＞99%")
        self.assertEqual(fetch_data.format_probability_pct(0.0), "0%")
        self.assertEqual(fetch_data.format_probability_pct(1.0), "100%")
        payload = self._sample_payload()
        for row, prob in zip(payload["events"], (0.001, 0.999)):
            row.update(probability=prob, probability_pct=prob*100, probability_label=fetch_data.format_probability_pct(prob))
        # The alternate YES/NO layout must not visually clamp tiny probabilities to 1/99.
        versus = generate_short.view_model(payload, style_override="versus")
        by_id = {e["id"]: e for e in versus["events"]}
        for src, yes_label, no_label in zip(payload["events"], ("＜1%", "＞99%"), ("＞99%", "＜1%")):
            e = by_id[src["id"]]
            self.assertEqual((e["probability_label"], e["no_probability_label"]), (yes_label, no_label))
            self.assertAlmostEqual(e["yes_pct"], src["probability"] * 100.0)
        html = generate_short.TEMPLATE.read_text()
        for obj in ("lead", "item", "topCard"):
            self.assertIn("esc(" + obj + ".probability_label)", html)
            self.assertIn("esc(" + obj + ".no_probability_label)", html)
        title, description, _ = generate_short.build_title_description(payload)
        title, description = youtube_metadata.normalize(title, description)
        self.assertIn("＜1%", description)
        self.assertIn("＞99%", description)
        self.assertNotRegex(title + description, r"[<>]")
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(payload, Path(tmp)))

    def test_audio_fallback_prints_notice_when_channel_bgm_missing_and_uses_preferred_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "tech_pol_odds_16s.mp3"
            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("fallback", stdout_buf.getvalue().lower())
            self.assertIn("a_night_alone_16s.mp3", stdout_buf.getvalue())

            # When preferred file exists, ensure_music is called on preferred directly
            present_pref = Path(tmp) / "tech_pol_odds_16s.mp3"
            present_pref.write_bytes(b"stub")
            with mock.patch.object(
                generate_short.video_utils, "ensure_music", return_value=present_pref
            ) as ensure_mock:
                chosen = generate_short.resolve_music_file(
                    preferred=present_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(chosen, present_pref)
            ensure_mock.assert_called_once_with(present_pref)

    def test_render_cards_for_5_and_4_events_passes_font_and_layout_checks(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())
        for event_count in (5, 4):
            payload = self._sample_payload(count=event_count)
            with tempfile.TemporaryDirectory() as tmp:
                cards = generate_short.render(payload, Path(tmp))
                generate_short.validate_cards(cards)
                self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

    def test_real_board_without_provider_keeps_distinct_titles_inside_safe_area(self):
        payload = json.loads((CHANNEL_DIR / "tests/fixtures/board_2026-12-30.json").read_text())
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(fetch_data.http_utils, "post_json") as post:
            events, polished = fetch_data.maybe_polish_titles_with_llm(payload["events"])
        post.assert_not_called()
        self.assertFalse(polished)
        payload["events"] = events
        self.assertEqual([e["probability_label"] for e in events], ["67%", "27%", "73%", "91%", "33%"])
        self.assertIn("2027年1月4日", events[1]["title_zh"])
        self.assertIn("2026年底", events[3]["title_zh"])
        self.assertIn("未发布", events[3]["title_zh"])
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(payload, Path(tmp)))

    def test_render_rejects_invalid_or_underfilled_payload(self) -> None:
        broken = self._sample_payload(count=4)
        broken["events"] = broken["events"][:3]
        with self.assertRaisesRegex(ValueError, "at least 4"):
            generate_short.view_model(broken)

    def test_title_description_roundtrips_with_youtube_upload_and_truncates_overlong_hook(self) -> None:
        payload = self._sample_payload(count=5)
        title, desc, content = generate_short.build_title_description(payload)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("Polymarket 实时预测市场 · 非投资建议", desc)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_desc)

        # Overlong title must be truncated safely within 100 chars while keeping #Shorts
        long_payload = self._sample_payload(count=5)
        for ev in long_payload["events"]:
            ev["title_zh"] = "超长政经科技盘口标题测试" * 8
        long_title, _d, long_content = generate_short.build_title_description(long_payload)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    @mock.patch.object(youtube_upload.history_store.HistoryStore, "record")
    def test_youtube_upload_cli_contract_for_tech_pol_odds_channel(self, record) -> None:
        payload = self._sample_payload(count=5)
        payload["source_mode"] = "live"
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / "Tech Pol Odds 2026-12-30.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            # Production stages these files during fetch, before the upload claim.
            hist, snap = fetch_data.stage_pending_records(payload, root)
            record.assert_not_called()

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_TECH_POL_ODDS_12345"}]
            }
            captured_upload_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_upload_kwargs.update(kwargs)
                return "vid-tpo-999"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_TECH_POL_ODDS_12345"},
                clear=False,
            ):
                with mock.patch.object(youtube_upload, "inspect_short_format"):
                    with mock.patch.object(youtube_upload, "build_youtube_client", return_value=yt):
                        with mock.patch.object(
                            youtube_upload,
                            "load_upload_state",
                            return_value=({"version": 1, "uploads": {}}, None),
                        ):
                            with mock.patch.object(
                                youtube_upload, "update_upload_state_entry", return_value=({}, "sha-ok")
                            ) as save_mock:
                                with mock.patch.object(
                                    youtube_upload, "upload_video", side_effect=fake_upload
                                ):
                                    youtube_upload.main(
                                        [
                                            "--channel",
                                            "tech-pol-odds",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Tech Pol Odds *.mp4",
                                            "--category-id",
                                            "25",
                                            "--tags",
                                            "Shorts,Polymarket,科技,政经",
                                        ]
                                    )

            record.assert_not_called()
            with mock.patch.object(fetch_data.history_store.SnapshotStore, "record") as snapshots:
                fetch_data.history_store.commit_after_upload(
                    "tech-pol-odds", receipt_path=root / "upload_receipt.json",
                    pending_history_path=hist, pending_snapshot_path=snap,
                )
            snapshots.assert_called_once()
            record.assert_called_once()
            meta = record.call_args.kwargs["meta_by_id"]
            self.assertEqual({k: v["probability"] for k, v in meta.items()},
                             {e["id"]: e["probability"] for e in payload["events"]})
            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "tech-pol-odds")
            self.assertEqual(captured_upload_kwargs["category_id"], "25")
            self.assertEqual(captured_upload_kwargs["tags"], ["Shorts", "Polymarket", "科技", "政经"])

    def test_workflows_and_protected_filenames_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        # Protected legacy filenames must remain intact
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        tpo_wf = (wf_dir / "tech-pol-odds.yml").read_text(encoding="utf-8")
        self.assertNotIn("environment: tech-pol-odds", tpo_wf)
        self.assertIn("group: tech-pol-odds-short", tpo_wf)
        self.assertIn("secrets.YOUTUBE_CLIENT_ID", tpo_wf)
        self.assertIn("secrets.YOUTUBE_CLIENT_SECRET", tpo_wf)
        self.assertIn("secrets.TECH_POL_ODDS_REFRESH_TOKEN", tpo_wf)
        self.assertIn("vars.TECH_POL_ODDS_CHANNEL_ID", tpo_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", tpo_wf)
        self.assertIn("shared/youtube_upload.py", tpo_wf)
        self.assertIn("--channel tech-pol-odds", tpo_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "tech-pol-odds.yml"', publish_all)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/tech-pol-odds/tests", validate_wf)
        self.assertIn("channels/tech-pol-odds/**", validate_wf)


if __name__ == "__main__":
    unittest.main()
