"""``parse_torrent_name`` 的直接单测(完全离线)。

这个函数是从 main() 里抽出来的纯解析逻辑,不碰网络也不碰缓存,可以直接调用。
它产出的 ``name`` 会参与 ``media_info_match_key``(持久化缓存的主键),所以
解析规则一旦改变,已有记录会全部失配 —— 这里的用例就是防止那种改动。
"""

from datetime import date

import pytest
from qb_fakes import FakeTorrent

from src.qb_rclone_auto_upload import parse_torrent_name


def parse(name, category="TVShows", tags=None):
    """按 main() 的调用方式解析一个种子名"""
    return parse_torrent_name(
        FakeTorrent(name, category=category), category, tags or []
    )


# ---------------------------------------------------------------------------
# 普通剧集/电影
# ---------------------------------------------------------------------------


class TestNonAnime:
    def test_basic_tvshow(self):
        parsed = parse("Slow.Horses.S01.2022.1080p.WEB-DL")

        assert parsed.name == "Slow Horses "
        assert parsed.year == "2022"
        assert parsed.season == "01"
        assert parsed.year_known is True
        assert parsed.is_movie is False
        assert parsed.query_flag is True
        assert parsed.media_info_match_key == "TVShows_Slow Horses _2022_S01_DL"

    def test_name_keeps_trailing_space(self):
        """name 的尾随空格必须保留(它是缓存主键的一部分)

        历史 bug:有人把 ``.strip(".")`` 改成 ``.strip(". ")`` 想清掉尾随空格,
        结果 90% 的缓存记录失配,种子全部重新查询 TMDB 然后 Renaming failed。
        尾随空格是在 tmdb.py 里统一 strip 的,不在这里处理。
        """
        parsed = parse("Slow.Horses.S01.2022.1080p.WEB-DL")

        assert parsed.name.endswith(" ")
        assert parsed.name == "Slow Horses "

    def test_season_suffix_is_stripped_from_name(self):
        """名字末尾的 S0x 会被去掉(季数单独记录)"""
        parsed = parse("Fargo.S05.2023.1080p.WEB-DL")

        assert parsed.name == "Fargo "
        assert parsed.season == "05"

    def test_movie_category(self):
        parsed = parse("Inception.2010.1080p.BluRay.x264.mkv", category="Movies")

        # 没有季数后缀可替换,所以名字末尾不会多出空格
        assert parsed.name == "Inception"
        assert parsed.year == "2010"
        assert parsed.is_movie is True
        assert parsed.season == ""

    def test_movie_key_has_no_release_group(self):
        """电影不拼发布组(is_movie 分支)"""
        parsed = parse("Inception.2010.1080p.BluRay.x264-GROUP", category="Movies")

        assert parsed.is_movie is True
        assert parsed.media_info_match_key == "Movies_Inception_2010"

    def test_tvshow_key_includes_release_group(self):
        parsed = parse("Slow.Horses.S01.2022.1080p.WEB-DL")

        assert parsed.media_info_match_key.endswith("_DL")

    def test_no_year_sets_year_known_false(self):
        """种子名里没有年份:year 为空且 year_known=False

        注意:没有年份时走的是另一条取名字的路径(直接截到分辨率前),不经过
        ``strip(".").split(".")``,所以名字里保留点号。
        """
        parsed = parse("Slow.Horses.S01.1080p.WEB-DL")

        assert parsed.year == ""
        assert parsed.year_known is False
        assert parsed.name == "Slow.Horses.S01"
        # 没有年份就不拼年份
        assert parsed.media_info_match_key == "TVShows_Slow.Horses.S01_S01_DL"

    def test_no_year_uses_resolution_prefix_as_name(self):
        """没有年份时用分辨率前的部分当标题(保留点号)"""
        parsed = parse("Slow.Horses.1080p.WEB-DL")

        assert parsed.name == "Slow.Horses"
        assert parsed.year_known is False

    def test_no_year_and_no_resolution_uses_whole_name(self):
        parsed = parse("SomeRandomName")

        assert parsed.name == "SomeRandomName"
        assert parsed.year_known is False

    def test_double_year_takes_the_second_one(self):
        """连续两个年份时取后一个(前面的年份属于上一级标题)

        正则末尾的 ``(?!\\d{4}[\\s\\.])`` 负向断言就是干这个的。
        """
        parsed = parse("Slow.Horses.2022.2024.1080p.WEB-DL")

        assert parsed.name == "Slow Horses 2022"
        assert parsed.year == "2024"

    def test_resolution_is_not_mistaken_for_year(self):
        """1920x1080 里的数字不能被当成年份"""
        parsed = parse("Some.Show.1920x1080.mkv")

        assert parsed.year_known is False

    def test_season_regex_requires_separator(self):
        """S 后面必须是分隔符,避免把别的数字当成季数"""
        parsed = parse("Some.Show.S01.2022.1080p.WEB-DL")
        assert parsed.season == "01"

        # S01E05 这种也能识别
        parsed = parse("Some.Show.S01E05.2022.1080p.WEB-DL")
        assert parsed.season == "01"

    def test_no_season(self):
        parsed = parse("Some.Movie.2022.1080p.mkv", category="Movies")

        assert parsed.season == ""
        assert parsed.media_info_match_key == "Movies_Some Movie_2022"

    def test_release_group_is_last_dash_segment(self):
        parsed = parse("Slow.Horses.S01.2022.1080p.WEB-DL-GROUP")

        assert parsed.media_info_match_key.endswith("_GROUP")


