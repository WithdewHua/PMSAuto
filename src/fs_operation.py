import os
import re
import uuid
from pathlib import Path

from src.log import logger
from src.utils import is_filename_length_gt_255, is_same_filename


def _is_same_file(old_path, new_path):
    """两个路径是否指向磁盘上同一个文件(大小写/规范化不敏感的文件系统上会命中同一项)"""
    try:
        return os.path.samefile(old_path, new_path)
    except OSError:
        return False


def _rename_to_normalized_form(old_path, new_path):
    """把只差 Unicode 规范化形式(NFC/NFD)的名字真正写成 new_path 的写法

    rclone 挂载(/Media2 等)把两种写法当成同一个文件，一步 os.rename 会被折成
    no-op，名字仍是原来的写法；而 Plex 按字节比对字幕与视频的文件名，NFD 写法的
    字幕匹配不上 NFC 写法的视频。借一个中间名断开「同一个文件」的判定。
    """
    tmp_path = os.path.join(
        os.path.dirname(os.path.abspath(new_path)), f".pmsauto-tmp-{uuid.uuid4().hex}"
    )
    os.rename(old_path, tmp_path)
    try:
        os.rename(tmp_path, new_path)
    except OSError:
        os.rename(tmp_path, old_path)  # 回滚，别把文件留在中间名上
        raise


def rename_media(old_path, new_path, dryrun=False, replace=True):
    old_abs, new_abs = os.path.abspath(old_path), os.path.abspath(new_path)
    if old_abs == new_abs:
        # 名字（含写法）完全没变，如 --force 重跑已处理过的文件：再往下走会先删掉
        # 目标、再 os.rename 一个已不存在的源文件，直接丢文件
        logger.debug(f"Skip renaming {old_path}: same path")
        return True
    if is_same_filename(old_abs, new_abs):
        # 只差 NFC/NFD 写法：目标名看似存在，其实命中的就是源文件本身，不能走下面的
        # 「删目标 + rename」，而是把名字改写成 new_path 的写法
        if not dryrun:
            _rename_to_normalized_form(old_path, new_path)
        logger.info(old_path + " --> " + new_path)
        return True
    if os.path.exists(new_path):
        if _is_same_file(old_path, new_path):
            # 目标名命中的就是源文件本身（rclone 挂载对 NFC/NFD 不敏感，
            # Windows/macOS 这类大小写不敏感的文件系统同理），删了就是丢文件
            logger.debug(f"Skip renaming {old_path}: same file as {new_path}")
            return True
        if not replace:
            logger.warning(f"{os.path.basename(new_path)} exists in {new_path}")
            return True
        elif not dryrun and os.path.isfile(new_path):
            logger.info(f"Removing existed file {new_path}")
            os.remove(new_path)
    if not dryrun:
        if os.path.isdir(old_path) and os.path.exists(new_path):
            for path in os.listdir(old_path):
                rename_media(
                    os.path.join(old_path, path),
                    os.path.join(new_path, path),
                    dryrun,
                    replace,
                )
        else:
            os.makedirs(os.path.dirname(new_path), exist_ok=True)
            os.rename(old_path, new_path)
    logger.info(old_path + " --> " + new_path)

    return True


def check_and_handle_long_filename(folder: str | Path, offset: int = 0):
    """处理文件名过长的问题"""
    if isinstance(folder, str):
        folder = Path(folder)
    for file in folder.rglob("*"):
        if not file.is_file():
            continue
        if is_filename_length_gt_255(file.name, extra_len=offset):
            logger.warning(f"文件名过长，尝试重命名: {file}")
            new_name = file.name.split(" - ", 1)[-1]
            new_path = file.with_name(new_name)
            try:
                file.rename(new_path)
                logger.info(f"重命名成功: {file} --> {new_path}")
            except Exception as e:
                logger.error(f"重命名失败: {file}, 错误: {e}")
                continue


def remove_long_filename_file(folder: str | Path, offset: int = 0):
    if isinstance(folder, str):
        folder = Path(folder)
    for file in folder.rglob("*"):
        if not file.is_file():
            continue
        if is_filename_length_gt_255(file.stem, extra_len=offset):
            logger.warning(f"文件 {file.name} 文件名过长, 将被删除")
            file.unlink()
            logger.info(f"删除成功：{file}")


def remove_hidden_files(root_dir_path, dryrun=False):
    removed_files = []
    for file in os.listdir(root_dir_path):
        if file.startswith("."):
            removed_files.append((file, 1 if os.path.isdir(file) else 0))
            if not dryrun:
                os.remove(os.path.join(root_dir_path, file))
            logger.info("Removed hidden file: " + os.path.join(root_dir_path, file))
    return removed_files


def remove_small_files(root_dir_path, threshold=128 * 1024 * 1024, dryrun=False):
    for file in os.listdir(root_dir_path):
        filepath = os.path.join(root_dir_path, file)
        if os.path.isfile(filepath):
            size = os.path.getsize(filepath)
            if size < threshold:
                if not dryrun:
                    os.remove(filepath)
                logger.info("Removed file: " + filepath + f", size {size}")


def remove_specified_keyword_files(file, dryrun=False):
    pattern = re.compile(
        r"(?<![a-zA-Z0-9])(NCED(\d+)?\.|NCOP(\d+)?\.|NC(OP|ED)\sVer)", re.IGNORECASE
    )
    if pattern.search(file):
        if not dryrun:
            os.remove(file)
        logger.info("Removed file: " + file)


def set_ownership(
    path: Path,
    uid: str | int,
    gid: str | int,
    recursive=True,
    start_prefix=None,
):
    if recursive:
        current_path = ""
        file_parts = str(path).strip("/").split("/")
        for part in file_parts:
            if not part:
                continue
            current_path = f"{current_path}/{part}" if current_path else f"/{part}"
            if start_prefix and start_prefix not in current_path:
                continue
            os.chown(current_path, uid=uid, gid=gid)
            logger.info(f"修改文件(夹)权限：{current_path} ({uid}:{gid})")
    else:
        os.chown(path, uid, gid)
        logger.info(f"修改文件(夹)权限：{current_path} ({uid}:{gid})")
