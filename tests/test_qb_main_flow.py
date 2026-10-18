"""``src/qb_rclone_auto_upload.py`` 的 ``main()`` 流程测试(完全离线)。

这个文件覆盖 main() 的**完整流程**:正常入库、各分类、各种跳过条件、记录复用、
失败处理。它是重构 main() 的安全网 —— 抽取函数时这些用例必须保持通过。

与 ``test_qb_rclone_auto_upload.py`` 的分工:
- 那个文件测纯函数(名称解析、集号、季数校验)与具体特性(年份兜底、通知汇总)
- 这个文件测 main() 的整体流程与分支
"""

from typing import ClassVar

from qb_fakes import FakeQbt, FakeTorrent

import src.qb_rclone_auto_upload as app
from tmdb_fakes import (
    movie_details,
    movie_result,
    release_dates,
    season_entry,
    tv_details,
    tv_result,
)


def setup_tv(api, tmdb_id, name, first_air_date, seasons, **details_kwargs):
    """在替身里准备一部剧:按标题(可带年份)搜索 + 详情

    搜索用 lambda 按年份过滤,忠实模拟 TMDB 的严格年份过滤行为。
    """
    year = int(first_air_date[:4])
    api.tv_search[name] = lambda params: (
        [tv_result(tmdb_id, name, first_air_date=first_air_date)]
        if params.get("first_air_date_year") in (None, year)
        else []
    )
    api.tv_details[str(tmdb_id)] = tv_details(
        name=name,
        original_name=details_kwargs.pop("original_name", name),
        first_air_date=first_air_date,
        seasons=seasons,
        **details_kwargs,
    )


def setup_movie(api, tmdb_id, title, release_date, **details_kwargs):
    year = int(release_date[:4])
    api.movie_search[title] = lambda params: (
        [movie_result(tmdb_id, title, release_date=release_date)]
        if params.get("year") in (None, year)
        else []
    )
    api.movie_details[str(tmdb_id)] = movie_details(
        title=title,
        original_title=details_kwargs.pop("original_title", title),
        release_date=release_date,
        **details_kwargs,
    )


