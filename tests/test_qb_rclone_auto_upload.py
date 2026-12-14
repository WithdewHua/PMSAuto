"""``src/qb_rclone_auto_upload.py`` 的单测(完全离线)。

覆盖:
- ``get_year_from_torrent_name``:从种子名提取年份(anitopy 拿不到时的兜底)
- ``get_max_episode_number``:集号解析(anime / 普通剧集)
- ``check_tv_season_mismatch``:季数/集数不一致判定
- ``main()``:年份对不上时的 need_confirm 流程(打标 + 不上传)
"""

import pytest
from qb_fakes import FakeTorrent

from src.qb_rclone_auto_upload import (
    RoundNotifier,
    check_tv_season_mismatch,
    clean_title_for_query,
    get_max_episode_number,
    get_year_from_torrent_name,
)
from tmdb_fakes import movie_details, movie_result, season_entry, tv_details, tv_result


def _video_files(count, prefix="E", suffix=".mkv", priority=1):
    return [
        {"name": f"Show/{prefix}{i:02d}{suffix}", "size": 10**9, "priority": priority}
        for i in range(1, count + 1)
    ]


# ---------------------------------------------------------------------------
# RoundNotifier:一轮的通知合并成一条发送
# ---------------------------------------------------------------------------


class TestRoundNotifier:
    """把一轮内的通知收集起来,轮次结束时只发一条汇总"""

    @staticmethod
    def _collect(monkeypatch):
        import src.qb_rclone_auto_upload as app

        sent = []
        monkeypatch.setattr(app, "send_tg_msg", lambda **kwargs: sent.append(kwargs))
        return sent

    def test_empty_does_not_send(self, monkeypatch):
        sent = self._collect(monkeypatch)

        RoundNotifier().flush()

        assert sent == []

    def test_aggregates_into_single_message(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("confirm", "A.S01", "年份对不上")
        notifier.add("failed", "B.S01", "Renaming failed")
        notifier.add("done", "C.S01", "已入库")
        notifier.flush()

        assert len(sent) == 1
        assert sent[0]["parse_mode"] == "html"
        text = sent[0]["text"]
        assert "本轮通知 3 条" in text
        assert "待人工确认 1" in text
        assert "处理失败 1" in text
        assert "已入库 1" in text
        assert "<code>A.S01</code>" in text

    def test_dedupes_identical_items(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("failed", "A.S01", "Renaming failed")
        notifier.add("failed", "A.S01", "Renaming failed")
        notifier.add("failed", "A.S01", "另一个原因")

        assert len(notifier) == 2
        notifier.flush()
        assert "处理失败 2" in sent[0]["text"]

    def test_category_order_is_fixed(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("done", "D", "")
        notifier.add("info", "E", "")
        notifier.add("failed", "B", "")
        notifier.add("confirm", "A", "")
        notifier.add("skipped", "C", "")
        notifier.add("notice", "F", "")
        notifier.flush()

        text = sent[0]["text"]
        positions = [
            text.index(title)
            for title in [
                "待人工确认",
                "处理失败",
                "提醒",
                "跳过",
                "已入库",
                "其他",
            ]
        ]
        assert positions == sorted(positions)

    def test_html_special_chars_are_escaped(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("failed", "Airota&VCB-Studio.S01", "a<b>c")
        notifier.flush()

        text = sent[0]["text"]
        assert "Airota&amp;VCB-Studio.S01" in text
        assert "a&lt;b&gt;c" in text
        # 不能出现未转义的原始字符
        assert "&VCB" not in text
        assert "<b>" not in text

    def test_caps_items_per_category(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        for i in range(RoundNotifier.MAX_ITEMS_PER_CATEGORY + 5):
            notifier.add("failed", f"Show{i}", "Renaming failed")
        notifier.flush()

        text = sent[0]["text"]
        assert f"处理失败 {RoundNotifier.MAX_ITEMS_PER_CATEGORY + 5}" in text
        assert "还有 5 条未列出" in text
        assert text.count("• <code>") == RoundNotifier.MAX_ITEMS_PER_CATEGORY

    def test_flush_clears_items(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("failed", "A", "")
        notifier.flush()
        notifier.flush()

        assert len(sent) == 1
        assert len(notifier) == 0

    def test_detail_is_optional(self, monkeypatch):
        sent = self._collect(monkeypatch)
        notifier = RoundNotifier()

        notifier.add("failed", "A.S01")
        notifier.flush()

        assert "• <code>A.S01</code>\n" in sent[0]["text"] + "\n"


# ---------------------------------------------------------------------------
# get_year_from_torrent_name
# ---------------------------------------------------------------------------


class TestGetYearFromTorrentName:
    """anitopy 只在年份带方括号时给 anime_year,点分隔的种子名要靠正则兜底"""

    @pytest.mark.parametrize(
        "name, expected",
        [
            (
                "Black.Butler.S04.2024.1080p.BluRay.Remux.AVC.FLAC.2.0-AnimeF@ADE",
                "2024",
            ),
            ("Uzaki.chan.Wants.to.Play.Double.S02.2022.1080p.BluRay.x264", "2022"),
            ("[Airota&VCB-Studio] Black Butler S04 [2024][1080p]", "2024"),
            ("Show.S01.2026.2160p.WEB-DL.H.265.DV.DDP5.1-HHWEB", "2026"),
            ("Show.2024.1080p.mkv", "2024"),
            ("Show (2019) 1080p", "2019"),
        ],
    )
    def test_extracts_year(self, name, expected):
        assert get_year_from_torrent_name(name) == expected

    @pytest.mark.parametrize(
        "name",
        [
            "The.Drop.A.Snowfall.Saga.S01.1080p.Disney+.WEB-DL.DDP.5.1.H.264-CHDWEB",
            "Show.S01.1080p.WEB-DL",
            "",
            None,
        ],
    )
    def test_returns_empty_when_no_year(self, name):
        assert get_year_from_torrent_name(name) == ""

    @pytest.mark.parametrize(
        "name",
        [
            # 分辨率里的数字不能被当成年份
            "Show.S01.1920x1080.WEB-DL",
            "Show.S01.1080p.WEB-DL",
            "Show.S01.2160p.WEB-DL",
            # 数字紧邻字母/数字时不算年份
            "Show.S01.x264.1080p",
            "Show.1080p.2024x264",
        ],
    )
    def test_ignores_resolution_like_numbers(self, name):
        assert get_year_from_torrent_name(name) == ""


class TestCleanTitleForQuery:
    """没有年份时从种子名截出的标题要整理后才能查 TMDB

    注意:只影响查询,不能改动 name 本身(name 参与 media_info_match_key)。
    """

    @pytest.mark.parametrize(
        "name, expected",
        [
            ("Black.Butler", "Black Butler"),
            ("Black.Butler.S01", "Black Butler"),
            ("Uzaki.chan.Wants.to.Play.Double.S02", "Uzaki chan Wants to Play Double"),
            ("25.Years.of.You.S01", "25 Years of You"),
            ("30.Rock.S01", "30 Rock"),
            ("Black Butler", "Black Butler"),
            ("Black_Butler_S01", "Black Butler"),
            ("Fargo.S01E05", "Fargo"),
            ("Fargo S01E05", "Fargo"),
            ("Show.E05", "Show"),
            ("Show.EP05", "Show"),
            ("Gate24", "Gate24"),
            ("  Black  Butler  ", "Black Butler"),
            ("", ""),
            (None, ""),
        ],
    )
    def test_cleans_title(self, name, expected):
        assert clean_title_for_query(name) == expected

    def test_does_not_strip_year_like_suffix(self):
        """不能把标题里的数字误当季数去掉"""
        assert clean_title_for_query("Show.2024") == "Show 2024"


# ---------------------------------------------------------------------------
# get_max_episode_number
# ---------------------------------------------------------------------------


class TestGetMaxEpisodeNumber:
    def test_non_anime_uses_episode_regex(self):
        torrent = FakeTorrent("Show", files=_video_files(5))
        assert get_max_episode_number(torrent) == 5

    def test_non_anime_recognizes_sxxexx(self):
        torrent = FakeTorrent(
            "Show",
            files=[
                {"name": "Show/S01E07.mkv", "size": 1, "priority": 1},
                {"name": "Show/S01E12.mkv", "size": 1, "priority": 1},
            ],
        )
        assert get_max_episode_number(torrent) == 12

    def test_anime_uses_anitopy(self):
        torrent = FakeTorrent(
            "Show",
            files=[
                {
                    "name": "Show/[Group] Show - 03 [1080p].mkv",
                    "size": 1,
                    "priority": 1,
                },
                {
                    "name": "Show/[Group] Show - 11 [1080p].mkv",
                    "size": 1,
                    "priority": 1,
                },
            ],
        )
        assert get_max_episode_number(torrent, is_anime=True) == 11

    def test_anime_episode_range_uses_last(self):
        torrent = FakeTorrent(
            "Show",
            files=[
                {
                    "name": "Show/[Group] Show - 01-28 [1080p].mkv",
                    "size": 1,
                    "priority": 1,
                }
            ],
        )
        assert get_max_episode_number(torrent, is_anime=True) == 28

    def test_skips_zero_priority_files(self):
        torrent = FakeTorrent(
            "Show",
            files=[
                {"name": "Show/E01.mkv", "size": 1, "priority": 1},
                {"name": "Show/E99.mkv", "size": 1, "priority": 0},
            ],
        )
        assert get_max_episode_number(torrent) == 1

    def test_skips_non_video_files(self):
        torrent = FakeTorrent(
            "Show",
            files=[
                {"name": "Show/E01.mkv", "size": 1, "priority": 1},
                {"name": "Show/E99.srt", "size": 1, "priority": 1},
                {"name": "Show/E98.nfo", "size": 1, "priority": 1},
            ],
        )
        assert get_max_episode_number(torrent) == 1

    def test_returns_zero_when_unparsable(self):
        torrent = FakeTorrent(
            "Show", files=[{"name": "Show/sample.mkv", "size": 1, "priority": 1}]
        )
        assert get_max_episode_number(torrent) == 0

    def test_empty_file_list(self):
        torrent = FakeTorrent("Show", files=[])
        assert get_max_episode_number(torrent) == 0


# ---------------------------------------------------------------------------
# check_tv_season_mismatch
# ---------------------------------------------------------------------------


class TestCheckTvSeasonMismatch:
    def test_no_season_returns_empty(self, tmdb):
        torrent = FakeTorrent("Show", files=_video_files(3))
        assert check_tv_season_mismatch(tmdb, "111", "", torrent) == ""

    def test_season_not_in_tmdb(self, api, tmdb):
        api.tv_details["111"] = tv_details(seasons=[season_entry(1, "2022-10-09", 12)])
        torrent = FakeTorrent("Show", files=_video_files(3))

        reason = check_tv_season_mismatch(tmdb, "111", "09", torrent)

        assert "season 09 is not in tmdb" in reason
        assert "1" in reason  # 列出 tmdb 已有的季

    def test_episode_count_exceeded(self, api, tmdb):
        api.tv_details["111"] = tv_details(seasons=[season_entry(1, "2022-10-09", 2)])
        torrent = FakeTorrent("Show", files=_video_files(5))

        reason = check_tv_season_mismatch(tmdb, "111", "01", torrent)

        assert reason == "max episode 5 exceeds tmdb season 01 episode count 2"

    def test_within_episode_count_is_ok(self, api, tmdb):
        api.tv_details["111"] = tv_details(seasons=[season_entry(1, "2022-10-09", 12)])
        torrent = FakeTorrent("Show", files=_video_files(5))

        assert check_tv_season_mismatch(tmdb, "111", "01", torrent) == ""

    def test_special_season_only_checks_existence(self, api, tmdb):
        """S00 特别篇本身不规则,只校验该季是否存在"""
        api.tv_details["111"] = tv_details(seasons=[season_entry(0, "2021-01-01", 1)])
        torrent = FakeTorrent("Show", files=_video_files(50))

        assert check_tv_season_mismatch(tmdb, "111", "00", torrent) == ""

    def test_placeholder_season_is_not_reported(self, api, tmdb):
        """占位季(air_date 空 / episode_count=0):集数无从校验,不报不一致"""
        api.tv_details["111"] = tv_details(
            seasons=[
                season_entry(1, "2022-10-09", 12),
                season_entry(2, "", 0),
            ]
        )
        torrent = FakeTorrent("Show", files=_video_files(50))

        assert check_tv_season_mismatch(tmdb, "111", "02", torrent) == ""

    def test_missing_seasons_info_is_skipped(self, api, tmdb):
        """拿不到季信息(如剧集不存在)时不报不一致,只记日志"""
        # 未准备 tv_details → 替身抛 TMDbException,被 get_tv_seasons_info 吞掉
        torrent = FakeTorrent("Show", files=_video_files(3))

        assert check_tv_season_mismatch(tmdb, "999", "01", torrent) == ""

    def test_season_number_is_normalized(self, api, tmdb):
        """S01 / 1 / 01 都应归一到同一季"""
        api.tv_details["111"] = tv_details(seasons=[season_entry(1, "2022-10-09", 2)])
        torrent = FakeTorrent("Show", files=_video_files(5))

        for season in ("1", "01", " 01 "):
            assert "exceeds" in check_tv_season_mismatch(tmdb, "111", season, torrent)


# ---------------------------------------------------------------------------
# main():年份对不上时的 need_confirm 流程
# ---------------------------------------------------------------------------


def _fargo_only_s01(api):
    """TMDB 只有 S01(2014),其余年份一律搜不到"""
    api.tv_search["Fargo"] = lambda params: (
        [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
        if params.get("first_air_date_year") in (None, 2014)
        else []
    )
    api.tv_details["60622"] = tv_details(
        first_air_date="2014-04-15",
        seasons=[season_entry(1, "2014-04-15", 10)],
    )


def _fargo_s05(api):
    """TMDB 有 S05(2023),年份过滤按真实 TMDB 的行为生效"""
    api.tv_search["Fargo"] = lambda params: (
        [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
        if params.get("first_air_date_year") in (None, 2014)
        else []
    )
    api.tv_details["60622"] = tv_details(
        first_air_date="2014-04-15",
        seasons=[
            season_entry(1, "2014-04-15", 10),
            season_entry(5, "2023-11-21", 10),
        ],
    )


class TestMainYearMismatch:
    def test_multi_season_year_mismatch_needs_confirm(self, api, run_main):
        """TMDB 只有 S01,种子写 S02:兜底按标题命中后强制人工确认,不上传"""
        _fargo_only_s01(api)

        result = run_main(FakeTorrent("Fargo.S02.2020.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.tagged_tags == [["T60622", "S02", "need_confirm"]]
        assert result.uploads == []
        assert any("无法按年份匹配" in text for text in result.tg_texts)

    def test_year_mismatch_with_valid_season_still_needs_confirm(self, api, run_main):
        """年份对不上但季数/集数都正常时,仍必须人工确认

        没有 year_mismatch 标志的话,季数/集数校验会通过,种子会被自动上传到
        "仅按标题"匹配到的剧集目录(可能是错的)。
        """
        _fargo_s05(api)

        # S05 播出年是 2023,种子写 2025 -> 年份校验失败
        result = run_main(FakeTorrent("Fargo.S05.2025.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.tagged_tags == [["T60622", "S05", "need_confirm"]]
        assert result.uploads == []

    def test_ambiguous_title_falls_back_to_renaming_failed(self, api, run_main):
        """标题不唯一时不兜底,仍走 Renaming failed"""
        api.tv_search["Fargo"] = lambda params: (
            [
                tv_result(60622, "Fargo", first_air_date="2014-04-15"),
                tv_result(99999, "Fargo", first_air_date="1996-01-01"),
            ]
            if params.get("first_air_date_year") is None
            else []
        )
        api.tv_details["60622"] = tv_details(first_air_date="2014-04-15")

        result = run_main(FakeTorrent("Fargo.S02.2020.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.tagged_tags == []
        assert result.uploads == []
        assert any("Renaming" in text for text in result.tg_texts)

    def test_normal_path_uploads(self, api, run_main):
        """年份对得上时走正常路径:不打 need_confirm,正常上传"""
        _fargo_s05(api)

        result = run_main(FakeTorrent("Fargo.S05.2023.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 05"
        ]
        # 上传成功后只打 up_done,不打 need_confirm
        assert result.tagged_tags == [["up_done"]]

    def test_confirmed_torrent_uploads_without_retagging(self, api, run_main):
        """人工确认后(T 标签已在、need_confirm 已移除)直接上传,不反复打标

        走的是"按 tmdb_id 查详情"分支,该分支不设置 year_mismatch,
        因此不会因为年份依旧对不上而被重新打标。
        """
        _fargo_s05(api)

        result = run_main(
            FakeTorrent("Fargo.S05.2025.1080p.WEB-DL", tags="A-test, T60622, S05")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 05"
        ]
        # 不会再被重新打上 need_confirm
        assert result.tagged_tags == [["up_done"]]

    def test_existing_need_confirm_tag_is_skipped(self, api, run_main):
        """已带 need_confirm 的种子不做任何处理,避免通知刷屏"""
        _fargo_only_s01(api)

        result = run_main(
            FakeTorrent("Fargo.S02.2020.1080p.WEB-DL", tags="A-test, need_confirm")
        )

        assert result.exceptions == []
        assert result.tagged_tags == []
        assert result.uploads == []
        assert result.tg_texts == []


class TestMainNoYearInName:
    """种子名里没有年份时(所有分类):不做年份过滤,按标题查 + 强制人工确认

    非动漫分支原本在没匹配到年份时**根本不查 TMDB**,直接 Renaming failed
    (代码里原本留了 `todo: 未匹配到年份时,也进行一次匹配查询`)。
    """

    def test_tvshow_without_year_needs_confirm(self, api, run_main):
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(1, "2008-10-02", 24)],
        )

        # 没有年份,也没有 Sxx 季数
        result = run_main(FakeTorrent("Black.Butler.1080p.BluRay.mkv"))

        assert result.exceptions == []
        assert result.tagged_tags == [["T50712", "need_confirm"]]
        assert result.uploads == []
        assert any("没有年份" in text for text in result.tg_texts)

    def test_tvshow_without_year_but_with_season(self, api, run_main):
        """有 Sxx 但没有年份:季数标签要带上,便于人工确认"""
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(1, "2008-10-02", 24)],
        )

        result = run_main(FakeTorrent("Black.Butler.S01.1080p.BluRay.mkv"))

        assert result.exceptions == []
        assert result.tagged_tags == [["T50712", "S01", "need_confirm"]]
        assert result.uploads == []

    def test_movie_without_year_needs_confirm(self, api, run_main):
        api.movie_search["Inception"] = [movie_result(27205, "Inception")]
        api.movie_details["27205"] = movie_details()

        result = run_main(FakeTorrent("Inception.1080p.BluRay.mkv", category="Movies"))

        assert result.exceptions == []
        assert result.tagged_tags == [["T27205", "need_confirm"]]
        assert result.uploads == []

    def test_movie_with_missing_release_date_needs_confirm(self, api, run_main):
        """仅按标题匹配到、但 TMDB 条目缺上映日期时不再报错,而是打 need_confirm

        真实例子:Cruzados.2026.1080p.NF.WEB-DL... 匹配到 tmdb-1516345(没有
        release_date),原本每轮都“Exception happens while handling torrent”,
        种子永远无法上传。现在用种子年份命名并交给人工确认。
        """
        api.movie_search["Cruzados"] = lambda params: (
            [] if "year" in params else [movie_result(1516345, "Cruzados")]
        )
        api.movie_details["1516345"] = movie_details(
            title="Cruzados", original_title="Cruzados", release_date=""
        )

        result = run_main(
            FakeTorrent(
                "Cruzados.2026.1080p.NF.WEB-DL.H.264.DDP5.1.Atmos-HHWEB",
                category="Movies",
            )
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["T1516345", "need_confirm"]]
        assert result.uploads == []

    def test_without_year_ambiguous_title_still_fails(self, api, run_main):
        """标题不唯一时仍走 Renaming failed"""
        api.tv_search["Black Butler"] = [
            tv_result(50712, "Black Butler"),
            tv_result(99999, "Black Butler"),
        ]

        result = run_main(FakeTorrent("Black.Butler.1080p.BluRay.mkv"))

        assert result.exceptions == []
        assert result.tagged_tags == []
        assert result.uploads == []
        assert any("Renaming" in text for text in result.tg_texts)

    def test_without_year_not_found_still_fails(self, api, run_main):
        api.tv_search["Nope"] = []

        result = run_main(FakeTorrent("Nope.1080p.BluRay.mkv"))

        assert result.exceptions == []
        assert result.tagged_tags == []
        assert result.uploads == []

    def test_confirmed_no_year_torrent_uploads(self, api, run_main):
        """人工确认后正常上传"""
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(1, "2008-10-02", 24)],
        )

        result = run_main(
            FakeTorrent("Black.Butler.S01.1080p.BluRay.mkv", tags="A-test, T50712, S01")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Black Butler (2008) {tmdb-50712}/Season 01"
        ]
        assert result.tagged_tags == [["up_done"]]


class TestMainRoundNotification:
    """一轮内的多条通知只发一条 TG 汇总消息"""

    def test_multiple_torrents_produce_single_message(self, api, run_main):
        """两个种子都失败时:打标各自进行,但 TG 只发一条汇总"""
        api.tv_search["Nope"] = []
        api.tv_search["Nada"] = []

        result = run_main(
            [
                FakeTorrent("Nope.S01.1080p.WEB-DL"),
                FakeTorrent("Nada.S01.1080p.WEB-DL"),
            ]
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert len(result.tg_msgs) == 1
        text = result.tg_msgs[0]["text"]
        assert result.tg_msgs[0]["parse_mode"] == "html"
        assert "本轮通知 2 条" in text
        assert "处理失败 2" in text
        assert "<code>Nope.S01.1080p.WEB-DL</code>" in text
        assert "<code>Nada.S01.1080p.WEB-DL</code>" in text

    def test_mixed_categories_in_one_message(self, api, run_main):
        """待确认 + 失败 + 已入库 混在一轮里也只发一条"""
        # 年份对不上 -> 待人工确认
        api.tv_search["Fargo"] = lambda params: (
            [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
            if params.get("first_air_date_year") in (None, 2014)
            else []
        )
        api.tv_details["60622"] = tv_details(
            first_air_date="2014-04-15",
            seasons=[season_entry(1, "2014-04-15", 10)],
        )
        # 正常入库
        api.tv_search["Slow Horses"] = [tv_result(95480, "Slow Horses")]
        api.tv_details["95480"] = tv_details(
            name="Slow Horses",
            original_name="Slow Horses",
            first_air_date="2022-04-01",
            seasons=[season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            [
                FakeTorrent("Fargo.S02.2020.1080p.WEB-DL"),
                FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            ]
        )

        assert result.exceptions == []
        assert len(result.tg_msgs) == 1
        text = result.tg_msgs[0]["text"]
        assert "本轮通知 2 条" in text
        assert "待人工确认 1" in text
        assert "已入库 1" in text
        # 待人工确认排在已入库前面
        assert text.index("待人工确认") < text.index("已入库")

    def test_no_notification_when_nothing_happens(self, api, run_main):
        """本轮没有任何通知时不发消息"""
        result = run_main([])

        assert result.exceptions == []
        assert result.tg_msgs == []

    def test_need_confirm_skip_does_not_notify(self, api, run_main):
        """已带 need_confirm 的种子直接跳过,不产生通知"""
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details()

        result = run_main(
            FakeTorrent("Fargo.S02.2020.1080p.WEB-DL", tags="A-test, need_confirm")
        )

        assert result.tg_msgs == []

    def test_flush_runs_even_if_round_raises(self, api, run_main, monkeypatch):
        """轮次中途抛异常时,已收集的通知仍要发出去(不能默默丢掉)"""
        import src.qb_rclone_auto_upload as app

        api.tv_search["Nope"] = []

        def boom(*args, **kwargs):
            raise RuntimeError("dump failed")

        monkeypatch.setattr(app, "dump_json", boom)

        result = run_main(FakeTorrent("Nope.S01.1080p.WEB-DL"))

        # 轮次级异常被吞掉并记录
        assert len(result.exceptions) == 1
        # 但通知仍然发出去了
        assert len(result.tg_msgs) == 1
        assert "处理失败 1" in result.tg_msgs[0]["text"]


class TestMainAnimeYearExtraction:
    """anitopy 拿不到年份时用正则兜底,否则多季动漫无法按季播出年份匹配

    实测生产日志:Black Butler S04/S05、Uzaki S02 这类点分隔的种子名,
    anitopy 只给出 anime_title/anime_season,anime_year 为空,导致 year 退化成
    今天 -> 按季校验和年份搜索都失败 -> Renaming failed。
    """

    def test_anime_with_dot_separated_year_resolves_by_season(self, api, run_main):
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[
                season_entry(1, "2008-10-02", 24),
                season_entry(4, "2024-04-13", 11),
                season_entry(5, "2025-04-05", 13),
            ],
        )

        result = run_main(
            FakeTorrent(
                "Black.Butler.S04.2024.1080p.BluRay.Remux.AVC.FLAC.2.0-AnimeF@ADE",
                category="Anime",
            )
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-Anime:/Inbox/Anime/Black Butler (2008) {tmdb-50712}/Season 04"
        ]
        # 上传成功后打上 up_done(没有 need_confirm)
        assert result.tagged_tags == [["up_done"]]

    def test_anime_year_is_used_as_season_year(self, api, run_main):
        """种子名里的年份要作为该季播出年份传给 TMDB(而不是推算出的首播年)"""
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(5, "2025-04-05", 13)],
        )

        run_main(
            FakeTorrent(
                "Black.Butler.S05.2025.1080p.BluRay.Remux.AVC.FLAC.2.0-AnimeF@ADE",
                category="Anime",
            )
        )

        # 按季校验:不带年份搜索一次(命中 S05 的播出年 2025)
        assert api.tv_search_calls == [{"query": "Black Butler"}]

    def test_anime_without_year_needs_confirm(self, api, run_main):
        """种子名里没有年份时不做年份过滤,直接按标题查并强制人工确认

        拿一个假年份(今天)去过滤只会把正确结果滤掉,所以此时不传年份。
        """
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(1, "2008-10-02", 24)],
        )

        result = run_main(
            FakeTorrent("[Group] Black Butler S01 [1080p].mkv", category="Anime")
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["T50712", "S01", "need_confirm"]]
        assert result.uploads == []
        assert any("没有年份" in text for text in result.tg_texts)
        # 只发生一次不带年份的搜索
        assert api.tv_search_calls == [{"query": "Black Butler"}]

    def test_anime_without_year_in_name_still_queries(self, api, run_main):
        """种子名里没有年份时退化成今天,不会崩(只是可能匹配不上)"""
        api.tv_search["Black Butler"] = []

        result = run_main(
            FakeTorrent(
                "[Group] Black Butler S04 [1080p].mkv",
                category="Anime",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []


# ---------------------------------------------------------------------------
# main():季数/集数校验的打标与跳过
# ---------------------------------------------------------------------------


def _fargo_s01_ten_episodes(api):
    """TMDB 上 Fargo 只有 S01,该季 10 集"""
    api.tv_search["Fargo"] = [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
    api.tv_details["60622"] = tv_details(
        first_air_date="2014-04-15",
        seasons=[season_entry(1, "2014-04-15", 10)],
    )


def _episode_files(torrent_name, episodes):
    """构造种子内文件列表(名字带种子名前缀,与 qBittorrent 返回的一致)"""
    return [
        {
            "name": f"{torrent_name}/E{episode:02d}.mkv",
            "size": 10**9,
            "priority": 1,
        }
        for episode in episodes
    ]


def _episode_names(episodes):
    return [f"E{episode:02d}.mkv" for episode in episodes]


class TestMainSeasonMismatch:
    """季数/集数不一致时打 wait_tmdb;已校验过或已人工确认的不再重复校验"""

    def test_pack_beyond_season_is_flagged(self, api, run_main):
        """整季包集号超出该季集数:打标等 tmdb 补数据,本轮不上传"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        # 12 集的包,TMDB 该季只有 10 集
        torrent = FakeTorrent(name, files=_episode_files(name, range(1, 13)))

        result = run_main(torrent, files=_episode_names(range(1, 13)))

        assert result.exceptions == []
        assert result.tagged_tags == [["T60622", "S01", "wait_tmdb"]]
        assert result.uploads == []
        assert any("exceeds" in text for text in result.tg_texts)

    def test_existing_record_skips_season_check(self, api, run_main):
        """同一 key 已有记录(tmdb_id 已确定)时不再校验,直接上传

        分集种子(每集一个种子、种子名里没有集号)会命中同一条记录。如果每集都
        拿单个文件的"集号"去跟"整季集数"比,刚开播的季(TMDB 只登记了 1 集)必然
        误报 —— 生产上 她的局 S01 就是这样,12 个分集种子全被打标。
        """
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        # 单集种子,文件是 E12 —— 集号 12 超过该季的 10 集
        torrent = FakeTorrent(name, files=_episode_files(name, [12]))

        result = run_main(
            torrent,
            files=_episode_names([12]),
            records={
                "TVShows_Fargo _2014_S01_DL": {
                    "tags": ["A-test"],
                    "category": "TVShows",
                    "tmdb_name": "Fargo (2014) {tmdb-60622}",
                    "tmdb_id": "60622",
                }
            },
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["up_done"]]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 01"
        ]

    def test_record_without_tmdb_id_still_checks(self, api, run_main):
        """记录里没有 tmdb_id 时不算"已校验过",仍要校验"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, range(1, 13)))

        result = run_main(
            torrent,
            files=_episode_names(range(1, 13)),
            records={
                "TVShows_Fargo _2014_S01_DL": {
                    "tags": ["A-test"],
                    "category": "TVShows",
                }
            },
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["T60622", "S01", "wait_tmdb"]]
        assert result.uploads == []

    def test_confirmed_torrent_skips_season_check(self, api, run_main):
        """人工确认后(T 标签已在、wait_tmdb 已移除)直接上传,不反复打标"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(
            name,
            tags="A-test, T60622, S01",
            files=_episode_files(name, range(1, 13)),
        )

        result = run_main(torrent, files=_episode_names(range(1, 13)))

        assert result.exceptions == []
        assert result.tagged_tags == [["up_done"]]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 01"
        ]

    def test_single_episode_without_record_is_still_flagged(self, api, run_main):
        """已知残留:没有记录时,单集种子仍会因"集号 > 整季集数"被打标

        校验判据是"文件里的最大集号 > 该季集数",对整季包成立;对单集种子则把
        "这一集的集号"当成了"这一季的集数"。新剧首播时(TMDB 只登记 1 集)第一个
        到达的分集种子会被误报一次,TMDB 补上集数后自动重试通过(见后面的用例)。
        """
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, [12]))

        result = run_main(torrent, files=_episode_names([12]))

        assert result.exceptions == []
        assert result.tagged_tags == [["T60622", "S01", "wait_tmdb"]]
        assert result.uploads == []

    def test_wait_tmdb_retries_when_tmdb_catches_up(self, api, run_main):
        """TMDB 补上集数后自动去掉 wait_tmdb 标签并正常上传,无需人工处理"""
        _fargo_s01_ten_episodes(api)
        api.tv_details["60622"] = tv_details(
            first_air_date="2014-04-15",
            seasons=[season_entry(1, "2014-04-15", 12)],
        )
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(
            name,
            tags="A-test, T60622, S01, wait_tmdb",
            files=_episode_files(name, range(1, 13)),
        )

        result = run_main(torrent, files=_episode_names(range(1, 13)))

        assert result.exceptions == []
        assert result.qbt.removed_tags == [(torrent.hash, "wait_tmdb")]
        assert result.tagged_tags == [["up_done"]]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 01"
        ]

    def test_wait_tmdb_keeps_waiting_when_still_mismatched(self, api, run_main):
        """TMDB 还没补上时继续等:不重复打标、不通知、不上传"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(
            name,
            tags="A-test, T60622, S01, wait_tmdb",
            files=_episode_files(name, range(1, 13)),
        )

        result = run_main(torrent, files=_episode_names(range(1, 13)))

        assert result.exceptions == []
        assert result.qbt.removed_tags == []
        assert result.tagged_tags == []
        assert result.uploads == []
        assert result.tg_texts == []

    def test_wait_tmdb_without_t_s_tag_keeps_waiting(self, api, run_main):
        """wait_tmdb 标签不全(没有 T/S)时无从校验,保持现状等人工处理"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(
            name,
            tags="A-test, wait_tmdb",
            files=_episode_files(name, range(1, 13)),
        )

        result = run_main(torrent, files=_episode_names(range(1, 13)))

        assert result.exceptions == []
        assert result.qbt.removed_tags == []
        assert result.tagged_tags == []
        assert result.uploads == []

    def test_successful_upload_remembers_season(self, api, run_main):
        """上传成功后记下这一季,之后同季再有集号超出就不再打标"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, range(1, 6)))

        result = run_main(torrent, files=_episode_names(range(1, 6)))

        assert result.exceptions == []
        assert result.uploaded_seasons == ["TVShows_Fargo_2014_S01_DL"]

    def test_uploaded_season_allows_episode_overflow(self, api, run_main):
        """这一季已经上传过:集号超出只是 tmdb 没更新,直接放行不再等"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, range(1, 13)))

        result = run_main(
            torrent,
            files=_episode_names(range(1, 13)),
            uploaded_seasons=["TVShows_Fargo_2014_S01_DL"],
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["up_done"]]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 01"
        ]

    def test_wait_tmdb_released_when_season_already_uploaded(self, api, run_main):
        """wait_tmdb 的种子所属季已上传过:直接去掉标签上传,不等 tmdb"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01.2014.1080p.WEB-DL"
        torrent = FakeTorrent(
            name,
            tags="A-test, T60622, S01, wait_tmdb",
            files=_episode_files(name, range(1, 13)),
        )

        result = run_main(
            torrent,
            files=_episode_names(range(1, 13)),
            uploaded_seasons=["TVShows_Fargo_2014_S01_DL"],
        )

        assert result.exceptions == []
        assert result.qbt.removed_tags == [(torrent.hash, "wait_tmdb")]
        assert result.tagged_tags == [["up_done"]]

    def test_per_episode_name_with_year_is_queryable(self, api, run_main):
        """名字里带集号又带年份的种子:查 TMDB 时要去掉集号,否则必然匹配不到"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01E05.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, [5]))

        result = run_main(torrent, files=_episode_names([5]))

        assert result.exceptions == []
        assert api.tv_search_calls == [{"query": "Fargo", "first_air_date_year": 2014}]
        assert result.tagged_tags == [["up_done"]]

    def test_per_episode_torrent_shares_season_key(self, api, run_main):
        """带集号的分集种子命中同一季的 key:这一季上传过就直接放行"""
        _fargo_s01_ten_episodes(api)
        name = "Fargo.S01E12.2014.1080p.WEB-DL"
        torrent = FakeTorrent(name, files=_episode_files(name, [12]))

        result = run_main(
            torrent,
            files=_episode_names([12]),
            uploaded_seasons=["TVShows_Fargo_2014_S01_DL"],
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["up_done"]]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Fargo (2014) {tmdb-60622}/Season 01"
        ]
