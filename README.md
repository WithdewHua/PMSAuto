## PMSAuto

### 项目简介

### 安装说明

### 使用说明

### 开发说明

#### 运行测试

```bash
uv run pytest            # 或 .venv/bin/python -m pytest
uv run pytest tests/test_tmdb.py -k seasons   # 只跑部分用例
```

测试全部离线运行(tmdbv3api 被替身接管),不会访问 TMDB API,也不需要 API key,
缓存写入临时目录。新增/修改 `src/tmdb.py` 的行为时,在 `tests/test_tmdb.py` 里补充对应用例;
构造 TMDB 响应的助手在 `tests/tmdb_fakes.py`。

### 感谢

- [Rhilip/AutoRclone](https://github.com/Rhilip/AutoRclone)
- [xyou365/AutoRclone](https://github.com/xyou365/AutoRclone)
