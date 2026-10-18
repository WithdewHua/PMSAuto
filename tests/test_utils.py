"""``src/utils.py`` 的单测(完全离线,不依赖 tmdbv3api 替身)

目前只覆盖 ``split_aka_titles``:种子名里用 aka 连接多个标题时的拆分规则。
"""

import pytest

from src.utils import split_aka_titles


class TestSplitAkaTitles:
    def test_no_aka_returns_original_only(self):
        """没有 aka 时只返回原始标题一项(调用方只查一次 TMDB)"""
        assert split_aka_titles("Nakamura") == ["Nakamura"]

    def test_dot_separated_title_is_not_split(self):
        """点分隔但没有 aka 的标题不能被拆开"""
        assert split_aka_titles("Black.Butler.S01") == ["Black.Butler.S01"]

    def test_original_title_comes_first(self):
        """原始标题固定在第一项:标题里本来就带 aka 时行为不变"""
        assert split_aka_titles("Colony AKA Gunche") == [
            "Colony AKA Gunche",
            "Colony",
            "Gunche",
        ]

    def test_multi_aka_produces_all_candidates(self):
        assert split_aka_titles("Colony AKA Gunche AKA Kolonie") == [
            "Colony AKA Gunche AKA Kolonie",
            "Colony",
            "Gunche",
            "Kolonie",
        ]

    def test_duplicate_candidates_are_deduped(self):
        assert split_aka_titles("Foo AKA Bar AKA Bar") == [
            "Foo AKA Bar AKA Bar",
            "Foo",
            "Bar",
        ]

    @pytest.mark.parametrize(
        "title",
        [
            "Colony.AKA.Gunche",
            "Colony.aka.Gunche",
            "Colony A.K.A. Gunche",
            "Colony a.k.a. Gunche",
            "Colony-AKA-Gunche",
            "Colony/AKA/Gunche",
        ],
    )
    def test_separator_variants(self, title):
        """点/空格/横线/斜线分隔,以及大小写和 a.k.a. 写法都要能拆"""
        assert split_aka_titles(title) == [title, "Colony", "Gunche"]

    @pytest.mark.parametrize(
        "title",
        [
            "Nakamura",  # aka 前面是字母
            "Akashic Records",  # aka 后面是字母
            "Kaka",  # 前后都是字母
            "Sakamoto Days",  # 词尾 aka 后面跟字母
        ],
    )
    def test_aka_inside_word_is_not_a_separator(self, title):
        """aka 只是单词的一部分时不能当分隔符,否则会拆出垃圾标题"""
        assert split_aka_titles(title) == [title]

    @pytest.mark.parametrize(
        "title, expected",
        [
            ("AKA Gunche", ["AKA Gunche", "Gunche"]),
            ("Gunche AKA", ["Gunche AKA", "Gunche"]),
        ],
    )
    def test_one_side_empty_is_ignored(self, title, expected):
        """分隔符只有一侧有内容时,拆出的空串要忽略"""
        assert split_aka_titles(title) == expected

    def test_aka_only_title_is_not_split(self):
        """片名本身就叫 AKA 时不能拆成空串"""
        assert split_aka_titles("AKA") == ["AKA"]

    @pytest.mark.parametrize("title", ["", "   ", None])
    def test_empty_title_returns_empty_list(self, title):
        assert split_aka_titles(title) == []

    def test_surrounding_whitespace_is_stripped(self):
        assert split_aka_titles("  Colony AKA Gunche  ") == [
            "Colony AKA Gunche",
            "Colony",
            "Gunche",
        ]

    def test_chinese_and_english_alias(self):
        """中文名和英文名用 aka 连接时也要能拆开"""
        assert split_aka_titles("殖民地 AKA Colony") == [
            "殖民地 AKA Colony",
            "殖民地",
            "Colony",
        ]

    def test_alias_part_separators_are_normalized(self):
        """拆出的候选本身还是点分隔时,要归一化成空格再拿去查 TMDB"""
        assert split_aka_titles("Colony.AKA.Gunche.Kolonie") == [
            "Colony.AKA.Gunche.Kolonie",
            "Colony",
            "Gunche Kolonie",
        ]

    def test_underscore_separated_alias(self):
        assert split_aka_titles("The_Boys_AKA_男孩们") == [
            "The_Boys_AKA_男孩们",
            "The Boys",
            "男孩们",
        ]
