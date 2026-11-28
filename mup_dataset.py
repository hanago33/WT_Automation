# encoding: utf-8
"""MUP 的 `System.Data.DataSet` BinaryFormatter（RemotingFormat=Binary）读写。

MUP 把两类 payload 存成 .NET BinaryFormatter 序列化的 DataSet：

- 机型功率/推力曲线：DataSet 名 `NewDataSet`，表 `curvevalues`，两列 Single
  （`bin` / `value`）；
- 元素计算模型 PCM：DataSet 名 `NewDataSet`，表 `computation_point`，11 列
  String（`key, subKey, elementId, idPoint, labelPoint, XPoint, YPoint, ZPoint,
  HPoint, posres, HZCoordType`）。

本模块不实现完整 BinaryFormatter，只实现这两类 DataSet 的**精确**线格式：
写者按 `BinaryFormatter` 对同一建表/建行序列的实际产出逐字节建模，读者解析同一
形状（含 `DataSet.Tables_0` 内嵌的表 schema 流）。字节契约由 PowerShell 金样锁定
（`tests/test_dataset_format.py`）；要改写出逻辑必须先改金样并说明原因。

线格式要点（全部经金样逐字节验证，容易写错的地方）：

1. 对象 ID 由遍历顺序决定：每个“成员对象值”占一个 `_currentId`；新对象取当前值，
   已见对象只推进计数并写 `MemberReference`；值类型（枚举）取负 ID 且不入对象表；
   与上一对象同一实例（字符串/空数组）不推进计数。因此**成员顺序与字符串实例
   共享关系**都会改变字节。
2. 对象按 FIFO 队列写出：类记录里的类/数组成员先写 `MemberReference` 并入队，
   字符串在该成员位置内联写 `BinaryObjectString`（重复实例写 `MemberReference`）。
3. `DataSet.Tables_0` 是内嵌的表 schema 流（对 DataTable 单独 BinaryFormatter
   序列化的 `MemoryStream.GetBuffer()`），长度是 MemoryStream 容量（2 的幂，
   最小 256，尾部补 0），不是流的实际长度。
4. 行数据列主序：`Records._items` 每列一个数组；String 列是 `ArraySingleString`
   （元素是记录，重复的字符串实例写 `MemberReference`），Single 列是
   `ArraySinglePrimitive`。`RowStates` 是 3×行数 的 BitArray（Unchanged=2），
   `NullBits` 每列一个长度=行数的 BitArray。
5. PCM 的 `key` 列是**唯一**做实例池化的列（生产宿主显式池化）；其余列即使文本
   相同也是不同实例、各写一条 `BinaryObjectString`。空字符串是 `String.Empty`
   单例（写 `MemberReference`）。

只支持本模块自己构造的单表 DataSet；读到多表/未知列类型时 fail-closed 报
`DatasetError`，不猜。
"""
from __future__ import annotations

import math
import re
import struct
from collections import deque
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from mup_nrbf import (
    NrbfError,
    _BT_CLASS,
    _BT_OBJECT,
    _BT_OBJECT_ARRAY,
    _BT_PRIMITIVE,
    _BT_PRIMITIVE_ARRAY,
    _BT_STRING,
    _BT_STRING_ARRAY,
    _BT_SYSTEM_CLASS,
    _Cursor,
    _ClassValue,
    _NullRun,
    _Reader,
    _resolve_value,
)

__all__ = [
    "DatasetError", "ColumnSpec", "DatasetSpec", "DatasetData",
    "serialize_dataset", "read_dataset", "format_double_g15",
]

_MSCORLIB = ("mscorlib, Version=4.0.0.0, Culture=neutral, "
             "PublicKeyToken=b77a5c561934e089")
_SYSTEM_DATA = ("System.Data, Version=4.0.0.0, Culture=neutral, "
                "PublicKeyToken=b77a5c561934e089")

_ASM_MSCORLIB = "mscorlib"
_ASM_SYSTEM_DATA = "System.Data"

# 记录类型（[MS-NRBF] 2.1.2.1）
_RT_CLASS_WITH_ID = 1
_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES = 4
_RT_CLASS_WITH_MEMBERS_AND_TYPES = 5
_RT_BINARY_OBJECT_STRING = 6
_RT_MEMBER_REFERENCE = 9
_RT_OBJECT_NULL = 10
_RT_MESSAGE_END = 11
_RT_BINARY_LIBRARY = 12
_RT_OBJECT_NULL_MULTIPLE_256 = 13
_RT_OBJECT_NULL_MULTIPLE = 14
_RT_ARRAY_SINGLE_PRIMITIVE = 15
_RT_ARRAY_SINGLE_OBJECT = 16
_RT_ARRAY_SINGLE_STRING = 17

# PrimitiveTypeEnum
_P_BOOL = 1
_P_BYTE = 2
_P_INT32 = 8
_P_INT64 = 9
_P_SINGLE = 11

