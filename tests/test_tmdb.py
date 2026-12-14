"""src/tmdb.py 的单元测试(完全离线,不访问 TMDB API)。

覆盖范围:
- ``get_tv_seasons_info`` / ``get_tv_season_air_year``:季信息解析与缓存过期
- ``get_tv_id_by_season``:不带年份搜索 + 按季播出年份校验
- ``get_id_by_title_only``:年份对不上时的兜底,只在能唯一定位时采用
- ``search_tmdb_id``:按标题(可带年份)搜索、year_deviation 回退、异常重试
- ``get_info_from_tmdb``:季数>1 时优先按季校验,失败回退年份搜索,
  再失败则按标题兜底并标记 ``year_mismatch``
- ``get_info_from_tmdb_by_id``:tmdb_name 生成、分类判定、缓存、缺失日期
- ``get_movie_certification``:分级判定
- 缓存读写与"缺失日期"异常窗口
"""

import datetime

import pytest

from tmdb_fakes import (
    UNSET,
    age_cache_entry,
    movie_details,
    movie_result,
    release_dates,
    season_entry,
    sg_zh_translation,
    tv_details,
    tv_result,
)


class _FakeClock:
    """替换 src.tmdb 里的 time 模块,用于测试 6 小时异常窗口"""

    def __init__(self, now=1000.0):
        self.now = now

    def time(self):
        return self.now


# ---------------------------------------------------------------------------
# 单例
# ---------------------------------------------------------------------------


class TestSingleton:
    def test_same_instance_per_media_type(self, api, module):
        assert module.TMDB(movie=False) is module.TMDB(movie=False)
        assert module.TMDB(movie=True) is module.TMDB(movie=True)
        assert module.TMDB(movie=False) is not module.TMDB(movie=True)


# ---------------------------------------------------------------------------
# get_tv_seasons_info
# ---------------------------------------------------------------------------


class TestGetTvSeasonsInfo:
    def test_parses_seasons(self, api, tmdb):
        api.tv_details["60622"] = tv_details(
            seasons=[
                season_entry(1, "2014-04-15", 10),
                season_entry(2, "2015-10-12", 10),
            ]
        )
        assert tmdb.get_tv_seasons_info("60622") == {
            "1": {"year": 2014, "episode_count": 10},
            "2": {"year": 2015, "episode_count": 10},
        }

    def test_request_uses_minimal_append_to_response(self, api, tmdb):
        """季信息只需要 seasons 字段,不应带上 append_to_response 的大 payload"""
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(1, "2014-04-15", 10)]
        )
        tmdb.get_tv_seasons_info("60622")
        assert api.tv_details_calls == [("60622", "")]

    def test_season_keys_are_normalized(self, api, tmdb):
        """季数统一转成字符串 key;season_number 为 None 的条目跳过"""
        api.tv_details["60622"] = tv_details(
            seasons=[
                season_entry(0, None, 3),
                season_entry("1", "2014-04-15", 10),
                season_entry(None, "2020-01-01", 5),
            ]
        )
        assert tmdb.get_tv_seasons_info("60622") == {
            "0": {"year": 0, "episode_count": 3},
            "1": {"year": 2014, "episode_count": 10},
        }

    def test_missing_air_date_yields_zero_year(self, api, tmdb):
        api.tv_details["60622"] = tv_details(seasons=[season_entry(2, None, 0)])
        assert tmdb.get_tv_seasons_info("60622") == {
            "2": {"year": 0, "episode_count": 0}
        }

    def test_empty_seasons(self, api, tmdb):
        api.tv_details["60622"] = tv_details(seasons=[])
        assert tmdb.get_tv_seasons_info("60622") == {}

    def test_result_is_cached(self, api, tmdb):
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(1, "2014-04-15", 10)]
        )
        tmdb.get_tv_seasons_info("60622")
        tmdb.get_tv_seasons_info("60622")
        assert len(api.tv_details_calls) == 1

    def test_unknown_show_caches_empty_result(self, api, tmdb, cache):
        """剧集不存在(TMDbException)时缓存空结果,避免反复请求"""
        assert tmdb.get_tv_seasons_info("999") == {}
        assert cache.get("seasons_info_999") == {}
        assert tmdb.get_tv_seasons_info("999") == {}
        assert len(api.tv_details_calls) == 1

    def test_network_error_is_not_cached(self, api, tmdb, cache):
        """网络异常不写缓存,否则会一直用空结果"""
        api.tv_details_errors["60622"] = RuntimeError("connection reset")
        assert tmdb.get_tv_seasons_info("60622") == {}
        assert not cache.contains("seasons_info_60622")

    def test_expired_cache_is_refetched_and_lru_cleared(self, api, tmdb, cache):
        """缓存过期后要重新获取,并且清掉 tmdbv3api 内部的 url 级 lru 缓存

        这是"集数滞后一直误报"的关键:光让 sqlite 缓存过期不够,
        tmdbv3api 内部还按 url 缓存了响应,必须一并清理。
        """
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(1, "2014-04-15", 10)]
        )
        assert tmdb.get_tv_seasons_info("60622")["1"]["episode_count"] == 10
        assert api.core.cache_clear_calls == 0

        # TMDB 后续补上了集数
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(1, "2014-04-15", 25)]
        )

        # 未过期 → 仍用旧值,且不清理 lru
        assert tmdb.get_tv_seasons_info("60622")["1"]["episode_count"] == 10
        assert api.core.cache_clear_calls == 0

        age_cache_entry(cache, "seasons_info_60622", tmdb.season_info_cache_seconds + 1)
        assert tmdb.get_tv_seasons_info("60622")["1"]["episode_count"] == 25
        assert api.core.cache_clear_calls == 1

    def test_first_fetch_does_not_clear_lru(self, api, tmdb):
        """首次获取(缓存里没有该 key)不应触发 cache_clear"""
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(1, "2014-04-15", 10)]
        )
        tmdb.get_tv_seasons_info("60622")
        assert api.core.cache_clear_calls == 0

    def test_ttl_is_configured(self, tmdb):
        assert tmdb.season_info_cache_seconds == 6 * 60 * 60


