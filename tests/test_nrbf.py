# encoding: utf-8
"""MS-NRBF 写者/读者的字节契约。

金样 `tests/fixtures/nrbf_cfd_empty.b64` / `nrbf_cfd_mixed.b64` 是
`System.Runtime.Serialization.Formatters.Binary.BinaryFormatter` 对同一载荷的真实
产物（两段 `List<KeyValuePair<string,string>>` 流的拼接，2026-11-27 由
`mup_cfd_import` 的原 PowerShell 宿主生成）。金样不依赖本机是否装 PowerShell，
所以无 PS 的环境同样能验证字节布局：键序、List 后备数组容量（容量位的 default
KeyValuePair = 两个 ObjectNull）、`_version` 变更计数、负 ObjectId 的数组内联元素。
"""

import base64
import pathlib
import unittest

import mup_nrbf as nrbf

_FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _load_golden(name):
    return base64.b64decode((_FIXTURES / name).read_bytes())


GOLDEN_EMPTY = _load_golden("nrbf_cfd_empty.b64")
GOLDEN_MIXED = _load_golden("nrbf_cfd_mixed.b64")

MIXED_DAS_BASE = [("DAS_A", "1"), ("DAS_中文", "值 with space")]
MIXED_DAS_OVERRIDES = [("DAS_A", "11"), ("DAS_New", "x")]
MIXED_NS_BASE = [("NSParameters_rlat", "28.5920525")]


class TestGoldenBytes(unittest.TestCase):
    def test_empty_payload_reproduces_golden_bytes(self):
        part1, items1 = nrbf.serialize_kvp_list([], [])
        part2, items2 = nrbf.serialize_kvp_list([], [])
        self.assertEqual(items1, [])
        self.assertEqual(items2, [])
        self.assertEqual(part1 + part2, GOLDEN_EMPTY)

    def test_mixed_payload_reproduces_golden_bytes(self):
        part1, items1 = nrbf.serialize_kvp_list(MIXED_DAS_BASE, MIXED_DAS_OVERRIDES)
        part2, items2 = nrbf.serialize_kvp_list(MIXED_NS_BASE, [])
        self.assertEqual(items1, [("DAS_A", "11"), ("DAS_中文", "值 with space"),
                                  ("DAS_New", "x")])
        self.assertEqual(items2, [("NSParameters_rlat", "28.5920525")])
        self.assertEqual(part1 + part2, GOLDEN_MIXED)

    def test_reader_parses_golden_streams(self):
        pairs1, cut = nrbf.read_kvp_list(GOLDEN_MIXED)
        pairs2, end = nrbf.read_kvp_list(GOLDEN_MIXED, cut)
        self.assertEqual(pairs1, [("DAS_A", "11"), ("DAS_中文", "值 with space"),
                                  ("DAS_New", "x")])
        self.assertEqual(pairs2, [("NSParameters_rlat", "28.5920525")])
        self.assertEqual(end, len(GOLDEN_MIXED))

    def test_reader_parses_empty_streams(self):
        pairs1, cut = nrbf.read_kvp_list(GOLDEN_EMPTY)
        pairs2, end = nrbf.read_kvp_list(GOLDEN_EMPTY, cut)
        self.assertEqual(pairs1, [])
        self.assertEqual(pairs2, [])
        self.assertEqual(end, len(GOLDEN_EMPTY))


class TestListCapacity(unittest.TestCase):
    def test_capacity_growth_matches_list_of_t(self):
        # List<T> 首 Add 分配 4，此后翻倍；容量位在 Serialize 时会写成 default(KVP)
        expected = {0: 0, 1: 4, 2: 4, 3: 4, 4: 4, 5: 8, 6: 8, 7: 8, 8: 8,
                    9: 16, 16: 16, 17: 32, 40: 64, 64: 64, 65: 128, 77: 128}
        for count, capacity in expected.items():
            self.assertEqual(nrbf.list_capacity_for(count), capacity, count)