# ---------------------------------------------------------------------------
# 正常入库
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_tvshow_with_season(self, api, run_main):
        """TVShows + 季数:上传到 Season NN,入库,打 up_done,写记录"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        assert result.tagged_tags == [["up_done"]]
        # media_handle 收到正确的路径与类型
        assert result.handled_srcs == [
            "/Media2/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        assert result.media_handle_calls[0]["media_type"] == "tv"
        assert result.media_handle_calls[0]["dst_path"] == "/Media2/TVShows"
        assert result.media_handle_calls[0]["tmdb_id"] == "95480"
        # 一条汇总通知
        assert len(result.tg_msgs) == 1
        assert "已入库 1" in result.tg_texts[0]
        # 记录已写入(含尾随空格的 key)
        record = app.MEDIA_INFO_CACHE.get("TVShows_Slow Horses _2022_S01_DL")
        assert record["tmdb_id"] == "95480"
        assert record["tmdb_name"] == "Slow Horses (2022) {tmdb-95480}"

    def test_tvshow_without_season_fails_renaming(self, api, run_main):
        """TVShows 但没有季数:走 Renaming failed(不做自动上传)"""
        setup_tv(api, 95480, "Slow Horses", "2022-04-01", [])

        result = run_main(FakeTorrent("Slow.Horses.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.uploads == []
        assert result.handled_srcs == []
        assert result.tagged_tags == []
        assert "处理失败 1" in result.tg_texts[0]

    def test_movie(self, api, run_main):
        """电影:上传到 Movies,media_type=movie"""
        setup_movie(api, 27205, "Inception", "2010-07-16")
        api.movie_release_dates["27205"] = release_dates(("US", ["PG-13"]))

        result = run_main(
            FakeTorrent("Inception.2010.1080p.BluRay.x264.mkv", category="Movies")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-Movies:/Inbox/Movies/Inception (2010) {tmdb-27205}"
        ]
        assert result.media_handle_calls[0]["media_type"] == "movie"
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Movies"
        assert result.tagged_tags == [["up_done"]]

    def test_movie_nc17_goes_to_separate_path(self, api, run_main):
        """TMDB 分级为 NC-17 的电影:save_path 换成 Inbox/NC17-Movies"""
        setup_movie(api, 27205, "Inception", "2010-07-16")
        api.movie_release_dates["27205"] = release_dates(("US", ["NC-17"]))

        result = run_main(
            FakeTorrent("Inception.2010.1080p.BluRay.x264.mkv", category="Movies")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-Movies:/Inbox/NC17-Movies/Inception (2010) {tmdb-27205}"
        ]

    def test_movie_nc17_with_no_rating_tag_stays(self, api, run_main):
        """带 no_rating 标签时不改路径"""
        setup_movie(api, 27205, "Inception", "2010-07-16")
        api.movie_release_dates["27205"] = release_dates(("US", ["NC-17"]))

        result = run_main(
            FakeTorrent(
                "Inception.2010.1080p.BluRay.x264.mkv",
                category="Movies",
                tags="A-test, no_rating",
            )
        )

        assert result.upload_dests == [
            "GD-Movies:/Inbox/Movies/Inception (2010) {tmdb-27205}"
        ]

    def test_chinese_title_queries_with_chinese_name(self, api, run_main):
        """中文名种子:先用中文查,命中即用"""
        api.tv_search["漫长的季节"] = [
            tv_result(205715, "漫长的季节", first_air_date="2023-04-22")
        ]
        api.tv_details["205715"] = tv_details(
            name="漫长的季节",
            original_name="The Long Season",
            first_air_date="2023-04-22",
            original_language="zh",
            seasons=[season_entry(1, "2023-04-22", 12)],
        )

        result = run_main(
            FakeTorrent("漫长的季节.The.Long.Season.S01.2023.1080p.WEB-DL")
        )

        assert result.exceptions == []
        # original_language=zh 时 tmdb_name 用原始名(见 tmdb.get_info_from_tmdb_by_id)
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/The Long Season (2023) {tmdb-205715}/Season 01"
        ]

    def test_bracketed_anime_name_uses_anitopy_title(self, api, run_main):
        """方括号动漫名:用 anitopy 解析出的标题查,而不是整串种子名

        anitopy 给出 ``Black Butler``;而普通分支的正则从
        ``[Airota&VCB-Studio] Black Butler S04 [2024][1080p]`` 里截不出标题
        (年份前面是 ``[`` 不是分隔符),会拿整串去查 -> 查不到 -> Renaming failed。
        """
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(4, "2024-04-13", 11)],
        )

        result = run_main(
            FakeTorrent(
                "[Airota&VCB-Studio] Black Butler S04 [2024][1080p]",
                category="Anime",
            )
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-Anime:/Inbox/Anime/Black Butler (2008) {tmdb-50712}/Season 04"
        ]

    def test_anime_queries_full_anitopy_title_without_splitting(self, api, run_main):
        """动漫分支不做中文/原名拆分,直接用 anitopy 的完整标题查

        普通分支会把 ``葬送的芙莉莲 Frieren`` 拆成中文部分和原名部分各试一次;
        动漫分支不拆。这里锁住"查的是完整标题"这个行为。
        """
        api.tv_search["葬送的芙莉莲 Frieren"] = [
            tv_result(209867, "葬送的芙莉莲 Frieren")
        ]
        api.tv_details["209867"] = tv_details(
            name="葬送的芙莉莲 Frieren",
            original_name="Sousou no Frieren",
            first_air_date="2023-09-29",
            seasons=[season_entry(1, "2023-09-29", 28)],
        )

        result = run_main(
            FakeTorrent(
                "[Lilith-Raws] 葬送的芙莉莲 Frieren S01 [2023][1080p]",
                category="Anime",
            )
        )

        assert result.exceptions == []
        queried = [call["query"] for call in api.tv_search_calls]
        assert "葬送的芙莉莲 Frieren" in queried
        # 没有被拆成两段
        assert "葬送的芙莉莲" not in queried
        assert "Frieren" not in queried

    def test_anime_episode_number_in_brackets_is_not_a_season(self, api, run_main):
        """``[04]`` 是集数不是季数:季数为空 -> Renaming failed

        ``[04]`` 这种方括号写法指的是集数(anitopy 也不给 anime_season,要 ``S04``
        或 ``[S04]`` 才给)。季数拿不到时剧集不自动上传,避免传错季目录。
        """

        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(4, "2024-04-13", 11)],
        )

        result = run_main(
            FakeTorrent(
                "[Airota&VCB-Studio] Black Butler [04][2024][1080p]",
                category="Anime",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert "处理失败 1" in result.tg_texts[0]

    def test_chinese_name_falls_back_to_original_title(self, api, run_main):
        """中文名查不到时,再拿原名查一次

        普通分支对中文名种子会试两次:先试中文部分,再试原名部分。
        """
        # 中文名查不到
        api.tv_search["漫长的季节"] = []
        # 原名能查到
        api.tv_search["The Long Season"] = [tv_result(205715, "The Long Season")]
        api.tv_details["205715"] = tv_details(
            name="The Long Season",
            original_name="The Long Season",
            first_air_date="2023-04-22",
            seasons=[season_entry(1, "2023-04-22", 12)],
        )

        result = run_main(
            FakeTorrent("漫长的季节.The.Long.Season.S01.2023.1080p.WEB-DL")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/The Long Season (2023) {tmdb-205715}/Season 01"
        ]
        # 两次查询都发出去了(第一次带年份,所以只比对 query 字段)
        queried = [call["query"] for call in api.tv_search_calls]
        assert "漫长的季节" in queried
        assert "The Long Season" in queried

    def test_anime_uses_anime_library(self, api, run_main):
        """Anime 分类:用 GD-Anime,media_type=anime"""
        api.tv_search["Black Butler"] = [tv_result(50712, "Black Butler")]
        api.tv_details["50712"] = tv_details(
            name="Black Butler",
            original_name="Black Butler",
            first_air_date="2008-10-02",
            seasons=[season_entry(4, "2024-04-13", 11)],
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
        assert result.media_handle_calls[0]["media_type"] == "anime"
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Anime"

    def test_variety_show_uses_variety_library(self, api, run_main):
        """TMDB 判定为综艺:library 用 VarietyShows(但 rclone 仍是 GD-TVShows2)"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
            genres=[{"id": 10764, "name": "Reality"}],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        assert result.media_handle_calls[0]["dst_path"] == "/Media2/VarietyShows"

    def test_documentary_uses_documentary_library(self, api, run_main):
        """TMDB 判定为纪录片:library 用 Documentary"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
            genres=[{"id": 99, "name": "Documentary"}],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.media_handle_calls[0]["dst_path"] == "/Media2/Documentary"


# ---------------------------------------------------------------------------
# 不查询 TMDB 的分类
# ---------------------------------------------------------------------------


class TestNoQueryCategories:
    def test_nsfw_skips_tmdb_and_goes_to_nsfw(self, api, run_main):
        """NSFW:不查 TMDB,不打 T 标签,media_type=av"""
        result = run_main(
            FakeTorrent("Some.NSFW.Movie.2024.1080p.mkv", category="NSFW")
        )

        assert result.exceptions == []
        assert api.tv_search_calls == []
        assert api.movie_search_calls == []
        assert result.upload_dests == [
            "GD-NSFW:/Inbox/NSFW/Some.NSFW.Movie.2024.1080p.mkv"
        ]
        assert result.media_handle_calls[0]["media_type"] == "av"
        # NSFW 自动带上 no_seed -> 上传后直接删除种子和文件,不打 up_done
        assert result.tagged_tags == []
        assert result.deleted == [
            {"delete_files": True, "torrent_hashes": "deadbeef" * 5}
        ]

    def test_music_skips_tmdb_and_goes_to_music(self, api, run_main):
        """Music:不查 TMDB,save_path=Music,media_type=music"""
        result = run_main(FakeTorrent("Some.Album.2024.FLAC.mkv", category="Music"))

        assert result.exceptions == []
        assert api.tv_search_calls == []
        assert result.upload_dests == ["GD-Music:/Music/Some.Album.2024.FLAC.mkv"]
        assert result.media_handle_calls[0]["media_type"] == "music"
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music"

    def test_music_format_tag_uses_singer_album_path(self, api, run_main):
        """带 format 标签的音乐:save_name 变成 歌手/专辑,dst 里带歌手子目录"""
        result = run_main(
            FakeTorrent("Some-Artist-Album-LeagueCD.mkv", category="Music")
        )

        assert result.exceptions == []
        # LeagueCD 触发 format 标签 → 按第一个 "-" 切成 歌手/专辑
        assert result.upload_dests == ["GD-Music:/Music/Some/Artist-Album-LeagueCD.mkv"]
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music/Some"

    def test_music_bracket_singer_album(self, api, run_main):
        """名字以 ``[歌手-专辑]`` 开头时用方括号里的内容,而不是整个种子名"""
        result = run_main(
            FakeTorrent("[Singer-Album]2024.LeagueCD.mkv", category="Music")
        )

        assert result.exceptions == []
        assert result.upload_dests == ["GD-Music:/Music/Singer/Album"]
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music/Singer"

    def test_music_singer_album_are_stripped(self, api, run_main):
        """歌手/专辑名两边的空格会去掉(否则目录名会带空格)"""
        result = run_main(
            FakeTorrent("Some Artist - Album Name-LeagueCD.mkv", category="Music")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-Music:/Music/Some Artist/Album Name-LeagueCD.mkv"
        ]
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music/Some Artist"

    def test_music_without_dash_uses_whole_name_and_notifies(self, api, run_main):
        """名字里没有 "-" 时拆不出歌手/专辑:按整名入库,但要通知人工处理

        以前这里直接 ``split("-", 1)`` 会抛 ValueError,被外层 except 吞掉后
        种子静默跳过(只有一条 error 日志)。
        """
        result = run_main(FakeTorrent("Some.Album.2024.LeagueCD.mkv", category="Music"))

        assert result.exceptions == []
        # 不抛异常,仍然上传
        assert result.upload_dests == ["GD-Music:/Music/Some.Album.2024.LeagueCD.mkv"]
        # 拆不出歌手,所以 dst 不带歌手子目录
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music"
        # 但必须通知,不能静默。归类到"提醒"而不是"处理失败" —— 上传是成功的,
        # 报成"处理失败"会和同一条消息里的"已入库"自相矛盾
        text = result.tg_texts[0]
        assert "提醒 1" in text
        assert "处理失败" not in text
        assert "拆不出歌手/专辑" in text
        # 它确实同时出现在"提醒"和"已入库"下:两处说的不是同一件事
        assert "已入库 1" in text
        assert text.count("Some.Album.2024.LeagueCD.mkv") == 2

    def test_music_bracket_without_dash_uses_whole_name(self, api, run_main):
        """``[SingerAlbum]`` 里也没有 "-":同样按整名入库并通知"""
        result = run_main(
            FakeTorrent("[SingerAlbum]2024.LeagueCD.mkv", category="Music")
        )

        assert result.exceptions == []
        assert result.upload_dests == ["GD-Music:/Music/[SingerAlbum]2024.LeagueCD.mkv"]
        assert result.media_handle_calls[0]["dst_path"] == "/Media/Music"
        assert "拆不出歌手/专辑" in result.tg_texts[0]

    def test_no_query_tag_skips_tmdb(self, api, run_main):
        """no_query 标签:即使 TVShows 也不查 TMDB"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, no_query")
        )

        assert result.exceptions == []
        assert api.tv_search_calls == []
        # 不查询 -> 没有 tmdb_name -> 不会走 Renaming failed(query_flag=False)
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow.Horses.S01.2022.1080p.WEB-DL/Season 01"
        ]


