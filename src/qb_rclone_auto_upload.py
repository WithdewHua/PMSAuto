#
# Author: WithdewHua
#

import argparse
import os
import re
import subprocess
import time
import traceback
from copy import deepcopy
from dataclasses import dataclass
from datetime import date

import anitopy
import qbittorrentapi
from tmdbv3api.exceptions import TMDbException

from src.autorclone import auto_rclone
from src.log import logger
from src.media_handle import handle_local_media, media_handle
from src.settings import (
    CATEGORY_SETTINGS_MAPPING,
    DATA_DIR,
    HANDLE_LOCAL_MEDIA,
    QBIT,
    RCLONE_ALWAYS_UPLOAD,
    REMOVE_EMPTY_FOLDER,
    SKIP_UPLOAD_BYPASS_TAGS,
    SKIP_UPLOAD_TAGS,
    TG_CHAT_ID,
)
from src.sqlite_cache import SQLiteCache
from src.tmdb import TMDB
from src.utils import (
    dump_json,
    get_file_list,
    load_json,
    remove_empty_folder,
    send_tg_msg,
    sumarize_tags,
    to_int,
)

if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR, exist_ok=True)

MEDIA_INFO_CACHE = SQLiteCache(
    os.path.join(DATA_DIR, "media_info.sqlite3"),
    table_name="media_info",
    legacy_pickle_paths=[
        os.path.join(DATA_DIR, "media_info.cache"),
        os.path.join(DATA_DIR, "media_info.cache.bak"),
    ],
)

NSFW_FILTER_STATES = {
    "downloading",
    "forcedDL",
    "queuedDL",
    "stalledDL",
    "pausedDL",
    "stoppedDL",
}
NSFW_SMALL_FILE_MAX_SIZE = 100 * 1024 * 1024

# 视频文件扩展名,用于从种子文件列表里解析集号
VIDEO_FILE_SUFFIXES = (
    ".mkv",
    ".mp4",
    ".avi",
    ".ts",
    ".m2ts",
    ".rmvb",
    ".wmv",
    ".flv",
    ".mov",
    ".iso",
)
# 剧集种子文件名里的集号(如 S01E25 / EP25)
EPISODE_REGEX = r"[ep](\d{2,4})(?!\d)"
# 种子名中的年份。要求前后是分隔符,避免匹配到 1920x1080 这类分辨率
TORRENT_YEAR_REGEX = re.compile(r"(?:^|[\.\s\[\(])((?:19|20)\d{2})(?=[\.\s\]\)]|$)")
# 季数/集数与 tmdb 不一致时打上的标签,人工确认后手动移除
NEED_CONFIRM_TAG = "need_confirm"


@dataclass
class ParsedTorrentName:
    """``parse_torrent_name`` 的解析结果

    ``year_known`` 表示"种子名里解析出了年份",main() 用它决定要不要按年份
    过滤 TMDB 查询结果(没有年份时拿默认年份去过滤只会把正确结果滤掉)。
    """

    name: str
    year: object
    season: object
    year_known: bool
    is_movie: bool
    is_nc17: bool
    is_anime: bool
    is_documentary: bool
    is_variety: bool
    query_flag: bool
    year_mismatch: bool
    media_info_match_key: str


def get_year_from_torrent_name(name: str) -> str:
    """从种子名中提取年份,提取不到时返回空字符串

    anitopy 只在年份带方括号时(如 ``[2024]``)才给出 ``anime_year``,点分隔的
    种子名(如 ``Show.S04.2024.1080p``)拿不到,这里用正则兜底。
    """
    match = TORRENT_YEAR_REGEX.search(name or "")
    return match.group(1) if match else ""


def clean_title_for_query(name: str) -> str:
    """把从种子名里截出的标题整理成可以拿去查 TMDB 的形式

    非动漫分支在没有年份时只能从种子名里截标题,会得到 ``Black.Butler.S01``
    这种形式:点分隔 + 结尾带季数标记,直接查 TMDB 匹配不上。季数已经单独作为
    ``season`` 传给查询,所以这里把结尾的季数标记去掉。

    注意:只能用于查询,不能改动 ``name`` 本身 —— ``name`` 参与
    ``media_info_match_key`` 的拼接,改了会让已有记录失配。
    """
    # 去掉结尾的季数标记(与匹配到年份的分支保持一致)
    cleaned = re.sub(r"[\s._][sS]\d{1,2}[\s._]?$", " ", name or "")
    return re.sub(r"[\s._]+", " ", cleaned).strip()


def get_max_episode_number(torrent, is_anime=False) -> int:
    """解析种子中视频文件名里的最大集号,解析不到时返回 0"""
    max_episode = 0
    for file in torrent.files:
        if file.get("priority") == 0:
            continue
        filename = os.path.basename(file.get("name") or "")
        if not filename.lower().endswith(VIDEO_FILE_SUFFIXES):
            continue
        if is_anime:
            episode = anitopy.parse(os.path.splitext(filename)[0]).get("episode_number")
            if isinstance(episode, list):
                episode = episode[-1] if episode else ""
        else:
            match = re.search(EPISODE_REGEX, filename, re.IGNORECASE)
            episode = match.group(1) if match else ""
        if str(episode).isdigit():
            max_episode = max(max_episode, int(episode))
    return max_episode