_PRIM_PACK = {
    _P_BOOL: ("<B", 1),
    _P_BYTE: ("<B", 1),
    _P_INT32: ("<i", 4),
    _P_INT64: ("<q", 8),
    _P_SINGLE: ("<f", 4),
}

_COLUMN_KINDS = {"string": "System.String", "single": "System.Single"}


class DatasetError(ValueError):
    """DataSet 流不合法，或形状超出本模块支持的 MUP payload。"""


# --- 类型声明 ---------------------------------------------------------------
class _ClassDef:
    __slots__ = ("name", "assembly", "members", "is_value_type")

    def __init__(self, name: str, assembly: str,
                 members: Sequence[Tuple[str, tuple]], is_value_type: bool = False):
        self.name = name
        self.assembly = assembly
        self.members = tuple(members)
        self.is_value_type = is_value_type


def _prim(code: int) -> tuple:
    return (_BT_PRIMITIVE, code)


def _prim_array(code: int) -> tuple:
    return (_BT_PRIMITIVE_ARRAY, code)


_STR = (_BT_STRING,)
_OBJ = (_BT_OBJECT,)
_OBJ_ARRAY = (_BT_OBJECT_ARRAY,)


def _sysclass(name: str) -> tuple:
    return (_BT_SYSTEM_CLASS, name)


def _class_mt(cls: _ClassDef) -> tuple:
    return (_BT_CLASS, cls)


_SERIALIZATION_FORMAT = _ClassDef(
    "System.Data.SerializationFormat", _ASM_SYSTEM_DATA,
    (("value__", _prim(_P_INT32)),), is_value_type=True)
_MAPPING_TYPE = _ClassDef(
    "System.Data.MappingType", _ASM_SYSTEM_DATA,
    (("value__", _prim(_P_INT32)),), is_value_type=True)
_DATASET_DATE_TIME = _ClassDef(
    "System.Data.DataSetDateTime", _ASM_SYSTEM_DATA,
    (("value__", _prim(_P_INT32)),), is_value_type=True)
_VERSION = _ClassDef(
    "System.Version", _ASM_MSCORLIB,
    (("_Major", _prim(_P_INT32)), ("_Minor", _prim(_P_INT32)),
     ("_Build", _prim(_P_INT32)), ("_Revision", _prim(_P_INT32))))
_UNITY_HOLDER = _ClassDef(
    "System.UnitySerializationHolder", _ASM_MSCORLIB,
    (("Data", _STR), ("UnityType", _prim(_P_INT32)), ("AssemblyName", _STR)))

_PROPERTY_COLLECTION_MEMBERS = (
    ("LoadFactor", _prim(_P_SINGLE)),
    ("Version", _prim(_P_INT32)),
    ("Comparer", _sysclass("System.Collections.IComparer")),
    ("HashCodeProvider", _sysclass("System.Collections.IHashCodeProvider")),
    ("HashSize", _prim(_P_INT32)),
    ("Keys", _OBJ_ARRAY),
    ("Values", _OBJ_ARRAY),
)
_PROPERTY_COLLECTION = _ClassDef(
    "System.Data.PropertyCollection", _ASM_SYSTEM_DATA,
    _PROPERTY_COLLECTION_MEMBERS)
_HASHTABLE = _ClassDef(
    "System.Collections.Hashtable", _ASM_MSCORLIB,
    _PROPERTY_COLLECTION_MEMBERS)
_ARRAY_LIST = _ClassDef(
    "System.Collections.ArrayList", _ASM_MSCORLIB,
    (("_items", _OBJ_ARRAY), ("_size", _prim(_P_INT32)),
     ("_version", _prim(_P_INT32))))
_BIT_ARRAY = _ClassDef(
    "System.Collections.BitArray", _ASM_MSCORLIB,
    (("m_array", _prim_array(_P_INT32)), ("m_length", _prim(_P_INT32)),
     ("_version", _prim(_P_INT32))))

_DATASET_FIXED = (
    ("DataSet.RemotingVersion", _sysclass("System.Version")),
    ("DataSet.RemotingFormat", _class_mt(_SERIALIZATION_FORMAT)),
    ("DataSet.DataSetName", _STR),
    ("DataSet.Namespace", _STR),
    ("DataSet.Prefix", _STR),
    ("DataSet.CaseSensitive", _prim(_P_BOOL)),
    ("DataSet.LocaleLCID", _prim(_P_INT32)),
    ("DataSet.EnforceConstraints", _prim(_P_BOOL)),
    ("DataSet.ExtendedProperties", _class_mt(_PROPERTY_COLLECTION)),
    ("DataSet.Tables.Count", _prim(_P_INT32)),
    ("DataSet.Tables_0", _prim_array(_P_BYTE)),
)


