import unittest
from datetime import datetime
from unittest.mock import patch

import server


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 15, tzinfo=tz)


class GachaScheduleTests(unittest.TestCase):
    def test_body_dates_across_year_boundary(self):
        for day in [(2026, 12, 25), (2027, 1, 2)]:
            with patch.object(server, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(*day, tzinfo=server.JST)
                for text, expected in [
                    ("ピックアップガチャスケジュール全期間：12/2~1/12", "1/12"),
                    ("新キャラ「ニーシャ」が実装 開催期間 12/23(水)アプデ後～1/13(水)06:59", "1/13"),
                    ("ガチャ情報【前半】12/22(火)~アンナ【後半】1/14(木)~ルシェル", "1/14"),
                    ("イベント開催期間12/24～1/6", ""),
                    ("ガチャ開催期間12/1～12/10", ""),
                ]:
                    self.assertEqual(server.banner_end_in_text(text), expected)

    @patch("server.datetime", FixedDateTime)
    def test_news_failure_still_checks_gacha(self):
        source = {"id": "test", "url": "news", "next_date_url": "home", "gacha_url": "gacha"}
        table = ("<tr><td>愛用カードガチャ</td><td>★★★★・〜11/17</td></tr>"
                 "<tr><td>オパールピックアップガチャ</td><td>★★★★★〜11/20 10:59</td></tr>")
        with patch.object(server, "http_get", side_effect=[OSError("offline"), "", table]):
            game = server.refresh_one(source)
        self.assertIsNone(game["error"])
        self.assertEqual((game["release_date"], game["date_url"]), ("11/20", "gacha"))

    @patch("server.datetime", FixedDateTime)
    def test_consecutive_outages_keep_valid_cache(self):
        source = {"id": "test", "url": "news", "next_date_url": "home"}
        game = {"release_date": "11/20", "fetched_at": "2026-11-14", "tier": [{"rank": "SS"}]}
        with patch.object(server, "http_get", side_effect=OSError("offline")):
            for _ in range(2):
                game = server.refresh_one(source, game)
                self.assertTrue(game["error"])
                self.assertEqual(game["release_date"], "11/20")
                self.assertEqual(game["stale_since"], "2026-11-14")
                self.assertEqual(game["tier"], [{"rank": "SS"}])

    def test_http_500_retry(self):
        url = "https://example.org/"
        error = server.urllib.error.HTTPError(url, 500, "temporary", {}, None)
        with patch.object(server.time, "sleep"), patch.object(server.urllib.request, "urlopen") as get:
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = b"ok"
            get.side_effect = [error, response]
            self.assertEqual(server.http_get(url), "ok")
            self.assertEqual(get.call_count, 2)


    def test_endfield_schedule_across_new_year(self):
        toc = '<a href="#hl_2">次のガチャ更新予定は1月7日以降</a>'
        heading = '<h2 id="hl_2">次のガチャ更新予定は1月7日</h2>'
        with patch.object(server, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 24, tzinfo=server.JST)
            self.assertEqual(server.endfield_schedule_date(toc)[0], "1/7")
            self.assertIsNone(server.endfield_schedule_date("<h3>ロッシ復刻ガチャ終了日が1月7日</h3>"))
            clock.now.return_value = datetime(2027, 1, 7, tzinfo=server.JST)
            self.assertEqual(server.endfield_schedule_date(heading)[0], "1/7")
            clock.now.return_value = datetime(2027, 1, 8, tzinfo=server.JST)
            self.assertIsNone(server.endfield_schedule_date(toc))


    def test_starrail_update_without_version_column(self):
        html = ('<table><tr><th>実装時期</th><td>2026/12/22</td></tr>'
                '<tr><th style="width:30%">アップデート日</th>'
                '<td>2026/12/23(水) 12:00頃</td></tr></table>')
        for day, expected in [(22, "12/23"), (23, "12/23"), (24, "")]:
            with self.subTest(day=day), patch.object(server, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, day, tzinfo=server.JST)
                self.assertEqual(server.starrail_update_date(html), expected)


    @patch("server.datetime", FixedDateTime)
    def test_silverpalace_limited_character(self):
        table = ("<table><tr><th>【期間限定演目】復讐の蟻</th></tr>"
                 "<tr><th>開催期間</th><td>サーバーオープン後〜2027/01/04(月)11:59</td></tr>"
                 "<tr><th>ピックアップ</th><td>シンデレラ 限定 ベリンダ</td></tr></table>")
        gear = table.replace("期間限定演目", "期間限定モノローグ").replace("シンデレラ", "装備")
        self.assertEqual(server.silverpalace_banner(gear + table), (["シンデレラ"], "1/4"))
        self.assertEqual(server.silverpalace_banner(table.replace("2027", "2026")), ([], ""))

    def test_silverpalace_excludes_teammates(self):
        html = ('<h2>SSランクキャラの評価・解説</h2><h3>シンデレラ</h3>'
                '<table><tr><td><img alt="シンデレラ画像">シンデレラ</td></tr>'
                '<tr><th>相性がいいキャラ</th><td><a href="/123">'
                '<img alt="コーディリア画像">コーディリア</a></td></tr></table>')
        self.assertEqual(server.parse_tier_game8(html), [{"rank": "SS", "chars": ["シンデレラ"]}])

    def test_genshin_schedule_before_and_across_new_year(self):
        html = ('<table><tr><th>ガチャ</th><th>おすすめ度/期間/ピックアップ</th></tr>'
                '<tr><td>武器ガチャ</td><td>12/10(木)～12/16(水)</td></tr>'
                '<tr><td>前半ガチャ</td><td>★★★★★12/16(水)～1/5(火)</td></tr>'
                '<tr><td>後半ガチャ</td><td>1/5(火)～1/26(火)</td></tr></table>')
        for day, expected in [((2026, 12, 2), "12/16"), ((2026, 12, 16), "12/16"),
                              ((2026, 12, 20), "1/5"), ((2027, 1, 2), "1/5"),
                              ((2027, 1, 6), "1/26")]:
            with self.subTest(day=day), patch.object(server, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(*day, tzinfo=server.JST)
                self.assertEqual(server.genshin_schedule_date(html)[0], expected)


    def test_trickcal_uses_variant_name_and_excludes_relic_gacha(self):
        html = ('<table><tr><th>ガチャ</th><th>おすすめ度/開催期間</th></tr>'
                '<tr><td><a href=\'#1\'>▼メイドスピッキーピックアップガチャ</a></td>'
                '<td>★★★★★〜12/3 10:59</td></tr>'
                '<tr><td>▼メイドスピッキー愛用カードガチャ</td><td>★★★★★〜12/3 10:59</td></tr>'
                '<tr><td>▼キャロット愛用カードガチャ</td><td>★★★★・〜12/3 10:59</td></tr>'
                '<tr><td>▼ピックアップ使徒選択ガチャ</td><td>★★★★・〜12/3 10:59</td></tr>'
                '</table><h3 id="1">スピッキー(メイド)ピックアップガチャ</h3>')
        with patch.object(server, "datetime", FixedDateTime):
            self.assertEqual(server.gacha_chars(html), ["スピッキー(メイド)"])
        class AfterEnd(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 4, tzinfo=tz)
        with patch.object(server, "datetime", AfterEnd):
            self.assertEqual(server.gacha_chars(html), [])

    def test_schedule_keeps_stars_inside_names(self):
        html = (
            '<table><tr><th colspan="4">前半(11/11~12/02)</th></tr>'
            '<tr><td>星神★アッハ</td><td>銀狼LV.999</td><td>火花</td><td>爻光</td></tr>'
            '<tr><th>後半(12/02~12/23)</th></tr><tr><td>後半キャラ</td></tr></table>'
        )
        with patch.object(server, "datetime", FixedDateTime):
            self.assertEqual(server.gw_schedule_banner_chars(html),
                             ["星神★アッハ", "銀狼LV.999", "火花", "爻光"])
        self.assertTrue(server._valid_name("星神☆アッハ"))
        for invalid in ("★★★★★", "★★★★☆", "123", "1.2", ""):
            self.assertFalse(server._valid_name(invalid))

    def test_end_only_periods_and_explicit_year(self):
        rows = [
            ("暴走ルーチェ", "12月10日(木) 10:59まで"),
            ("暴走ソイ", "12月10日(木) 10:59まで"),
            ("山岸風花", "11月26日(木) 10:59まで"),
            ("結城理", "2027年6月26日(土) 10:59まで"),
            ("終了キャラ", "2026年6月26日(金) 10:59まで"),
            ("水着美波", "11月19日(木) から"),
        ]
        html = '<table><tr><th>ガチャ</th><th>開催期間/ピックアップ</th></tr>'
        for name, period in rows:
            html += (f'<tr><td>PICKUP怪ドル契約</td><td>【開催期間】{period}'
                     f'【ピックアップ対象】★5怪盗「{name}」</td></tr>')
        with patch.object(server, "datetime", FixedDateTime):
            self.assertEqual(server.gacha_chars(html + '</table>'),
                             ["暴走ルーチェ", "暴走ソイ", "山岸風花", "結城理"])

    def test_current_range_excludes_upcoming_and_low_rarity(self):
        html = (
            '<table><tr><th>ガチャ</th><th>開催期間/ピックアップ</th></tr>'
            '<tr><td>前半</td><td>【開催期間】2026/11/4~2026/11/24'
            '【ピックアップ対象】★5「ミティヤ」★5「フリーナ」★4「バレリー」</td></tr>'
            '<tr><td>後半</td><td>【開催期間】2026/11/24~2026/12/15'
            '【ピックアップ対象】★5「兹白」★5「リンネア」</td></tr></table>'
        )
        with patch.object(server, "datetime", FixedDateTime):
            self.assertEqual(server.gacha_chars(html), ["ミティヤ", "フリーナ"])


class Game8TierTests(unittest.TestCase):
    def test_azur_rank_subheadings_ignore_attributes_and_other_sections(self):
        html = ('<h2>最強キャラの評価</h2><h3>SSランク</h3><table>'
                '<tr><td rowspan="3"><a href="https://game8.jp/azurpromilia/846241">'
                '<img alt="塗山小玉画像" data-src="https://img.game8.jp/tama.webp">塗山小玉</a></td></tr>'
                '<tr><td><img alt="風画像"></td></tr></table>'
                '<h3>Sランク</h3><table><tr><td><a href="https://game8.jp/azurpromilia/123">'
                '<img alt="シャル画像">シャル</a></td></tr></table>'
                '<h2>関連記事</h2><a href="/other">対象外</a>')
        self.assertEqual(server.parse_tier_game8(html), [
            {"rank": "SS", "chars": ["塗山小玉"]}, {"rank": "S", "chars": ["シャル"]}])
        links, images = server._game8_char_maps(html)
        self.assertEqual(links["塗山小玉"], "https://game8.jp/azurpromilia/846241")
        self.assertEqual(images["塗山小玉"], "https://img.game8.jp/tama.webp")

    def test_azur_current_pickup_and_endfield_format(self):
        class DecemberDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 1, tzinfo=tz)

        html = ('<table><tr><td>開催期間 2026/11/26(木)〜2026/12/17(木)4:59'
                ' おすすめ度 ★★★★☆ PU★5 塗山小玉</td></tr>'
                '<tr><td>開催期間 2026/12/17(木)〜2027/1/5(火)4:59 PU★5 源千代</td></tr>'
                '<tr><td>開催期間 2026/11/1(日)〜2026/11/26(木) PU★5 終了キャラ</td></tr></table>')
        with patch.object(server, "datetime", DecemberDateTime):
            self.assertEqual(server.game8_gacha_chars(html), ["塗山小玉"])
            self.assertEqual(server.game8_gacha_chars(html.replace('PU★5 塗山小玉', 'PUキャラ 塗山小玉')),
                             ["塗山小玉"])

    def test_rank_sections_restore_js_ranking_without_badges(self):
        html = '<div class="react-user_rating_tier_tabs-wrapper"></div>'
        expected = []
        for rank in ("SS", "S", "A", "B", "C", "D"):
            names = [rank + "キャラ甲", rank + "キャラ乙"]
            expected.append({"rank": rank, "chars": names})
            html += f'<h2>{rank}ランクキャラの評価・解説</h2><table>'
            for name in names:
                html += (f'<tr><td rowspan="2"><a href="https://game8.jp/test/123">'
                         f'<img alt="{name}画像">{name}</a></td>'
                         '<td><a href="/role"><img alt="前衛画像">前衛</a></td></tr>'
                         '<tr><td colspan="3">簡易解説</td></tr>')
            html += '</table>'
        html += ('<h2>ランキングの評価基準</h2><table><tr><td>'
                 '<a href="/other"><img alt="対象外画像">対象外</a></td></tr></table>')
        self.assertEqual(server.parse_tier_game8(html), expected)

    def test_legacy_rank_table_still_parses(self):
        html = ('<table><tr><th><img alt="SSバナー"></th>'
                '<td><img alt="ギルベルタのアイコン"></td></tr></table>')
        self.assertEqual(server.parse_tier_game8(html),
                         [{"rank": "SS", "chars": ["ギルベルタ"]}])


class LeakAndThumbnailTests(unittest.TestCase):
    def test_refresh_does_not_fetch_or_restore_leaks(self):
        source = {"id": "old", "name": "旧データ", "short": "旧",
                  "url": "news", "gamsgo": "https://www.gamsgo.com/old-leaks"}
        prev = {**source, "release_date": "12/3", "date_source": "予測（PU終了日）",
                "leak_url": source["gamsgo"], "leak_characters": [{"name": "リークキャラ"}],
                "new_characters": [{"name": "開催中キャラ"}], "tier": [{"rank": "SS", "chars": ["開催中キャラ"]}],
                "fetched_at": "2026-12-01", "error": None}
        for fail in (False, True):
            with (
                self.subTest(fail=fail),
                patch.object(server, "http_get", side_effect=OSError("offline") if fail else None,
                             return_value=""),
                patch.object(server, "resolve_gamsgo") as resolve,
            ):
                game = server.refresh_one(source, prev)
                resolve.assert_not_called()
                self.assertIsNone(game["gamsgo"])
                self.assertEqual(game["leak_characters"], [])
                self.assertEqual(game["leak_url"], "")
                self.assertEqual(game["new_characters"], prev["new_characters"])
                self.assertEqual(game["tier"], prev["tier"])

    def test_old_leak_date_is_removed(self):
        game = server._clear_leaks({"release_date": "12/10", "next_version": "9.9",
                                   "date_source": "gamsgo（リーク）", "gacha_url": "schedule"})
        self.assertEqual(game["release_date"], "未定")
        self.assertEqual(game["next_version"], "")
        self.assertEqual(game["date_source"], "")
        self.assertEqual(game["date_url"], "schedule")

    def test_p5x_pickup_aliases_use_tier_icons_and_links(self):
        source = {"id": "p5x", "name": "P5X", "short": "P5X",
                  "url": "news", "next_date_url": "schedule", "tier_url": "tier"}
        tier = '<div class="w-tier-table-ui"><ol>'
        pairs = [("暴走ルーチェ", "星輝・生命欲の暴走", "586554", "58"),
                 ("暴走ソイ", "駿・生命欲の暴走", "586874", "57")]
        for alias, canonical, article, icon in pairs:
            tier += (f'<li d-name="{canonical}" d-tier="1" '
                     f'd-img="https://img.gamewith.jp/chara_{icon}.png" '
                     f'd-link="https://gamewith.jp/p5x/{article}"></li>')
        tier += '</ol></div>'
        for alias, _, article, _ in pairs:
            tier += f"<a href='/p5x/{article}'>{alias}</a>"
        schedule = '<img alt="暴走ルーチェ" src="https://img.gamewith.jp/wrong-banner.png">'
        with (
            patch.object(server, "http_get", side_effect=lambda url: tier if url == "tier" else schedule),
            patch.object(server, "parse_gamewith", return_value={"version": ""}),
            patch.object(server, "gw_schedule_banner_chars", return_value=[]),
            patch.object(server, "gacha_chars", return_value=[p[0] for p in pairs]),
        ):
            game = server.refresh_one(source)
        self.assertIsNone(game["error"])
        self.assertEqual(game["new_characters"], [
            {"name": alias, "img": f"https://img.gamewith.jp/chara_{icon}.png",
             "url": f"https://gamewith.jp/p5x/{article}"}
            for alias, _, article, icon in pairs
        ])

    def test_article_does_not_follow_another_games_related_link(self):
        html = (
            '<article><img alt="NTE クロバネ" width="96" height="96" '
            'src="https://static.gamsgocdn.com/image/crow.webp">'
            '<a href="/ja/blog/arknights-endfield-1-6-banners">関連記事</a></article>'
        )
        with patch.object(server, "gamsgo_get", return_value=html) as get:
            _, _, chars, _ = server.resolve_gamsgo(
                "https://www.gamsgo.com/ja/blog/nte-leaks", "1.4", ["NTE"]
            )
        self.assertEqual(chars, [{
            "name": "クロバネ",
            "img": "https://static.gamsgocdn.com/image/crow.webp",
        }])
        get.assert_called_once()

    def test_cached_articles_have_game_specific_portraits(self):
        for slug, name, prefix in (
            ("hsr-leaks", "パール", "スタレ"),
            ("nte-leaks", "クロバネ", "NTE"),
        ):
            url = "https://www.gamsgo.com/ja/blog/" + slug
            with open(server._gamsgo_cache_path(url), encoding="utf-8") as f:
                html = f.read()
            with self.subTest(slug=slug), patch.object(server, "gamsgo_get", return_value=html):
                _, _, chars, _ = server.resolve_gamsgo(url, "", [prefix])
                self.assertIn(name, [c["name"] for c in chars])
                self.assertTrue(all("REPLACE_ME" not in c["img"] for c in chars))
                self.assertNotIn("アークナイツ：エンドフィールド", [c["name"] for c in chars])

    def test_gacha_uses_schedule_image_when_tier_and_leak_have_none(self):
        source = {
            "id": "starrail", "name": "崩壊：スターレイル", "short": "スタレ",
            "url": "news", "next_date_url": "schedule", "tier_url": "tier",
        }
        schedule = (
            '<img alt="パール" src="https://img.gamewith.jp/pearl.png">'
        )
        with (
            patch.object(server, "http_get", side_effect=lambda url: schedule if url == "schedule" else ""),
            patch.object(server, "parse_gamewith", return_value={"version": "Ver.4.6"}),
            patch.object(server, "gacha_chars", return_value=[]),
            patch.object(server, "gw_schedule_banner_chars", return_value=["パール"]),
        ):
            game = server.refresh_one(source)
        self.assertEqual(game["new_characters"], [{
            "name": "パール", "img": "https://img.gamewith.jp/pearl.png", "url": None,
        }])

    def test_nte_current_pickup_overrides_stale_tier_banner(self):
        source = next(s for s in server.load_sources() if s["id"] == "nte")
        self.assertEqual(source["gacha_url"], source["next_date_url"])
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 10, 26, tzinfo=tz)

        schedule = (
            '<table><tr><th>ガチャ</th><th>おすすめ度/開催期間/ピックアップ</th></tr>'
            '<tr><td>一番星</td><td>【開催期間】10月21日~11月11日まで'
            '【ピックアップ対象】Sランクキャラ「明音凛」</td></tr></table>'
        )
        with (
            patch.object(server, "http_get", side_effect=lambda url: schedule if url == source["gacha_url"] else ""),
            patch.object(server, "parse_gamewith", return_value={"version": "Ver.1.0"}),
            patch.object(server, "parse_tier", return_value=[]),
            patch.object(server, "latest_chars", return_value=["クロバネ"]),
            patch.object(server, "_tier_widget", return_value=([], [("明音凛", 1, "https://img.gamewith.jp/akane.png")])),
            patch.object(server, "_tier_links", return_value={"明音凛": "https://gamewith.jp/nte/573344"}),
            patch.object(server, "resolve_gamsgo", return_value=(None, None, [], source["gamsgo"])),
            patch.object(server, "datetime", FixedDateTime),
        ):
            game = server.refresh_one(source)
        self.assertIsNone(game["error"])
        self.assertEqual(game["new_characters"], [{
            "name": "明音凛", "img": "https://img.gamewith.jp/akane.png",
            "url": "https://gamewith.jp/nte/573344",
        }])


if __name__ == "__main__":
    unittest.main()