class TestMergeSemantics(unittest.TestCase):
    def test_override_replaces_in_place_and_new_key_appends(self):
        items, _mutations = nrbf._merge_like_host(
            [("A", "1"), ("B", "2")], [("A", "11"), ("C", "3")])
        self.assertEqual(items, [("A", "11"), ("B", "2"), ("C", "3")])

    def test_version_counts_every_add_and_every_indexer_set(self):
        # 宿主 Fill(base) + Patch(base) + Patch(overrides)：索引赋值也算变更，
        # 即使值相同。40+77 的生产规模即 2*40+覆盖 + 2*77+覆盖。
        _items, mutations = nrbf._merge_like_host([("A", "1"), ("B", "2")], [("A", "1")])
        self.assertEqual(mutations, 2 + 2 + 1)

    def test_duplicate_base_key_only_patches_first_hit(self):
        # PowerShell 的 Patch-Into 只找首个命中；复刻这份行为才能逐字节相同
        items, mutations = nrbf._merge_like_host([("A", "1"), ("A", "2")], [("A", "3")])
        self.assertEqual(items, [("A", "3"), ("A", "2")])
        self.assertEqual(mutations, 2 + 2 + 1)

    def test_roundtrip_long_utf8_value_uses_multibyte_length_prefix(self):
        # 200 个汉字 = 600 字节，7-bit 长度前缀要跨两字节；与宿主同样的 BinaryWriter
        text = "汉" * 200
        part, _items = nrbf.serialize_kvp_list([("A", text)], [])
        pairs, _end = nrbf.read_kvp_list(part)
        self.assertEqual(pairs, [("A", text)])


class TestReaderRejectsMalformed(unittest.TestCase):
    def test_truncated_stream_is_rejected(self):
        with self.assertRaises(nrbf.NrbfError):
            nrbf.read_kvp_list(GOLDEN_MIXED[:120])

    def test_stream_without_message_end_is_rejected(self):
        # 第一段完好，截掉的是第二段的 MessageEnd：读第二段才应报错
        truncated = GOLDEN_EMPTY[:-1]
        with self.assertRaises(nrbf.NrbfError):
            _pairs, cut = nrbf.read_kvp_list(truncated)
            nrbf.read_kvp_list(truncated, cut)

    def test_garbage_after_message_end_is_not_read_as_another_stream(self):
        _pairs, cut = nrbf.read_kvp_list(GOLDEN_EMPTY)
        _pairs2, end = nrbf.read_kvp_list(GOLDEN_EMPTY, cut)
        with self.assertRaises(nrbf.NrbfError):
            nrbf.read_kvp_list(GOLDEN_EMPTY + b"\x00\x01", end)

    def test_root_of_wrong_type_is_rejected(self):
        # 只保留 header + MessageEnd（没有根对象记录）
        header = GOLDEN_EMPTY[:17]
        with self.assertRaises(nrbf.NrbfError):
            nrbf.read_kvp_list(header + b"\x0b")

    def test_type_name_constants_match_golden_prefix(self):
        # 类型名是最容易写错的部分（外层 List 省略自身程序集后缀、
        # 成员数组类型 "KVP[]" 不带后缀），金样前缀直接锁住
        self.assertTrue(GOLDEN_EMPTY.startswith(
            b"\x00\x01\x00\x00\x00\xff\xff\xff\xff\x01\x00\x00\x00\x00\x00\x00\x00\x04"
            + nrbf._i32(1)
            + nrbf._seven_bit_length(len(nrbf.LIST_TYPE.encode("utf-8")))
            + nrbf.LIST_TYPE.encode("utf-8")))
        self.assertEqual(nrbf.LIST_TYPE[-2:], "]]")
        self.assertTrue(nrbf.KEY_VALUE_PAIR_TYPE.endswith("]]"))
        self.assertNotIn("mscorlib", nrbf.KEY_VALUE_PAIR_TYPE[-40:])


if __name__ == "__main__":
    unittest.main()