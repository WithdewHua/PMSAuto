"""
Auto STRM 自动化处理模块

包含以下子模块：
- file_collector: 文件收集功能
- file_processor: 文件处理功能
- plex_scanner: Plex 扫描功能
- auto_strm: 主控制模块
"""

from .auto_strm import auto_strm, generate_strm_cache, print_not_handled_summary
from .file_collector import (
    collect_files_from_remote_folder,
    get_remote_folder_video_files,
)
from .file_processor import process_single_file
from .plex_scanner import (
    batch_plex_scan_diff_and_update,
    get_plex_file_list_from_server,
    plex_scan_diff_and_update,
)

__all__ = [
    "auto_strm",
    "batch_plex_scan_diff_and_update",
    "collect_files_from_remote_folder",
    "generate_strm_cache",
    "get_plex_file_list_from_server",
    "get_remote_folder_video_files",
    "plex_scan_diff_and_update",
    "print_not_handled_summary",
    "process_single_file",
]
