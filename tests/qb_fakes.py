"""``src/qb_rclone_auto_upload.py`` 单测用的替身与跑测工具(完全离线)。

提供:
- ``FakeTorrent`` / ``FakeQbt``:qBittorrent 客户端替身
- ``make_run_main``:构造一个"跑一轮 main()"的函数,收集打标 / 上传 / TG /
  media_handle 调用 / 被吞掉的异常

``main()`` 是长驻循环且内部吞掉所有异常,所以这里:
- 用 ``_FakeTime.sleep`` 抛 ``StopLoop`` 跳出 ``while True``;
- 替换 ``logger.exception`` 以捕获被吞掉的异常(否则"用例通过"可能只是循环被打断);
- 替换 ``subprocess.run``,不真的调 rclone;
- 清理 ``main()`` 写在 /tmp 的 ``files_from_*.txt``(生产代码不删这些文件)。
"""

import glob
import os

import src.qb_rclone_auto_upload as app
from src.sqlite_cache import SQLiteCache


class StopLoop(Exception):
    """用于从 ``main()`` 的 ``while True`` 里跳出来"""


class FakeTorrent:
    """qBittorrent torrent 对象的替身

    默认值对应一个"下载完成、可以处理"的普通种子;测试里按需覆盖。
    """

    def __init__(
        self,
        name,
        category="TVShows",
        tags="A-test",
        files=None,
        completion_on=0,
        **kwargs,
    ):
        self.name = name
        self.hash = kwargs.get("hash", "deadbeef" * 5)
        self.category = category
        self.tags = tags
        self.progress = kwargs.get("progress", 1)
        self.state = kwargs.get("state", "uploading")
        # 默认是"很久以前就完成",跳过 main() 的 60 秒最小限制
        self.completion_on = completion_on
        self.size = kwargs.get("size", 10**10)
        # 默认非 0,避免被当成辅种直接 ignore
        self.downloaded = kwargs.get("downloaded", self.size)
        self.save_path = kwargs.get("save_path", f"/Media2/Inbox/{category}")
        self.content_path = kwargs.get(
            "content_path", f"/Media2/Inbox/{category}/{name}"
        )
        self.files = (
            files
            if files is not None
            else [
                {"name": f"{name}/E{i:02d}.mkv", "size": 10**9, "priority": 1}
                for i in range(1, 4)
            ]
        )


class FakeQbt:
    """qBittorrent Client 替身,记录打标 / 删除 / 分类变更 / 文件优先级"""

    def __init__(self, torrents):
        self._torrents = list(torrents)
        self.tagged = []
        self.removed_tags = []
        self.deleted = []
        self.categories_set = []
        self.file_priorities = []
        self.app = type("App", (), {"version": "test", "web_api_version": "2"})()

    def auth_log_in(self, *args, **kwargs):
        return None

    def torrents_info(self, **kwargs):
        return list(self._torrents)

    def torrents_add_tags(self, tags=None, torrent_hashes=None):
        # 真实调用既可能传字符串也可能传列表,统一成列表便于断言
        if tags is None:
            normalized = None
        elif isinstance(tags, str):
            normalized = [tags]
        else:
            normalized = list(tags)
        self.tagged.append((torrent_hashes, normalized))

    def torrents_remove_tags(self, tags=None, torrent_hashes=None):
        self.removed_tags.append((torrent_hashes, tags))

    def torrents_delete(self, **kwargs):
        self.deleted.append(kwargs)

    def torrents_set_category(self, *args, **kwargs):
        self.categories_set.append((args, kwargs))

    def torrents_set_tags(self, *args, **kwargs):
        pass

    def torrents_file_priority(self, **kwargs):
        self.file_priorities.append(kwargs)


class _FakeCompletedProcess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _fake_subprocess_run(cmd, **kwargs):
    """避免测试真的去调 rclone:模拟成功并返回文件列表"""
    if list(cmd[:2]) == ["rclone", "ls"]:
        return _FakeCompletedProcess(stdout="E01.mkv\nE02.mkv\n")
    return _FakeCompletedProcess()


class _FakeTime:
    """替换模块里的 ``time``:``sleep`` 跳出循环,``time`` 返回固定值"""

    def __init__(self, now=1_000_000.0):
        self._now = now

    def time(self):
        return self._now

    def sleep(self, seconds):
        raise StopLoop


class MainResult:
    """一轮 ``main()`` 的结果"""

    def __init__(
        self, qbt, uploads, tg_msgs, exceptions, media_handle_calls, season_cache=None
    ):
        self.qbt = qbt
        self.uploads = uploads
        self.tg_msgs = tg_msgs
        self.exceptions = exceptions
        self.media_handle_calls = media_handle_calls
        self.season_cache = season_cache

    @property
    def tagged_tags(self):
        """所有被打上的标签列表(按打标顺序)"""
        return [tags for _, tags in self.qbt.tagged]

    @property
    def upload_dests(self):
        return [upload.get("dest_path") for upload in self.uploads]

    @property
    def upload_srcs(self):
        return [upload.get("src_path") for upload in self.uploads]

    @property
    def deleted(self):
        """被删除的种子(delete_files=True 表示连文件一起删)"""
        return self.qbt.deleted

    @property
    def tg_texts(self):
        return [msg.get("text", "") for msg in self.tg_msgs]

    @property
    def handled_srcs(self):
        """传给 media_handle 的源路径"""
        return [call["path"] for call in self.media_handle_calls]

    @property
    def uploaded_seasons(self):
        """被记为"已上传过"的剧集+季 key"""
        if self.season_cache is None:
            return []
        return [key for key, _ in self.season_cache.items()]