# ---------------------------------------------------------------------------
# 跳过条件
# ---------------------------------------------------------------------------


class TestSkipConditions:
    def test_recently_completed_is_skipped(self, api, run_main):
        """完成不足 60 秒:跳过(等文件系统稳定)"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", completion_on=980),
            now=1000.0,
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == []
        assert result.tg_msgs == []

    def test_unknown_category_is_skipped(self, api, run_main):
        """分类不在 CATEGORY_SETTINGS_MAPPING 里:静默跳过(连通知都不发)"""
        result = run_main(FakeTorrent("Some.Show.S01.2022.mkv", category="Unknown"))

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == []
        # 静默:不会去查 TMDB,也不会报 Renaming failed
        assert api.tv_search_calls == []
        assert result.tg_msgs == []

    def test_ignore_tag_is_skipped(self, api, run_main):
        """ignore 标签:跳过"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, ignore")
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == []

    def test_ignore_with_no_seed_deletes_torrent(self, api, run_main):
        """ignore + no_seed:删除种子和文件"""
        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                tags="A-test, ignore, no_seed",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.deleted == [
            {"delete_files": True, "torrent_hashes": "deadbeef" * 5}
        ]

    def test_zero_downloaded_gets_ignore_tag(self, api, run_main):
        """下载量为 0(辅种):打 ignore 标签并跳过"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", downloaded=0)
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == [["ignore"]]

    def test_not_uploading_state_is_skipped(self, api, run_main):
        """未完成下载:跳过"""
        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                progress=0.5,
                state="downloading",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tg_msgs == []

    def test_completed_progress_is_processed_regardless_of_state(self, api, run_main):
        """progress==1 时即使 state 不在 uploading/forcedUP 里也要处理

        条件是两个分支的或:``progress == 1 or state in ["uploading", "forcedUP"]``。
        做种中的种子常见状态是 stalledUP / pausedUP。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                progress=1,
                state="stalledUP",
            )
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_empty_tags_string_does_not_write_empty_tag(self, api, run_main):
        """torrent.tags 为空字符串时不往记录里写空标签

        ``"".split(", ")`` 得到 ``[""]``,必须先去掉这个空串。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags=""))

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        record = app.MEDIA_INFO_CACHE.get("TVShows_Slow Horses _2022_S01_DL")
        assert record["tags"] == []

    def test_error_state_notifies(self, api, run_main):
        """种子处于 error 状态:通知需要检查"""
        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                progress=0.5,
                state="error",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert "处理失败 1" in result.tg_texts[0]
        assert "error" in result.tg_texts[0]

    def test_skip_upload_tag(self, api, run_main):
        """skip_upload 标签:跳过并写入记录(让同 key 的种子也跳过)"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, skip_upload")
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.handled_srcs == []
        assert result.tagged_tags == []
        # 记录里写入了 skip_upload
        record = app.MEDIA_INFO_CACHE.get("TVShows_Slow Horses _2022_S01_DL")
        assert "skip_upload" in record["tags"]

    def test_record_skip_upload_skips_same_key(self, api, run_main):
        """记录里有 skip_upload:同 key 的种子也跳过"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["skip_upload"],
                    "category": "TVShows",
                }
            },
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == []

    def test_force_upload_bypasses_skip_upload(self, api, run_main):
        """force_upload 标签:绕过记录里的 skip_upload"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                tags="A-test, force_upload",
            ),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["skip_upload", "T95480", "S01"],
                    "category": "TVShows",
                    "tmdb_name": "Slow Horses (2022) {tmdb-95480}",
                    "tmdb_id": "95480",
                }
            },
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_force_upload_with_record_lacking_tmdb_id_requeries(self, api, run_main):
        """记录里没有 tmdb_id 时按"没有记录"处理,重新查 TMDB

        skip_upload 写进记录的是 ``{"tags": [...], "category": ...}``,不含 tmdb_id;
        如果把它当成"有记录"就会卡在"有记录所以不查询 TMDB"与"没有 tmdb_id
        所以用不了"之间,最终 Renaming failed。所以这种记录不箦可用记录。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                tags="A-test, force_upload",
            ),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["skip_upload"],
                    "category": "TVShows",
                }
            },
        )

        assert result.exceptions == []
        # 重新按标题查了 TMDB
        assert {"query": "Slow Horses", "first_air_date_year": 2022} in (
            api.tv_search_calls
        )
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        assert result.tagged_tags == [["up_done"]]

    def test_up_done_without_no_seed_does_nothing(self, api, run_main):
        """up_done 但没有 no_seed:什么都不做(继续做种)"""
        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, up_done")
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.deleted == []
        assert result.tagged_tags == []

    def test_up_done_with_no_seed_deletes(self, api, run_main):
        """up_done + no_seed:已入库,删除种子和文件"""
        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                tags="A-test, up_done, no_seed",
            )
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.deleted == [
            {"delete_files": True, "torrent_hashes": "deadbeef" * 5}
        ]

    def test_end_without_up_done_removes_record_after_upload(self, api, run_main):
        """end 但没有 up_done:照常上传,上传后删记录并打 ignore

        这是 ``if local_record and "end" in tags`` 那条分支(在 up_done 分支之外),
        用于"处理完就不再需要记录"的种子。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, end"),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["A-test", "end", "T95480", "S01"],
                    "category": "TVShows",
                    "tmdb_name": "Slow Horses (2022) {tmdb-95480}",
                    "tmdb_id": "95480",
                }
            },
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]
        assert result.tagged_tags == [["up_done"], ["ignore"]]
        assert app.MEDIA_INFO_CACHE.get("TVShows_Slow Horses _2022_S01_DL") is None

    def test_up_done_with_end_removes_record(self, api, run_main):
        """up_done + end:删除记录并打 ignore 标签"""
        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, up_done, end"
            ),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["A-test"],
                    "category": "TVShows",
                }
            },
        )

        assert result.exceptions == []
        assert result.tagged_tags == [["ignore"]]
        assert app.MEDIA_INFO_CACHE.get("TVShows_Slow Horses _2022_S01_DL") is None