def check_tv_season_mismatch(tmdb, tmdb_id, season, torrent, is_anime=False) -> str:
    """检查种子的季数/集数与 tmdb 的季结构是否一致

    返回不一致的原因,一致时返回空字符串。常见的不一致情况:
    1. tmdb 中只有一季,但种子名分成了多季;
    2. tmdb 中有多季,但种子把多季合并成了一季(集号超出该季的集数)。
    """
    season = str(season).strip()
    if not season:
        return ""

    seasons_info = tmdb.get_tv_seasons_info(tmdb_id)
    if not seasons_info:
        logger.warning(f"Can not get seasons info of {tmdb_id}, skip season checking")
        return ""

    season_key = str(to_int(season))
    if season_key not in seasons_info:
        tmdb_seasons = ", ".join(sorted(seasons_info, key=to_int))
        return f"season {season} is not in tmdb (tmdb seasons: {tmdb_seasons})"

    # 特别篇(S00)本身就不规则,只校验该季是否存在
    if to_int(season) == 0:
        return ""

    episode_count = seasons_info[season_key].get("episode_count") or 0
    if not episode_count:
        # 占位季(已公布但 TMDB 还没填数据,如 air_date 为空/episode_count=0):
        # 集数无从校验,不报不一致,只记日志便于事后追溯
        logger.info(
            f"Season {season} of {tmdb_id} has no episode data yet "
            f"(placeholder season), skip episode count check"
        )
        return ""

    max_episode = get_max_episode_number(torrent, is_anime)
    if max_episode > episode_count:
        return (
            f"max episode {max_episode} exceeds tmdb season {season} "
            f"episode count {episode_count}"
        )

    return ""


def parse():
    parser = argparse.ArgumentParser(description="qBittorrent Auto Rclone")
    parser.add_argument(
        "-s",
        "--src",
        default="",
        help="qBittorrent download path mapping (for container), {host_path}:{container_path}",
    )

    return parser.parse_args()


def skip_nsfw_small_files(qbt_client, torrent):
    torrent_files = torrent.files
    largest_file_size = max((file.get("size", 0) for file in torrent_files), default=0)
    small_file_max_size = min(NSFW_SMALL_FILE_MAX_SIZE, largest_file_size * 0.05)
    skipped_files = [
        file
        for file in torrent_files
        if (
            0 < file.get("size", 0) <= small_file_max_size and file.get("priority") != 0
        )
    ]
    if not skipped_files:
        return

    qbt_client.torrents_file_priority(
        torrent_hash=torrent.hash,
        file_ids=[file.get("index") for file in skipped_files],
        priority=0,
    )
    logger.info(
        f"Skipping {len(skipped_files)} small file(s) in NSFW torrent {torrent.name}: "
        f"{', '.join(file.get('name', '') for file in skipped_files)}"
    )


# 通知分类:(键, 汇总消息里的标题)。列表顺序即显示顺序
NOTIFY_CATEGORIES = (
    ("confirm", "待人工确认"),
    ("failed", "处理失败"),
    ("skipped", "跳过"),
    ("done", "已入库"),
    ("info", "其他"),
)


class RoundNotifier:
    """收集一轮内的通知,轮次结束时合并成一条发送

    原来每个种子每条消息都单独发一条 TG,一轮里可能有十几条;现在同一轮只发
    一条汇总,大幅减少通知数量。同一轮内完全相同的条目会自动去重。

    用 HTML 解析模式(与 media_handle.py 里一致):动态内容放进 ``<code>`` 里,
    只需转义 ``& < >`` 三个字符,比 markdownv2 稳妥。
    """

    # 每个分类最多列出这么多条,避免汇总消息过长(Telegram 上限 4096 字符)
    MAX_ITEMS_PER_CATEGORY = 10

    def __init__(self):
        self._items = []
        self._seen = set()

    def add(self, category, torrent_name, detail=""):
        """记录一条通知;完全相同的条目只保留一次"""
        item = (category, str(torrent_name), str(detail))
        if item in self._seen:
            return
        self._seen.add(item)
        self._items.append(item)

    def __len__(self):
        return len(self._items)

    @staticmethod
    def _escape(text):
        """HTML 解析模式下只需转义 & < >"""
        return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def build_text(self):
        """生成汇总消息"""
        lines = [f"PMSAuto 本轮通知 {len(self._items)} 条"]
        for key, title in NOTIFY_CATEGORIES:
            items = [item for item in self._items if item[0] == key]
            if not items:
                continue
            lines.append("")
            lines.append(f"{title} {len(items)}")
            for _, torrent_name, detail in items[: self.MAX_ITEMS_PER_CATEGORY]:
                line = f"• <code>{self._escape(torrent_name)}</code>"
                if detail:
                    line += f" {self._escape(detail)}"
                lines.append(line)
            hidden = len(items) - self.MAX_ITEMS_PER_CATEGORY
            if hidden > 0:
                lines.append(f"• 还有 {hidden} 条未列出")
        return "\n".join(lines)

    def flush(self):
        """把本轮收集到的通知合并成一条发送;没有内容时不发送"""
        if not self._items:
            return
        text = self.build_text()
        self._items.clear()
        self._seen.clear()
        send_tg_msg(chat_id=TG_CHAT_ID, text=text, parse_mode="html")