def _dataset_members(column_count: int) -> Tuple[Tuple[str, tuple], ...]:
    members: List[Tuple[str, tuple]] = list(_DATASET_FIXED)
    members.append(("DataTable_0.Constraints", _sysclass("System.Collections.ArrayList")))
    members.append(("DataSet.Relations", _sysclass("System.Collections.ArrayList")))
    for index in range(column_count):
        members.append((f"DataTable_0.DataColumn_{index}.Expression", _STR))
    members.extend((
        ("DataTable_0.Rows.Count", _prim(_P_INT32)),
        ("DataTable_0.Records.Count", _prim(_P_INT32)),
        ("DataTable_0.RowStates", _sysclass("System.Collections.BitArray")),
        ("DataTable_0.Records", _sysclass("System.Collections.ArrayList")),
        ("DataTable_0.NullBits", _sysclass("System.Collections.ArrayList")),
        ("DataTable_0.RowErrors", _sysclass("System.Collections.Hashtable")),
        ("DataTable_0.ColumnErrors", _sysclass("System.Collections.Hashtable")),
    ))
    return tuple(members)

_DATATABLE_FIXED = (
    ("DataTable.RemotingVersion", _sysclass("System.Version")),
    ("DataTable.RemotingFormat", _class_mt(_SERIALIZATION_FORMAT)),
    ("DataTable.TableName", _STR),
    ("DataTable.Namespace", _STR),
    ("DataTable.Prefix", _STR),
    ("DataTable.CaseSensitive", _prim(_P_BOOL)),
    ("DataTable.caseSensitiveAmbient", _prim(_P_BOOL)),
    ("DataTable.LocaleLCID", _prim(_P_INT32)),
    ("DataTable.MinimumCapacity", _prim(_P_INT32)),
    ("DataTable.NestedInDataSet", _prim(_P_BOOL)),
    ("DataTable.TypeName", _STR),
    ("DataTable.RepeatableElement", _prim(_P_BOOL)),
    ("DataTable.ExtendedProperties", _class_mt(_PROPERTY_COLLECTION)),
    ("DataTable.Columns.Count", _prim(_P_INT32)),
)
_DATA_COLUMN_FIELDS = (
    ("ColumnName", _STR),
    ("Namespace", _OBJ),
    ("Prefix", _STR),
    ("ColumnMapping", _class_mt(_MAPPING_TYPE)),
    ("AllowDBNull", _prim(_P_BOOL)),
    ("AutoIncrement", _prim(_P_BOOL)),
    ("AutoIncrementStep", _prim(_P_INT64)),
    ("AutoIncrementSeed", _prim(_P_INT64)),
    ("Caption", _STR),
    ("DefaultValue", _sysclass("System.UnitySerializationHolder")),
    ("ReadOnly", _prim(_P_BOOL)),
    ("MaxLength", _prim(_P_INT32)),
    ("DataType", _sysclass("System.UnitySerializationHolder")),
    ("XmlDataType", _STR),
    ("SimpleType", _OBJ),
    ("DateTimeMode", _class_mt(_DATASET_DATE_TIME)),
    ("AutoIncrementCurrent", _prim(_P_INT64)),
    ("ExtendedProperties", _OBJ),
)


def _datatable_members(column_count: int) -> Tuple[Tuple[str, tuple], ...]:
    members: List[Tuple[str, tuple]] = list(_DATATABLE_FIXED)
    for index in range(column_count):
        for field_name, member_type in _DATA_COLUMN_FIELDS:
            members.append((f"DataTable.DataColumn_{index}.{field_name}", member_type))
    return tuple(members)


# --- 对象图节点 -------------------------------------------------------------
class _Str:
    """一个 .NET string 实例；实例共享关系由调用方用同一对象表达。"""
    __slots__ = ("text",)

    def __init__(self, text: str):
        self.text = text


class _Cls:
    __slots__ = ("cls", "members")

    def __init__(self, cls: _ClassDef, members: Sequence[object]):
        self.cls = cls
        self.members = list(members)


class _Arr:
    __slots__ = ("kind", "ptype", "values")

    def __init__(self, kind: str, values: Sequence[object], ptype: int = 0):
        self.kind = kind  # "prim" | "obj" | "str"
        self.ptype = ptype
        self.values = list(values)


def _list_capacity(adds: int) -> int:
    capacity = 0
    count = 0
    for _ in range(adds):
        if count == capacity:
            capacity = 4 if capacity == 0 else capacity * 2
        count += 1
    return capacity


def _memory_stream_capacity(length: int) -> int:
    capacity = 256
    while capacity < length:
        capacity *= 2
    return capacity


