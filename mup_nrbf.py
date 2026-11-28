"""MS-NRBF（.NET BinaryFormatter）读写：CFD 参数快照的 List<KeyValuePair<string,string>>。

只覆盖 MUP 参数快照两段流的形状：`System.Collections.Generic.List`1` 装载
`KeyValuePair`2<string,string>`，不实现完整 BinaryFormatter。写者按 PowerShell 宿主
（`System.Runtime.Serialization.Formatters.Binary.BinaryFormatter`）对同一
Fill+Patch 序列的实际产出逐字节建模：

- 键序 = 基础键按给定顺序，覆盖键原位替换、新键追加；
- List 后备数组容量按 List<T> 的增长序列（0→4→8→…），容量大于 Count 时尾部是
  default(KeyValuePair)（两个 ObjectNull）——BinaryFormatter 序列化的是整个
  `_items` 数组而不是前 Count 项；
- `_version` 是变更计数（Add 和索引器赋值都 +1，即使值相同）；
- 内联数组元素（KeyValuePair 实例）用负 ObjectId，键/值字符串用正 ObjectId；
- 首元素写 SystemClassWithMembersAndTypes（完整类名），后续元素写 ClassWithId
  引用首元素的 ObjectId 作为 metadata id。

读者用于写后自检（把产物读回来逐键比对），也用于解析模板段落。

字节契约由 `tests/test_nrbf.py` 的 PowerShell 金样锁定：同一载荷下本模块产物与
BinaryFormatter 产物逐字节相同；要改写出逻辑必须先改金样并说明原因。
"""

from __future__ import annotations

import struct
from typing import Dict, List, Optional, Sequence, Tuple

# 类型名的组法与 BinaryFormatter 实测一致（容易写错的三处，均由金样锁定）：
# 1. 泛型实参 System.String 带完整程序集限定；
# 2. KeyValuePair 作为 List 的泛型实参时带 ", mscorlib, ..." 后缀，
#    但作为数组元素类名 / 成员类型 "KVP[]" 时不带；
# 3. List 自身的程序集后缀被省略（"List`1[[<KVP 全名>]]" 就结束）。
_MSCORLIB = "mscorlib, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089"
_STRING = "System.String, " + _MSCORLIB

KEY_VALUE_PAIR_TYPE = ("System.Collections.Generic.KeyValuePair`2[[%s],[%s]]"
                       % (_STRING, _STRING))
_KEY_VALUE_PAIR_QUALIFIED = KEY_VALUE_PAIR_TYPE + ", " + _MSCORLIB
LIST_TYPE = "System.Collections.Generic.List`1[[%s]]" % _KEY_VALUE_PAIR_QUALIFIED
_KEY_VALUE_PAIR_ARRAY_TYPE = KEY_VALUE_PAIR_TYPE + "[]"

# 记录类型（[MS-NRBF] 2.1.2.1）
_RT_HEADER = 0
_RT_CLASS_WITH_ID = 1
_RT_SYSTEM_CLASS_WITH_MEMBERS = 2
_RT_CLASS_WITH_MEMBERS = 3
_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES = 4
_RT_CLASS_WITH_MEMBERS_AND_TYPES = 5
_RT_BINARY_OBJECT_STRING = 6
_RT_BINARY_ARRAY = 7
_RT_MEMBER_PRIMITIVE_TYPED = 8
_RT_MEMBER_REFERENCE = 9
_RT_OBJECT_NULL = 10
_RT_MESSAGE_END = 11
_RT_BINARY_LIBRARY = 12
_RT_OBJECT_NULL_MULTIPLE_256 = 13
_RT_OBJECT_NULL_MULTIPLE = 14
_RT_ARRAY_SINGLE_PRIMITIVE = 15
_RT_ARRAY_SINGLE_OBJECT = 16
_RT_ARRAY_SINGLE_STRING = 17

# BinaryTypeEnum（MemberTypeInfo 与数组元素）
_BT_PRIMITIVE = 0
_BT_STRING = 1
_BT_OBJECT = 2
_BT_SYSTEM_CLASS = 3
_BT_CLASS = 4
_BT_OBJECT_ARRAY = 5
_BT_STRING_ARRAY = 6
_BT_PRIMITIVE_ARRAY = 7

