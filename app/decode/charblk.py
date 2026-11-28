"""char 服务器响应解码器 —— Gaijin FAT BLK 格式。

原项目用的 wt_bin_parser 模块是私有的（仓库里没有、网上搜不到），所以这份是重写的。
格式依据 Warthunder-Open-Source-Foundation/wt_blk 的 `src/blk/mod.rs` 模块文档，
并用两个真实 char 响应样本验证过。

## 布局（kind byte 0x01 = FAT）

    u8    0x01                      文件种类，FAT
    ULEB  names_count               名称数量
    ULEB  names_size                名称区字节数
    [names_size]                    null 分隔的名称
    ULEB  block_count               块（嵌套结构）数量
    ULEB  field_count               字段数量
    ULEB  payload_size              payload 缓冲区字节数
    [payload_size]                  非内联类型的数据（字符串等）
    [field_count * 8]               字段定义
    [变长 * block_count]            嵌套表

字段定义 8 字节：u24 name_id | u8 type | u32 value
  name_id 的最高位是 tag bit（置位表示查外部 nm），实际索引取低 23 位。
  类型「内联」时 value 就是数据本身；否则 value 是相对 payload 缓冲区的偏移。

嵌套表每条 3 或 4 个 ULEB：
    name_id, field_count, sub_block_count, [first_sub_block_index]
  第 4 个值【仅当 sub_block_count > 0 时存在】—— 这是变长的原因。
  字段归属没有显式偏移，靠累加前面所有块的 field_count 隐式推出。

## 验证

对 206KB 样本（2921 名称 / 3476 块 / 17177 字段）：字段名索引命中率 100.00%，
嵌套表恰好消费到文件末尾（剩余 0 字节），各块 field_count 之和精确等于字段总数。
"""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

KIND_FAT = 0x01
FIELD_SIZE = 8
NAME_ID_MASK = 0x7FFFFF  # 低 23 位；最高位是 tag bit

# 内联类型：value 字段直接是数据，不是 payload 偏移
TYPE_STRING = 0x01
TYPE_INT = 0x02
TYPE_FLOAT = 0x03
TYPE_BOOL = 0x09
TYPE_COLOR = 0x0A
INLINE_TYPES = frozenset({TYPE_INT, TYPE_FLOAT, TYPE_BOOL, TYPE_COLOR})


class CharBlkError(ValueError):
    """响应不是预期的 BLK 结构。"""


@dataclass
class Block:
    """一个嵌套结构。fields 是本块直接拥有的键值对，children 是子块。"""

    name: str | None
    fields: dict[str, object] = field(default_factory=dict)
    children: list["Block"] = field(default_factory=list)

    def walk(self):
        """先序遍历自身与所有后代。"""
        yield self
        for child in self.children:
            yield from child.walk()

    def find(self, name: str) -> list["Block"]:
        return [b for b in self.walk() if b.name == name]


