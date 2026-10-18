"""pytest 公共 fixture。

测试完全离线:tmdbv3api 的 TMDb/Search/TV/Movie 全部被替换为可编程替身
(``tmdb_fakes.TMDBApiStub``),不会发出任何 HTTP 请求,也不需要 TMDB API key。

用法示例::

    from tmdb_fakes import tv_details, tv_result

    def test_xxx(api, tmdb):
        api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
        api.tv_details["60622"] = tv_details(first_air_date="2014-04-15")

        assert tmdb.search_tmdb_id("Fargo", 2014) == "60622"
        assert api.tv_search_calls == [{"query": "Fargo", "first_air_date_year": 2014}]
"""

import tempfile

import pytest

# src.tmdb 在 import 时就会按 settings.DATA_DIR 创建 SQLite 缓存(mkdir + 建表),
# 所以必须在导入它之前把 DATA_DIR 指向临时目录,避免往 /opt/PMSAuto/data 写文件。
# 这也是本文件必须作为 conftest 被 pytest 最先加载的原因。
_TMP_DATA_DIR = tempfile.mkdtemp(prefix="pmsauto-tests-")

from src import settings  # noqa: E402

settings.DATA_DIR = _TMP_DATA_DIR

import src.tmdb as tmdb_module  # noqa: E402
from src.sqlite_cache import SQLiteCache  # noqa: E402
from tmdb_fakes import TMDBApiStub  # noqa: E402


@pytest.fixture
def api(monkeypatch, tmp_path):
    """把 src.tmdb 依赖的 tmdbv3api 全部换成替身,并给每个测试独立的 sqlite 缓存"""
    stub = TMDBApiStub()
    monkeypatch.setattr(tmdb_module, "TMDb", lambda session=None: stub.core)
    monkeypatch.setattr(tmdb_module, "Search", lambda session=None: stub.search)
    monkeypatch.setattr(tmdb_module, "TV", lambda session=None: stub.tv)
    monkeypatch.setattr(tmdb_module, "Movie", lambda session=None: stub.movie)
    # 不创建真实的 requests.Session(避免连接池/atexit 副作用)
    monkeypatch.setattr(tmdb_module, "get_http_session", lambda timeout=10: object())
    monkeypatch.setattr(
        tmdb_module.TMDB,
        "cache_store",
        SQLiteCache(tmp_path / "tmdb_info.sqlite3", table_name="tmdb_info"),
    )
    tmdb_module.TMDB._instances.clear()
    yield stub
    tmdb_module.TMDB._instances.clear()


@pytest.fixture
def tmdb(api):
    """电视剧 TMDB 实例"""
    return tmdb_module.TMDB(movie=False)


@pytest.fixture
def movie_tmdb(api):
    """电影 TMDB 实例"""
    return tmdb_module.TMDB(movie=True)


@pytest.fixture
def cache(tmdb):
    """当前测试使用的 sqlite 缓存"""
    return tmdb_module.TMDB.cache_store


@pytest.fixture
def module():
    """需要直接访问 src.tmdb 模块常量时使用"""
    return tmdb_module


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """跑一轮 ``src.qb_rclone_auto_upload.main()`` 的工具(实现见 tests/qb_fakes.py)

    放在 conftest 里而不是测试模块里,是为了避免测试函数参数与导入名同名
    (ruff F811)。
    """
    from qb_fakes import make_run_main

    return make_run_main(monkeypatch, tmp_path)


def pytest_configure(config):
    """让临时数据目录在测试结束后自动清理"""
    import atexit
    import shutil

    atexit.register(shutil.rmtree, _TMP_DATA_DIR, True)