# ---------------------------------------------------------------------------
# 分类标志
# ---------------------------------------------------------------------------


class TestCategoryFlags:
    @pytest.mark.parametrize(
        ("category", "is_movie", "is_nc17", "query_flag", "is_anime"),
        [
            ("TVShows", False, False, True, False),
            ("Movies", True, False, True, False),
            ("Concerts", True, False, True, False),
            ("NC17-Movies", True, True, True, False),
            ("Anime", False, False, True, True),
            # 这三个分类不查 TMDB
            ("NSFW", False, False, False, False),
            ("Music", False, False, False, False),
            ("Hentai", False, False, False, False),
        ],
    )
    def test_flags(self, category, is_movie, is_nc17, query_flag, is_anime):
        parsed = parse("Some.Thing.2022.1080p.mkv", category=category)

        assert parsed.is_movie is is_movie
        assert parsed.is_nc17 is is_nc17
        assert parsed.query_flag is query_flag
        assert parsed.is_anime is is_anime

    def test_no_query_tag_disables_query(self):
        parsed = parse("Some.Thing.2022.1080p.mkv", tags=["no_query"])

        assert parsed.query_flag is False

    def test_documentary_and_variety_start_false(self):
        """这两个标志由 TMDB 结果决定,解析阶段一律 False"""
        parsed = parse("Some.Thing.2022.1080p.mkv")

        assert parsed.is_documentary is False
        assert parsed.is_variety is False

    def test_year_mismatch_starts_false(self):
        parsed = parse("Some.Thing.2022.1080p.mkv")

        assert parsed.year_mismatch is False


# ---------------------------------------------------------------------------
# 动漫
# ---------------------------------------------------------------------------