# --- 写 ---------------------------------------------------------------------
class _Writer:
    def __init__(self) -> None:
        self.out = bytearray()
        self.current = 1
        self.objects: Dict[int, int] = {}
        self.previous: Optional[object] = None
        self.previous_id = 0
        self.queue: deque = deque()
        self.metadata: Dict[int, int] = {}

    # -- 基本类型 --
    def _seven_bit_length(self, length: int) -> None:
        while True:
            chunk = length & 0x7F
            length >>= 7
            if length:
                self.out.append(chunk | 0x80)
            else:
                self.out.append(chunk)
                return

    def _write_chars(self, text: str) -> None:
        data = text.encode("utf-8")
        self._seven_bit_length(len(data))
        self.out += data

    def _i32(self, value: int) -> None:
        self.out += struct.pack("<i", value)

    def _i64(self, value: int) -> None:
        self.out += struct.pack("<q", value)

    def _primitive(self, code: int, value: object) -> None:
        if code == _P_BOOL:
            self.out.append(1 if value else 0)
        elif code in (_P_BYTE,):
            self.out.append(int(value) & 0xFF)
        elif code == _P_INT32:
            number = int(value)
            if not -0x80000000 <= number <= 0x7FFFFFFF:
                number = number - 0x100000000 if number >= 0 else number + 0x100000000
            self.out += struct.pack("<i", number)
        else:
            fmt, _size = _PRIM_PACK[code]
            self.out += struct.pack(fmt, value)

    # -- 库记录 --
    def _write_library(self, library_id: int, name: str) -> None:
        self.out.append(_RT_BINARY_LIBRARY)
        self._i32(library_id)
        self._write_chars(name)

    def _new_id(self, node: object) -> Tuple[int, bool]:
        """复刻 ObjectWriter.InternalGetId 的正对象分支，返回 (objectId, isNew)。"""
        if node is self.previous:
            return self.previous_id, False
        old = self.current
        self.current += 1
        object_id = self.objects.get(id(node))
        if object_id is None:
            self.objects[id(node)] = old
            self.previous, self.previous_id = node, old
            return old, True
        self.previous, self.previous_id = node, object_id
        return object_id, False

    def _write_reference(self, node: object) -> None:
        if node is None:
            self.out.append(_RT_OBJECT_NULL)
            return
        object_id, is_new = self._new_id(node)
        if is_new:
            self.queue.append(node)
        self.out.append(_RT_MEMBER_REFERENCE)
        self._i32(object_id)

    def _write_string_value(self, node: Optional[_Str]) -> None:
        if node is None:
            self.out.append(_RT_OBJECT_NULL)
            return
        object_id, is_new = self._new_id(node)
        if is_new:
            self.out.append(_RT_BINARY_OBJECT_STRING)
            self._i32(object_id)
            self._write_chars(node.text)
        else:
            self.out.append(_RT_MEMBER_REFERENCE)
            self._i32(object_id)

    def _write_value_type(self, node: _Cls) -> None:
        if node is self.previous:
            object_id = self.previous_id
        else:
            object_id = -self.current
            self.current += 1
            self.previous, self.previous_id = node, object_id
        self._write_class_body(node, object_id)

    def _write_object_value(self, value: object, assign_unique_value_type: bool) -> None:
        if value is None:
            self.out.append(_RT_OBJECT_NULL)
        elif isinstance(value, _Str):
            self._write_string_value(value)
        elif isinstance(value, _Cls):
            if value.cls.is_value_type and not assign_unique_value_type:
                self._write_value_type(value)
            else:
                self._write_reference(value)
        elif isinstance(value, _Arr):
            self._write_reference(value)
        else:
            raise DatasetError("不支持的成员值类型: %r" % (type(value).__name__,))

    def _write_member(self, member_type: tuple, value: object) -> None:
        binary_type = member_type[0]
        if binary_type == _BT_PRIMITIVE:
            self._primitive(member_type[1], value)
        elif binary_type == _BT_STRING:
            self._write_string_value(value)  # type: ignore[arg-type]
        elif binary_type == _BT_OBJECT:
            # Object 成员上的装箱值类型由 BinaryFormatter 分配正 ID；MUP 的两类
            # DataSet 没有这种成员（Object 成员只出现 null），拒绝而不是猜。
            if isinstance(value, _Cls) and value.cls.is_value_type:
                raise DatasetError("暂不支持 Object 成员上的装箱值类型")
            self._write_object_value(value, True)
        else:
            self._write_object_value(value, False)

    # -- 类记录 --
    def _write_member_type_info(self, members: Sequence[Tuple[str, tuple]]) -> None:
        # [MS-NRBF] MemberTypeInfo = BinaryTypeEnum[]（全部成员）后跟
        # AdditionalInfos[]（按成员顺序）；逐成员「类型+附加信息」交错会整体错位。
        for _name, member_type in members:
            self.out.append(member_type[0])
        for _name, member_type in members:
            binary_type = member_type[0]
            if binary_type in (_BT_PRIMITIVE, _BT_PRIMITIVE_ARRAY):
                self.out.append(member_type[1])
            elif binary_type == _BT_SYSTEM_CLASS:
                self._write_chars(member_type[1])
            elif binary_type == _BT_CLASS:
                cls: _ClassDef = member_type[1]
                self._write_chars(cls.name)
                self._i32(2 if cls.assembly == _ASM_SYSTEM_DATA else 0)

    def _write_class_body(self, node: _Cls, object_id: int) -> None:
        cls = node.cls
        metadata_id = self.metadata.get(id(cls))
        if metadata_id is not None and metadata_id != object_id:
            self.out.append(_RT_CLASS_WITH_ID)
            self._i32(object_id)
            self._i32(metadata_id)
        else:
            if metadata_id is None:
                self.metadata[id(cls)] = object_id
            if cls.assembly == _ASM_SYSTEM_DATA:
                self.out.append(_RT_CLASS_WITH_MEMBERS_AND_TYPES)
                self._i32(object_id)
                self._write_chars(cls.name)
                self._i32(len(cls.members))
                for name, _member_type in cls.members:
                    self._write_chars(name)
                self._write_member_type_info(cls.members)
                self._i32(2)  # System.Data LibraryId
            else:
                self.out.append(_RT_SYSTEM_CLASS_WITH_MEMBERS_AND_TYPES)
                self._i32(object_id)
                self._write_chars(cls.name)
                self._i32(len(cls.members))
                for name, _member_type in cls.members:
                    self._write_chars(name)
                self._write_member_type_info(cls.members)
        for (_name, member_type), value in zip(cls.members, node.members):
            self._write_member(member_type, value)

    # -- 数组 --
    def _flush_nulls(self, count: int) -> None:
        if count <= 0:
            return
        if count == 1:
            self.out.append(_RT_OBJECT_NULL)
        elif count <= 0xFF:
            self.out.append(_RT_OBJECT_NULL_MULTIPLE_256)
            self.out.append(count)
        else:
            self.out.append(_RT_OBJECT_NULL_MULTIPLE)
            self._i32(count)

    def _write_array_body(self, node: _Arr, object_id: int) -> None:
        if node.kind == "prim":
            self.out.append(_RT_ARRAY_SINGLE_PRIMITIVE)
            self._i32(object_id)
            self._i32(len(node.values))
            self.out.append(node.ptype)
            for value in node.values:
                self._primitive(node.ptype, value)
            return
        record_type = _RT_ARRAY_SINGLE_STRING if node.kind == "str" else _RT_ARRAY_SINGLE_OBJECT
        self.out.append(record_type)
        self._i32(object_id)
        self._i32(len(node.values))
        nulls = 0
        for value in node.values:
            if value is None:
                nulls += 1
                continue
            self._flush_nulls(nulls)
            nulls = 0
            if node.kind == "str":
                if not isinstance(value, _Str):
                    raise DatasetError("String 数组元素不是字符串实例")
                self._write_string_value(value)
            else:
                self._write_object_value(value, False)
        self._flush_nulls(nulls)

    def _write_node_body(self, node: object) -> None:
        if isinstance(node, _Cls):
            object_id = self.objects[id(node)]
            self._write_class_body(node, object_id)
        elif isinstance(node, _Arr):
            object_id = self.objects[id(node)]
            self._write_array_body(node, object_id)
        else:
            raise DatasetError("队列中出现未知节点: %r" % (type(node).__name__,))

    def write_root(self, root: _Cls) -> bytes:
        if root is None or not isinstance(root, _Cls):
            raise DatasetError("根对象必须是类实例")
        self.out.append(0)  # SerializedStreamHeader
        self._i32(1)
        self._i32(-1)
        self._i32(1)
        self._i32(0)
        # 根对象 ID 先于库 ID 分配（ObjectWriter 顺序），库 ID 因此是 2。
        self.current = 2
        self.objects[id(root)] = 1
        self.previous, self.previous_id = root, 1
        self.metadata[id(root.cls)] = 1
        if root.cls.assembly == _ASM_SYSTEM_DATA:
            self.current += 1  # 库 ID 2
            self._write_library(2, _SYSTEM_DATA)
        elif root.cls.assembly != _ASM_MSCORLIB:
            raise DatasetError("未知程序集: %s" % root.cls.assembly)
        self._write_class_body(root, 1)
        while self.queue:
            self._write_node_body(self.queue.popleft())
        self.out.append(_RT_MESSAGE_END)
        return bytes(self.out)