# PrimitiveTypeEnum → (struct 格式, 字节数)。实测值（.NET 4.x，值 4 未使用）：
# 1 Boolean / 2 Byte / 3 Char / 5 Decimal / 6 Double / 7 Int16 / 8 Int32 /
# 9 Int64 / 10 SByte / 11 Single / 12 TimeSpan / 13 DateTime / 14 UInt16 /
# 15 UInt32 / 16 UInt64 / 17 Null / 18 String。
_PRIMITIVES = {
    1: ("<B", 1), 2: ("<B", 1), 3: ("<H", 2), 5: ("<16s", 16), 6: ("<d", 8),
    7: ("<h", 2), 8: ("<i", 4), 9: ("<q", 8), 10: ("<b", 1), 11: ("<f", 4),
    12: ("<q", 8), 13: ("<q", 8), 14: ("<H", 2), 15: ("<I", 4), 16: ("<Q", 8),
}
_PRIMITIVE_NULL = 17
_PRIMITIVE_STRING = 18


class NrbfError(ValueError):
    """NRBF 流不合法（截断、未知记录、形状不符）。"""


# --- 写 ---------------------------------------------------------------------
def _i32(value: int) -> bytes:
    return struct.pack("<i", value)


def _seven_bit_length(length: int) -> bytes:
    out = bytearray()
    while True:
        chunk = length & 0x7F
        length >>= 7
        if length:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _write_string(out: bytearray, text: str) -> None:
    data = text.encode("utf-8")
    out += _seven_bit_length(len(data))
    out += data


def list_capacity_for(adds: int) -> int:
    """List<T> 连续 Add N 次后的后备数组容量（首 Add 分配 4，此后翻倍）。"""
    capacity = 0
    count = 0
    for _ in range(adds):
        if count == capacity:
            capacity = 4 if capacity == 0 else capacity * 2
        count += 1
    return capacity


def _merge_like_host(base: Sequence[Tuple[str, str]],
                     overrides: Sequence[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], int]:
    """复刻 PowerShell 宿主的 Fill+Patch 序列，返回 (列表内容, _version 变更计数)。

    宿主先 Fill-FromPairs(base) 逐项 Add，再 Patch-Into(base) 逐键找首个命中并
    索引赋值，最后 Patch-Into(overrides)（命中替换、未命中追加）。索引赋值即使
    值相同也计一次变更，所以 _version = len(base) + len(base) + len(overrides)，
    而 Count 只由 Add 决定。
    """
    items: List[Tuple[str, str]] = []
    mutations = 0
    for key, value in base:
        items.append((key, value))
        mutations += 1
    for key, value in base:
        for index, (existing, _old) in enumerate(items):
            if existing == key:
                items[index] = (key, value)
                break
        mutations += 1
    for key, value in overrides:
        for index, (existing, _old) in enumerate(items):
            if existing == key:
                items[index] = (key, value)
                break
        else:
            items.append((key, value))
        mutations += 1
    return items, mutations