# ---------------------------------------------------------------------------
# 记录复用(不重新查询 TMDB)
# ---------------------------------------------------------------------------


class TestRecordReuse:
    def test_record_hit_reuses_tmdb_name(self, api, run_main):
        """记录命中且 T 标签一致:直接用记录里的 tmdb_name,不查询"""
        api.tv_details["95480"] = tv_details(
            name="Slow Horses",
            original_name="Slow Horses",
            first_air_date="2022-04-01",
            seasons=[season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, T95480, S01"
            ),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["A-test", "T95480", "S01"],
                    "category": "TVShows",
                    "tmdb_name": "Slow Horses (2022) {tmdb-95480}",
                    "tmdb_id": "95480",
                }
            },
        )

        assert result.exceptions == []
        # 没有按标题查询(只按 id 查了详情)
        assert api.tv_search_calls == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_record_with_tmdb_id_reuses_stored_name(self, api, run_main):
        """记录里有 tmdb_id 且没有 T 标签时,直接用记录里存的 tmdb_name

        锁定"有 tmdb_id 的记录算可用记录":如果把它也当成不可用,就会走
        "按 id 查详情"分支而用 TMDB 当前的名字覆盖记录里的名字。
        """
        # TMDB 现在返回的名字与记录里的不同(比如剧集被改名)
        api.tv_details["95480"] = tv_details(
            name="Slow Horses Renamed",
            original_name="Slow Horses Renamed",
            first_air_date="2022-04-01",
            seasons=[season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test"),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["A-test"],
                    "category": "TVShows",
                    "tmdb_name": "Slow Horses (2022) {tmdb-95480}",
                    "tmdb_id": "95480",
                }
            },
        )

        assert result.exceptions == []
        assert api.tv_search_calls == []
        # 用的是记录里的名字,不是 TMDB 当前的名字
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_record_with_t_tag_but_no_tmdb_id_queries_by_id(self, api, run_main):
        """记录里只有 T 标签、没有 tmdb_id 字段时,按 T 标签的 id 查详情

        ``skip_upload`` 写记录时会把种子上的标签一起存进去,所以会出现
        ``tags`` 里含 ``T95480`` 但 ``tmdb_id`` 字段为空的记录。这种记录同样
        不算可用记录,否则会卡在"有记录所以不查询"上 -> Renaming failed。
        """
        api.tv_details["95480"] = tv_details(
            name="Slow Horses",
            original_name="Slow Horses",
            first_air_date="2022-04-01",
            seasons=[season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                tags="A-test, T95480, force_upload",
            ),
            records={
                "TVShows_Slow Horses _2022_S01_DL": {
                    "tags": ["T95480", "skip_upload"],
                    "category": "TVShows",
                }
            },
        )

        assert result.exceptions == []
        # 按 id 查了详情(记录里的 T 标签),没有按标题搜索
        assert api.tv_search_calls == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_tmdb_id_tag_drives_lookup(self, api, run_main):
        """有 T 标签:按 id 查详情,不按标题搜索"""
        api.tv_details["95480"] = tv_details(
            name="Slow Horses",
            original_name="Slow Horses",
            first_air_date="2022-04-01",
            seasons=[season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, T95480")
        )

        assert result.exceptions == []
        assert api.tv_search_calls == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_year_tag_overrides_torrent_year(self, api, run_main):
        """Y 标签:覆盖种子名里的年份"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2024.1080p.WEB-DL", tags="A-test, Y2022")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_season_tag_overrides_torrent_season(self, api, run_main):
        """S 标签:覆盖种子名里的季数"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [
                season_entry(1, "2022-04-01", 6),
                season_entry(2, "2024-09-04", 6),
            ],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", tags="A-test, S02")
        )

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 02"
        ]


