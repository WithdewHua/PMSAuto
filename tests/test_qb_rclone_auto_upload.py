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