# --- DataSet 图构造 ---------------------------------------------------------
@dataclass(frozen=True)
class ColumnSpec:
    name: str
    kind: str  # "string" | "single"

    def __post_init__(self) -> None:
        if self.kind not in _COLUMN_KINDS:
            raise DatasetError("不支持的列类型: %r" % (self.kind,))
        if not self.name:
            raise DatasetError("列名不能为空")


@dataclass(frozen=True)
class DatasetSpec:
    table_name: str
    columns: Tuple[ColumnSpec, ...]
    rows: Tuple[Tuple[object, ...], ...]
    dataset_name: str = "NewDataSet"
    locale_lcid: int = 30724
    case_sensitive: bool = False
    enforce_constraints: bool = True

    def __post_init__(self) -> None:
        if not self.table_name:
            raise DatasetError("表名不能为空")
        if not self.columns:
            raise DatasetError("DataSet 至少需要一列")
        names = [column.name for column in self.columns]
        if len(set(names)) != len(names):
            raise DatasetError("列名重复: %s" % (names,))
        for row in self.rows:
            if len(row) != len(self.columns):
                raise DatasetError("行宽 %d 与列数 %d 不符" % (len(row), len(self.columns)))
            for column, value in zip(self.columns, row):
                if column.kind == "string":
                    if not isinstance(value, str):
                        raise DatasetError("String 列 %s 收到 %r" % (column.name, value))
                else:
                    if isinstance(value, str) or not math.isfinite(float(value)):
                        raise DatasetError("Single 列 %s 收到非法值 %r" % (column.name, value))

    @property
    def column_count(self) -> int:
        return len(self.columns)

    @property
    def row_count(self) -> int:
        return len(self.rows)