# ---------------------------------------------------------------------------
# 失败处理
# ---------------------------------------------------------------------------


class TestFailureHandling:
    def test_rclone_failure_notifies(self, api, run_main):
        """rclone 上传失败:通知,不打 up_done

        注意(既有行为,非本次改动引入):``auto_rclone`` 的 except 分支没有
        ``continue``,所以失败后仍会走到 ``handle_flag = True`` 并调用
        media_handle —— 即把本地 Inbox 的文件整理进媒体库,只是没有上传到 GD。
        副作用是下一轮 ``src_path`` 已不存在,会一直报"读取文件列表失败",
        该种子永远拿不到 up_done(GD 备份静默缺失)。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            rclone_error=RuntimeError("403 rate limit"),
        )

        assert result.exceptions == []
        # 没有 up_done(下一轮会重试上传)
        assert result.tagged_tags == []
        assert "处理失败 1" in result.tg_texts[0]
        assert "403 rate limit" in result.tg_texts[0]
        # 但仍然整理了本地文件
        assert result.handled_srcs == [
            "/Media2/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_media_handle_failure_is_retried_later(self, api, run_main):
        """media_handle 失败:记入 to_handle 等待后续重试"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            media_handle_error=RuntimeError("mount not ready"),
        )

        assert result.exceptions == []
        # 上传成功(打了 up_done),但入库失败
        assert result.tagged_tags == [["up_done"]]
        assert "处理失败 1" in result.tg_texts[0]
        assert "自动整理失败" in result.tg_texts[0]
        # 记入 to_handle_media.json
        import os

        from src.utils import load_json

        to_handle = load_json(os.path.join(app.DATA_DIR, "to_handle_media.json"))
        assert "Slow.Horses.S01.2022.1080p.WEB-DL" in to_handle
        assert to_handle["Slow.Horses.S01.2022.1080p.WEB-DL"]["tmdb_id"] == "95480"

    def test_handled_limit_breaks_round(self, api, run_main):
        """一轮最多处理 3 个种子"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            [
                FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", hash=f"{i:040d}")
                for i in range(5)
            ]
        )

        assert result.exceptions == []
        assert len(result.handled_srcs) == 3
        assert len(result.uploads) == 3

    def test_torrent_exception_does_not_stop_round(self, api, run_main):
        """单个种子抛异常不影响同轮其他种子"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        # 第一个种子的详情查不到 -> get_info_from_tmdb_by_id 抛异常
        # 用 T 标签强制走按 id 查详情的分支
        bad = FakeTorrent("Bad.Show.S01.2022.1080p.WEB-DL", tags="A-test, T99999")
        good = FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL")

        result = run_main([bad, good])

        # 第二个种子正常入库
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]