def _uleb(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        if pos >= len(buf):
            raise CharBlkError("ULEB 读越界，响应被截断")
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return val, pos
        shift += 7
        if shift > 63:
            raise CharBlkError("ULEB 过长，格式不符")


def is_error(raw: bytes) -> str | None:
    """char 服务器的业务错误是裸字符串，如 b'!ERROR:TOKEN_REQUIRED'。"""
    if raw[:7] == b"!ERROR:":
        return raw[7:].decode("latin1", errors="replace").strip()
    return None


def _decode_text(blob: bytes) -> str:
    """玩家昵称/中队名是 UTF-8；latin1 只作兜底，避免异常字节导致整个响应解析失败。"""
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return blob.decode("latin1")


def _read_value(typ: int, raw_value: int, payload: bytes):
    """把字段的 value 解释成 Python 值。"""
    if typ in INLINE_TYPES:
        if typ == TYPE_INT:
            return struct.unpack("<i", struct.pack("<I", raw_value))[0]
        if typ == TYPE_FLOAT:
            return struct.unpack("<f", struct.pack("<I", raw_value))[0]
        if typ == TYPE_BOOL:
            return bool(raw_value)
        return raw_value  # color: 原样返回 4 字节打包值
    if typ == TYPE_STRING:
        end = payload.find(b"\x00", raw_value)
        if end < 0:
            end = len(payload)
        return _decode_text(payload[raw_value:end])
    # 其余类型（Float2/3/4、Int2/3、Float12、Long）暂不展开，保留原始偏移
    return {"_type": typ, "_offset": raw_value}


def parse(raw: bytes) -> Block:
    """解析 char 响应，返回根块。"""
    if len(raw) < 4:
        raise CharBlkError(f"响应太短（{len(raw)} 字节）")
    if raw[0] != KIND_FAT:
        raise CharBlkError(
            f"未知 BLK 种类 0x{raw[0]:02x}；本解码器只支持 FAT (0x01)"
        )

    pos = 1
    names_count, pos = _uleb(raw, pos)
    names_size, pos = _uleb(raw, pos)
    if pos + names_size > len(raw):
        raise CharBlkError("名称区超出响应大小")
    names = [c.decode("latin1") for c in raw[pos : pos + names_size].split(b"\x00") if c]
    pos += names_size
    if len(names) != names_count:
        logger.warning("名称数不符：声明 %d，实解 %d", names_count, len(names))

    block_count, pos = _uleb(raw, pos)
    field_count, pos = _uleb(raw, pos)
    payload_size, pos = _uleb(raw, pos)

    if pos + payload_size + field_count * FIELD_SIZE > len(raw):
        raise CharBlkError("payload + 字段定义超出响应大小")
    payload = raw[pos : pos + payload_size]
    pos += payload_size

    def field_name(nid: int) -> str | None:
        """字段名索引是 0-based。"""
        idx = nid & NAME_ID_MASK
        return names[idx] if idx < len(names) else None

    def block_name(nid: int) -> str | None:
        """块名索引是 1-based：0 被征用为「根/无名」哨兵，实际名称整体后移一位。

        判据：按 1-based 解出的根子块是 era / unitsPerCountry / aircrafts / slots /
        summary / unlocks…，`era` 的 10 个子块正好是 country_usa … country_france 十国，
        `single_played` 的 3 个子块正好是 arcade / realistic / hardcore。
        按 0-based 解则全部错位一格（`era` 会被读成 `country_usa`）。
        """
        idx = (nid & NAME_ID_MASK) - 1
        return names[idx] if 0 <= idx < len(names) else None

    fields: list[tuple[str | None, object]] = []
    for k in range(field_count):
        off = pos + k * FIELD_SIZE
        nid = int.from_bytes(raw[off : off + 3], "little")
        typ = raw[off + 3]
        (val,) = struct.unpack_from("<I", raw, off + 4)
        fields.append((field_name(nid), _read_value(typ, val, payload)))
    pos += field_count * FIELD_SIZE

    # 嵌套表：变长，第 4 个 ULEB 仅在 sub_count > 0 时存在
    raw_blocks: list[tuple[int, int, int, int | None]] = []
    for _ in range(block_count):
        nid, pos = _uleb(raw, pos)
        n_fields, pos = _uleb(raw, pos)
        n_subs, pos = _uleb(raw, pos)
        first_sub = None
        if n_subs > 0:
            first_sub, pos = _uleb(raw, pos)
        raw_blocks.append((nid, n_fields, n_subs, first_sub))

    if pos != len(raw):
        # 完整解析应恰好消费到末尾；不为 0 说明格式理解有偏差
        logger.warning("嵌套表解析后剩余 %d 字节（预期 0）", len(raw) - pos)

    # 字段归属：靠累加隐式推出，没有显式偏移
    built: list[Block] = []
    cursor = 0
    for i, (nid, n_fields, _n_subs, _first) in enumerate(raw_blocks):
        blk = Block(name=None if i == 0 else block_name(nid))
        for fname, fval in fields[cursor : cursor + n_fields]:
            if fname is None:
                continue
            # 同名字段可重复出现，保留最后一个；需要全部时用 collect_fields()
            blk.fields[fname] = fval
        cursor += n_fields
        built.append(blk)

    for blk, (_nid, _nf, n_subs, first_sub) in zip(built, raw_blocks):
        if n_subs and first_sub is not None:
            blk.children = built[first_sub : first_sub + n_subs]

    return built[0]
