"""Undo the PKWARE Data Compression Library's "implode", which Multisim packs its files with."""

from __future__ import annotations


def _table(lengths: list[int]) -> dict[tuple[int, int], int]:
    """(bits, code) -> symbol, from code lengths packed as length + 16 * (repeats - 1)."""
    every = [b & 15 for b in lengths for _ in range((b >> 4) + 1)]
    out, code = {}, 0
    for bits in range(1, 14):
        for symbol, n in enumerate(every):
            if n == bits:
                out[bits, code] = symbol
                code += 1
        code <<= 1
    return out


_LITERAL = _table([
    11, 124, 8, 7, 28, 7, 188, 13, 76, 4, 10, 8, 12, 10, 12, 10, 8, 23, 8, 9, 7, 6, 7, 8, 7, 6, 55, 8, 23, 24, 12, 11,
    7, 9, 11, 12, 6, 7, 22, 5, 7, 24, 6, 11, 9, 6, 7, 22, 7, 11, 38, 7, 9, 8, 25, 11, 8, 11, 9, 12, 8, 12, 5, 38, 5,
    38, 5, 11, 7, 5, 6, 21, 6, 10, 53, 8, 7, 24, 10, 27, 44, 253, 253, 253, 252, 252, 252, 13, 12, 45, 12, 45, 12, 61,
    12, 45, 44, 173])
_LENGTH = _table([2, 35, 36, 53, 38, 23])
_DISTANCE = _table([2, 20, 53, 230, 247, 151, 248])
_BASE = (3, 2, 4, 5, 6, 7, 8, 9, 10, 12, 16, 24, 40, 72, 136, 264)
_EXTRA = (0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8)
END = 519


def explode(data: bytes, start: int = 0) -> tuple[bytes, int]:
    """The unpacked bytes of the stream at `start`, and where it ends. ValueError when there is none."""
    if start + 4 > len(data) or data[start] > 1 or not 4 <= data[start + 1] <= 6:
        raise ValueError("no imploded data here")
    coded, low = data[start], data[start + 1]
    at, have, held = start + 2, 0, 0
    out = bytearray()

    def bits(n: int) -> int:
        nonlocal at, have, held
        while have < n:
            if at >= len(data):
                raise ValueError("the imploded data is cut short")
            held |= data[at] << have
            at += 1
            have += 8
        v = held & (1 << n) - 1
        held >>= n
        have -= n
        return v

    def symbol(table) -> int:
        code = 0
        for n in range(1, 14):
            code = code << 1 | bits(1) ^ 1
            if (n, code) in table:
                return table[n, code]
        raise ValueError("a code that means nothing")

    while True:
        if not bits(1):
            out.append(symbol(_LITERAL) if coded else bits(8))
            continue
        s = symbol(_LENGTH)
        length = _BASE[s] + bits(_EXTRA[s])
        if length == END:
            return bytes(out), at
        shift = 2 if length == 2 else low
        back = (symbol(_DISTANCE) << shift) + bits(shift) + 1
        if back > len(out):
            raise ValueError("a copy from before the start")
        for _ in range(length):
            out.append(out[-back])