# ---------------------------------------------------------------------------
# MoviePilot
# ---------------------------------------------------------------------------


class TestMoviePilot:
    def test_moviepilot_tag_sets_category_and_removes_tag(self, api, run_main):
        """MOVIEPILOT 标签:按 save_path 目录名设置分类,并移除该标签"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent(
                "Slow.Horses.S01.2022.1080p.WEB-DL",
                category="Unknown",
                tags="A-test, MOVIEPILOT",
                save_path="/Media2/Inbox/TVShows/",
            )
        )

        assert result.exceptions == []
        # 分类被改成 save_path 的目录名
        assert result.qbt.categories_set == [
            ((), {"category": "TVShows", "torrent_hashes": "deadbeef" * 5})
        ]
        # MOVIEPILOT 标签被移除
        assert result.qbt.removed_tags == [("deadbeef" * 5, "MOVIEPILOT")]
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]


# ---------------------------------------------------------------------------
# 文件列表检查
# ---------------------------------------------------------------------------


class TestFileListChecks:
    def test_files_not_ready_is_skipped(self, api, run_main):
        """挂载点上的文件还没就绪:跳过,等下一轮"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            files=["E99.mkv"],
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.tagged_tags == []
        assert "跳过 1" in result.tg_texts[0]

    def test_no_torrent_files_notifies(self, api, run_main):
        """种子文件列表为空:通知"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL", files=[]))

        assert result.exceptions == []
        assert result.uploads == []
        assert "找不到种子里的文件" in result.tg_texts[0]

    def test_upload_verification_failure_retries(self, api, run_main):
        """上传后 rclone ls 校验失败:不打 up_done,等下一轮"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        class _Empty:
            returncode = 0
            stdout = ""

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            subprocess_run=lambda cmd, **kw: _Empty(),
        )

        assert result.exceptions == []
        assert result.tagged_tags == []
        assert "处理失败 1" in result.tg_texts[0]
        assert "上传后校验失败" in result.tg_texts[0]

    def test_sample_folder_is_purged(self, api, run_main):
        """目标里有 Sample 目录:purge 掉"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        calls = []

        class _WithSample:
            returncode = 0
            stdout = "Sample/sample.mkv\nE01.mkv\n"

        class _Ok:
            returncode = 0
            stdout = ""

        def _run(cmd, **kwargs):
            calls.append(list(cmd))
            return _WithSample() if list(cmd[:2]) == ["rclone", "ls"] else _Ok()

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"), subprocess_run=_run
        )

        assert result.exceptions == []
        assert any(
            cmd[:2] == ["rclone", "purge"] and cmd[2].endswith("/Sample")
            for cmd in calls
        )
        assert result.tagged_tags == [["up_done"]]


class TestUploadPathResolution:
    """上传路径与文件列表的细节(这些点出错会静默传错/漏传文件)"""

    def test_missing_rclone_config_skips_torrent(self, api, run_main, monkeypatch):
        """配置里没有 rclone 远端:跳过该种子,不做上传也不整理本地文件"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        # 把 TVShows 的配置改成没有 rclone 字段
        monkeypatch.setitem(
            app.CATEGORY_SETTINGS_MAPPING,
            "TVShows",
            [((None, None), {"local": "TVShows", "mount_point": "/Media2"})],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.uploads == []
        assert result.handled_srcs == []
        assert result.tagged_tags == []

    def test_get_file_list_failure_skips_torrent(self, api, run_main):
        """读挂载点文件列表失败:跳过,不尝试上传"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"),
            get_file_list=lambda path: (False, "mount not ready"),
        )

        assert result.exceptions == []
        assert result.uploads == []
        assert result.handled_srcs == []
        assert "读取文件列表失败" in result.tg_texts[0]

    def test_zero_priority_files_are_excluded(self, api, run_main):
        """priority=0 的文件不参与"文件是否就绪"的比对

        这类文件是用户手动取消下载的(比如 Sample),挂载点上没有它们也不该
        阻止上传。
        """
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        torrent = FakeTorrent(
            "Slow.Horses.S01.2022.1080p.WEB-DL",
            files=[
                {
                    "name": "Slow.Horses.S01.2022.1080p.WEB-DL/E01.mkv",
                    "size": 10**9,
                    "priority": 1,
                },
                {
                    "name": "Slow.Horses.S01.2022.1080p.WEB-DL/E02.mkv",
                    "size": 10**9,
                    "priority": 1,
                },
                # 被取消下载的文件,挂载点上不存在
                {
                    "name": "Slow.Horses.S01.2022.1080p.WEB-DL/extras.mkv",
                    "size": 10**9,
                    "priority": 0,
                },
            ],
        )

        result = run_main(torrent, files=["E01.mkv", "E02.mkv"])

        assert result.exceptions == []
        assert result.upload_dests == [
            "GD-TVShows2:/Inbox/TVShows/Slow Horses (2022) {tmdb-95480}/Season 01"
        ]

    def test_dollar_sign_is_escaped_in_src_path(self, api, run_main):
        """src_path 里的 $ 要转义(否则 rclone 的 files-from 会被当成变量)"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        torrent = FakeTorrent(
            "Slow.Horses.S01.2022.1080p.WEB-DL",
            content_path="/Media2/Inbox/TVShows/A$B/Slow.Horses.S01.2022.1080p.WEB-DL",
        )

        result = run_main(torrent)

        assert result.exceptions == []
        assert result.upload_srcs == [
            "/Media2/Inbox/TVShows/A\\$B/Slow.Horses.S01.2022.1080p.WEB-DL"
        ]

    def test_src_dir_remaps_container_path_to_host_path(self, api, run_main):
        """src_dir 形如 /host:/container:把容器内路径换成宿主机路径"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )
        torrent = FakeTorrent(
            "Slow.Horses.S01.2022.1080p.WEB-DL",
            content_path="/Media2/Inbox/TVShows/Slow.Horses.S01.2022.1080p.WEB-DL",
        )

        result = run_main(torrent, src_dir="/mnt/host:/Media2")

        assert result.exceptions == []
        assert result.upload_srcs == [
            "/mnt/host/Inbox/TVShows/Slow.Horses.S01.2022.1080p.WEB-DL"
        ]

    def test_single_file_has_no_files_from(self, api, run_main):
        """单文件种子不给 rclone 传 files_from"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"), isfile=True)

        assert result.exceptions == []
        assert len(result.uploads) == 1
        assert result.uploads[0]["files_from"] is None

    def test_folder_passes_files_from(self, api, run_main):
        """文件夹种子把待传文件列表写进 /tmp 并传给 rclone"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        result = run_main(FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"))

        assert result.exceptions == []
        assert result.uploads[0]["files_from"].startswith("/tmp/files_from_")

    def test_sample_purge_failure_is_notified(self, api, run_main):
        """purge Sample 失败也要通知"""
        setup_tv(
            api,
            95480,
            "Slow Horses",
            "2022-04-01",
            [season_entry(1, "2022-04-01", 6)],
        )

        class _WithSample:
            returncode = 0
            stdout = "Sample/sample.mkv\nE01.mkv\n"

        class _PurgeFailed:
            returncode = 1
            stdout = ""

        def _run(cmd, **kwargs):
            return (
                _WithSample() if list(cmd[:2]) == ["rclone", "ls"] else _PurgeFailed()
            )

        result = run_main(
            FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL"), subprocess_run=_run
        )

        assert result.exceptions == []
        assert "删除 Sample 目录失败" in result.tg_texts[0]
        # purge 失败不影响打 up_done
        assert result.tagged_tags == [["up_done"]]


class TestUploadToGdriveReturnValues:
    """直接调用 ``upload_to_gdrive`` 检查三种返回值

    走 main() 只能观察到"有没有跳过",看不出 rclone 失败与成功的区别
    (两者都会继续整理本地文件),所以这里直接断言返回值。
    """

    CONFIGS: ClassVar[dict] = {
        "rclone": "GD-TVShows",
        "local": "TVShows",
        "mount_point": "/Media",
    }

    @staticmethod
    def _call(monkeypatch, tmp_path, *, configs=None, rclone_error=None, ls_ok=True):
        import src.qb_rclone_auto_upload as app

        torrent = FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL")
        qbt = FakeQbt([torrent])
        notifier = app.RoundNotifier()

        def _auto_rclone(**kwargs):
            if rclone_error is not None:
                raise rclone_error

        class _Ls:
            returncode = 0 if ls_ok else 1
            stdout = "E01.mkv\n" if ls_ok else ""

        monkeypatch.setattr(app, "auto_rclone", _auto_rclone)
        monkeypatch.setattr(
            app, "get_file_list", lambda path: (True, ["E01.mkv", "E02.mkv", "E03.mkv"])
        )
        monkeypatch.setattr(app.os.path, "isfile", lambda path: False)
        monkeypatch.setattr(app.subprocess, "run", lambda cmd, **kw: _Ls())

        status = app.upload_to_gdrive(
            qbt_client=qbt,
            torrent=torrent,
            notifier=notifier,
            configs=TestUploadToGdriveReturnValues.CONFIGS
            if configs is None
            else configs,
            category="TVShows",
            library="TVShows",
            save_path="Inbox/TVShows",
            save_name="Slow Horses (2022) {tmdb-95480}",
            src_dir="",
            uuid="testuuid",
            tags=["A-test"],
        )
        return status, qbt

    def test_success_returns_done(self, monkeypatch, tmp_path):
        status, qbt = self._call(monkeypatch, tmp_path)

        assert status == app.UPLOAD_DONE
        assert qbt.tagged == [("deadbeef" * 5, ["up_done"])]

    def test_rclone_error_returns_failed(self, monkeypatch, tmp_path):
        status, qbt = self._call(
            monkeypatch, tmp_path, rclone_error=RuntimeError("403")
        )

        assert status == app.UPLOAD_FAILED
        # 失败时不能打 up_done
        assert qbt.tagged == []

    def test_verification_failure_returns_skip(self, monkeypatch, tmp_path):
        status, qbt = self._call(monkeypatch, tmp_path, ls_ok=False)

        assert status == app.UPLOAD_SKIP
        assert qbt.tagged == []

    def test_missing_rclone_config_returns_skip(self, monkeypatch, tmp_path):
        status, _ = self._call(
            monkeypatch, tmp_path, configs={"local": "TVShows", "mount_point": "/Media"}
        )

        assert status == app.UPLOAD_SKIP

    def test_no_seed_deletes_instead_of_tagging(self, monkeypatch, tmp_path):
        import src.qb_rclone_auto_upload as app

        torrent = FakeTorrent("Slow.Horses.S01.2022.1080p.WEB-DL")
        qbt = FakeQbt([torrent])
        monkeypatch.setattr(app, "auto_rclone", lambda **kwargs: None)
        monkeypatch.setattr(
            app, "get_file_list", lambda path: (True, ["E01.mkv", "E02.mkv", "E03.mkv"])
        )
        monkeypatch.setattr(app.os.path, "isfile", lambda path: False)

        class _Ls:
            returncode = 0
            stdout = "E01.mkv\n"

        monkeypatch.setattr(app.subprocess, "run", lambda cmd, **kw: _Ls())

        status = app.upload_to_gdrive(
            qbt_client=qbt,
            torrent=torrent,
            notifier=app.RoundNotifier(),
            configs=self.CONFIGS,
            category="TVShows",
            library="TVShows",
            save_path="Inbox/TVShows",
            save_name="Slow Horses",
            src_dir="",
            uuid="testuuid",
            tags=["A-test", "no_seed"],
        )

        assert status == app.UPLOAD_DONE
        assert qbt.tagged == []
        assert qbt.deleted == [{"delete_files": True, "torrent_hashes": "deadbeef" * 5}]


# ---------------------------------------------------------------------------
# NSFW 小文件过滤
# ---------------------------------------------------------------------------


class TestNsfwSmallFileFilter:
    def test_small_files_are_deprioritized(self, api, run_main):
        """NSFW 下载中:把过小的文件优先级设为 0"""
        big = 10 * 1024**3
        torrent = FakeTorrent(
            "Some.NSFW.Movie.2024.1080p.mkv",
            category="NSFW",
            progress=0.5,
            state="downloading",
            files=[
                {"name": "movie.mkv", "size": big, "priority": 1, "index": 0},
                {"name": "sample.mkv", "size": 1024, "priority": 1, "index": 1},
            ],
        )

        result = run_main(torrent)

        assert result.exceptions == []
        assert len(result.qbt.file_priorities) == 1
        assert result.qbt.file_priorities[0]["file_ids"] == [1]
        assert result.qbt.file_priorities[0]["priority"] == 0

    def test_filter_runs_once_per_torrent(self, api, run_main):
        """同一个种子在一轮内只过滤一次(用 hash 去重)"""
        big = 10 * 1024**3
        torrent = FakeTorrent(
            "Some.NSFW.Movie.2024.1080p.mkv",
            category="NSFW",
            progress=0.5,
            state="downloading",
            files=[
                {"name": "movie.mkv", "size": big, "priority": 1, "index": 0},
                {"name": "sample.mkv", "size": 1024, "priority": 1, "index": 1},
            ],
        )

        result = run_main([torrent, torrent])

        assert len(result.qbt.file_priorities) == 1
