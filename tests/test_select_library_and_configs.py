"""``select_library_and_configs`` 的直接单测(完全离线)。

这个函数决定种子最终进哪个媒体库、用哪个 rclone 远端/挂载点,是按年份分段的:
比如 TVShows 在 2024 及以前放 ``/Media``(GD-TVShows),2025 起放 ``/Media2``
(GD-TVShows2)。选错会导致文件落到错误的挂载点。

这里用一份和生产 ``settings.tpl.py`` 同形状的映射表(带年份区间)来测,而不是
用 ``src/settings.py`` 里那份(所有区间都是 ``(None, None)``,测不出分段逻辑)。
"""

import pytest

import src.qb_rclone_auto_upload as app
from src.qb_rclone_auto_upload import select_library_and_configs

OLD = {"rclone": "GD-TVShows", "local": "TVShows", "mount_point": "/Media"}
NEW = {"rclone": "GD-TVShows2", "local": "TVShows", "mount_point": "/Media2"}
OLD_MOVIES = {"rclone": "GD-Movies", "local": "Movies", "mount_point": "/Media"}
NEW_MOVIES = {"rclone": "GD-Movies2", "local": "Movies", "mount_point": "/Media2"}
ANIME_OLD = {"rclone": "GD-TVShows", "local": "Anime", "mount_point": "/Media"}
ANIME_NEW = {"rclone": "GD-TVShows2", "local": "Anime", "mount_point": "/Media2"}
VARIETY = {"rclone": "GD-TVShows2", "local": "VarietyShows", "mount_point": "/Media2"}
DOCUMENTARY = {
    "rclone": "GD-TVShows2",
    "local": "Documentary",
    "mount_point": "/Media2",
}
NSFW = {"rclone": "GD-NSFW", "local": "NSFW", "mount_point": "/Media"}

#: 与生产 settings.tpl.py 同形状(按年份分两段)
MAPPING = {
    "TVShows": [((None, 2024), OLD), ((2025, None), NEW)],
    "Anime": [((None, 2024), ANIME_OLD), ((2025, None), ANIME_NEW)],
    "VarietyShows": [((None, None), VARIETY)],
    "Documentary": [((None, None), DOCUMENTARY)],
    "Movies": [((None, 2024), OLD_MOVIES), ((2025, None), NEW_MOVIES)],
    "NSFW": [((None, None), NSFW)],
}


@pytest.fixture
def mapping(monkeypatch):
    """把模块里的配置表换成带年份区间的版本"""
    monkeypatch.setattr(app, "CATEGORY_SETTINGS_MAPPING", MAPPING)
    return MAPPING


def select(
    category="TVShows",
    *,
    is_anime=False,
    is_variety=False,
    is_documentary=False,
    query_flag=True,
    tmdb_name="",
    year="2022",
):
    return select_library_and_configs(
        category=category,
        is_anime=is_anime,
        is_variety=is_variety,
        is_documentary=is_documentary,
        query_flag=query_flag,
        tmdb_name=tmdb_name,
        year=year,
    )


# ---------------------------------------------------------------------------
# 年份分段
# ---------------------------------------------------------------------------


class TestYearRanges:
    @pytest.mark.parametrize(
        ("year", "expected"),
        [
            ("2000", OLD),  # 早于第一段的上界
            ("2024", OLD),  # 上界包含在内
            ("2025", NEW),  # 下界包含在内
            ("2030", NEW),  # 晚于第二段的下界
        ],
    )
    def test_boundaries_are_inclusive(self, mapping, year, expected):
        _, configs, _ = select(year=year)

        assert configs == expected

    def test_year_gap_returns_no_config(self, mapping, monkeypatch):
        """年份落在两段之间(配置有空洞)时返回空 configs,调用方应跳过"""
        monkeypatch.setitem(
            MAPPING,
            "TVShows",
            [((None, 2020), OLD), ((2025, None), NEW)],
        )

        _, configs, _ = select(year="2022")

        assert not configs

    def test_first_matching_range_wins(self, mapping, monkeypatch):
        """区间重叠时取第一个匹配的(靠 break),不是最后一个

        配置表按顺序写,越靠前越优先;去掉 break 会让最后一个匹配的区间生效,
        也就是配置顺序失去意义。
        """
        monkeypatch.setitem(
            MAPPING,
            "TVShows",
            [((None, 2030), OLD), ((2025, None), NEW)],
        )

        _, configs, _ = select(year="2026")

        assert configs == OLD

    def test_int_year_is_accepted(self, mapping):
        """动漫分支的 year 是 int,普通分支是 str,两者都要能用"""
        _, configs, _ = select(year=2025)

        assert configs == NEW

    def test_year_from_tmdb_name_overrides(self, mapping):
        """tmdb_name 里的年份覆盖种子名解析出的年份"""
        _, configs, year = select(
            year="2022", tmdb_name="Slow Horses (2025) {tmdb-95480}"
        )

        assert year == "2025"
        assert configs == NEW

    def test_year_kept_when_tmdb_name_absent(self, mapping):
        _, configs, year = select(year="2022", tmdb_name="")

        assert year == "2022"
        assert configs == OLD


# ---------------------------------------------------------------------------
# 媒体库选择
# ---------------------------------------------------------------------------


class TestLibrarySelection:
    def test_plain_category(self, mapping):
        library, _, _ = select(category="Movies", is_anime=False)

        assert library == "Movies"

    def test_anime_wins(self, mapping):
        library, configs, _ = select(category="Anime", is_anime=True, year="2025")

        assert library == "Anime"
        assert configs == ANIME_NEW

    def test_variety_beats_documentary(self, mapping):
        library, _, _ = select(is_variety=True, is_documentary=True)

        assert library == "VarietyShows"

    def test_anime_beats_variety(self, mapping):
        library, _, _ = select(is_anime=True, is_variety=True)

        assert library == "Anime"

    def test_documentary(self, mapping):
        library, configs, _ = select(is_documentary=True)

        assert library == "Documentary"
        assert configs == DOCUMENTARY

    def test_variety_uses_own_library_but_tvshows_drive(self, mapping):
        """综艺有独立的 local 目录,但共用 GD-TVShows2 远端"""
        library, configs, _ = select(is_variety=True)

        assert library == "VarietyShows"
        assert configs == VARIETY
        assert configs["rclone"] == "GD-TVShows2"
        assert configs["local"] == "VarietyShows"


# ---------------------------------------------------------------------------
# 不查 TMDB 的分类
# ---------------------------------------------------------------------------


class TestNoQuery:
    def test_no_query_takes_last_config(self, mapping):
        """不查 TMDB 时没有年份可用,直接取最后一段配置"""
        _, configs, _ = select(category="NSFW", query_flag=False, year="")

        assert configs == NSFW

    def test_no_query_ignores_year(self, mapping):
        """即使有年份也不做分段(NSFW/Music 只有一段配置)"""
        _, configs, _ = select(category="NSFW", query_flag=False, year="2025")

        assert configs == NSFW

    def test_no_query_takes_last_of_multi_range(self, mapping):
        """多段配置时取最后一段(生产里就是最新的挂载点)"""
        _, configs, _ = select(category="TVShows", query_flag=False, year="")

        assert configs == NEW