class TestAnime:
    def test_bracketed_year_is_used(self):
        parsed = parse(
            "[Airota&VCB-Studio] Black Butler [04][2024][1080p]", category="Anime"
        )

        assert parsed.is_anime is True
        assert parsed.year_known is True

    def test_dotted_year_falls_back_to_regex(self):
        """anitopy 拿不到点分隔的年份,必须用正则兜底

        不兜底的话 year 会退化成今天,多季剧集就无法按季播出年份匹配
        (实测 Black Butler S04 2024 / Uzaki S02 2022)。
        """
        parsed = parse(
            "Black.Butler.S04.2024.1080p.BluRay.Remux.AVC.FLAC.2.0-AnimeF@ADE",
            category="Anime",
        )

        assert parsed.year_known is True
        assert parsed.year == "2024"
        assert parsed.season == "04"

    def test_no_year_at_all_falls_back_to_today(self):
        """完全没有年份时 year 退化成今天,但 year_known=False 表示不可信"""
        parsed = parse("[Airota&VCB-Studio] Black Butler [04][1080p]", category="Anime")

        assert parsed.year_known is False
        assert parsed.year == date.today().year

    def test_anime_key_includes_release_group_when_anitopy_finds_it(self):
        """发布组由 anitopy 提供;它认不出来时就不拼这一段"""
        with_group = parse(
            "[Airota&VCB-Studio] Black Butler [04][2024][1080p]", category="Anime"
        )
        without_group = parse(
            "Black.Butler.S04.2024.1080p.BluRay.Remux.AVC.FLAC.2.0-AnimeF@ADE",
            category="Anime",
        )

        assert with_group.media_info_match_key == (
            "Anime_Black Butler_2024_Airota&VCB-Studio"
        )
        assert without_group.media_info_match_key == "Anime_Black Butler_2024_S04"

    def test_anime_episode_number_in_brackets_is_not_a_season(self):
        """``[04]`` 是集数不是季数:anitopy 不给 anime_season,季数段被跳过

        要 ``S04`` 或 ``[S04]`` 才会被当成季数。
        """
        parsed = parse(
            "[Airota&VCB-Studio] Black Butler [04][2024][1080p]", category="Anime"
        )

        assert parsed.season is None
        assert "_S" not in parsed.media_info_match_key

    def test_anime_name_comes_from_anitopy(self):
        parsed = parse(
            "[Airota&VCB-Studio] Black Butler [04][2024][1080p]", category="Anime"
        )

        assert parsed.name == "Black Butler"


# ---------------------------------------------------------------------------
# 缓存主键(改这些规则会让已有记录失配)
# ---------------------------------------------------------------------------


class TestMediaInfoMatchKey:
    def test_key_composition(self):
        parsed = parse("Slow.Horses.S01.2022.1080p.WEB-DL")

        assert parsed.media_info_match_key == "TVShows_Slow Horses _2022_S01_DL"

    def test_key_omits_missing_parts(self):
        """年份/季数缺失时不拼对应的段

        发布组这一段的取值是 ``name.split("-")[-1]``,没有 "-" 时就是整个名字,
        所以这里会重复一次(既有行为)。
        """
        parsed = parse("SomeRandomName")

        assert parsed.media_info_match_key == "TVShows_SomeRandomName_SomeRandomName"

    def test_key_includes_category(self):
        """同一个种子在不同分类下是不同的记录"""
        tv = parse("Some.Thing.2022.1080p.mkv", category="TVShows")
        movie = parse("Some.Thing.2022.1080p.mkv", category="Movies")

        assert tv.media_info_match_key != movie.media_info_match_key


# ---------------------------------------------------------------------------
# season_match_key:去掉集号的季级 key
# ---------------------------------------------------------------------------


class TestSeasonMatchKey:
    def test_episode_torrent_shares_key_with_season_pack(self):
        """分集种子与整季包落到同一个季级 key 上"""
        pack = parse("Fargo.S01.2014.1080p.WEB-DL")
        episode = parse("Fargo.S01E05.2014.1080p.WEB-DL")

        assert pack.season_match_key == episode.season_match_key
        # 主 key 仍然各是各的(不能改,否则已有记录会失配)
        assert pack.media_info_match_key != episode.media_info_match_key

    def test_different_episodes_share_key(self):
        e05 = parse("Fargo.S01E05.2014.1080p.WEB-DL")
        e09 = parse("Fargo.S01E09.2014.1080p.WEB-DL")

        assert e05.season_match_key == e09.season_match_key

    def test_different_release_group_is_not_shared(self):
        """不同发布组不共用:放行范围不能无限扩大"""
        a = parse("Fargo.S01E05.2014.1080p.WEB-DL-GRP")
        b = parse("Fargo.S01E05.2014.1080p.WEB-DL-OTHER")

        assert a.season_match_key != b.season_match_key

    def test_digits_in_title_are_not_stripped(self):
        """标题里的数字(如 Gate24)不能被当成集号去掉"""
        parsed = parse("Gate24.2014.1080p.WEB-DL")

        assert "Gate24" in parsed.season_match_key
