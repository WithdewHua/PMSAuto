"""tmdbv3api 替身与 TMDB 响应构造助手。

这个模块**不导入 src.tmdb**,因此可以被 conftest 和测试文件自由导入,
不会影响 ``DATA_DIR`` 的替换时机(见 conftest.py 顶部说明)。
"""

import sqlite3
import time

from tmdbv3api.as_obj import AsObj
from tmdbv3api.exceptions import TMDbException

# ---------------------------------------------------------------------------
# 数据构造助手:尽量贴近真实的 TMDB 响应结构
# ---------------------------------------------------------------------------


def tv_result(tmdb_id, name, original_name=None, first_air_date=None):
    """构造 /search/tv 里的单条结果"""
    return {
        "id": tmdb_id,
        "name": name,
        "original_name": original_name if original_name is not None else name,
        "first_air_date": first_air_date,
        "original_language": "en",
        "overview": "overview",
    }


def movie_result(tmdb_id, title, original_title=None, release_date=None):
    """构造 /search/movie 里的单条结果"""
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": original_title if original_title is not None else title,
        "release_date": release_date,
        "original_language": "en",
        "overview": "overview",
    }


def season_entry(season_number, air_date, episode_count):
    """构造 /tv/{id} 响应里 seasons 数组的一项"""
    return {
        "season_number": season_number,
        "air_date": air_date,
        "episode_count": episode_count,
        "name": f"Season {season_number}",
    }


def tv_details(**overrides):
    """构造 /tv/{id} 的响应,只包含 src.tmdb 会读到的字段"""
    data = {
        "id": 60622,
        "name": "Fargo",
        "original_name": "Fargo",
        "first_air_date": "2014-04-15",
        "original_language": "en",
        "origin_country": ["US"],
        "type": "Scripted",
        "genres": [{"id": 18, "name": "Drama"}],
        "translations": {"translations": []},
        "seasons": [],
    }
    data.update(overrides)
    return data


def movie_details(**overrides):
    """构造 /movie/{id} 的响应,只包含 src.tmdb 会读到的字段"""
    data = {
        "id": 27205,
        "title": "Inception",
        "original_title": "Inception",
        "release_date": "2010-07-16",
        "original_language": "en",
        "origin_country": ["US", "GB"],
        "translations": {"translations": []},
    }
    data.update(overrides)
    return data


def sg_zh_translation(name):
    """构造一条新加坡简体中文译名,用于验证 tmdb_name 的译名回退"""
    return {
        "iso_3166_1": "SG",
        "iso_639_1": "zh",
        "data": {"name": name, "title": name},
    }


def release_dates(*country_entries):
    """构造 /movie/{id}/release_dates 的响应

    每个参数形如 ``("US", ["NC-17"])``。
    """
    return {
        "results": [
            {
                "iso_3166_1": iso,
                "release_dates": [{"certification": cert} for cert in certs],
            }
            for iso, certs in country_entries
        ]
    }