def serialize_kvp_list(base: Sequence[Tuple[str, str]],
                       overrides: Sequence[Tuple[str, str]]) -> Tuple[bytes, List[Tuple[str, str]]]:
    """生成一段 `List<KeyValuePair<string,string>>` 的 BinaryFormatter 流。

    返回 (字节, 实际写入的键值列表)。与 PowerShell 宿主在同一载荷下的产物逐字节相同。
    """
    items, mutations = _merge_like_host(base, overrides)
    count = len(items)
    capacity = list_capacity_for(count)

    out = bytearray()
    out += bytes([_RT_HEADER]) + _i32(1) + _i32(-1) + _i32(1) + _i32(0)

    # List 实例（objectId=1）：_items 用 MemberReference 指到后面的数组（objectId=2）。
    out += bytes([_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES]) + _i32(1)
    _write_string(out, LIST_TYPE)
    out += _i32(3)
    _write_string(out, "_items")
    _write_string(out, "_size")
    _write_string(out, "_version")
    out += bytes([_BT_SYSTEM_CLASS, _BT_PRIMITIVE, _BT_PRIMITIVE])
    _write_string(out, _KEY_VALUE_PAIR_ARRAY_TYPE)
    out += bytes([8, 8])  # 两个 Int32 的 PrimitiveTypeEnum
    out += bytes([_RT_MEMBER_REFERENCE]) + _i32(2)
    out += _i32(count) + _i32(mutations)

    # 后备数组（objectId=2）：元素类型是 KeyValuePair 类，元素逐个写成类记录。
    out += bytes([_RT_BINARY_ARRAY]) + _i32(2)
    out += bytes([0])  # BinaryArrayTypeEnum.Single
    out += _i32(1) + _i32(capacity)
    out += bytes([_BT_SYSTEM_CLASS])
    _write_string(out, KEY_VALUE_PAIR_TYPE)

    next_id = 3
    first_element_id = 0
    for slot in range(capacity):
        element_id = next_id
        next_id += 1
        if slot == 0:
            first_element_id = -element_id
            out += bytes([_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES]) + _i32(-element_id)
            _write_string(out, KEY_VALUE_PAIR_TYPE)
            out += _i32(2)
            _write_string(out, "key")
            _write_string(out, "value")
            out += bytes([_BT_STRING, _BT_STRING])
        else:
            out += bytes([_RT_CLASS_WITH_ID]) + _i32(-element_id) + _i32(first_element_id)
        if slot < count:
            key, value = items[slot]
            out += bytes([_RT_BINARY_OBJECT_STRING]) + _i32(next_id)
            _write_string(out, key)
            next_id += 1
            out += bytes([_RT_BINARY_OBJECT_STRING]) + _i32(next_id)
            _write_string(out, value)
            next_id += 1
        else:
            out += bytes([_RT_OBJECT_NULL, _RT_OBJECT_NULL])
    out += bytes([_RT_MESSAGE_END])
    return bytes(out), items


# --- 读 ---------------------------------------------------------------------
class _Cursor:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def u8(self) -> int:
        if self.pos >= len(self.data):
            raise NrbfError("NRBF 流在偏移 %d 处截断" % self.pos)
        value = self.data[self.pos]
        self.pos += 1
        return value

    def i32(self) -> int:
        if self.pos + 4 > len(self.data):
            raise NrbfError("NRBF 流在偏移 %d 处截断（int32）" % self.pos)
        value = struct.unpack_from("<i", self.data, self.pos)[0]
        self.pos += 4
        return value

    def raw(self, size: int) -> bytes:
        if self.pos + size > len(self.data):
            raise NrbfError("NRBF 流在偏移 %d 处截断（%d 字节）" % (self.pos, size))
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def string(self) -> str:
        length = 0
        shift = 0
        while True:
            byte = self.u8()
            length |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
            if shift > 35:
                raise NrbfError("NRBF 字符串长度前缀过长（偏移 %d）" % self.pos)
        return self.raw(length).decode("utf-8")


class _NullRun:
    """ObjectNullMultiple* 的解码结果；只在数组上下文里合法。"""

    __slots__ = ("count",)

    def __init__(self, count: int):
        self.count = count


class _ClassValue:
    __slots__ = ("name", "members")

    def __init__(self, name: str, members: Dict[str, object]):
        self.name = name
        self.members = members


class _Ref:
    """MemberReference 的惰性占位：BinaryFormatter 允许引用后文才出现的对象。"""

    __slots__ = ("object_id",)

    def __init__(self, object_id: int):
        self.object_id = object_id


def _resolve_value(value: object, objects: Dict[int, object], seen: Dict[int, object]) -> object:
    if isinstance(value, _Ref):
        target = objects.get(value.object_id)
        if target is None:
            raise NrbfError("MemberReference 指向未知 ObjectId=%d" % value.object_id)
        return _resolve_value(target, objects, seen)
    if isinstance(value, _ClassValue):
        cached = seen.get(id(value))
        if cached is not None:
            return cached
        seen[id(value)] = value
        for name, member in value.members.items():
            value.members[name] = _resolve_value(member, objects, seen)
        return value
    if isinstance(value, list):
        cached = seen.get(id(value))
        if cached is not None:
            return cached
        seen[id(value)] = value
        for index, element in enumerate(value):
            value[index] = _resolve_value(element, objects, seen)
        return value
    return value