# ---------------------------------------------------------------------------
# get_tv_season_air_year
# ---------------------------------------------------------------------------


class TestGetTvSeasonAirYear:
    @pytest.fixture(autouse=True)
    def _seasons(self, api):
        api.tv_details["60622"] = tv_details(
            seasons=[
                season_entry(1, "2014-04-15", 10),
                season_entry(5, "2023-11-21", 10),
                season_entry(2, None, 0),
            ]
        )

    def test_returns_year(self, tmdb):
        assert tmdb.get_tv_season_air_year("60622", 5) == "2023"

    def test_accepts_string_season(self, tmdb):
        assert tmdb.get_tv_season_air_year("60622", "5") == "2023"

    def test_unknown_season_returns_empty(self, tmdb):
        assert tmdb.get_tv_season_air_year("60622", 9) == ""

    def test_season_without_air_date_returns_empty(self, tmdb):
        assert tmdb.get_tv_season_air_year("60622", 2) == ""


# ---------------------------------------------------------------------------
# get_tv_id_by_season
# ---------------------------------------------------------------------------


class TestGetTvIdBySeason:
    def test_searches_without_year(self, api, tmdb):
        """核心行为:不带年份搜索,否则多季剧集查不到"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == "60622"
        assert api.tv_search_calls == [{"query": "Fargo"}]

    def test_trailing_whitespace_in_title_is_stripped(self, api, tmdb):
        """种子名解析结果可能带尾随空格(如 'Fargo '),查询前必须 strip"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo ", 5, 2023) == "60622"
        assert api.tv_search_calls == [{"query": "Fargo"}]

    @pytest.mark.parametrize(
        "season_year, expected",
        [(2022, "60622"), (2023, "60622"), (2024, "60622"), (2021, "")],
    )
    def test_season_year_tolerance(self, api, tmdb, season_year, expected):
        """季跨年播出,允许 ±1 年偏差"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, season_year) == expected

    def test_matches_by_first_air_year(self, api, tmdb):
        """部分种子名里的年份是剧集首播年份"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2014) == "60622"

    def test_skips_candidates_with_mismatched_title(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(111, "Fargo Fan Film"),
            tv_result(60622, "Fargo", first_air_date="2014-04-15"),
        ]
        api.tv_details["111"] = tv_details(seasons=[season_entry(5, "2023-11-21", 10)])
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == "60622"
        # 标题不匹配的候选根本不会被查询季信息
        assert [call[0] for call in api.tv_details_calls] == ["60622"]

    def test_matches_original_name(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(
                60622, "冰血暴", original_name="Fargo", first_air_date="2014-04-15"
            ),
            tv_result(111, "Fargo Fan Film"),
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == "60622"

    def test_single_result_accepted_without_title_match(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "法戈", first_air_date="2014-04-15")]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == "60622"

    def test_candidate_limit(self, api, tmdb, monkeypatch):
        """候选过多时只校验前 N 个,避免产生大量 tmdb 请求"""
        monkeypatch.setattr(tmdb, "season_check_max_candidates", 2)
        api.tv_search["Fargo"] = [tv_result(100 + i, "Fargo") for i in range(5)]
        for i in range(5):
            api.tv_details[str(100 + i)] = tv_details(
                seasons=[season_entry(5, "2000-01-01", 10)]
            )

        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == ""
        assert [call[0] for call in api.tv_details_calls] == ["100", "101"]

    def test_no_results(self, api, tmdb):
        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == ""
        assert api.tv_search_calls == [{"query": "Fargo"}]

    def test_search_exception_returns_empty(self, api, tmdb):
        api.tv_search_errors["Fargo"] = RuntimeError("boom")
        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == ""

    def test_season_lookup_failure_does_not_break_search(self, api, tmdb):
        """季信息查不到(如剧集不存在)时不应抛异常,继续尝试下一个候选"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        # 未准备 tv_details → 替身抛 TMDbException,被 get_tv_seasons_info 吞掉
        assert tmdb.get_tv_id_by_season("Fargo", 5, 2023) == ""


# ---------------------------------------------------------------------------
# get_id_by_title_only
# ---------------------------------------------------------------------------


class TestGetIdByTitleOnly:
    """年份对不上时的兜底:仅按标题搜索,只在能唯一定位时采用"""

    def test_single_result_is_used(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]

        assert tmdb.get_id_by_title_only("Fargo") == "60622"
        # 关键:查询不带年份
        assert api.tv_search_calls == [{"query": "Fargo"}]

    def test_no_result_returns_empty(self, api, tmdb):
        api.tv_search["Nope"] = []

        assert tmdb.get_id_by_title_only("Nope") == ""

    def test_unique_exact_match_among_many(self, api, tmdb):
        """多条结果里只有一条标题精确匹配时仍可采用"""
        api.tv_search["Fargo"] = [
            tv_result(111, "Fargo: The Series"),
            tv_result(60622, "Fargo"),
            tv_result(222, "Fargo Tales"),
        ]

        assert tmdb.get_id_by_title_only("Fargo") == "60622"

    def test_multiple_exact_matches_are_ambiguous(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo"),
            tv_result(99999, "Fargo"),
        ]

        assert tmdb.get_id_by_title_only("Fargo") == ""

    def test_no_exact_match_among_many(self, api, tmdb):
        """多条结果但都不精确匹配时放弃(避免匹配到错误的剧集)"""
        api.tv_search["Fargo"] = [
            tv_result(111, "Fargo: The Series"),
            tv_result(222, "Fargo Tales"),
        ]

        assert tmdb.get_id_by_title_only("Fargo") == ""

    def test_original_name_counts_as_match(self, api, tmdb):
        api.tv_search["Bocchi"] = [
            tv_result(111, "BOCCHI THE ROCK!", original_name="Bocchi"),
            tv_result(222, "Bocchi Tales"),
        ]

        assert tmdb.get_id_by_title_only("Bocchi") == "111"

    def test_movie_uses_movie_search(self, api, movie_tmdb):
        api.movie_search["Inception"] = [movie_result(27205, "Inception")]

        assert movie_tmdb.get_id_by_title_only("Inception") == "27205"
        assert api.tv_search_calls == []
        assert api.movie_search_calls == [{"query": "Inception"}]

    def test_movie_original_title_counts_as_match(self, api, movie_tmdb):
        api.movie_search["Inception"] = [
            movie_result(111, "Inception (Remake)", original_title="Inception"),
            movie_result(222, "Inception Tales"),
        ]

        assert movie_tmdb.get_id_by_title_only("Inception") == "111"

    def test_search_error_returns_empty(self, api, tmdb):
        api.tv_search_errors["Fargo"] = RuntimeError("boom")

        assert tmdb.get_id_by_title_only("Fargo") == ""

    def test_title_is_stripped(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]

        assert tmdb.get_id_by_title_only("Fargo ") == "60622"
        assert api.tv_search_calls == [{"query": "Fargo"}]


# ---------------------------------------------------------------------------
# search_tmdb_id
# ---------------------------------------------------------------------------


class TestSearchTmdbId:
    def test_tv_uses_first_air_date_year(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"
        assert api.tv_search_calls == [{"query": "Fargo", "first_air_date_year": 2014}]

    def test_movie_uses_year(self, api, movie_tmdb):
        api.movie_search["Inception"] = [movie_result(27205, "Inception")]
        assert movie_tmdb.search_tmdb_id("Inception", 2010) == "27205"
        assert api.movie_search_calls == [{"query": "Inception", "year": 2010}]

    def test_trailing_whitespace_in_title_is_stripped(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        assert tmdb.search_tmdb_id("Fargo ", 2014) == "60622"
        assert api.tv_search_calls == [{"query": "Fargo", "first_air_date_year": 2014}]

    def test_matches_original_name(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(60622, "冰血暴", original_name="Fargo"),
            tv_result(111, "Fargo Fan Film"),
        ]
        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"

    def test_single_result_accepted_without_title_match(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "法戈")]
        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"

    def test_title_mismatch_returns_empty(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(111, "Fargo Fan Film"),
            tv_result(222, "Fargo Documentary"),
        ]
        assert tmdb.search_tmdb_id("Fargo", 2014) == ""

    def test_no_results_returns_empty(self, api, tmdb):
        assert tmdb.search_tmdb_id("Fargo", 2014) == ""
        assert len(api.tv_search_calls) == 1

    @pytest.mark.parametrize(
        "deviation, expected_years",
        [
            (0, [2014]),
            (1, [2014, 2014]),
            (2, [2014, 2013, 2013]),
        ],
    )
    def test_year_deviation_lowers_year(self, api, tmdb, deviation, expected_years):
        """year_deviation 决定最多尝试几次,以及从第几次开始回退年份"""
        assert tmdb.search_tmdb_id("Fargo", 2014, year_deviation=deviation) == ""
        assert [c["first_air_date_year"] for c in api.tv_search_calls] == expected_years

    def test_year_deviation_finds_lower_year(self, api, tmdb):
        api.tv_search["Fargo"] = lambda params: (
            [tv_result(60622, "Fargo")] if params["first_air_date_year"] == 2013 else []
        )
        assert tmdb.search_tmdb_id("Fargo", 2014, year_deviation=2) == "60622"
        assert [c["first_air_date_year"] for c in api.tv_search_calls] == [2014, 2013]

    def test_retries_on_exception(self, api, tmdb):
        api.tv_search_errors["Fargo"] = [RuntimeError("boom"), RuntimeError("boom")]
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]

        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"
        assert len(api.tv_search_calls) == 3

    def test_gives_up_after_three_attempts(self, api, tmdb):
        api.tv_search_errors["Fargo"] = RuntimeError("boom")
        assert tmdb.search_tmdb_id("Fargo", 2014) == ""
        assert len(api.tv_search_calls) == 3


# ---------------------------------------------------------------------------
# get_info_from_tmdb
# ---------------------------------------------------------------------------


class TestGetInfoFromTmdb:
    def test_uses_season_lookup_for_multi_season(self, api, tmdb):
        """多季剧集:先用不带年份的搜索 + 按季播出年份校验"""
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "60622"
        # 只发生了不带年份的那次搜索
        assert api.tv_search_calls == [{"query": "Fargo"}]

    def test_trailing_whitespace_in_title_is_stripped(self, api, tmdb):
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo ", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "60622"
        assert api.tv_search_calls == [{"query": "Fargo"}]

    @pytest.mark.parametrize(
        "season, season_year",
        [
            ("01", "2023"),  # 第 1 季的推算年份就是种子名年份,无需校验
            ("00", "2023"),  # 特别篇不参与推算
            ("05", ""),  # 没有原始年份可校验
            ("", "2023"),  # 没有季数
            ("abc", "2023"),  # 非法季数
        ],
    )
    def test_season_lookup_skipped(self, api, tmdb, season, season_year):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details()

        tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2014},
            season=season,
            season_year=season_year,
        )

        assert api.tv_search_calls == [{"query": "Fargo", "first_air_date_year": 2014}]

    def test_falls_back_to_year_search(self, api, tmdb):
        """按季校验失败时回退到原来的(推算)年份搜索"""
        api.tv_search["Fargo"] = lambda params: (
            [tv_result(99999, "Fargo")] if "first_air_date_year" in params else []
        )
        api.tv_details["99999"] = tv_details(first_air_date="2019-01-01")

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "99999"
        assert api.tv_search_calls == [
            {"query": "Fargo"},
            {"query": "Fargo", "first_air_date_year": 2019},
        ]

    def test_movie_ignores_season_params(self, api, movie_tmdb):
        api.movie_search["Inception"] = [movie_result(27205, "Inception")]
        api.movie_details["27205"] = movie_details()

        info = movie_tmdb.get_info_from_tmdb(
            {"query": "Inception", "year": 2010},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "27205"
        assert api.tv_search_calls == []
        assert api.movie_search_calls == [{"query": "Inception", "year": 2010}]

    def test_defaults_to_current_year(self, api, tmdb):
        tmdb.get_info_from_tmdb({"query": "Fargo"})
        assert api.tv_search_calls == [
            {"query": "Fargo", "first_air_date_year": datetime.date.today().year},
            # 年份搜索失败后还会做一次"仅按标题"的兜底查询
            {"query": "Fargo"},
        ]

    def test_returns_empty_when_not_found(self, api, tmdb):
        assert (
            tmdb.get_info_from_tmdb({"query": "Nope", "first_air_date_year": 2014})
            == {}
        )

    def test_adds_tmdb_id_to_result(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details()

        info = tmdb.get_info_from_tmdb({"query": "Fargo", "first_air_date_year": 2014})

        assert info["tmdb_id"] == "60622"
        assert info["tmdb_name"] == "Fargo (2014) {tmdb-60622}"

    # -- 年份对不上时的标题兜底 ------------------------------------------

    def test_year_mismatch_multi_season(self, api, tmdb):
        """TMDB 只有 S01,种子写 S02:按季校验和年份搜索都失败,兜底按标题命中"""
        api.tv_search["Fargo"] = lambda params: (
            [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
            if params.get("first_air_date_year") in (None, 2014)
            else []
        )
        api.tv_details["60622"] = tv_details(
            first_air_date="2014-04-15",
            seasons=[season_entry(1, "2014-04-15", 10)],
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="02",
            season_year="2020",
        )

        assert info["tmdb_id"] == "60622"
        assert info["year_mismatch"] is True
        # 按季校验 -> 带年份搜索 -> 仅按标题兜底
        assert api.tv_search_calls == [
            {"query": "Fargo"},
            {"query": "Fargo", "first_air_date_year": 2019},
            {"query": "Fargo"},
        ]

    def test_year_mismatch_single_season(self, api, tmdb):
        """单季剧集也可能年份对不上(S01 不做按季校验,直接走年份搜索+兜底)"""
        api.tv_search["Fargo"] = lambda params: (
            [tv_result(60622, "Fargo", first_air_date="2014-04-15")]
            if params.get("first_air_date_year") is None
            else []
        )
        api.tv_details["60622"] = tv_details(first_air_date="2014-04-15")

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="01",
            season_year="2019",
        )

        assert info["tmdb_id"] == "60622"
        assert info["year_mismatch"] is True

    def test_year_mismatch_movie(self, api, movie_tmdb):
        """电影同样兜底:年份过滤后无结果,仅按标题能唯一定位"""
        api.movie_search["Inception"] = lambda params: (
            [movie_result(27205, "Inception", release_date="2010-07-16")]
            if params.get("year") is None
            else []
        )
        api.movie_details["27205"] = movie_details(release_date="2010-07-16")

        info = movie_tmdb.get_info_from_tmdb({"query": "Inception", "year": 1999})

        assert info["tmdb_id"] == "27205"
        assert info["year_mismatch"] is True

    def test_no_year_mismatch_on_normal_path(self, api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "60622"
        assert info["year_mismatch"] is False

    def test_ambiguous_title_does_not_fall_back(self, api, tmdb):
        """标题不唯一时不兜底,仍返回空(调用方走 Renaming failed)"""
        api.tv_search["Fargo"] = lambda params: (
            [
                tv_result(60622, "Fargo", first_air_date="2014-04-15"),
                tv_result(99999, "Fargo", first_air_date="1996-01-01"),
            ]
            if params.get("first_air_date_year") is None
            else []
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="02",
            season_year="2020",
        )

        assert info == {}

    def test_title_not_found_does_not_fall_back(self, api, tmdb):
        """标题根本搜不到时也不兜底"""
        api.tv_search["熊出没之神奇宝物2"] = []

        info = tmdb.get_info_from_tmdb(
            {"query": "熊出没之神奇宝物2", "first_air_date_year": 2026},
            season="02",
            season_year="2026",
        )

        assert info == {}

    def test_fallback_not_used_when_season_lookup_succeeds(self, api, tmdb):
        """按季校验成功时不应该多打一次仅按标题的查询"""
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        tmdb.get_info_from_tmdb(
            {"query": "Fargo", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert api.tv_search_calls == [{"query": "Fargo"}]

    def test_missing_date_falls_back_to_seed_year(self, api, movie_tmdb):
        """仅按标题匹配到、但 TMDB 条目缺上映日期时,用种子年份命名而不是抛异常

        真实例子:Cruzados.2026.1080p.NF... 匹配到 tmdb-1516345,该条目没有
        release_date,原本会让整条种子直接失败。
        """
        api.movie_search["Cruzados"] = lambda params: (
            []
            if "year" in params
            else [movie_result(1516345, "Cruzados", release_date="")]
        )
        api.movie_details["1516345"] = movie_details(
            title="Cruzados", original_title="Cruzados", release_date=""
        )

        info = movie_tmdb.get_info_from_tmdb({"query": "Cruzados", "year": 2026})

        assert info["tmdb_id"] == "1516345"
        assert info["tmdb_name"] == "Cruzados (2026) {tmdb-1516345}"
        # 仅按标题匹配 → 仍然要人工确认
        assert info["year_mismatch"] is True

    def test_missing_date_still_raises_without_seed_year(self, api, movie_tmdb):
        """种子名里没有年份时没有可信年份可用,保持原有行为(抛异常)"""
        api.movie_search["Cruzados"] = [
            movie_result(1516345, "Cruzados", release_date="")
        ]
        api.movie_details["1516345"] = movie_details(
            title="Cruzados", original_title="Cruzados", release_date=""
        )

        with pytest.raises(Exception, match="Not found first_air_date"):
            movie_tmdb.get_info_from_tmdb({"query": "Cruzados"}, year_known=False)


# ---------------------------------------------------------------------------
# get_info_from_tmdb:标题里带 aka 时的候选拆分
# ---------------------------------------------------------------------------


class TestGetInfoFromTmdbAka:
    """种子名把国际名和原名用 aka 连起来时,要拆开逐个查

    真实例子:``Colony.AKA.Gunche.2026.REPACK.2160p...``。整串查 TMDB 无结果,
    但拆出的 ``Gunche`` 能查到电影 ``군체``(tmdb-1375646)。
    """

    def test_no_aka_queries_only_once(self, api, movie_tmdb):
        """没有 aka 时不能多出任何一次查询(行为与拆分前完全一致)"""
        api.movie_search["Inception"] = [movie_result(27205, "Inception")]
        api.movie_details["27205"] = movie_details()

        movie_tmdb.get_info_from_tmdb({"query": "Inception", "year": 2010})

        assert api.movie_search_calls == [{"query": "Inception", "year": 2010}]

    def test_falls_through_to_second_candidate(self, api, movie_tmdb):
        """第一个候选查不到时用第二个候选查到结果"""
        api.movie_search["Colony AKA Gunche"] = []
        api.movie_search["Colony"] = []
        api.movie_search["Gunche"] = [
            movie_result(
                1375646, "群体", original_title="군체", release_date="2026-05-21"
            )
        ]
        api.movie_details["1375646"] = movie_details(
            title="群体", original_title="군체", release_date="2026-05-21"
        )

        info = movie_tmdb.get_info_from_tmdb(
            {"query": "Colony AKA Gunche", "year": 2026}
        )

        assert info["tmdb_id"] == "1375646"
        assert info["year_mismatch"] is False
        # 候选按原顺序逐个尝试;每个候选失败后还会做一次"仅按标题"的兜底查询
        assert [call["query"] for call in api.movie_search_calls] == [
            "Colony AKA Gunche",
            "Colony AKA Gunche",  # 仅按标题兜底
            "Colony",
            "Colony",  # 仅按标题兜底
            "Gunche",
        ]
        # 每个候选的年份搜索都带上了原始年份条件(仅按标题的兜底查询不带年份)
        assert [call.get("year") for call in api.movie_search_calls] == [
            2026,
            None,
            2026,
            None,
            2026,
        ]

    def test_clean_match_wins_over_year_mismatch(self, api, tmdb):
        """一个候选只能靠标题兜底、另一个能干净匹配时,采用干净匹配的

        否则别名里的第一个候选会把整个查询拖进人工确认流程。
        """
        api.tv_search["Colony AKA Gunche"] = []
        # Colony:带年份搜不到,只能靠"仅按标题"兜底 -> year_mismatch=True
        api.tv_search["Colony"] = lambda params: (
            [tv_result(62858, "Colony", first_air_date="2016-01-14")]
            if params.get("first_air_date_year") is None
            else []
        )
        api.tv_details["62858"] = tv_details(name="Colony", first_air_date="2016-01-14")
        # Gunche:带年份就能搜到 -> 干净匹配
        api.tv_search["Gunche"] = [
            tv_result(1375646, "군체", first_air_date="2026-05-21")
        ]
        api.tv_details["1375646"] = tv_details(name="군체", first_air_date="2026-05-21")

        info = tmdb.get_info_from_tmdb(
            {"query": "Colony AKA Gunche", "first_air_date_year": 2026}
        )

        assert info["tmdb_id"] == "1375646"
        assert info["year_mismatch"] is False

    def test_returns_first_year_mismatch_when_no_clean_match(self, api, tmdb):
        """所有候选都只能兜底匹配时,返回第一个兜底结果(交给人工确认)"""
        api.tv_search["Colony AKA Gunche"] = []
        api.tv_search["Colony"] = lambda params: (
            [tv_result(62858, "Colony")]
            if params.get("first_air_date_year") is None
            else []
        )
        api.tv_details["62858"] = tv_details(name="Colony")
        api.tv_search["Gunche"] = lambda params: (
            [tv_result(77777, "Gunche")]
            if params.get("first_air_date_year") is None
            else []
        )
        api.tv_details["77777"] = tv_details(name="Gunche")

        info = tmdb.get_info_from_tmdb(
            {"query": "Colony AKA Gunche", "first_air_date_year": 2026}
        )

        assert info["tmdb_id"] == "62858"
        assert info["year_mismatch"] is True

    def test_returns_empty_when_no_candidate_matches(self, api, tmdb):
        api.tv_search["Colony AKA Gunche"] = []
        api.tv_search["Colony"] = []
        api.tv_search["Gunche"] = []

        info = tmdb.get_info_from_tmdb(
            {"query": "Colony AKA Gunche", "first_air_date_year": 2026}
        )

        assert info == {}

    def test_aka_without_year_uses_title_only_lookup(self, api, tmdb):
        """种子名没有年份时,每个候选都走"仅按标题"查询"""
        api.tv_search["Colony AKA Gunche"] = []
        api.tv_search["Colony"] = []
        api.tv_search["Gunche"] = [tv_result(1375646, "군체")]
        api.tv_details["1375646"] = tv_details(name="군체")

        info = tmdb.get_info_from_tmdb({"query": "Colony AKA Gunche"}, year_known=False)

        assert info["tmdb_id"] == "1375646"
        assert info["year_mismatch"] is True
        assert api.tv_search_calls == [
            {"query": "Colony AKA Gunche"},
            {"query": "Colony"},
            {"query": "Gunche"},
        ]

    def test_aka_multi_season_checks_each_candidate_by_season(self, api, tmdb):
        """多季剧集:按季播出年份校验要对每个候选标题各自做一次"""
        api.tv_search["Fargo AKA Kolonie"] = []
        api.tv_search["Fargo"] = [
            tv_result(60622, "Fargo", first_air_date="2014-04-15")
        ]
        api.tv_details["60622"] = tv_details(
            seasons=[season_entry(5, "2023-11-21", 10)]
        )

        info = tmdb.get_info_from_tmdb(
            {"query": "Fargo AKA Kolonie", "first_air_date_year": 2019},
            season="05",
            season_year="2023",
        )

        assert info["tmdb_id"] == "60622"
        assert info["year_mismatch"] is False
        # 第一个候选按季校验 + 年份搜索 + 标题兜底全失败,第二个候选按季校验命中
        assert [call["query"] for call in api.tv_search_calls] == [
            "Fargo AKA Kolonie",
            "Fargo AKA Kolonie",
            "Fargo AKA Kolonie",
            "Fargo",
        ]


# ---------------------------------------------------------------------------
# get_info_from_tmdb_by_id
# ---------------------------------------------------------------------------


class TestGetInfoFromTmdbById:
    def test_zh_original_language(self, api, tmdb):
        api.tv_details["301742"] = tv_details(
            name="熊出没之神奇宝物",
            original_name="熊出没之神奇宝物",
            first_air_date="2025-10-01",
            original_language="zh",
            origin_country=["CN"],
            genres=[{"id": 16}],
        )

        info = tmdb.get_info_from_tmdb_by_id("301742")

        assert info["tmdb_name"] == "熊出没之神奇宝物 (2025) {tmdb-301742}"
        assert info["title"] == "熊出没之神奇宝物"
        assert info["year"] == "2025"
        assert info["month"] == "10"
        assert info["country"] == "CN"
        assert info["is_anime"] is True

    def test_uses_sg_zh_translation_when_title_equals_original(self, api, tmdb):
        api.tv_details["60622"] = tv_details(
            translations={"translations": [sg_zh_translation("冰血暴")]}
        )

        info = tmdb.get_info_from_tmdb_by_id("60622")

        assert info["tmdb_name"] == "[冰血暴] Fargo (2014) {tmdb-60622}"
        assert info["title"] == "冰血暴"

    def test_without_translation_uses_original_name(self, api, tmdb):
        api.tv_details["60622"] = tv_details()
        info = tmdb.get_info_from_tmdb_by_id("60622")
        assert info["tmdb_name"] == "Fargo (2014) {tmdb-60622}"

    def test_different_title_uses_bracket_form(self, api, tmdb):
        api.tv_details["60622"] = tv_details(name="冰血暴", original_name="Fargo")
        info = tmdb.get_info_from_tmdb_by_id("60622")
        assert info["tmdb_name"] == "[冰血暴] Fargo (2014) {tmdb-60622}"

    def test_long_name_falls_back_to_chinese_name(self, api, tmdb):
        """原名超长时改用中文名,避免超出文件名长度限制"""
        api.tv_details["60622"] = tv_details(name="短标题", original_name="L" * 300)
        info = tmdb.get_info_from_tmdb_by_id("60622")
        assert info["tmdb_name"] == "短标题 (2014) {tmdb-60622}"

    def test_slash_and_quote_are_sanitized(self, api, tmdb):
        api.tv_details["60622"] = tv_details(name="A/B", original_name='Say "Hi"')
        info = tmdb.get_info_from_tmdb_by_id("60622")
        assert "/" not in info["tmdb_name"]
        assert '"' not in info["tmdb_name"]
        assert "／" in info["tmdb_name"]

    def test_country_sorted_and_joined(self, api, movie_tmdb):
        api.movie_details["27205"] = movie_details(origin_country=["US", "GB"])
        info = movie_tmdb.get_info_from_tmdb_by_id("27205")
        assert info["country"] == "GB&US"

    def test_result_is_cached(self, api, tmdb):
        api.tv_details["60622"] = tv_details()
        first = tmdb.get_info_from_tmdb_by_id("60622")
        second = tmdb.get_info_from_tmdb_by_id("60622")
        assert second == first
        assert len(api.tv_details_calls) == 1

    @pytest.mark.parametrize(
        "overrides, expected",
        [
            ({"genres": [{"id": 16}]}, {"is_anime": True}),
            ({"genres": [{"id": 10764}]}, {"is_variety": True}),
            ({"genres": [{"id": 10767}]}, {"is_variety": True}),
            ({"type": "Talk Show"}, {"is_variety": True}),
            ({"type": "Reality"}, {"is_variety": True}),
            ({"type": "Documentary"}, {"is_documentary": True}),
            ({"genres": [{"id": 99}]}, {"is_documentary": True}),
            # 纪录片类型 + 剧情类型 → 不算纪录片
            ({"genres": [{"id": 99}, {"id": 18}]}, {"is_documentary": False}),
            ({"genres": [{"id": 18}]}, {}),
        ],
    )
    def test_tv_classification(self, api, tmdb, overrides, expected):
        api.tv_details["60622"] = tv_details(**overrides)
        info = tmdb.get_info_from_tmdb_by_id("60622")

        for key, value in expected.items():
            assert info[key] is value
        for key in ("is_anime", "is_documentary", "is_variety"):
            if key not in expected:
                assert info[key] is False

    def test_movie_is_nc17(self, api, movie_tmdb):
        api.movie_details["27205"] = movie_details()
        api.movie_release_dates["27205"] = release_dates(("US", ["NC-17"]))

        info = movie_tmdb.get_info_from_tmdb_by_id("27205")

        assert info["is_nc17"] is True
        assert api.movie_release_dates_calls == ["27205"]

    def test_movie_is_not_nc17_by_default(self, api, movie_tmdb):
        api.movie_details["27205"] = movie_details()
        info = movie_tmdb.get_info_from_tmdb_by_id("27205")
        assert info["is_nc17"] is False

    @pytest.mark.parametrize("first_air_date", ["", "2014"])
    def test_missing_month_raises(self, api, tmdb, first_air_date):
        api.tv_details["60622"] = tv_details(first_air_date=first_air_date)
        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")

    def test_year_only_date_raises(self, api, movie_tmdb):
        api.movie_details["27205"] = movie_details(release_date="2010")
        with pytest.raises(Exception, match="Not found first_air_date"):
            movie_tmdb.get_info_from_tmdb_by_id("27205")

    def test_missing_date_uses_fallback_year(self, api, movie_tmdb):
        """TMDB 缺上映日期时用种子年份兜底,月份按当前月份补齐

        否则整条种子都会因为取不到名字而反复失败(如 TMDB 新建条目还没填日期)。
        """
        api.movie_details["1516345"] = movie_details(
            title="Cruzados", original_title="Cruzados", release_date=""
        )
        today_month = f"{datetime.date.today().month:02d}"

        info = movie_tmdb.get_info_from_tmdb_by_id("1516345", fallback_year=2026)

        assert info["year"] == "2026"
        assert info["month"] == today_month
        assert info["tmdb_name"] == "Cruzados (2026) {tmdb-1516345}"

    def test_missing_month_keeps_tmdb_year(self, api, tmdb):
        """TMDB 只有年份没有月份时保留 TMDB 的年份,只补月份"""
        api.tv_details["60622"] = tv_details(first_air_date="2014")

        info = tmdb.get_info_from_tmdb_by_id("60622", fallback_year=2026)

        assert info["year"] == "2014"
        assert info["month"] == f"{datetime.date.today().month:02d}"


# ---------------------------------------------------------------------------
# get_movie_certification
# ---------------------------------------------------------------------------


class TestGetMovieCertification:
    @pytest.mark.parametrize(
        "entries, expected",
        [
            ((("US", ["NC-17"]),), True),
            ((("US", ["R"]),), False),
            ((("HK", ["III"]),), True),
            ((("JP", ["R18+"]),), True),
            # 有美国分级时以美国为主,忽略其他国家
            ((("US", ["R"]), ("HK", ["III"])), False),
            ((("US", ["NC-17"]), ("HK", ["III"])), True),
            ((("GB", ["18"]),), False),
            ((), False),
        ],
    )
    def test_certification(self, api, movie_tmdb, entries, expected):
        api.movie_release_dates["27205"] = release_dates(*entries)
        assert movie_tmdb.get_movie_certification("27205") is expected

    def test_error_returns_false(self, api, movie_tmdb):
        api.movie_release_dates_errors["27205"] = RuntimeError("boom")
        assert movie_tmdb.get_movie_certification("27205") is False


# ---------------------------------------------------------------------------
# 缓存读写
# ---------------------------------------------------------------------------


class TestCacheHelpers:
    def test_write_read_delete(self, api, tmdb):
        tmdb.write_cache_by_key("k", {"a": 1})
        assert tmdb.get_cache_by_key("k") == {"a": 1}

        tmdb.delete_cache_by_key("k")
        assert tmdb.get_cache_by_key("k") is None

    def test_missing_key_returns_none(self, api, tmdb):
        assert tmdb.get_cache_by_key("nope") is None

    def test_delete_missing_key_does_not_raise(self, api, tmdb):
        tmdb.delete_cache_by_key("nope")


# ---------------------------------------------------------------------------
# 缺失日期异常窗口
# ---------------------------------------------------------------------------


class TestMissingDateWindow:
    @pytest.fixture
    def clock(self, monkeypatch, module):
        clock = _FakeClock()
        monkeypatch.setattr(module, "time", clock)
        return clock

    def test_clears_lru_once_after_threshold(self, api, tmdb, clock):
        api.tv_details["60622"] = tv_details(first_air_date="")

        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        assert api.core.cache_clear_calls == 0
        assert tmdb._missing_date_first_seen_at == 1000.0

        # 阈值内不清理
        clock.now += tmdb.missing_date_clear_after_seconds - 1
        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        assert api.core.cache_clear_calls == 0

        # 超过阈值后清理一次
        clock.now += 2
        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        assert api.core.cache_clear_calls == 1

        # 只清理一次,不会反复清理
        clock.now += 10 * tmdb.missing_date_clear_after_seconds
        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        assert api.core.cache_clear_calls == 1

    def test_window_reset_after_recovery(self, api, tmdb, clock):
        api.tv_details["60622"] = tv_details(first_air_date="")

        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        clock.now += tmdb.missing_date_clear_after_seconds + 1
        with pytest.raises(Exception, match="Not found first_air_date"):
            tmdb.get_info_from_tmdb_by_id("60622")
        assert tmdb._missing_date_cache_cleared is True

        # 数据恢复 → 重置窗口
        api.tv_details["60622"] = tv_details()
        tmdb.get_info_from_tmdb_by_id("60622")
        assert tmdb._missing_date_cache_cleared is False
        assert tmdb._missing_date_first_seen_at is None


# ---------------------------------------------------------------------------
# 替身自身的健全性检查:保证测试基础设施没有悄悄失效
# ---------------------------------------------------------------------------


class TestFakeSanity:
    def test_data_dir_is_redirected_to_temp(self, module):
        """守卫:conftest 的导入顺序被改动后,测试会惄惄往生产路径写缓存"""
        assert "pmsauto-tests-" in str(module.DATA_PATH)

    def test_unset_sentinel_is_used_for_default_append_to_response(self, api, tmdb):
        api.tv_details["60622"] = tv_details()
        tmdb.get_info_from_tmdb_by_id("60622")
        assert api.tv_details_calls == [("60622", UNSET)]

    def test_unknown_media_raises_tmdb_exception(self, api, tmdb):
        from tmdbv3api.exceptions import TMDbException

        with pytest.raises(TMDbException):
            tmdb.get_info_from_tmdb_by_id("999")

    def test_callable_search_value_receives_params(self, api, tmdb):
        seen = []

        def fake(params):
            seen.append(params)
            return [tv_result(60622, "Fargo")]

        api.tv_search["Fargo"] = fake
        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"
        assert seen == [{"query": "Fargo", "first_air_date_year": 2014}]