def parse_torrent_name(torrent, category, tags):
    """解析种子名,得到查询 TMDB 所需的标题/年份/季数等信息

    从 main() 里搬出来的(原来嵌在 1061 行的 main 中,缩进 24 层)。这里只做
    纯解析,不碰网络也不碰缓存,便于单独测试。

    返回 ``ParsedTorrentName``。注意 ``name`` 会参与 ``media_info_match_key``
    的拼接,解析规则不能随便改 —— 改了会让已有缓存记录全部失配。
    """
    # init flags
    is_movie = bool(re.search(r"Movies|Concerts", category))
    is_nc17 = bool(re.search(r"NC17-Movies", category))
    query_flag = not re.search(r"NSFW|Music|Hentai", category)
    is_anime = bool(re.search(r"Anime", category))
    is_documentary, is_variety = False, False
    # tmdb_id 是否来自"仅按标题"的兜底匹配(年份对不上/无年份)
    year_mismatch = False
    # 种子名里是否解析出了年份(没有年份时不做年份过滤)
    year_known = True
    if "no_query" in tags:
        query_flag = False

    # get media info from torrent name
    if re.search(r"Anime", category):
        parse_rslt = anitopy.parse(torrent.name)
        name = parse_rslt.get("anime_title")
        # anitopy 只在年份带方括号时才给 anime_year,点分隔的种子名
        # 拿不到;不兜底的话 year 会退化成今天,多季剧集就无法按
        # 季播出年份匹配(实测 Black Butler S04 2024 / Uzaki S02 2022)
        parsed_year = parse_rslt.get("anime_year") or get_year_from_torrent_name(
            torrent.name
        )
        year = parsed_year or date.today().year
        # 没有年份信息时不拿默认年份去过滤
        year_known = bool(parsed_year)
        season = parse_rslt.get("anime_season")
        release_group = parse_rslt.get("release_group")
    else:
        torrent_name_match = re.search(
            r"^((.+?)[\s\.](\d{4})[\.\s])(?!\d{4}[\s\.])",
            torrent.name,
        )
        # not matched
        if not torrent_name_match:
            year = ""
            # 种子名里没有年份信息:后面不做年份过滤,直接按标题查
            year_known = False
            try:
                name = re.search(r"^(.+?)[\s\.](\d{3,4}[Pp])", torrent.name).group(1)
            except Exception:
                name = torrent.name
        # matched year in torrent name
        else:
            name = " ".join(
                re.sub(
                    r"[\.\s][sS]\d{1,2}[\.\s]?$",
                    " ",
                    torrent_name_match.group(2),
                )
                # 注意:这里不能把尾随空格去掉。name 会参与
                # media_info_match_key 的拼接,改变解析结果会让
                # 已有缓存记录全部失配。尾随空格在查询 tmdb 时
                # 由 tmdb.py 统一 strip 处理。
                .strip(".")
                .split(".")
            )
            year = torrent_name_match.group(3)
        season_match = re.search(r"[\.\s]S(\d{2})[\s\.Ee]", torrent.name)
        season = season_match.group(1) if season_match else ""
        release_group = torrent.name.split("-")[-1]
    # media info cache key
    media_info_match_key = f"{category}_{name}"
    if year:
        media_info_match_key += f"_{year}"
    if season:
        media_info_match_key += f"_S{season}"
    if not is_movie and release_group:
        media_info_match_key += f"_{release_group}"
    logger.debug(f"{media_info_match_key=}")
    return ParsedTorrentName(
        name=name,
        year=year,
        season=season,
        year_known=year_known,
        is_movie=is_movie,
        is_nc17=is_nc17,
        is_anime=is_anime,
        is_documentary=is_documentary,
        is_variety=is_variety,
        query_flag=query_flag,
        year_mismatch=year_mismatch,
        media_info_match_key=media_info_match_key,
    )