class _Reader:
    def __init__(self, cursor: _Cursor):
        self.cursor = cursor
        self.objects: Dict[int, object] = {}
        self.schemas: Dict[int, Tuple[str, List[str], list]] = {}
        self.root_id: Optional[int] = None

    def read_stream(self) -> object:
        """读到 MessageEnd，返回根对象（header 的 rootId 指向的对象）。"""
        while True:
            if self.cursor.pos >= len(self.cursor.data):
                raise NrbfError("NRBF 流没有 MessageEnd")
            record_type = self.cursor.u8()
            if record_type == _RT_HEADER:
                self.root_id = self.cursor.i32()
                header_id = self.cursor.i32()
                self.cursor.i32()
                self.cursor.i32()
                if header_id != -1:
                    raise NrbfError("NRBF 头 headerId=%d（应为 -1）" % header_id)
            elif record_type == _RT_MESSAGE_END:
                if self.root_id is None:
                    raise NrbfError("NRBF 流没有 header，取不到根对象")
                if self.root_id not in self.objects:
                    raise NrbfError("NRBF 根对象 id=%d 没有对应记录" % self.root_id)
                return self.objects[self.root_id]
            else:
                self._read_record(record_type)

    # 成员值 / 元素值：引用类型在类记录里是一个完整记录，在数组里也一样。
    def _read_value(self) -> object:
        record_type = self.cursor.u8()
        if record_type == _RT_MEMBER_REFERENCE:
            return _Ref(self.cursor.i32())
        if record_type == _RT_OBJECT_NULL:
            return None
        if record_type == _RT_OBJECT_NULL_MULTIPLE_256:
            return _NullRun(self.cursor.u8())
        if record_type == _RT_OBJECT_NULL_MULTIPLE:
            return _NullRun(self.cursor.i32())
        return self._read_record(record_type)

    def _read_member_types(self, count: int) -> List[Tuple[int, object]]:
        binary_types = [self.cursor.u8() for _ in range(count)]
        infos: List[object] = []
        for binary_type in binary_types:
            if binary_type in (_BT_PRIMITIVE, _BT_PRIMITIVE_ARRAY):
                infos.append(self.cursor.u8())
            elif binary_type == _BT_SYSTEM_CLASS:
                infos.append(self.cursor.string())
            elif binary_type == _BT_CLASS:
                # ObjectUser 的类型信息 = 类名 + AssemblyId（BinaryTypeConverter.
                # WriteTypeInfo）；SystemClass(ObjectUrt) 只有类名。漏读 assemId
                # 会让后续成员类型整体错位（DataSet 流首字节就撞上它）。
                infos.append((self.cursor.string(), self.cursor.i32()))
            else:
                infos.append(None)
        return list(zip(binary_types, infos))

    def _read_primitive(self, primitive_type: int) -> object:
        if primitive_type == _PRIMITIVE_NULL:
            return None
        if primitive_type == _PRIMITIVE_STRING:
            return self.cursor.string()
        fmt, size = _PRIMITIVES[primitive_type]
        raw = self.cursor.raw(size)
        return struct.unpack(fmt, raw)[0]

    def _read_member_values(self, names: List[str], types: List[Tuple[int, object]]) -> Dict[str, object]:
        members: Dict[str, object] = {}
        for name, (binary_type, info) in zip(names, types):
            if binary_type == _BT_PRIMITIVE:
                members[name] = self._read_primitive(int(info))
            else:
                value = self._read_value()
                if isinstance(value, _NullRun):
                    # 类成员位置的 NullMultiple 只可能是数组占位；这里不接受。
                    raise NrbfError("成员 %s 出现 ObjectNullMultiple（类记录里无此形状）" % name)
                members[name] = value
        return members

    def _read_class_info(self) -> Tuple[int, str, List[str]]:
        object_id = self.cursor.i32()
        name = self.cursor.string()
        count = self.cursor.i32()
        if count < 0 or count > 4096:
            raise NrbfError("NRBF 类成员数不合理：%d" % count)
        names = [self.cursor.string() for _ in range(count)]
        return object_id, name, names

    def _read_class(self, record_type: int) -> _ClassValue:
        object_id, name, names = self._read_class_info()
        # [MS-NRBF] ClassWithMembers = ClassInfo + LibraryId；
        # ClassWithMembersAndTypes = ClassInfo + MemberTypeInfo + LibraryId。
        # 两种记录的 LibraryId 位置不同，混用会让成员类型整体错位。
        if record_type == _RT_CLASS_WITH_MEMBERS:
            self.cursor.i32()  # LibraryId
        if record_type in (_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES, _RT_CLASS_WITH_MEMBERS_AND_TYPES):
            types = self._read_member_types(len(names))
            if record_type == _RT_CLASS_WITH_MEMBERS_AND_TYPES:
                self.cursor.i32()  # LibraryId
        elif record_type in (_RT_SYSTEM_CLASS_WITH_MEMBERS, _RT_CLASS_WITH_MEMBERS):
            # 无类型信息：成员只能是 System 类型（本模块不会产出），拒绝而不是猜。
            raise NrbfError("暂不支持无 MemberTypeInfo 的类记录（%s）" % name)
        else:
            raise NrbfError("不是类记录类型：%d" % record_type)
        members = self._read_member_values(names, types)
        value = _ClassValue(name, members)
        self.objects[object_id] = value
        self.schemas[object_id] = (name, names, types)
        return value

    def _read_class_with_id(self) -> _ClassValue:
        object_id = self.cursor.i32()
        metadata_id = self.cursor.i32()
        if metadata_id not in self.schemas:
            raise NrbfError("ClassWithId 引用未知 metadata id=%d" % metadata_id)
        name, names, types = self.schemas[metadata_id]
        members = self._read_member_values(names, types)
        value = _ClassValue(name, members)
        self.objects[object_id] = value
        self.schemas[object_id] = (name, names, types)
        return value

    def _read_array(self) -> list:
        object_id = self.cursor.i32()
        array_type = self.cursor.u8()
        rank = self.cursor.i32()
        if array_type != 0 or rank != 1:
            raise NrbfError("只支持一维 Single 数组（type=%d rank=%d）" % (array_type, rank))
        length = self.cursor.i32()
        if length < 0 or length > 1_000_000:
            raise NrbfError("数组长度不合理：%d" % length)
        binary_type = self.cursor.u8()
        if binary_type in (_BT_PRIMITIVE, _BT_PRIMITIVE_ARRAY):
            primitive_type = self.cursor.u8()
        elif binary_type == _BT_SYSTEM_CLASS:
            primitive_type = None
            self.cursor.string()  # 元素类名
        elif binary_type == _BT_CLASS:
            primitive_type = None
            self.cursor.string()  # 元素类名
            self.cursor.i32()     # AssemblyId（见 BinaryTypeConverter.WriteTypeInfo）
        else:
            primitive_type = None
        elements: list = []
        while len(elements) < length:
            if binary_type == _BT_PRIMITIVE:
                elements.append(self._read_primitive(primitive_type))
            elif binary_type == _BT_STRING:
                elements.append(self.cursor.string())
            elif binary_type in (_BT_SYSTEM_CLASS, _BT_CLASS):
                elements.append(self._read_value())
            else:
                raise NrbfError("数组元素 BinaryType=%d 暂不支持" % binary_type)
        self.objects[object_id] = elements
        return elements

    def _read_record(self, record_type: int) -> object:
        if record_type in (_RT_SYSTEM_CLASS_WITH_MEMBERS, _RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES,
                           _RT_CLASS_WITH_MEMBERS, _RT_CLASS_WITH_MEMBERS_AND_TYPES):
            return self._read_class(record_type)
        if record_type == _RT_CLASS_WITH_ID:
            return self._read_class_with_id()
        if record_type == _RT_BINARY_OBJECT_STRING:
            object_id = self.cursor.i32()
            value = self.cursor.string()
            self.objects[object_id] = value
            return value
        if record_type == _RT_BINARY_ARRAY:
            return self._read_array()
        if record_type == _RT_MEMBER_PRIMITIVE_TYPED:
            return self._read_primitive(self.cursor.u8())
        if record_type == _RT_BINARY_LIBRARY:
            self.cursor.i32()
            self.cursor.string()
            return None
        if record_type == _RT_ARRAY_SINGLE_PRIMITIVE:
            object_id = self.cursor.i32()
            length = self.cursor.i32()
            primitive_type = self.cursor.u8()
            if length < 0 or length > 1_000_000:
                raise NrbfError("数组长度不合理：%d" % length)
            values = [self._read_primitive(primitive_type) for _ in range(length)]
            self.objects[object_id] = values
            return values
        if record_type == _RT_ARRAY_SINGLE_OBJECT:
            object_id = self.cursor.i32()
            length = self.cursor.i32()
            if length < 0 or length > 1_000_000:
                raise NrbfError("数组长度不合理：%d" % length)
            values: list = []
            while len(values) < length:
                value = self.cursor.u8()
                if value == _RT_OBJECT_NULL:
                    values.append(None)
                elif value == _RT_OBJECT_NULL_MULTIPLE_256:
                    values.extend([None] * self.cursor.u8())
                elif value == _RT_OBJECT_NULL_MULTIPLE:
                    values.extend([None] * self.cursor.i32())
                elif value == _RT_MEMBER_REFERENCE:
                    values.append(_Ref(self.cursor.i32()))
                else:
                    values.append(self._read_record(value))
            self.objects[object_id] = values
            return values
        if record_type == _RT_ARRAY_SINGLE_STRING:
            object_id = self.cursor.i32()
            length = self.cursor.i32()
            if length < 0 or length > 1_000_000:
                raise NrbfError("数组长度不合理：%d" % length)
            # ArraySingleString 的元素是**记录**（BinaryObjectString /
            # MemberReference / ObjectNull*），不是裸字符串：生产端复用同一个
            # key 字符串实例时会写 MemberReference（PCM 金样逐字节验证）。
            values: list = []
            while len(values) < length:
                value = self._read_value()
                if isinstance(value, _NullRun):
                    values.extend([None] * value.count)
                else:
                    values.append(value)
            self.objects[object_id] = values
            return values
        raise NrbfError("未知 NRBF 记录类型 %d（偏移 %d）" % (record_type, self.cursor.pos - 1))


