# AGENTS.md

给在本仓库工作的 AI agent 的约定。

## 测试规范

### 除非用户明确要求，不要主动写测试

这是本仓库最重要的一条约定。

- 修 bug、加功能、重构时，**不要**顺手新增测试文件或测试用例，也不要因为
  「这个改动应该有测试覆盖」而提议补测试。
- 只有用户明确要求时（例如「帮我加个测试」「完善下 xx 的单测」）才写测试，
  并按下面「写测试时的硬性要求」执行。
- 改动完成后需要验证时，用**一次性脚本**（放 `/tmp` 下）或直接调用真实接口验证；
  验证完删除脚本，不要留在仓库里。

理由：本项目的被改动对象大多依赖外部服务（TMDB、qBittorrent、rclone、Plex/Emby），
维护一套覆盖完整的测试成本高于收益；用户更看重改动在生产环境是否真实生效。

### 已有测试

目前 `src/tmdb.py` 与 `src/qb_rclone_auto_upload.py` 有单测(用户明确要求写的):

```
tests/
  conftest.py                     fixture: api / tmdb / movie_tmdb / cache / module / run_main
  tmdb_fakes.py                   tmdbv3api 替身 + TMDB 响应构造助手
  qb_fakes.py                     qBittorrent/torrent 替身 + 跑一轮 main() 的 harness
  test_tmdb.py                    src/tmdb.py 的用例
  test_qb_rclone_auto_upload.py   src/qb_rclone_auto_upload.py 的用例
```

运行：

```bash
uv run pytest                                # 或 .venv/bin/python -m pytest
uv run pytest tests/test_tmdb.py -k seasons  # 只跑部分用例
```

写 `main()` 相关的用例时用 `run_main` fixture（定义在 conftest，实现见 `qb_fakes.py`）：

```python
def test_xxx(api, run_main):
    api.tv_search["Fargo"] = [tv_result(60622, "Fargo")]
    result = run_main(FakeTorrent("Fargo.S02.2020.1080p.WEB-DL"))
    assert result.tagged_tags == [["T60622", "S02", "need_confirm"]]
    assert result.uploads == []
```

它替换了 qBittorrent 客户端、rclone、TG、`time.sleep`（跳出 `while True`），
并捕获 `main()` 内部吞掉的异常（断言 `result.exceptions == []`，否则"用例通过"
可能只是循环被打断了）。

### 写测试时的硬性要求

1. **完全离线**：不访问网络，不需要 `TMDB_API_KEY`。外部依赖一律用替身接管。
2. **不碰生产路径**：`src.tmdb` 在 import 时就会按 `settings.DATA_DIR` 建缓存文件，
   所以 `tests/conftest.py` 必须在导入 `src.tmdb` **之前**把 `DATA_DIR` 指向临时目录。
   调整 conftest 的导入顺序时留意守卫测试
   `TestFakeSanity::test_data_dir_is_redirected_to_temp`。
3. **每个测试独立**：用 `tmp_path` 建独立 sqlite 缓存，并清空 `TMDB._instances` 单例。
4. **复用现有助手**，不要在用例里手写 TMDB 响应字典：`tv_result` / `tv_details` /
   `movie_result` / `movie_details` / `season_entry` / `release_dates` /
   `sg_zh_translation`（都在 `tests/tmdb_fakes.py`）。
5. **断言调用行为**，不只是返回值：`api.tv_search_calls` / `api.tv_details_calls` /
   `api.core.cache_clear_calls`。很多 bug 是「查了但参数不对」，只看返回值会漏掉。
6. **自查测试是否有效**：写完做一次变异测试 —— 手工回退刚改的逻辑，确认测试会失败。
   只跑绿不算数。**注意先清 `__pycache__`**：等长改动（如 `> 1` 改成 `> 0`）
   且与上次编译同秒时，`.pyc` 的 `(mtime, size)` 校验会命中，Python 会继续用旧
   字节码，变异测试就会撒谎。
7. 提交前跑 `pre-commit run --files <改动文件>`。

## 部署说明

生产环境通过 `bash sync.sh` 同步到服务器，由 supervisor 常驻运行。

- **`/Media`、`/Media2` 是 rclone 远程挂载目录**：不要对其执行 `find`、`du -sh`、
  递归扫描等重操作（会给挂载和远端 API 造成压力）。需要查看文件时用已知的具体路径
  `ls`，或用 `rclone ls/lsjson` 走远端 API。
- **重启服务前必须确认没有进行中的任务**：要确认没有正在进行的 `rclone copy` 和
  `media_handle`，否则种子可能卡在 `up_done` 而不入库。
- `tests/` 与 `AGENTS.md` 只在本地使用，`sync.sh` 已排除，不会同步到生产环境。