def age_cache_entry(cache_store, key, seconds):
    """把缓存条目的 updated_at 往前拨 seconds 秒,用于测试过期逻辑"""
    with sqlite3.connect(cache_store.db_path) as conn:
        conn.execute(
            f"UPDATE {cache_store.table_name} SET updated_at = ? WHERE key = ?",
            (int(time.time()) - seconds, key),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# tmdbv3api 替身
# ---------------------------------------------------------------------------

#: 表示调用方没有传 append_to_response(与真实 tmdbv3api 的默认参数对应)
UNSET = object()


class TMDbCoreStub:
    """替代 tmdbv3api.TMDb,只保留 src.tmdb 用到的接口"""

    def __init__(self, session=None):
        self.session = session
        self.api_key = None
        self.language = None
        self.debug = False
        self.cache_clear_calls = 0

    def cache_clear(self):
        self.cache_clear_calls += 1


class _SearchStub:
    """替代 tmdbv3api.Search"""

    def __init__(self, api):
        self._api = api

    def tv_shows(self, params):
        return self._api._search("tv", params)

    def movies(self, params):
        return self._api._search("movie", params)


class _MediaStub:
    """替代 tmdbv3api.TV / tmdbv3api.Movie"""

    def __init__(self, api, kind):
        self._api = api
        self._kind = kind

    def details(self, media_id, append_to_response=UNSET):
        return self._api._details(self._kind, media_id, append_to_response)

    def release_dates(self, media_id):
        return self._api._release_dates(self._kind, media_id)


class TMDBApiStub:
    """可编程的 tmdbv3api 替身

    数据用声明式方式准备(``tv_search`` / ``tv_details`` 等字典),
    字典的值也可以是一个接收 params 的可调用对象,用于按年份等条件返回不同结果;
    故障用 ``*_errors`` 注入(异常实例表示每次都抛,异常列表表示每次弹出一个),
    调用记录放在 ``*_calls`` 里供断言。
    """

    def __init__(self):
        self.core = TMDbCoreStub()
        self.search = _SearchStub(self)
        self.tv = _MediaStub(self, "tv")
        self.movie = _MediaStub(self, "movie")

        # 数据:查询词/ID -> 响应
        self.tv_search = {}
        self.movie_search = {}
        self.tv_details = {}
        self.movie_details = {}
        self.tv_release_dates = {}
        self.movie_release_dates = {}

        # 故障注入
        self.tv_search_errors = {}
        self.movie_search_errors = {}
        self.tv_details_errors = {}
        self.movie_details_errors = {}
        self.tv_release_dates_errors = {}
        self.movie_release_dates_errors = {}

        # 调用记录
        self.tv_search_calls = []
        self.movie_search_calls = []
        self.tv_details_calls = []
        self.movie_details_calls = []
        self.tv_release_dates_calls = []
        self.movie_release_dates_calls = []

    # -- 内部实现 ----------------------------------------------------------

    @staticmethod
    def _maybe_raise(error):
        if error is None:
            return
        if isinstance(error, list):
            if error:
                raise error.pop(0)
            return
        raise error

    @staticmethod
    def _pick(kind, tv_value, movie_value):
        return tv_value if kind == "tv" else movie_value

    def _search(self, kind, params):
        table = self._pick(kind, self.tv_search, self.movie_search)
        errors = self._pick(kind, self.tv_search_errors, self.movie_search_errors)
        calls = self._pick(kind, self.tv_search_calls, self.movie_search_calls)
        calls.append(dict(params))
        self._maybe_raise(errors.get(params["query"]))
        value = table.get(params["query"], [])
        if callable(value):
            value = value(dict(params))
        return [AsObj(**item) for item in value]

    def _details(self, kind, media_id, append_to_response):
        table = self._pick(kind, self.tv_details, self.movie_details)
        errors = self._pick(kind, self.tv_details_errors, self.movie_details_errors)
        calls = self._pick(kind, self.tv_details_calls, self.movie_details_calls)
        media_id = str(media_id)
        calls.append((media_id, append_to_response))
        self._maybe_raise(errors.get(media_id))
        item = table.get(media_id)
        if item is None:
            # 与真实 tmdbv3api 一致:不存在的资源抛 TMDbException
            raise TMDbException(
                f"The resource you requested could not be found. ({media_id})"
            )
        return AsObj(**item)

    def _release_dates(self, kind, media_id):
        table = self._pick(kind, self.tv_release_dates, self.movie_release_dates)
        errors = self._pick(
            kind, self.tv_release_dates_errors, self.movie_release_dates_errors
        )
        calls = self._pick(
            kind, self.tv_release_dates_calls, self.movie_release_dates_calls
        )
        media_id = str(media_id)
        calls.append(media_id)
        self._maybe_raise(errors.get(media_id))
        return AsObj(**table.get(media_id, {"results": []}))


__all__ = [
    "UNSET",
    "TMDBApiStub",
    "TMDbCoreStub",
    "TMDbException",
    "age_cache_entry",
    "movie_details",
    "movie_result",
    "release_dates",
    "season_entry",
    "sg_zh_translation",
    "tv_details",
    "tv_result",
]
