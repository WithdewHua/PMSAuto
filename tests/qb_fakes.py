"""``src/qb_rclone_auto_upload.py`` 单测用的替身与跑测工具(完全离线)。

提供:
- ``FakeTorrent`` / ``FakeQbt``:qBittorrent 客户端替身
- ``run_main`` fixture:跑一轮 ``main()``,收集打标 / 上传 / TG / 被吞掉的异常

``main()`` 是长驻循环且内部吞掉所有异常,所以这里:
- 用 ``_FakeTime.sleep`` 抛 ``StopLoop`` 跳出 ``while True``;
- 替换 ``logger.exception`` 以捕获被吞掉的异常(否则"用例通过"可能只是循环被打断)。
"""

import src.qb_rclone_auto_upload as app
from src.sqlite_cache import SQLiteCache


class StopLoop(Exception):
    """用于从 ``main()`` 的 ``while True`` 里跳出来"""


class FakeTorrent:
    """qBittorrent torrent 对象的替身"""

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
        self.completion_on = completion_on
        self.size = kwargs.get("size", 10**10)
        self.downloaded = self.size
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
    """qBittorrent Client 替身,记录打标 / 删除 / 分类变更"""

    def __init__(self, torrents):
        self._torrents = list(torrents)
        self.tagged = []
        self.deleted = []
        self.categories_set = []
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

    def torrents_delete(self, **kwargs):
        self.deleted.append(kwargs)

    def torrents_set_category(self, *args, **kwargs):
        self.categories_set.append((args, kwargs))

    def torrents_set_tags(self, *args, **kwargs):
        pass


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

    def __init__(self, qbt, uploads, tg_msgs, exceptions):
        self.qbt = qbt
        self.uploads = uploads
        self.tg_msgs = tg_msgs
        self.exceptions = exceptions

    @property
    def tagged_tags(self):
        """所有被打上的标签列表(按打标顺序)"""
        return [tags for _, tags in self.qbt.tagged]

    @property
    def upload_dests(self):
        return [upload.get("dest_path") for upload in self.uploads]

    @property
    def tg_texts(self):
        return [msg.get("text", "") for msg in self.tg_msgs]


def make_run_main(monkeypatch, tmp_path):
    """构造一个"跑一轮 ``main()``"的函数

    由 ``tests/conftest.py`` 的 ``run_main`` fixture 调用。
    用法::

        result = run_main([FakeTorrent("Fargo.S02.2020.1080p.WEB-DL")])
        assert result.tagged_tags == [["T60622", "S02", "need_confirm"]]
        assert result.uploads == []
    """

    def _run(torrents, *, files=None, rclone_always_upload=False):
        if isinstance(torrents, FakeTorrent):
            torrents = [torrents]

        qbt = FakeQbt(torrents)
        uploads = []
        tg_msgs = []
        exceptions = []

        monkeypatch.setattr(app.qbittorrentapi, "Client", lambda **kwargs: qbt)
        monkeypatch.setattr(app, "auto_rclone", lambda **kwargs: uploads.append(kwargs))
        monkeypatch.setattr(app, "send_tg_msg", lambda **kwargs: tg_msgs.append(kwargs))
        monkeypatch.setattr(app, "media_handle", lambda *a, **k: None)
        monkeypatch.setattr(app, "handle_local_media", lambda *a, **k: None)
        monkeypatch.setattr(app, "remove_empty_folder", lambda *a, **k: None)
        monkeypatch.setattr(
            app,
            "get_file_list",
            lambda path: (True, files or ["E01.mkv", "E02.mkv", "E03.mkv"]),
        )
        # 每个测试独立的记录缓存,避免用例间互相污染
        monkeypatch.setattr(
            app,
            "MEDIA_INFO_CACHE",
            SQLiteCache(tmp_path / "media_info.sqlite3", table_name="media_info"),
        )
        monkeypatch.setattr(app, "REMOVE_EMPTY_FOLDER", False)
        monkeypatch.setattr(app, "HANDLE_LOCAL_MEDIA", False)
        monkeypatch.setattr(app, "RCLONE_ALWAYS_UPLOAD", rclone_always_upload)
        # 上传后的 rclone ls 校验:不真的调 rclone
        monkeypatch.setattr(app.subprocess, "run", _fake_subprocess_run)
        # main() 内部会吞掉异常,这里捕获以便断言"没有发生意外异常"
        monkeypatch.setattr(
            app.logger, "exception", lambda *a, **k: exceptions.append(a)
        )
        monkeypatch.setattr(app, "time", _FakeTime())

        try:
            app.main()
        except StopLoop:
            pass

        return MainResult(qbt, uploads, tg_msgs, exceptions)

    return _run
