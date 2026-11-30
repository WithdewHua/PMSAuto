import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from copy import deepcopy
from pathlib import Path

from src.http_session import get_http_session
from src.log import logger
from src.settings import MEDIA_SUFFIX, TG_API_KEY


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def dump_json(obj, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=4, separators=(",", ": "))


def to_int(value, default=0) -> int:
    """把年份/季数/集数等转换成 int,无法转换时返回 default"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


# 种子名里用 aka 连接多个标题(如 "Colony AKA Gunche")。前后都要求不是
# 字母/数字,避免把 Nakamura / Akashic 这类词里的 aka 当成分隔符。
AKA_SEPARATOR_RE = re.compile(r"(?i)(?<![a-z0-9])a\.?\s*k\.?\s*a\.?(?![a-z0-9])")


def split_aka_titles(title: str) -> list[str]:
    """把 "A AKA B" 这类别名拼接的标题拆成候选标题列表

    种子名里常把国际名和原名用 aka 连起来(如 ``Colony.AKA.Gunche.2026``),
    整串拿去查 TMDB 必然查不到,需要拆开逐个查。

    返回的列表**第一项固定是原始标题**(拆分结果去重后追加在后面),这样
    标题里本来就带 aka 的情况行为不变,没有 aka 时也只返回原始标题一项。

    例:
        ``"Colony AKA Gunche"`` -> ``["Colony AKA Gunche", "Colony", "Gunche"]``
        ``"Nakamura"`` -> ``["Nakamura"]``
        ``"AKA"`` -> ``["AKA"]``(拆出来是空串,忽略)
    """
    original = str(title or "").strip()
    if not original or not AKA_SEPARATOR_RE.search(original):
        return [original] if original else []

    candidates = [original]
    for part in AKA_SEPARATOR_RE.split(original):
        # 分隔符两侧可能残留点/下划线/空格等连接符
        cleaned = re.sub(r"[\s._]+", " ", part.strip(" ._-/\\")).strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    return candidates


# BOT
TG_BOT_MSG = f"https://api.telegram.org/bot{TG_API_KEY}/sendMessage"
# TG_BOT_PIC = f'https://api.telegram.org/bot{API_KEY}/sendPhoto'

# 消息缓存：用于防止短时间内发送重复消息
# 格式: {message_hash: last_send_timestamp}
_tg_msg_cache = {}
_tg_msg_cache_lock = threading.Lock()
_TG_MSG_INTERVAL = 300  # 5分钟 = 300秒


def send_tg_msg(chat_id, text, parse_mode="markdownv2"):
    """Send telegram message

    相同消息在5分钟内只发送一次，避免触发Telegram的消息限制
    """
    # 生成消息的唯一标识（使用 chat_id 和 text 组合）
    msg_key = f"{chat_id}:{text}"

    # 检查是否需要发送
    current_time = time.time()
    with _tg_msg_cache_lock:
        last_send_time = _tg_msg_cache.get(msg_key, 0)
        if current_time - last_send_time < _TG_MSG_INTERVAL:
            logger.debug(
                f"消息被限流跳过（距上次发送 {int(current_time - last_send_time)}秒）: {text[:50]}..."
            )
            return

        # 更新发送时间
        _tg_msg_cache[msg_key] = current_time

        # 清理过期的缓存记录（超过10分钟的）
        expired_keys = [
            k
            for k, v in _tg_msg_cache.items()
            if current_time - v > _TG_MSG_INTERVAL * 2
        ]
        for k in expired_keys:
            del _tg_msg_cache[k]

    if isinstance(chat_id, (str, int)):
        chat_id = [chat_id]
    headers = {"Accept": "application/json", "Content-Type": "application/json"}

    # 使用全局 HTTP Session
    session = get_http_session()
    for _chat_id in chat_id:
        try:
            res = session.post(
                TG_BOT_MSG,
                data=json.dumps(
                    {
                        "chat_id": _chat_id,
                        "text": text,
                        "parse_mode": parse_mode,
                    }
                ),
                headers=headers,
                timeout=10,
            )
            if res.status_code == 429:
                logger.warning(
                    f"Telegram API rate limit exceeded when sending message to {_chat_id}. Message: {text[:50]}..."
                )
            res.raise_for_status()
        except Exception as e:
            logger.error(f"Send notification failed due to {e}")
            continue
        else:
            break


# remove_empty_folder 的默认目录列表(模块级常量,避免用可变对象做默认参数)
DEFAULT_EMPTY_FOLDER_CATEGORIES = [
    "Anime",
    "Movies",
    "TVShows",
    "NSFW",
    "NC17-Movies",
    "Concerts",
]


def remove_empty_folder(
    root="/Media/Inbox",
    folders=None,
    remove_root_folder=False,
    exclude_filter: str | None = None,
    delete_file_filter: str | None = None,
):
    """Remove empty folder
    args:
        exclude_filter: folders to exclude
        delete_file_filter: folders only contains the specified file will be deleted
    """

    if folders is None:
        folders = list(DEFAULT_EMPTY_FOLDER_CATEGORIES)

    if not folders:
        folders = [root]

    for folder in folders:
        root_folder = folder if folder == root else os.path.join(root, folder)
        logger.debug(f"Checking folder: {root_folder}")
        if not os.path.exists(root_folder):
            continue

        for rootdir, subdir, files in os.walk(root_folder, topdown=False):
            # 跳过匹配 exclude_filter 的文件夹
            if exclude_filter and re.search(rf"{exclude_filter}", rootdir):
                continue
            if os.path.basename(rootdir) == root_folder and not remove_root_folder:
                continue
            # 空文件夹
            if not files and not subdir:
                logger.info(f"Removing empty foler: {rootdir}")
                os.rmdir(rootdir)
            # 文件夹中只包含匹配 delete_file_filter 的文件
            if not subdir and delete_file_filter:
                all_match = True
                for file in files:
                    if not re.search(rf"{delete_file_filter}", file):
                        all_match = False
                        break
                if all_match:
                    shutil.rmtree(rootdir, ignore_errors=True)
                    logger.info(f"Removing foler: {rootdir}, which contains {files}")


def is_filename_length_gt_255(filename, extra_len=0):
    return len(filename.encode("utf-8")) + extra_len > 255


def sumarize_tags(ori_tags: list[str], new_tags: list[str]) -> list[str]:
    """
    对种子 tag 进行更新：
    1. 取并集
    2. 相同类型取新 tag，可能类型有 Y(年份) / T(TMDB ID) / O(offset) / S(季)
    """
    tags = deepcopy(ori_tags)
    for tag in new_tags:
        # 匹配关键字 tag
        match = re.match(r"([TYOS])-?\d+", tag)
        if match:
            # 获取 tag 类型
            _type = match.group(1)
            for _ in ori_tags:
                if _.startswith(_type):
                    logger.info(f"Removing tag {_}")
                    tags.remove(_)
    return list(set(tags).union(new_tags))


def is_same_filename(a: str | Path, b: str | Path) -> bool:
    """比较两个文件名/路径是否指同一个名字(忽略 Unicode 规范化形式差异)

    /Media2 这类 rclone 挂载对 NFC/NFD 不敏感: 两种写法都能查到同一个文件,
    但 os.listdir/os.walk 拿到的可能是 NFD(如片名里的韩文), 而程序用 TMDB
    标题拼出来的名字是 NFC。直接比较会被误判成两个不同的文件, 进而在
    rename_media 里「先删目标再 rename」把源文件本身删掉。
    """
    return unicodedata.normalize("NFC", str(a)) == unicodedata.normalize("NFC", str(b))


def remove_original_title_from_file(path: str) -> None:
    """对指定路径下的文件进行重命名,移除 tmdb 名字中的原标题"""
    files = iterdir_recursive(path)
    for file in files:
        new_name = re.sub(r"\[(.*)\].*(\(\d{4}\)\s+{tmdb-\d+})", r"\1 \2", file.name)
        if new_name == file.name:
            continue
        if is_filename_length_gt_255(new_name):
            new_name = new_name.split(" - ", 1)[1].strip()
        file.rename(file.parent / new_name)
        logger.info(f"Renaming {file.name} to {new_name}")


def iterdir_recursive(path: str | Path) -> list[Path]:
    """递归获取指定路径下所有文件"""
    files = []
    for p in Path(path).iterdir():
        if p.is_dir():
            files.extend(iterdir_recursive(p))
        files.append(p)
    return files


def remove_folder_contains_no_media(path):
    for dir in Path(path).iterdir():
        if re.search(r"Aired_", dir.name):
            continue
        remove_flag = True
        for file in iterdir_recursive(dir.absolute()):
            suffix = file.name.split(".")[-1]
            if suffix in MEDIA_SUFFIX:
                logger.info(f"file {file.name} is media, skip...")
                remove_flag = False
                break
        if remove_flag:
            logger.info(f"Removing folder: {dir.absolute()}")
            shutil.rmtree(dir.absolute())


def get_file_list(path):
    try:
        rslt = subprocess.run(
            f'rclone lsjson -R "{path}"',
            encoding="utf-8",
            shell=True,
            capture_output=True,
            check=False,
        )
        if rslt.returncode:
            return False, f"Failed to check {path}: {rslt.stdout}"
        files = json.loads(rslt.stdout.strip())
        files = [file.get("Path") for file in files]
        return True, files
    except Exception as e:
        return False, f"Failed to check {path} due to: {e}"


class Singleton(type):
    _instance_lock = threading.Lock()

    def __call__(cls, *args, **kwds):
        with Singleton._instance_lock:
            if not hasattr(cls, "_instance"):
                cls._instance = super().__call__(*args, **kwds)
        return cls._instance
