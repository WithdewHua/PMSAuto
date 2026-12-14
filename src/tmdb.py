import datetime
import threading
import time
from pathlib import Path
from typing import ClassVar

from tmdbv3api import TV, Movie, Search, TMDb
from tmdbv3api.exceptions import TMDbException

from src.http_session import get_http_session
from src.log import logger
from src.settings import DATA_DIR, LOG_LEVEL, TMDB_API_KEY
from src.sqlite_cache import SQLiteCache
from src.utils import is_filename_length_gt_255, split_aka_titles, to_int

DATA_PATH = Path(DATA_DIR)


class TMDB:
    cache: Path = DATA_PATH / "tmdb_info.sqlite3"
    cache_store = SQLiteCache(
        cache,
        table_name="tmdb_info",
        legacy_pickle_paths=[DATA_PATH / "tmdb_info.cache"],
    )
    missing_date_clear_after_seconds = 6 * 60 * 60
    # 按季校验 tmdb 结果时允许的播出年份偏差(季跨年播出)
    season_year_tolerance = 1
    # 不带年份搜索时最多校验的候选剧集数量,避免产生过多 tmdb 请求
    season_check_max_candidates = 10
    # 季信息的缓存时间(秒)。剧集播出中集数会持续增加,数据滞后时不能一直用旧值
    season_info_cache_seconds = 6 * 60 * 60

    _instances: ClassVar[dict] = {}
    _instance_lock: ClassVar[threading.Lock] = threading.Lock()

    def __new__(cls, movie: bool = False, **kwargs):
        """
        根据 movie 参数返回对应的单例实例
        movie=True 返回电影实例，movie=False 返回电视剧实例
        """
        with cls._instance_lock:
            # 使用 movie 参数作为 key 来缓存实例
            instance_key = f"movie_{movie}"
            if instance_key not in cls._instances:
                instance = super().__new__(cls)
                cls._instances[instance_key] = instance
                # 标记该实例尚未初始化
                instance._initialized = False
            return cls._instances[instance_key]

    def __init__(
        self,
        api_key: str = TMDB_API_KEY,
        language: str = "zh",
        movie: bool = False,
        log_level: str = LOG_LEVEL,
        timeout: int = 10,
    ) -> None:
        # 避免重复初始化同一个实例
        if self._initialized:
            return

        # 使用全局共享的 HTTP Session
        self._session = get_http_session(timeout)

        # 将 session 传递给 TMDb
        self.tmdb = TMDb(session=self._session)
        self.tmdb.api_key = api_key
        self.tmdb.language = language
        if log_level == "DEBUG":
            self.tmdb.debug = True
        self.is_movie = movie
        self.tmdb_search = Search(session=self._session)
        if self.is_movie:
            self.tmdb_media = Movie(session=self._session)
        else:
            self.tmdb_media = TV(session=self._session)

        # 缺失日期异常窗口：首次异常开始计时，超过阈值后只清理一次 lru 缓存
        self._missing_date_first_seen_at = None
        self._missing_date_cache_cleared = False

        # 标记为已初始化
        self._initialized = True

    def _handle_missing_date_exception(self):
        now = time.time()

        if self._missing_date_first_seen_at is None:
            self._missing_date_first_seen_at = now
            logger.warning("Missing date detected, start 6h timer before cache_clear")
            return

        elapsed = now - self._missing_date_first_seen_at
        if (
            not self._missing_date_cache_cleared
            and elapsed >= self.missing_date_clear_after_seconds
        ):
            self.tmdb.cache_clear()
            self._missing_date_cache_cleared = True
            logger.warning(
                "Missing date persisted over 6h, tmdb lru cache cleared once"
            )

    def _reset_missing_date_exception_window(self):
        # 仅在已经执行过一次 cache_clear 后，才在恢复正常时重置窗口
        if self._missing_date_cache_cleared:
            self._missing_date_first_seen_at = None
            self._missing_date_cache_cleared = False

    def __enter__(self):
        """支持 with 语句(向后兼容,但不做任何资源管理)"""
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        pass

    @classmethod
    def get_cache_by_key(cls, key):
        """Get cache by key"""
        value = cls.cache_store.get(key)
        if value is not None:
            logger.info(f"Cache hit for {key}")
            return value
        logger.info(f"No cache found for {key}")

    @classmethod
    def write_cache_by_key(cls, key, value):
        """Write cache by key"""
        if cls.cache_store.contains(key):
            logger.info(f"Cache updated for {key}")
        else:
            logger.info(f"Cache added for {key}")
        cls.cache_store.set(key, value)

    @classmethod
    def delete_cache_by_key(cls, key):
        """Delete cache by key"""
        if cls.cache_store.delete(key):
            logger.info(f"Cache deleted for {key}")
        else:
            logger.info(f"No cache found for {key}")

    def get_tv_seasons_info(self, tmdb_id: str) -> dict:
        """获取电视剧各季信息,返回 {季数: {"year": 播出年份, "episode_count": 集数}} 映射

        结果带过期时间:剧集播出中集数会变化,过期后重新获取,避免一直用滞后的集数。
        """
        key = f"seasons_info_{tmdb_id}"
        cached = self.cache_store.get(key, max_age=self.season_info_cache_seconds)
        if cached is not None:
            logger.debug(f"Cache hit for {key}")
            return cached

        # 缓存已过期:tmdbv3api 内部按 url 缓存了请求结果,需要清掉才能拿到最新数据
        if self.cache_store.contains(key):
            self.tmdb.cache_clear()

        seasons = {}
        try:
            details = self.tmdb_media.details(tmdb_id, append_to_response="")
            for season in details.get("seasons") or []:
                season_number = season.get("season_number")
                if season_number is None:
                    continue
                seasons[str(to_int(season_number))] = {
                    "year": to_int((season.get("air_date") or "").split("-")[0]),
                    "episode_count": to_int(season.get("episode_count")),
                }
        except TMDbException as e:
            # 剧集不存在等情况,缓存空结果避免重复请求
            logger.info(f"No seasons found for {tmdb_id}: {e}")
            self.cache_store.set(key, seasons)
            return seasons
        except Exception as e:
            # 网络异常等不写入缓存,避免污染缓存
            logger.warning(f"Failed to get seasons of {tmdb_id}: {e}")
            return seasons

        self.cache_store.set(key, seasons)
        return seasons

    def get_tv_season_air_year(self, tmdb_id: str, season_num: int) -> str:
        """获取指定季的播出年份,无该季或查询失败时返回空字符串"""
        season = self.get_tv_seasons_info(tmdb_id).get(str(to_int(season_num))) or {}
        return str(season.get("year") or "")

    def get_tv_id_by_season(
        self, query_title: str, season_num: int, season_year: int
    ) -> str:
        """不带年份搜索电视剧,再用对应季数的播出年份校验,返回匹配的 tmdb_id

        种子名中的年份通常是该季的播出年份,但部分种子用的是剧集首播年份,
        因此两种口径都接受。
        """
        # 种子名解析后可能带尾随空格,直接拿去比较会永远匹配不上
        query_title = str(query_title).strip()
        try:
            res = self.tmdb_search.tv_shows({"query": query_title})
        except Exception as e:
            logger.exception(e)
            return ""
        if not res:
            logger.info(f"No result for {query_title} (search without year)")
            return ""

        checked = 0
        for rslt in res:
            title = rslt.get("name")
            original_title = rslt.get("original_name")
            logger.debug(f"{rslt=}")
            if query_title not in [title, original_title] and len(res) != 1:
                continue
            if checked >= self.season_check_max_candidates:
                logger.warning(
                    f"Too many candidates for {query_title}, stop checking season air year"
                )
                break
            checked += 1

            # 种子名中的年份就是该季的播出年份
            air_year = to_int(self.get_tv_season_air_year(rslt.id, season_num))
            if air_year and abs(air_year - season_year) <= self.season_year_tolerance:
                logger.info(
                    f"Got tmdb_id for {query_title} by season {season_num} air year "
                    f"{air_year}: {rslt.id}"
                )
                return str(rslt.id)

            # 部分种子名中的年份是剧集首播年份
            first_air_year = to_int((rslt.get("first_air_date") or "").split("-")[0])
            if first_air_year and first_air_year == season_year:
                logger.info(
                    f"Got tmdb_id for {query_title} by first air year "
                    f"{first_air_year}: {rslt.id}"
                )
                return str(rslt.id)

        logger.info(
            f"No season {season_num} air year match for {query_title} ({season_year})"
        )
        return ""

    def get_id_by_title_only(self, query_title: str) -> str:
        """仅按标题搜索(不带年份),只在能唯一定位时返回 tmdb_id

        用于年份校验失败后的兜底:此时年份对不上,可能是种子季数/年份标错、
        也可能是 TMDB 数据异常,两种都该人工确认。判定规则:
        - 搜索结果只有一条时直接采用(与 search_tmdb_id 的既有约定一致);
        - 否则要求标题精确匹配(片名或原始片名)且只有一条。
        无法唯一定位时返回空字符串,由调用方走原有的失败分支。
        """
        query_title = str(query_title).strip()
        search_func = (
            self.tmdb_search.movies if self.is_movie else self.tmdb_search.tv_shows
        )
        try:
            res = search_func({"query": query_title})
        except Exception as e:
            logger.exception(e)
            return ""

        if not res:
            logger.info(f"No result for {query_title} (title only)")
            return ""

        if len(res) == 1:
            matched = list(res)
        else:
            name_key = "title" if self.is_movie else "name"
            original_key = "original_title" if self.is_movie else "original_name"
            matched = [
                rslt
                for rslt in res
                if query_title in [rslt.get(name_key), rslt.get(original_key)]
            ]
        if len(matched) != 1:
            logger.info(
                f"{len(matched)} candidates for {query_title} (title only), "
                f"not unique, skip fallback"
            )
            return ""

        tmdb_id = str(matched[0].id)
        logger.info(
            f"Got tmdb_id for {query_title} by title only (year not verified): {tmdb_id}"
        )
        return tmdb_id

    def search_tmdb_id(
        self, query_title: str, query_year: int, year_deviation: int = 0
    ) -> str:
        """按标题(可带年份)搜索,返回 tmdb_id,查询失败时返回空字符串"""
        # 种子名解析后可能带尾随空格,直接拿去比较会永远匹配不上
        query_title = str(query_title).strip()
        search_func = (
            self.tmdb_search.movies if self.is_movie else self.tmdb_search.tv_shows
        )

        tmdb_id = ""
        retry = 0
        year_param = "year" if self.is_movie else "first_air_date_year"
        while retry < 3:
            try:
                while year_deviation >= 0:
                    res = search_func({"query": query_title, year_param: query_year})
                    if not res:
                        # 注意:这里只说明「带该年份过滤后无结果」,
                        # 不代表标题搜不到(标题可能搜到但年份对不上)
                        logger.info(
                            f"No result for {query_title} with "
                            f"{year_param}={query_year}, exit"
                        )
                        year_deviation -= 1
                        if year_deviation > 0:
                            query_year -= 1
                        continue
                    else:
                        for rslt in res:
                            title = rslt.title if self.is_movie else rslt.name
                            original_title = (
                                rslt.original_title
                                if self.is_movie
                                else rslt.original_name
                            )
                            logger.debug(f"{rslt=}")
                            if query_title in [title, original_title] or len(res) == 1:
                                tmdb_id = str(rslt.id)

                                logger.info(f"Got tmdb_id for {query_title}: {tmdb_id}")
                                break
                        break
                break
            except Exception as e:
                logger.exception(e)
                retry += 1
                continue

        return tmdb_id

    def get_info_from_tmdb(
        self,
        query_dict: dict,
        year_deviation: int = 0,
        season: str = "",
        season_year: str = "",
        year_known: bool = True,
    ) -> dict:
        """按标题查询 TMDB,标题里带 aka 时逐个候选标题尝试

        种子名里常把国际名和原名用 aka 连起来(如
        ``Colony.AKA.Gunche.2026.REPACK.2160p...``),整串拿去查 TMDB 查不到,
        但拆开后的 ``Gunche`` 能查到。因此这里把标题拆成候选列表逐个查询。

        候选结果的选择顺序:先返回**年份校验通过**的结果;只有当所有候选都只能
        靠"仅按标题"兜底匹配时才返回第一个兜底结果(带 ``year_mismatch=True``,
        调用方会强制人工确认)。这样别名里只要有一个能干净匹配上,就不会被另一个
        只能兜底匹配的候选抢走。

        标题里没有 aka 时只查一次,行为与拆分前完全一致。

        其余参数见 :meth:`_get_info_from_tmdb_single`。
        """
        candidates = split_aka_titles(query_dict["query"])
        if len(candidates) > 1:
            logger.info(f"Title has aka, trying candidates: {candidates}")

        fallback = {}
        for candidate in candidates:
            tmdb_info = self._get_info_from_tmdb_single(
                {**query_dict, "query": candidate},
                year_deviation=year_deviation,
                season=season,
                season_year=season_year,
                year_known=year_known,
            )
            if not tmdb_info:
                continue
            if not tmdb_info.get("year_mismatch"):
                return tmdb_info
            if not fallback:
                fallback = tmdb_info
        return fallback

    def _get_info_from_tmdb_single(
        self,
        query_dict: dict,
        year_deviation: int = 0,
        season: str = "",
        season_year: str = "",
        year_known: bool = True,
    ) -> dict:
        """Get TV/Movie name from tmdb

        season/season_year 仅用于电视剧:season 为季数,season_year 为种子名中的年份
        (通常就是该季的播出年份)。多季剧集各季播出年份可能相差很大,用首播年份推算
        会查不到结果,因此先用不带年份的搜索,再用对应季数的播出年份校验。

        ``year_known=False`` 表示种子名里没有年份信息:此时不做任何年份过滤
        (拿一个假年份去过滤只会把正确结果滤掉),直接按标题查,并标记
        ``year_mismatch`` 交给调用方强制人工确认。
        """
        query_title = query_dict["query"]
        query_year = (
            query_dict.get("year", datetime.date.today().year)
            if self.is_movie
            else query_dict.get("first_air_date_year", datetime.date.today().year)
        )

        tmdb_id = ""
        year_mismatch = False
        if not year_known:
            # 没有年份信息:直接按标题查,标记 year_mismatch 交给调用方人工确认
            tmdb_id = self.get_id_by_title_only(query_title)
            year_mismatch = bool(tmdb_id)
        else:
            # 多季剧集:先不带年份搜索,再按对应季数的播出年份校验
            # (第 1 季的推算年份就是种子名中的年份,不需要额外校验)
            check_by_season = (
                not self.is_movie and to_int(season) > 1 and to_int(season_year) > 0
            )
            if check_by_season:
                tmdb_id = self.get_tv_id_by_season(
                    query_title, to_int(season), to_int(season_year)
                )
            # 未匹配到,再按(推算的)首播年份搜索
            if not tmdb_id:
                tmdb_id = self.search_tmdb_id(query_title, query_year, year_deviation)
            # 年份对不上时的兜底:仅按标题匹配,且只在能唯一定位时采用。剧集(含单季)
            # 与电影都可能出现年份对不上的情况,因此都兜底。这样拿到的 tmdb_id 可能是
            # 错误的剧集/电影,因此标记 year_mismatch 交给调用方强制人工确认,
            # 绝不能据此自动上传到可能错误的目录。
            if not tmdb_id:
                tmdb_id = self.get_id_by_title_only(query_title)
                year_mismatch = bool(tmdb_id)

        if not tmdb_id:
            logger.error(f"Failed to get tmdb_id for {query_title}")
            return {}
        # 种子名里没有年份(year_known=False)时不兜底:没有可信的年份可用,
        # 保持原有行为(抛异常),交给人工处理。
        tmdb_info = self.get_info_from_tmdb_by_id(
            tmdb_id, fallback_year=query_year if year_known else None
        )
        tmdb_info.update({"tmdb_id": tmdb_id, "year_mismatch": year_mismatch})

        return tmdb_info

    def get_info_from_tmdb_by_id(
        self, tmdb_id: str, fallback_year: str | int | None = None
    ) -> dict:
        """Get movies/shows' details using tmdb_id

        fallback_year：TMDB 条目缺少首播/上映日期时用来兜底的年份(通常传种子名里
        的年份)。新建的 TMDB 条目常常还没填日期，此时整条种子都会因为拿不到名字
        而反复失败；有种子年份兜底后就能正常命名并入库，月份未知则按当前月份归档。
        """
        tmdb_name = ""
        tmdb_id = str(tmdb_id)
        # 先从缓存中读取
        info = self.get_cache_by_key(tmdb_id)
        if info:
            logger.info(f"Cache hit for {tmdb_id}")
            return info

        details = self.tmdb_media.details(tmdb_id)
        date = details.release_date if self.is_movie else details.first_air_date
        date_list = (date or "").split("-")
        if len(date_list) > 1:
            year, month = date_list[:2]
        else:
            year, month = date_list[0], None
        if not year or not month:
            if not fallback_year:
                self._handle_missing_date_exception()
                raise Exception("Not found first_air_date")
            # TMDB 缺首播/上映日期:年份用种子年份兜底(已有年份则保留),月份未知
            # 按当前月份归档,避免后续拼出 MNone 之类的目录名。
            year = year or str(fallback_year)
            month = f"{datetime.date.today().month:02d}"
            logger.warning(
                f"TMDB 缺少首播/上映日期, 用种子年份兜底: {tmdb_id} -> {year}-{month}"
            )
        else:
            # 数据恢复正常后，重置异常窗口
            self._reset_missing_date_exception_window()
        original_title = (
            details.original_title if self.is_movie else details.original_name
        )
        title = details.title if self.is_movie else details.name
        contries = "&".join(sorted(details.origin_country))
        if details.original_language == "zh":
            tmdb_name = f"{original_title} ({year}) {{tmdb-{tmdb_id}}}"
        else:
            if title == original_title:
                translations = details.get("translations").get("translations")
                for translation in translations:
                    if (
                        translation.get("iso_3166_1") == "SG"
                        and translation.get("iso_639_1") == "zh"
                    ):
                        title = (
                            translation.get("data")["name"]
                            if not self.is_movie
                            else translation.get("data")["title"]
                        )
                        break
            original_name = f"{original_title} ({year}) {{tmdb-{tmdb_id}}}"
            chinese_name = f"{title} ({year}) {{tmdb-{tmdb_id}}}"
            tmdb_name = (
                f"[{title}] {original_name}"
                if title and title != original_title
                else original_name
            )
            if is_filename_length_gt_255(tmdb_name):
                tmdb_name = original_name
                # 原名也超长时，改用中文名，避免超出文件名长度限制。
                if is_filename_length_gt_255(tmdb_name):
                    tmdb_name = chinese_name
        is_anime, is_documentary, is_variety = False, False, False
        is_nc17 = False
        # 判断电视剧分类
        if not self.is_movie:
            # 通过类型判断
            show_type = details.type
            if show_type == "Documentary":
                is_documentary = True
            if show_type in ["Talk Show", "Reality"]:
                is_variety = True
            # 通过 genre 分类判断
            genres = [int(genre.get("id")) for genre in details.genres]
            for genre_id in genres:
                if genre_id == 16:
                    is_anime = True
                    break
                # 10764-真人秀，10767-脱口秀
                if genre_id in [10764, 10767]:
                    is_variety = True
                    break
                # 99-纪录片, 18-剧情
                if genre_id == 99 and 18 not in genres:
                    is_documentary = True
                    break
        # 判断是否为 nc17
        else:
            is_nc17 = self.get_movie_certification(tmdb_id)

        info = {
            "tmdb_name": tmdb_name.replace("/", "／").replace('"', ""),
            "title": title,
            "year": year,
            "month": month,
            "country": contries,
            "is_anime": is_anime,
            "is_documentary": is_documentary,
            "is_variety": is_variety,
            "is_nc17": is_nc17,
        }
        self.write_cache_by_key(tmdb_id, info)
        return info

    def get_movie_certification(self, tmdb_id: str) -> bool:
        """Get movie's certifacation"""
        is_nc17 = False
        _ = {
            "US": "NC-17",
            "HK": "III",
            "JP": "R18+",
        }
        try:
            rslts = self.tmdb_media.release_dates(tmdb_id).get("results")
        except Exception as e:
            logger.exception(f"Getting certifacation of {tmdb_id} failed")
            logger.exception(e)
            return is_nc17
        iso_3166_1_list = [__.get("iso_3166_1") for __ in rslts]
        for _iso, _cert in _.items():
            # 没有定义的国家的分级信息，则直接跳过
            # 以美国分级为主
            if _iso not in iso_3166_1_list or (
                "US" in iso_3166_1_list and _iso != "US"
            ):
                continue
            index = iso_3166_1_list.index(_iso)
            rslt = rslts[index]
            release_dates = rslt.get("release_dates")
            for release_date in release_dates:
                certification = release_date.get("certification")
                logger.debug(
                    f"Getting certification of {tmdb_id} succeed: {certification}"
                )
                if certification == _cert:
                    return True

        return is_nc17


if __name__ == "__main__":
    # 测试单例模式
    tmdb_movie_1 = TMDB(movie=True)
    tmdb_movie_2 = TMDB(movie=True)
    tmdb_tv_1 = TMDB(movie=False)
    tmdb_tv_2 = TMDB(movie=False)

    # 验证同类型的实例是同一个对象
    print(f"tmdb_movie_1 is tmdb_movie_2: {tmdb_movie_1 is tmdb_movie_2}")  # True
    print(f"tmdb_tv_1 is tmdb_tv_2: {tmdb_tv_1 is tmdb_tv_2}")  # True
    print(f"tmdb_movie_1 is tmdb_tv_1: {tmdb_movie_1 is tmdb_tv_1}")  # False

    # 测试功能
    print(tmdb_movie_1.get_info_from_tmdb_by_id(tmdb_id=27205))
    print(tmdb_tv_1.get_info_from_tmdb_by_id(tmdb_id=64197))