def main(src_dir=""):
    # instantiate a Client using the appropriate WebUI configuration
    qbt_client = qbittorrentapi.Client(
        host=QBIT.get("host"),
        port=QBIT.get("port"),
        username=QBIT.get("user"),
        password=QBIT.get("password"),
    )

    # the Client will automatically acquire/maintain a logged-in state
    # in line with any request. therefore, this is not strictly necessary;
    # however, you may want to test the provided login credentials.
    try:
        qbt_client.auth_log_in()
    except qbittorrentapi.LoginFailed as e:
        logger.error(e)

    # display qBittorrent info
    logger.info(f"qBittorrent: {qbt_client.app.version}")
    logger.info(f"qBittorrent Web API: {qbt_client.app.web_api_version}")
    # for k,v in qbt_client.app.build_info.items(): print(f'{k}: {v}')

    # current uuid
    uuid = os.urandom(16).hex()
    nsfw_filtered_hashes = set()

    # retrieve torrents filtered by tag
    while True:
        # 本轮通知:先收集,轮次结束时合并成一条发送,避免 TG 刷屏
        notifier = RoundNotifier()
        try:
            # 上传完的种子但没有处理的种子
            try:
                to_handle = load_json(os.path.join(DATA_DIR, "to_handle_media.json"))
            except Exception:
                to_handle = {}
            torrents = qbt_client.torrents_info(sort="size")

            # 按分类排序：NSFW 分类的放后面，其他分类放前面，然后再按大小排序
            def sort_key(torrent):
                # 分类为 NSFW 的排在后面
                is_nsfw = (
                    1 if re.search(r"NSFW", getattr(torrent, "category", "")) else 0
                )
                # tag 中有 HP 的优先（False < True）
                has_hp = 0 if "HP" in getattr(torrent, "tags", "") else 1
                # 小文件优先
                size = getattr(torrent, "size", 0)
                return (is_nsfw, has_hp, size)

            torrents = sorted(torrents, key=sort_key)
            handled = 0
            for torrent in torrents:
                try:
                    if (
                        re.search(r"NSFW", getattr(torrent, "category", ""))
                        and torrent.progress < 1
                        and torrent.state in NSFW_FILTER_STATES
                        and torrent.hash not in nsfw_filtered_hashes
                    ):
                        skip_nsfw_small_files(qbt_client, torrent)
                        nsfw_filtered_hashes.add(torrent.hash)

                    if torrent.progress == 1 or torrent.state in [
                        "uploading",
                        "forcedUP",
                    ]:
                        # workaround：跳过刚完成少于 1min 的种子,最小限制
                        if time.time() - int(torrent.completion_on) < 60:
                            logger.info(f"{torrent.name} is completed less than 60s")
                            continue

                        # get torrent's tags
                        tags = torrent.tags.split(", ")
                        if "" in tags:
                            tags.remove("")
                        category = torrent.category
                        if re.search(r"NSFW", category):
                            tags.append("no_seed")

                        # process torrents added by MoviePilot
                        if "MOVIEPILOT" in tags:
                            category = os.path.basename(torrent.save_path.rstrip("/"))
                            # set category
                            qbt_client.torrents_set_category(
                                category=category, torrent_hashes=torrent.hash
                            )
                            # delete tag
                            qbt_client.torrents_remove_tags(
                                tags="MOVIEPILOT", torrent_hashes=torrent.hash
                            )

                        # 非媒体库目录
                        if category not in CATEGORY_SETTINGS_MAPPING:
                            if "up_done" in tags and "no_seed" in tags:
                                logger.info(
                                    f"{torrent.name} is completed and uploaded, cleaning up..."
                                )
                                qbt_client.torrents_delete(
                                    delete_files=True, torrent_hashes=torrent.hash
                                )
                            continue

                        # 跳过需要做种，且标记了忽略的种子
                        if "ignore" in tags:
                            if "no_seed" in tags:
                                qbt_client.torrents_delete(
                                    delete_files=True, torrent_hashes=torrent.hash
                                )
                            continue

                        # 如果下载量为 0，说明为辅种，直接 ignore
                        if torrent.downloaded == 0:
                            if "ignore" not in tags:
                                tags.append("ignore")
                                # add ignore tag
                                qbt_client.torrents_add_tags(
                                    tags="ignore", torrent_hashes=torrent.hash
                                )
                            continue

                        # 解析种子名(标题/年份/季数/分类标志)
                        parsed = parse_torrent_name(torrent, category, tags)
                        name = parsed.name
                        year = parsed.year
                        season = parsed.season
                        year_known = parsed.year_known
                        is_movie = parsed.is_movie
                        is_nc17 = parsed.is_nc17
                        is_anime = parsed.is_anime
                        is_documentary = parsed.is_documentary
                        is_variety = parsed.is_variety
                        query_flag = parsed.query_flag
                        year_mismatch = parsed.year_mismatch
                        media_info_match_key = parsed.media_info_match_key
                        # get media info cache
                        media_info = MEDIA_INFO_CACHE

                        # 跳过上传 tag 会写入 cache，让后续相同 media info key 的种子也跳过。
                        media_info_rslt = media_info.get(media_info_match_key, {})
                        record_tags = media_info_rslt.get("tags", [])
                        current_skip_tags = [
                            tag for tag in SKIP_UPLOAD_TAGS if tag in tags
                        ]
                        record_skip_tags = [
                            tag for tag in SKIP_UPLOAD_TAGS if tag in record_tags
                        ]
                        bypass_skip_upload = any(
                            tag in tags for tag in SKIP_UPLOAD_BYPASS_TAGS
                        )
                        if (
                            "up_done" not in tags
                            and (current_skip_tags or record_skip_tags)
                            and not bypass_skip_upload
                        ):
                            if current_skip_tags:
                                cache_tags = sumarize_tags(record_tags, tags)
                                cache_tags = [
                                    tag
                                    for tag in cache_tags
                                    if tag not in SKIP_UPLOAD_BYPASS_TAGS
                                ]
                                media_info_rslt.update(
                                    {
                                        "tags": cache_tags,
                                        "category": category,
                                    }
                                )
                                media_info.update(
                                    {media_info_match_key: media_info_rslt}
                                )
                            logger.info(
                                f"Skipping {torrent.name} upload due to tag: "
                                f"{', '.join(current_skip_tags or record_skip_tags)}"
                            )
                            continue

                        # torrent is downloaded, and uploaded to GoogleDrive
                        # clean up torrent
                        logger.debug(f"{torrent.name}'s tag: {tags}")
                        if "up_done" in tags:
                            if "no_seed" in tags:
                                logger.info(
                                    f"{torrent.name} is completed and uploaded, cleaning up..."
                                )
                                qbt_client.torrents_delete(
                                    delete_files=True, torrent_hashes=torrent.hash
                                )
                            if "end" in tags and media_info_match_key in media_info:
                                media_info.pop(media_info_match_key)
                                # add ignore tag
                                qbt_client.torrents_add_tags(
                                    tags="ignore", torrent_hashes=torrent.hash
                                )
                                logger.info(
                                    f"Removing {torrent.name}'s record: {media_info_match_key}"
                                )
                        # torrent is downloaded, and not uploaded to GoogleDrive
                        if "up_done" not in tags:
                            # 已标记待人工确认的种子,不做任何自动处理,等待人工移除标签
                            if NEED_CONFIRM_TAG in tags:
                                logger.info(
                                    f"{torrent.name} is waiting for manual confirmation, skipping"
                                )
                                continue
                            tmdb_name = ""
                            tmdb_id = None
                            with TMDB(movie=is_movie) as tmdb:
                                # get media info from file
                                local_record = False
                                write_record = True
                                if media_info_rslt:
                                    local_record = True
                                    write_record = False
                                    tmdb_name = media_info_rslt.get("tmdb_name")
                                    tmdb_id = media_info_rslt.get("tmdb_id")
                                    record_tags = media_info_rslt.get("tags", [])
                                    # 除了 tmdb_name 和 tmdb_id 其他都需要重新获取
                                    tmdb_info = (
                                        {}
                                        if not tmdb_id
                                        else tmdb.get_info_from_tmdb_by_id(tmdb_id)
                                    )
                                    is_anime = tmdb_info.get("is_anime")
                                    is_documentary = tmdb_info.get("is_documentary")
                                    is_variety = tmdb_info.get("is_variety")
                                    is_nc17 = tmdb_info.get("is_nc17")
                                    # 更新 tags
                                    if tags:
                                        tags = sumarize_tags(record_tags, tags)
                                        tags = [
                                            tag
                                            for tag in tags
                                            if tag not in SKIP_UPLOAD_BYPASS_TAGS
                                        ]
                                        # 更新记录
                                        write_record = True
                                        media_info_rslt.update({"tags": tags})
                                    else:
                                        tags = record_tags
                                    logger.debug(
                                        f"Got {media_info_match_key}'s info: "
                                        f"\ntmdb_name: {tmdb_name}"
                                        f"\ntmdb_id: {tmdb_id}"
                                        f"\nrecord_tags: {record_tags}"
                                        f"\ntags: {tags}"
                                        f"\nis_anime: {is_anime}"
                                        f"\nis_documentary: {is_documentary}"
                                        f"\nis_variety: {is_variety}"
                                    )
                                else:
                                    media_info_rslt = {
                                        "tags": [
                                            tag
                                            for tag in tags
                                            if tag not in SKIP_UPLOAD_BYPASS_TAGS
                                        ],
                                        "category": category,
                                    }

                                # GoogleDrive's default base save path
                                save_path = "Inbox" + "/" + category
                                # default save name
                                save_name = tmdb_name or torrent.name

                                # get year from tag
                                year_tag = re.search(r"Y(\d{4})", ", ".join(tags))
                                year = int(year_tag.group(1)) if year_tag else year
                                # get episode offset from tag
                                offset_tag = re.search(r"O(-?\d+)", ", ".join(tags))
                                offset = int(offset_tag.group(1)) if offset_tag else 0
                                # get season info from tag
                                season_flag = re.search(r"S(\d{2})", ", ".join(tags))
                                season = season_flag.group(1) if season_flag else season
                                # get tmdb_id from tag
                                tmdb_id_tag = re.search(r"T(\d+)", ", ".join(tags))
                                tmdb_id = (
                                    tmdb_id_tag.group(1) if tmdb_id_tag else tmdb_id
                                )

                                # tmdb 与记录中 tmdb 一致，直接用之前的 tmdb_name
                                if (
                                    tmdb_id
                                    and local_record
                                    and str(tmdb_id)
                                    == str(media_info_rslt.get("tmdb_id", ""))
                                ):
                                    save_name = tmdb_name
                                    # None 代表没有记录，重新获取下
                                    if (
                                        is_anime is None
                                        or is_documentary is None
                                        or is_variety is None
                                        or (is_nc17 is None and is_movie)
                                    ):
                                        _tmdb_info = tmdb.get_info_from_tmdb_by_id(
                                            tmdb_id
                                        )
                                        is_anime = _tmdb_info.get("is_anime")
                                        is_documentary = _tmdb_info.get(
                                            "is_documentary"
                                        )
                                        is_variety = _tmdb_info.get("is_variety")
                                        is_nc17 = _tmdb_info.get("is_nc17")
                                        # 需要更新记录
                                        write_record = True
                                # 没有记录，或者 tag 的 tmdb_id 发生变化
                                elif tmdb_id and (
                                    not local_record
                                    or (
                                        local_record
                                        and str(tmdb_id) not in ",".join(record_tags)
                                    )
                                ):
                                    try:
                                        tmdb_info = tmdb.get_info_from_tmdb_by_id(
                                            tmdb_id
                                        )
                                        tmdb_name = (
                                            tmdb_info.get("tmdb_name")
                                            if not tmdb_name or write_record
                                            else tmdb_name
                                        )
                                        # 判断是否为 anime
                                        is_anime = tmdb_info.get("is_anime")
                                        is_documentary = tmdb_info.get("is_documentary")
                                        is_variety = tmdb_info.get("is_variety")
                                        is_nc17 = tmdb_info.get("is_nc17")
                                        save_name = tmdb_name
                                    except Exception as e:
                                        logger.error(f"Failed to get tmdb info: {e}")
                                        logger.error(traceback.format_exc())
                                        continue
                                # 否则通过种子名字进行查询
                                else:
                                    # year_deviation 恒为 0(不做年份回退)
                                    tv_year_deviation = 0
                                    movie_year_deviation = 0

                                    # anime 种子名比较特殊,进行特殊处理
                                    if "Anime" in category:
                                        # 种子名中的年份,通常为该季的播出年份
                                        # 种子名中没有年份时不用按季校验,避免用默认年份误匹配
                                        season_year = ""
                                        # S00(特别篇)/S01 的年份不需要推算,只有多季剧集才需要
                                        if not year_tag and season and int(season) > 1:
                                            if year_known:
                                                season_year = year
                                            year = int(year) - int(season) + 1
                                        if not local_record:
                                            tmdb_info = tmdb.get_info_from_tmdb(
                                                {
                                                    "query": name,
                                                    "first_air_date_year": int(year),
                                                },
                                                year_deviation=tv_year_deviation,
                                                season=season,
                                                season_year=season_year,
                                                year_known=year_known,
                                            )
                                            tmdb_name = tmdb_info.get("tmdb_name")
                                            tmdb_id = tmdb_info.get("tmdb_id")
                                            year_mismatch = tmdb_info.get(
                                                "year_mismatch"
                                            )
                                        save_name = (
                                            torrent.name if not tmdb_name else tmdb_name
                                        )
                                    # 一般种子
                                    else:
                                        # 匹配到年份
                                        if year_known:
                                            # 种子名中的年份,通常为该季的播出年份
                                            # S00(特别篇)/S01 的年份不需要推算,只有多季剧集才需要
                                            season_year = ""
                                            if (
                                                not year_tag
                                                and season
                                                and int(season) > 1
                                                and not re.search(
                                                    r"HHWEB", torrent.name
                                                )
                                            ):
                                                season_year = year
                                                year = int(year) - int(season) + 1
                                            # rename if there is chinese
                                            cn_match = re.match(
                                                r"\[?([\u4e00-\u9fa5]+.*?[\u4e00-\u9fa5]*?)\]? (?![\u4e00-\u9fa5]+)(.+)$",
                                                name,
                                            )
                                            if cn_match:
                                                if query_flag and not local_record:
                                                    # query tmdb with chinese or other language
                                                    for i in range(2):
                                                        _g = i + 1
                                                        if is_movie:
                                                            tmdb_info = tmdb.get_info_from_tmdb(
                                                                {
                                                                    "query": cn_match.group(
                                                                        _g
                                                                    ),
                                                                    "year": int(year),
                                                                },
                                                                year_deviation=movie_year_deviation,
                                                            )
                                                        else:
                                                            tmdb_info = tmdb.get_info_from_tmdb(
                                                                {
                                                                    "query": cn_match.group(
                                                                        _g
                                                                    ),
                                                                    "first_air_date_year": int(
                                                                        year
                                                                    ),
                                                                },
                                                                year_deviation=tv_year_deviation,
                                                                season=season,
                                                                season_year=season_year,
                                                            )
                                                        tmdb_name = tmdb_info.get(
                                                            "tmdb_name"
                                                        )
                                                        tmdb_id = tmdb_info.get(
                                                            "tmdb_id"
                                                        )
                                                        year_mismatch = tmdb_info.get(
                                                            "year_mismatch"
                                                        )
                                                        is_anime = tmdb_info.get(
                                                            "is_anime"
                                                        )
                                                        is_documentary = tmdb_info.get(
                                                            "is_documentary"
                                                        )
                                                        is_variety = tmdb_info.get(
                                                            "is_variety"
                                                        )
                                                        is_nc17 = tmdb_info.get(
                                                            "is_nc17"
                                                        )
                                                        if tmdb_name:
                                                            break
                                                save_name = (
                                                    f"[{cn_match.group(1)}] {cn_match.group(2)} ({year})"
                                                    if not tmdb_name
                                                    else tmdb_name
                                                )
                                            else:
                                                if query_flag and not local_record:
                                                    if is_movie:
                                                        tmdb_info = tmdb.get_info_from_tmdb(
                                                            {
                                                                "query": name,
                                                                "year": int(year),
                                                            },
                                                            year_deviation=movie_year_deviation,
                                                        )
                                                    else:
                                                        tmdb_info = tmdb.get_info_from_tmdb(
                                                            {
                                                                "query": name,
                                                                "first_air_date_year": int(
                                                                    year
                                                                ),
                                                            },
                                                            year_deviation=tv_year_deviation,
                                                            season=season,
                                                            season_year=season_year,
                                                        )
                                                    tmdb_name = tmdb_info.get(
                                                        "tmdb_name"
                                                    )
                                                    tmdb_id = tmdb_info.get("tmdb_id")
                                                    year_mismatch = tmdb_info.get(
                                                        "year_mismatch"
                                                    )
                                                    is_anime = tmdb_info.get("is_anime")
                                                    is_documentary = tmdb_info.get(
                                                        "is_documentary"
                                                    )
                                                    is_variety = tmdb_info.get(
                                                        "is_variety"
                                                    )
                                                    is_nc17 = tmdb_info.get("is_nc17")
                                                    save_name = (
                                                        name + " " + f"({year})"
                                                        if not tmdb_name
                                                        else tmdb_name
                                                    )

                                        # 种子名里没有年份:不做年份过滤(拿假年份过滤
                                        # 只会把正确结果滤掉),直接按标题查;命中后
                                        # year_mismatch=True,由下面统一强制人工确认
                                        elif query_flag and not local_record:
                                            tmdb_info = tmdb.get_info_from_tmdb(
                                                {"query": clean_title_for_query(name)},
                                                season=season,
                                                year_known=False,
                                            )
                                            tmdb_name = tmdb_info.get("tmdb_name")
                                            tmdb_id = tmdb_info.get("tmdb_id")
                                            year_mismatch = tmdb_info.get(
                                                "year_mismatch"
                                            )
                                            is_anime = tmdb_info.get("is_anime")
                                            is_documentary = tmdb_info.get(
                                                "is_documentary"
                                            )
                                            is_variety = tmdb_info.get("is_variety")
                                            is_nc17 = tmdb_info.get("is_nc17")
                                            save_name = tmdb_name or name

                                # tmdb_id 来自"仅按标题"的兜底匹配(年份对不上或种子名里
                                # 没有年份):可能是错误的剧集/电影,因此即使季数/集数校验
                                # 通过也必须人工确认,绝不能据此自动上传到可能错误的目录
                                if query_flag and year_mismatch and tmdb_id:
                                    confirm_tags = [f"T{tmdb_id}"]
                                    if season:
                                        confirm_tags.append(f"S{str(season).zfill(2)}")
                                    confirm_tags.append(NEED_CONFIRM_TAG)
                                    media_kind = "电影" if is_movie else "剧集"
                                    reason = (
                                        "种子名里没有年份,无法校验"
                                        if not year_known
                                        else "无法按年份匹配到 TMDB"
                                    )
                                    logger.warning(
                                        f"{torrent.name}: tmdb_id {tmdb_id} matched by "
                                        f"title only ({reason}), tagging "
                                        f"{', '.join(confirm_tags)} and waiting for "
                                        f"manual confirmation"
                                    )
                                    qbt_client.torrents_add_tags(
                                        tags=confirm_tags,
                                        torrent_hashes=torrent.hash,
                                    )
                                    notifier.add(
                                        "confirm",
                                        torrent.name,
                                        f"{reason} TMDB {media_kind}; "
                                        f"仅按标题匹配到 {tmdb_name}; "
                                        f"已打上 {', '.join(confirm_tags)}",
                                    )
                                    continue
                                # stop if rename fail
                                if (
                                    query_flag
                                    and (not tmdb_name or (not is_movie and not season))
                                    and (not RCLONE_ALWAYS_UPLOAD)
                                ):
                                    logger.error(
                                        f"Renaming {torrent.name} failed, please adjust manually"
                                    )
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        "Renaming failed, 需人工处理",
                                    )
                                    continue
                                # 季数/集数与 tmdb 不一致时,打标等待人工确认,不做自动处理
                                if (
                                    query_flag
                                    and not is_movie
                                    and tmdb_id
                                    and season
                                    and "manual" not in tags
                                    and re.search(r"TVShows|Anime", category)
                                ):
                                    mismatch = check_tv_season_mismatch(
                                        tmdb,
                                        tmdb_id,
                                        season,
                                        torrent,
                                        is_anime=bool(re.search(r"Anime", category)),
                                    )
                                    if mismatch:
                                        confirm_tags = [
                                            f"T{tmdb_id}",
                                            f"S{str(season).zfill(2)}",
                                            NEED_CONFIRM_TAG,
                                        ]
                                        logger.warning(
                                            f"{torrent.name}: {mismatch}, tagging "
                                            f"{', '.join(confirm_tags)} and waiting for "
                                            f"manual confirmation"
                                        )
                                        qbt_client.torrents_add_tags(
                                            tags=confirm_tags,
                                            torrent_hashes=torrent.hash,
                                        )
                                        notifier.add(
                                            "confirm",
                                            torrent.name,
                                            f"季数/集数与 TMDB 不一致: {mismatch}; "
                                            f"已打上 {', '.join(confirm_tags)}",
                                        )
                                        continue
                                # add season info for tvshows
                                if re.search(r"TVShows|Anime", category) and season:
                                    save_name = (
                                        save_name + "/" + f"Season {season.zfill(2)}"
                                    )

                                # get certification info for movie
                                if tmdb.is_movie and tmdb_name:
                                    # 记录中没有则进行查询
                                    if is_nc17 is None:
                                        is_nc17 = tmdb.get_movie_certification(tmdb_id)
                                    if is_nc17 and "no_rating" not in tags:
                                        save_path = "Inbox/NC17-Movies"

                                if re.search(r"Music", category):
                                    save_name = torrent.name
                                    if re.search(r"-HHWEB|LeagueCD", torrent.name):
                                        tags.append("format")
                                    save_path = "Music"
                                    # 对于种子名在 [] 中包含歌手名-专辑名
                                    if "format" in tags:
                                        singer_album_match = re.search(
                                            r"^\[(.*?)\]", torrent.name
                                        )
                                        if singer_album_match:
                                            singer_album = singer_album_match.group(1)
                                            singer, album = singer_album.split("-", 1)
                                        else:
                                            singer, album = torrent.name.split("-", 1)
                                        singer = singer.strip()
                                        album = album.strip()
                                        save_name = f"{singer}/{album}"

                            # 根据分类/年份来决定 GD/挂载点等
                            configs = {}
                            if is_anime:
                                library = "Anime"
                            # 优先判断是否为综艺
                            elif is_variety:
                                library = "VarietyShows"
                            elif is_documentary:
                                library = "Documentary"
                            else:
                                library = category
                            if query_flag:
                                if tmdb_name:
                                    year = re.search(
                                        r"\s\((\d{4})\)\s", tmdb_name
                                    ).group(1)
                                for (
                                    start_year,
                                    end_year,
                                ), settings in CATEGORY_SETTINGS_MAPPING[library]:
                                    if (
                                        start_year is None or start_year <= int(year)
                                    ) and (end_year is None or int(year) <= end_year):
                                        configs = settings
                                        break
                            else:
                                configs = CATEGORY_SETTINGS_MAPPING[library][-1][1]
                            if not configs:
                                logger.error(
                                    f"Can not find settings for category {category} (library: {library})"
                                )
                                continue
                            logger.debug(f"{configs=}")

                            # full path in GoogleDrive
                            google_drive = configs.get("rclone")
                            if not google_drive:
                                logger.error(
                                    f"Can not find drive for category {category} (library: {library})"
                                )
                                continue
                            google_drive_save_path = (
                                f"{google_drive}:/{save_path}/" + save_name
                            )
                            # full path in host
                            if src_dir:
                                host_dir, container_dir = src_dir.split(":")
                                src_path = torrent.content_path.replace(
                                    container_dir, host_dir
                                )
                            else:
                                src_path = torrent.content_path

                            src_path = src_path.replace("$", r"\$")

                            logger.debug(f"{src_path=}")
                            # 如果是单文件
                            if os.path.isfile(src_path):
                                files_from_file = None
                            # 如果是文件夹
                            else:
                                # torrent files list
                                torrent_files = [
                                    file.get("name")
                                    .removeprefix(os.path.basename(src_path))
                                    .lstrip("/")
                                    for file in torrent.files
                                    if file.get("priority") != 0
                                ]
                                logger.debug(torrent.files)
                                logger.debug(torrent_files)
                                if not torrent_files:
                                    logger.error(
                                        f"Can not find files of {torrent.name}"
                                    )
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        "找不到种子里的文件",
                                    )
                                    continue
                                # 检查文件夹下的文件列表，确保文件无误才进行传输
                                flag, files = get_file_list(src_path)
                                if not flag:
                                    logger.error(f"Checking files list failed: {files}")
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        f"读取文件列表失败: {files}",
                                    )
                                    continue
                                if not set(torrent_files).issubset(set(files)):
                                    logger.error(
                                        f"{torrent.name} files not ready yet, ignore"
                                    )
                                    notifier.add(
                                        "skipped",
                                        torrent.name,
                                        "文件未就绪,稍后重试",
                                    )
                                    continue

                                # rclone file include
                                files_from_file = f"/tmp/files_from_{uuid}.txt"
                                with open(files_from_file, "w") as f:
                                    f.write("\n".join(torrent_files))

                            # rclone copy
                            logger.info(f"{torrent.name} is completed, copying")

                            # rslt = subprocess.run(["rclone", "copy", torrent.content_path, f"{google_drive_save_path}"])
                            try:
                                auto_rclone(
                                    src_path=src_path,
                                    dest_path=google_drive_save_path,
                                    files_from=files_from_file,
                                )
                            except Exception as e:
                                logger.error(f"Copying {torrent.name} failed: {e}")
                                notifier.add(
                                    "failed",
                                    torrent.name,
                                    f"rclone 上传失败: {e}",
                                )
                            else:
                                # check the target folder after copying
                                rslt = subprocess.run(
                                    ["rclone", "ls", f"{google_drive_save_path}"],
                                    encoding="utf-8",
                                    capture_output=True,
                                    check=False,
                                )
                                # 空文件夹或者无文件夹，说明上传失败了，不再处理该种子，等待下轮处理
                                if rslt.returncode or (not rslt.stdout):
                                    logger.error(f"Checking {torrent.name} failed")
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        "上传后校验失败,等待下轮重试",
                                    )
                                    continue
                                else:
                                    # delete sample foler
                                    if "Sample" in rslt.stdout:
                                        logger.info(
                                            f"Deleting sample folder in {torrent.name}"
                                        )
                                        rslt = subprocess.run(
                                            [
                                                "rclone",
                                                "purge",
                                                f"{google_drive_save_path}/Sample",
                                            ],
                                            check=False,
                                        )
                                        if rslt.returncode:
                                            logger.error(
                                                f"Deleting sample folder in {google_drive_save_path} failed"
                                            )
                                            notifier.add(
                                                "failed",
                                                google_drive_save_path,
                                                "删除 Sample 目录失败",
                                            )
                                        else:
                                            logger.info(
                                                f"Deleting sample folder in {google_drive_save_path} succeed"
                                            )
                                            notifier.add(
                                                "info",
                                                google_drive_save_path,
                                                "删除 Sample 目录成功",
                                            )

                                # upload successfully, update torrent's info
                                if "no_seed" not in tags:
                                    logger.info(
                                        f"Copying {torrent.name} to {google_drive_save_path} succeed, tagging it..."
                                    )
                                    # add tag "up_done"
                                    qbt_client.torrents_add_tags(
                                        tags="up_done", torrent_hashes=torrent.hash
                                    )
                                else:
                                    # delete torrent and data if no need to seed
                                    logger.info(
                                        f"Copying {torrent.name} to {google_drive_save_path} succeed, deleting it..."
                                    )
                                    qbt_client.torrents_delete(
                                        delete_files=True, torrent_hashes=torrent.hash
                                    )
                                notifier.add(
                                    "done",
                                    save_name if save_name else torrent.name,
                                    "已入库",
                                )

                            handle_flag = True
                            dst_base_path = configs.get("local")
                            media_type = "tv"
                            # tvshows handle if get tmdb_name successfully
                            if (
                                re.search(r"TVShows|Anime", category)
                                and tmdb_name
                                and "manual" not in tags
                            ):
                                media_type = "tv" if "TVShows" in category else "anime"
                            # movie handle
                            elif is_movie:
                                media_type = "movie"
                            # nsfw handle
                            elif category == "NSFW":
                                media_type = "av"
                            # music handle
                            elif category == "Music":
                                media_type = "music"  # todo
                                if "format" in tags:
                                    dst_base_path += f"/{singer}"
                            else:
                                handle_flag = False

                            if handle_flag:
                                try:
                                    logger.info(f"Processing {torrent.name} starts")
                                    media_handle(
                                        f"{configs.get('mount_point')}/{save_path}/{save_name}",
                                        media_type=media_type,
                                        dst_path=f"{configs.get('mount_point')}/{dst_base_path}",
                                        offset=offset,
                                        tmdb_id=tmdb_id,
                                        keep_nfo=False,
                                    )
                                # tmdb resource deleted
                                except TMDbException as e:
                                    logger.error(f"Exception happens: {e}")
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        "TMDB 条目已删除,请检查",
                                    )
                                    if media_info_match_key in media_info:
                                        media_info.pop(media_info_match_key)
                                except Exception as e:
                                    logger.error(f"Exception happens: {e}")
                                    notifier.add(
                                        "failed",
                                        torrent.name,
                                        "自动整理失败,稍后重试",
                                    )
                                    # 可能因为挂载缓存问题，导致无法找到文件夹，先做记录后续再尝试
                                    to_handle.update(
                                        {
                                            torrent.name: {
                                                "src": f"{configs.get('mount_point')}/{save_path}/{save_name}",
                                                "media_type": media_type,
                                                "dst": f"{configs.get('mount_point')}/{dst_base_path}",
                                                "offset": offset,
                                                "keep_nfo": False,
                                                "tmdb_id": tmdb_id,
                                            }
                                        }
                                    )
                                else:
                                    logger.info(
                                        f"Processed {torrent.name} successfully"
                                    )
                                    # 处理计数
                                    handled += 1

                            # media_info handle
                            # add
                            if (
                                name
                                and tmdb_name
                                and write_record
                                and "end" not in tags
                            ):
                                media_info_rslt.update(
                                    {
                                        "tmdb_name": tmdb_name,
                                        "tmdb_id": tmdb_id,
                                        # 不存这些标志，直接从 tmdb 获取（有缓存），方便清缓存重新获取
                                        # "is_anime": is_anime,
                                        # "is_documentary": is_documentary,
                                        # "is_variety": is_variety,
                                        # "is_nc17": is_nc17,
                                    }
                                )
                                media_info.update(
                                    {media_info_match_key: media_info_rslt}
                                )
                            # delete
                            if local_record and "end" in tags:
                                media_info.pop(media_info_match_key)
                                qbt_client.torrents_add_tags(
                                    tags="ignore", torrent_hashes=torrent.hash
                                )
                    else:
                        # torrent is in inappropiate state
                        if torrent.state in ["error", "missingFiles"]:
                            logger.warning(
                                f"{torrent.name} is in {torrent.state} state, need checking"
                            )
                            notifier.add(
                                "failed",
                                torrent.name,
                                f"种子状态异常: {torrent.state}",
                            )
                        else:
                            logger.debug(
                                f"{torrent.name} is in {torrent.state} ({torrent.progress * 100}%), skipping"
                            )
                        continue
                except Exception as e:
                    logger.error(
                        f"Exception happens while handling torrent {torrent.name}: {e}"
                    )
                    logger.exception(traceback.format_exc())
                    continue
                if handled >= 3:
                    logger.info("Handled 3 torrents, break for this round")
                    break
            # 处理遗留的
            if to_handle:
                _ = deepcopy(to_handle)
                for t, t_info in _.items():
                    try:
                        logger.info(f"Processing {t} starts")
                        media_handle(
                            t_info.get("src"),
                            media_type=t_info.get("media_type"),
                            dst_path=t_info.get("dst"),
                            offset=t_info.get("offset"),
                            keep_nfo=t_info.get("keep_nfo"),
                            tmdb_id=t_info.get("tmdb_id"),
                        )
                    except Exception as e:
                        logger.error(f"Exception happens: {e}")
                        notifier.add(
                            "failed",
                            t,
                            "自动整理失败,稍后重试",
                        )
                    else:
                        logger.info(f"Processed {t} successfully")
                        del to_handle[t]

            # 更新
            dump_json(to_handle, os.path.join(DATA_DIR, "to_handle_media.json"))

        except Exception as e:
            logger.exception(e)

        # clean empty folder
        if REMOVE_EMPTY_FOLDER:
            remove_empty_folder(folders=list(CATEGORY_SETTINGS_MAPPING.keys()))

        # 处理本地资源，可能是手动加入的或者处理失败的
        if HANDLE_LOCAL_MEDIA:
            handle_local_media()

        # 本轮通知汇总:合并成一条发送(没有内容时不发送)
        try:
            notifier.flush()
        except Exception as e:
            logger.error(f"Failed to send round notification: {e}")

        # check interval
        time.sleep(5)


if __name__ == "__main__":
    args = parse()
    main(src_dir=args.src)