def make_run_main(monkeypatch, tmp_path):
    """构造一个"跑一轮 ``main()``"的函数

    由 ``tests/conftest.py`` 的 ``run_main`` fixture 调用。
    用法::

        result = run_main([FakeTorrent("Fargo.S02.2020.1080p.WEB-DL")])
        assert result.tagged_tags == [["T60622", "S02", "need_confirm"]]
        assert result.uploads == []

    参数:
        torrents: 一个 FakeTorrent 或它们的列表
        files: ``get_file_list`` 返回的文件列表(默认 3 个 E0x.mkv)
        records: 预先写入 MEDIA_INFO_CACHE 的记录 ``{key: {...}}``
        uploaded_seasons: 预先记为"已上传过"的季级 key(去集号的 media_info key)
        now: 假时钟的当前时间(用于测试 60 秒最小限制)
        src_dir: 传给 ``main(src_dir=...)``,形如 ``/host:/container``
        get_file_list: 覆盖 ``get_file_list``(可以返回 ``(False, ...)``)
        isfile: ``os.path.isfile`` 的返回值(True 表示把种子当单文件)
        rclone_always_upload: 覆盖模块里的同名开关
        media_handle_error: 让 ``media_handle`` 抛出的异常
        rclone_error: 让 ``auto_rclone`` 抛出的异常
        subprocess_run: 覆盖 ``subprocess.run``(用于测试 rclone ls / purge)
    """

    def _run(
        torrents,
        *,
        files=None,
        records=None,
        uploaded_seasons=None,
        now=1_000_000.0,
        src_dir="",
        get_file_list=None,
        isfile=False,
        rclone_always_upload=False,
        media_handle_error=None,
        rclone_error=None,
        subprocess_run=None,
    ):
        if isinstance(torrents, FakeTorrent):
            torrents = [torrents]

        qbt = FakeQbt(torrents)
        uploads = []
        tg_msgs = []
        exceptions = []
        media_handle_calls = []

        def _auto_rclone(**kwargs):
            if rclone_error is not None:
                raise rclone_error
            uploads.append(kwargs)

        def _media_handle(path, **kwargs):
            if media_handle_error is not None:
                raise media_handle_error
            media_handle_calls.append({"path": path, **kwargs})

        monkeypatch.setattr(app.qbittorrentapi, "Client", lambda **kwargs: qbt)
        monkeypatch.setattr(app, "auto_rclone", _auto_rclone)
        monkeypatch.setattr(app, "send_tg_msg", lambda **kwargs: tg_msgs.append(kwargs))
        monkeypatch.setattr(app, "media_handle", _media_handle)
        monkeypatch.setattr(app, "handle_local_media", lambda *a, **k: None)
        monkeypatch.setattr(app, "remove_empty_folder", lambda *a, **k: None)
        monkeypatch.setattr(
            app,
            "get_file_list",
            get_file_list
            or (lambda path: (True, files or ["E01.mkv", "E02.mkv", "E03.mkv"])),
        )
        # 单文件/文件夹的判断:默认当文件夹处理(测试里没有真实挂载点)
        monkeypatch.setattr(app.os.path, "isfile", lambda path: isfile)
        # 每个测试独立的记录缓存,避免用例间互相污染
        cache = SQLiteCache(tmp_path / "media_info.sqlite3", table_name="media_info")
        if records:
            cache.update(records)
        monkeypatch.setattr(app, "MEDIA_INFO_CACHE", cache)
        # "已上传过的季"同样按测试隔离,否则上一个测试的记录会把本测试的种子放行
        season_cache = SQLiteCache(
            tmp_path / "uploaded_season.sqlite3", table_name="uploaded_season"
        )
        for season_match_key in uploaded_seasons or []:
            season_cache.set(season_match_key, True)
        monkeypatch.setattr(app, "UPLOADED_SEASON_CACHE", season_cache)
        # to_handle_media.json 也按 DATA_DIR 落盘,必须一起隔离,
        # 否则上一个测试留下的待重试记录会被下一轮 main() 重新处理
        monkeypatch.setattr(app, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(app, "REMOVE_EMPTY_FOLDER", False)
        monkeypatch.setattr(app, "HANDLE_LOCAL_MEDIA", False)
        monkeypatch.setattr(app, "RCLONE_ALWAYS_UPLOAD", rclone_always_upload)
        # 上传后的 rclone ls 校验:不真的调 rclone
        monkeypatch.setattr(
            app.subprocess, "run", subprocess_run or _fake_subprocess_run
        )
        # main() 内部会吞掉异常,这里捕获以便断言"没有发生意外异常"
        monkeypatch.setattr(
            app.logger, "exception", lambda *a, **k: exceptions.append(a)
        )
        monkeypatch.setattr(app, "time", _FakeTime(now))

        # main() 会把待上传文件列表写到 /tmp/files_from_<uuid>.txt 且不删,
        # 测试里跑完清理掉,避免每次跑测试都往 /tmp 里堆文件
        litter_before = set(glob.glob("/tmp/files_from_*.txt"))
        try:
            app.main(src_dir=src_dir)
        except StopLoop:
            pass
        finally:
            for path in set(glob.glob("/tmp/files_from_*.txt")) - litter_before:
                try:
                    os.remove(path)
                except OSError:
                    pass

        return MainResult(
            qbt, uploads, tg_msgs, exceptions, media_handle_calls, season_cache
        )

    return _run