def _empty_property_collection() -> _Cls:
    return _Cls(_PROPERTY_COLLECTION,
                [0.72, 0, None, None, 3, _Arr("obj", []), _Arr("obj", [])])


def _version_2_0() -> _Cls:
    return _Cls(_VERSION, [2, 0, -1, -1])


def _unity_type_holder(type_name: str) -> _Cls:
    return _Cls(_UNITY_HOLDER, [_Str(type_name), 4, _Str(_MSCORLIB)])


def _unity_dbnil_holder(empty: _Str) -> _Cls:
    return _Cls(_UNITY_HOLDER, [None, 2, empty])


def _bit_array(length: int, words: Sequence[int], version: int) -> _Cls:
    return _Cls(_BIT_ARRAY, [_Arr("prim", tuple(words), _P_INT32), length, version])


def _row_state_words(row_count: int) -> Tuple[int, ...]:
    """每行 3 bit 的 Unchanged(2) 打包成 BitArray 的 int[]（低位在前）。"""
    word_count = (row_count * 3 + 31) // 32
    words = [0] * word_count
    for index in range(row_count):
        bit = index * 3 + 1
        words[bit // 32] |= 1 << (bit % 32)
    return tuple(words)


def _table_graph(spec: DatasetSpec) -> _Cls:
    empty = _Str("")
    dbnil = _unity_dbnil_holder(empty)
    type_holders = {kind: _unity_type_holder(_COLUMN_KINDS[kind])
                    for kind in {column.kind for column in spec.columns}}
    members: List[object] = [
        _version_2_0(),
        _Cls(_SERIALIZATION_FORMAT, [1]),
        _Str(spec.table_name),
        empty,
        empty,
        bool(spec.case_sensitive),
        True,             # caseSensitiveAmbient（表未显式设过 CaseSensitive）
        int(spec.locale_lcid),
        50,               # MinimumCapacity
        1,                # NestedInDataSet
        empty,            # TypeName
        False,            # RepeatableElement
        _empty_property_collection(),
        spec.column_count,
    ]
    for column in spec.columns:
        caption = _Str(column.name)
        members.extend([
            caption,          # ColumnName
            None,             # Namespace
            empty,            # Prefix
            _Cls(_MAPPING_TYPE, [1]),
            True,             # AllowDBNull
            False,            # AutoIncrement
            1,                # AutoIncrementStep
            0,                # AutoIncrementSeed
            caption,          # Caption（与 ColumnName 同一实例）
            dbnil,            # DefaultValue
            False,            # ReadOnly
            -1,               # MaxLength
            type_holders[column.kind],  # DataType（同类型共享实例）
            empty,            # XmlDataType
            None,             # SimpleType
            _Cls(_DATASET_DATE_TIME, [3]),
            0,                # AutoIncrementCurrent
            None,             # ExtendedProperties
        ])
    return _Cls(_ClassDef("System.Data.DataTable", _ASM_SYSTEM_DATA,
                          _datatable_members(spec.column_count)), members)


def _string_array_nodes(spec: DatasetSpec, empty: _Str) -> List[_Arr]:
    """按列构造行数组；key 列是唯一池化列（宿主显式池化同一 string 实例）。"""

    pools: Dict[int, Dict[str, _Str]] = {}
    for column_index, column in enumerate(spec.columns):
        if column.kind == "string" and column.name == "key":
            pools[column_index] = {}
    arrays: List[_Arr] = []
    for column_index, column in enumerate(spec.columns):
        if column.kind == "string":
            values: List[object] = []
            pool = pools.get(column_index)
            for row in spec.rows:
                text = str(row[column_index])
                if text == "":
                    values.append(empty)
                elif pool is not None:
                    node = pool.get(text)
                    if node is None:
                        node = _Str(text)
                        pool[text] = node
                    values.append(node)
                else:
                    values.append(_Str(text))
            arrays.append(_Arr("str", values))
        else:
            values = [float(row[column_index]) for row in spec.rows]
            arrays.append(_Arr("prim", values, _P_SINGLE))
    return arrays


def _dataset_graph(spec: DatasetSpec, table_blob: bytes) -> _Cls:
    empty = _Str("")
    column_count = spec.column_count
    row_count = spec.row_count
    # 空 ArrayList 的 _items 是 .NET 的静态空数组，多个空列表共享同一实例；
    # 这既决定 ID 序列，也决定 Relations/NullBits 是否推进 _currentId。
    empty_array = _Arr("obj", [])
    if row_count == 0:
        records = _Cls(_ARRAY_LIST, [empty_array, 0, 0])
        null_bits = _Cls(_ARRAY_LIST, [empty_array, 0, 0])
    else:
        records = _Cls(_ARRAY_LIST, [
            _Arr("obj", _string_array_nodes(spec, empty)
                 + [None] * (_list_capacity(column_count) - column_count)),
            column_count, column_count])
        null_bits = _Cls(_ARRAY_LIST, [
            _Arr("obj", [_bit_array(row_count, (0,), row_count) for _ in range(column_count)]
                 + [None] * (_list_capacity(column_count) - column_count)),
            column_count, column_count])
    members: List[object] = [
        _version_2_0(),
        _Cls(_SERIALIZATION_FORMAT, [1]),
        _Str(spec.dataset_name),
        empty,
        empty,
        bool(spec.case_sensitive),
        int(spec.locale_lcid),
        bool(spec.enforce_constraints),
        _empty_property_collection(),
        1,
        _Arr("prim", table_blob, _P_BYTE),
        _Cls(_ARRAY_LIST, [empty_array, 0, 0]),   # Constraints
        _Cls(_ARRAY_LIST, [empty_array, 0, 0]),   # Relations
    ]
    members.extend([empty] * column_count)            # Expression columns
    members.extend([
        row_count,
        row_count,
        _bit_array(row_count * 3, _row_state_words(row_count), row_count),
        records,
        null_bits,
        _Cls(_HASHTABLE, [0.72, 0, None, None, 3, _Arr("obj", []), _Arr("obj", [])]),
        _Cls(_HASHTABLE, [0.72, 0, None, None, 3, _Arr("obj", []), _Arr("obj", [])]),
    ])
    return _Cls(_ClassDef("System.Data.DataSet", _ASM_SYSTEM_DATA,
                          _dataset_members(column_count)), members)


def serialize_dataset(spec: DatasetSpec) -> bytes:
    """序列化单表 DataSet，字节与 .NET BinaryFormatter 在同一建表序列下相同。"""
    table_bytes = _Writer().write_root(_table_graph(spec))
    capacity = _memory_stream_capacity(len(table_bytes))
    table_blob = table_bytes + b"\x00" * (capacity - len(table_bytes))
    return _Writer().write_root(_dataset_graph(spec, table_blob))


def serialize_dataset_table_schema(spec: DatasetSpec) -> bytes:
    """只序列化表 schema 流（不含行），供测试/取证对齐内嵌 `Tables_0`。

    返回**未补零**的流；`serialize_dataset` 内部按 MemoryStream 容量补零。
    """
    return _Writer().write_root(_table_graph(spec))


# --- 读 ---------------------------------------------------------------------
@dataclass
class DatasetData:
    dataset_name: str
    locale_lcid: int
    table_name: str
    columns: Tuple[ColumnSpec, ...]
    rows: List[Tuple[object, ...]]


def _expect_class(value: object, name: str, context: str) -> _ClassValue:
    if not isinstance(value, _ClassValue) or value.name != name:
        got = value.name if isinstance(value, _ClassValue) else type(value).__name__
        raise DatasetError("%s 不是 %s（实际 %s）" % (context, name, got))
    return value


def _column_specs(table: _ClassValue) -> Tuple[ColumnSpec, ...]:
    try:
        count = int(table.members["DataTable.Columns.Count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise DatasetError("表 schema 缺 DataTable.Columns.Count") from exc
    if count < 1 or count > 4096:
        raise DatasetError("列数不合理: %d" % count)
    specs: List[ColumnSpec] = []
    for index in range(count):
        prefix = f"DataTable.DataColumn_{index}."
        try:
            name = table.members[prefix + "ColumnName"]
            holder = table.members[prefix + "DataType"]
        except KeyError as exc:
            raise DatasetError("表 schema 缺列 %d 的字段" % index) from exc
        if not isinstance(name, str):
            raise DatasetError("列 %d 名不是字符串" % index)
        if not isinstance(holder, _ClassValue) or holder.name != "System.UnitySerializationHolder":
            raise DatasetError("列 %d 的 DataType 不是 UnitySerializationHolder" % index)
        type_name = holder.members.get("Data")
        kind = {value: key for key, value in _COLUMN_KINDS.items()}.get(type_name)
        if kind is None:
            raise DatasetError("列 %s 类型不支持: %r" % (name, type_name))
        specs.append(ColumnSpec(name, kind))
    return tuple(specs)


def _array_values(value: object, context: str) -> List[object]:
    if not isinstance(value, list):
        raise DatasetError("%s 不是数组" % context)
    return list(value)


def read_dataset(data: bytes) -> DatasetData:
    """解析 `mup_dataset.serialize_dataset` 写出的 DataSet 流（含补零的 schema）。"""
    try:
        reader = _Reader(_Cursor(data))
        root = _resolve_value(reader.read_stream(), reader.objects, {})
    except NrbfError as exc:
        raise DatasetError("NRBF 解析失败: %s" % exc) from exc
    dataset = _expect_class(root, "System.Data.DataSet", "根对象")
    try:
        dataset_name = dataset.members["DataSet.DataSetName"]
        locale_lcid = int(dataset.members["DataSet.LocaleLCID"])
        table_count = int(dataset.members["DataSet.Tables.Count"])
        table_blob = dataset.members["DataSet.Tables_0"]
        records = dataset.members["DataTable_0.Records"]
        row_count = int(dataset.members["DataTable_0.Rows.Count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise DatasetError("DataSet 形状不完整: %s" % exc) from exc
    if table_count != 1:
        raise DatasetError("只支持单表 DataSet（实际 %d 表）" % table_count)
    if not isinstance(dataset_name, str):
        raise DatasetError("DataSetName 不是字符串")
    if not isinstance(table_blob, list):
        raise DatasetError("DataSet.Tables_0 不是字节数组")
    blob = bytes(int(value) & 0xFF for value in table_blob)
    try:
        table_reader = _Reader(_Cursor(blob))
        table = _resolve_value(table_reader.read_stream(), table_reader.objects, {})
    except NrbfError as exc:
        raise DatasetError("内嵌表 schema 解析失败: %s" % exc) from exc
    table_class = _expect_class(table, "System.Data.DataTable", "内嵌表")
    table_name = table_class.members.get("DataTable.TableName")
    if not isinstance(table_name, str):
        raise DatasetError("表名不是字符串")
    columns = _column_specs(table_class)

    records_class = _expect_class(records, "System.Collections.ArrayList", "Records")
    items = _array_values(records_class.members.get("_items"), "Records._items")
    size = int(records_class.members.get("_size"))
    if row_count == 0:
        # .NET 的 0 行 DataTable 不建列数组：Records/NullBits 是共享的空 ArrayList。
        if size != 0:
            raise DatasetError("0 行时 Records._size=%d 应为 0" % size)
        column_arrays: list = []
    else:
        if size != len(columns):
            raise DatasetError("Records._size=%d 与列数 %d 不符" % (size, len(columns)))
        column_arrays = items[:size]
    for column, array in zip(columns, column_arrays):
        if not isinstance(array, list):
            raise DatasetError("列 %s 的行数据不是数组" % column.name)
        if len(array) != row_count:
            raise DatasetError("列 %s 行数 %d 与 Rows.Count %d 不符"
                               % (column.name, len(array), row_count))
        if column.kind == "string":
            if any(not isinstance(value, str) for value in array):
                raise DatasetError("String 列 %s 含非字符串值" % column.name)
        else:
            if array and not isinstance(array[0], float):
                raise DatasetError("Single 列 %s 不是浮点数组" % column.name)
    rows = [tuple(column_arrays[index][row]
                  for index in range(len(columns)))
            for row in range(row_count)]
    return DatasetData(dataset_name, locale_lcid, table_name, columns, rows)


# --- .NET double -> string（G15，当前区域性小数点为 '.'） ---------------------
def format_double_g15(value: float) -> str:
    """复刻 .NET Framework `[string][double]` 的 G15 文本（zh-CN 区域性）。

    PowerShell 宿主的 `[string][double]` 用 **CurrentCulture** 格式化；MUP 现场是
    zh-CN（小数点为 '.'）。G15 = 15 位有效数字，指数 < -4 或 >= 15 时用科学计数，
    指数至少两位（`E-05` / `E+15`）。Python 的 `.15g` 与其在已验证样本上逐字相同；
    若现场区域性的小数点不是 '.'，本函数与宿主会不同（宿主行为本身也随区域性变）。
    """
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "Infinity" if number > 0 else "-Infinity"
    if number == 0.0:
        # .NET Framework 4.8 对 -0.0 也输出 "0"（真机 [BitConverter] 位模式已核，
        # [string] 转换与 "G15" 一致）；不要按 .NET Core 3.0+ 的 "-0" 处理。
        return "0"
    text = format(number, ".15g")
    if "e" in text or "E" in text:
        mantissa, exponent = re.split("[eE]", text)
        power = int(exponent)
        text = "%sE%s%02d" % (mantissa, "-" if power < 0 else "+", abs(power))
    return text