def read_kvp_list(data: bytes, offset: int = 0) -> Tuple[List[Tuple[Optional[str], Optional[str]]], int]:
    """解析一段 `List<KeyValuePair<string,string>>` 流。

    返回 (前 Count 项键值列表, 该段流结束后的偏移)。容量尾部的占位元素不返回。
    """
    cursor = _Cursor(data, offset)
    reader = _Reader(cursor)
    root = reader.read_stream()
    root = _resolve_value(root, reader.objects, {})
    if not isinstance(root, _ClassValue) or root.name != LIST_TYPE:
        got = root.name if isinstance(root, _ClassValue) else type(root).__name__
        raise NrbfError("根对象不是 %s（实际 %s）" % (LIST_TYPE, got))
    try:
        size = int(root.members["_size"])
        items = root.members["_items"]
    except (KeyError, TypeError, ValueError):
        raise NrbfError("List 形状不完整（缺 _size/_items）")
    if not isinstance(items, list):
        raise NrbfError("List._items 不是数组")
    if not 0 <= size <= len(items):
        raise NrbfError("List._size=%d 超出后备数组长度 %d" % (size, len(items)))
    pairs: List[Tuple[Optional[str], Optional[str]]] = []
    for element in items[:size]:
        if element is None:
            pairs.append((None, None))
            continue
        if not isinstance(element, _ClassValue) or element.name != KEY_VALUE_PAIR_TYPE:
            raise NrbfError("数组元素不是 KeyValuePair（%s）"
                            % (element.name if isinstance(element, _ClassValue) else type(element).__name__))
        pairs.append((element.members.get("key"), element.members.get("value")))
    return pairs, cursor.pos