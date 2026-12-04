"""Lo que ve x2t en un archivo OLE: Word, Excel y PowerPoint antiguos, y los cifrados.

x2t (el conversor de ONLYOFFICE 10.0) mira antes que nada si el archivo es un OLE
(Common/OfficeFileFormatChecker2.cpp, ``isOfficeFile``): lo abre con POLE
(Common/3dParty/pole/pole.cpp) y, por los flujos que lleve, lo lee como Word,
Excel o PowerPoint antiguos, como un documento cifrado... o como otras cosas: una
pagina web dentro del flujo de Word (con su lector de paginas), un paquete
incrustado, un proyecto de macros o el unico flujo que tenga, sea lo que sea.

``kind`` repite lo que hace POLE al abrirlo y al buscar y leer esos flujos, y lo
que concluye x2t con ellos. Solo con un OLE sin rarezas: tablas, directorio y
flujos dentro del archivo, cadenas que acaban donde deben, sin ciclos, sin
punteros fuera de sitio y sin nombres repetidos. Con cualquier rareza, None: no
se sabe que veria x2t (POLE las pasa por alto a su manera y a veces lee memoria
sin inicializar).
"""

from __future__ import annotations

import os
import struct
import sys
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Lo que concluye x2t.
DOC = "doc"  # Word 97-2003
XLS = "xls"  # Excel 97-2003
PPT = "ppt"  # PowerPoint 97-2003
ENCRYPTED = "encrypted"  # con contrasena (ECMA-376): dentro, un Word, Excel o PowerPoint moderno
OTHER = "other"  # cualquier otra cosa

_END = 0xFFFFFFFE  # fin de una cadena de sectores
_NONE = 0xFFFFFFFF  # sin hermano o sin hijo (DirTree::End)
_THRESHOLD = 4096  # los flujos mas pequenos van en el miniflujo
_MINI = 64  # tamano de los minisectores
_WORD_MARKS = (b"\xec\xa5", b"\xdc\xa5", b"\xdb\xa5")  # Word 97-2003, 95 y 2.0
_WORKBOOK = ("Workbook", "Book", "WORKBOOK", "BOOK", "book")  # en este orden
MAX_ENTRIES = 100_000  # entradas del directorio (un documento normal tiene decenas)
MAX_COMPOBJ = 1024**2
MAX_TABLE = 64 * 1024**2  # cada tabla de sectores (la de un OLE de 1 GB ocupa 8 MB)


class _Bad(Exception):
    """Un OLE con rarezas: no se sabe que veria POLE."""


@dataclass(frozen=True)
class _Entry:
    name: str
    kind: int  # 1, carpeta; 2, flujo; 5, raiz
    prev: int
    next: int
    child: int
    start: int
    size: int


def _u16(data: bytes, at: int) -> int:
    return int(struct.unpack_from("<H", data, at)[0])


def _u32(data: bytes, at: int) -> int:
    return int(struct.unpack_from("<I", data, at)[0])


def _table(data: bytes) -> array[int]:
    table = array("I")
    if table.itemsize != 4:  # pragma: no cover - en las plataformas de Molino es 4
        raise _Bad
    table.frombytes(data)
    if sys.byteorder != "little":  # pragma: no cover
        table.byteswap()
    return table


class _Storage:
    """Un OLE abierto como lo abre POLE (``StorageIO::load``), sin pasar por alto nada."""

    def __init__(self, fh: BinaryIO, size: int) -> None:
        self._fh = fh
        self._size = size
        header = self._read(0, 512)
        if len(header) != 512 or header[:8] != MAGIC:
            raise _Bad
        b_shift, s_shift = _u16(header, 0x1E), _u16(header, 0x20)
        num_bat, dirent_start = _u32(header, 0x2C), _u32(header, 0x30)
        threshold = _u32(header, 0x38) or _THRESHOLD  # POLE: 0 es 4096
        sbat_start, mbat_start, num_mbat = _u32(header, 0x3C), _u32(header, 0x44), _u32(header, 0x48)
        # Lo que POLE da por bueno (Header::valid) y, de eso, los tamanos de siempre.
        if threshold != _THRESHOLD or num_bat == 0 or (num_bat < 109 and num_mbat != 0):
            raise _Bad
        if (b_shift, s_shift) not in ((9, 6), (12, 6)):
            raise _Bad
        self._bs = bs = 1 << b_shift
        self._sectors = max(size // bs - 1, 0)  # sectores completos tras la cabecera
        per = bs // 4
        if num_bat > self._sectors or num_bat * bs > MAX_TABLE:  # mas tabla que archivo, o enorme
            raise _Bad
        # Los sectores de la tabla: 109 en la cabecera y el resto en la cadena DIFAT,
        # leida como POLE (StorageIO::getbbatBlocks): per - 1 por sector y el siguiente.
        blocks = [0] * num_bat
        for i in range(min(109, num_bat)):
            blocks[i] = _u32(header, 0x4C + 4 * i)
        meta: set[int] = set()
        if num_bat > 109:
            if num_mbat != -(-(num_bat - 109) // (per - 1)):
                raise _Bad
            k, sector = 109, mbat_start
            for r in range(num_mbat):
                if r:
                    k -= 1
                    sector = blocks[k]
                if sector in meta:
                    raise _Bad
                meta.add(sector)
                data = self._sector(sector)
                for s in range(per):
                    if k >= num_bat:
                        break
                    blocks[k] = _u32(data, 4 * s)
                    k += 1
            if k != num_bat:
                raise _Bad
        if len(set(blocks)) != len(blocks) or meta & set(blocks):
            raise _Bad
        self._fat = _table(b"".join(self._sector(b) for b in blocks))
        # La minitabla, el directorio y el miniflujo (lo que dice la raiz).
        minifat = self._follow(self._fat, sbat_start)
        if len(minifat) * bs > MAX_TABLE:
            raise _Bad
        self._minifat = _table(b"".join(self._sector(b) for b in minifat))
        directory = self._follow(self._fat, dirent_start)
        if not directory:
            raise _Bad  # POLE no lo abre: x2t seguiria mirando otras cosas
        if len(directory) * bs // 128 > MAX_ENTRIES:
            raise _Bad
        self._dir = b"".join(self._sector(b) for b in directory)
        self._count = len(self._dir) // 128
        self._ministream = self._follow(self._fat, _u32(self._dir, 0x74))
        for sector in self._ministream:
            self._sector(sector)
        self._all_streams: list[_Entry] = []
        self._root = self._check_tree()
        self._check_streams([*blocks, *meta, *minifat, *directory, *self._ministream])

    # ------------------------------------------------------------ lectura

    def _read(self, at: int, length: int) -> bytes:
        self._fh.seek(at)
        return self._fh.read(length)

    def _sector(self, number: int) -> bytes:
        """Un sector entero, dentro del archivo (POLE leeria memoria sin inicializar)."""
        if number >= self._sectors:
            raise _Bad
        data = self._read((number + 1) * self._bs, self._bs)
        if len(data) != self._bs:
            raise _Bad
        return data

    def _follow(self, table: array[int], start: int) -> list[int]:
        """La cadena desde ``start`` (AllocTable::follow), que tiene que acabar en su fin.

        POLE corta sin decir nada ante un ciclo o un numero fuera de la tabla."""
        if start >= len(table):
            return []
        chain = [start]
        seen = {start}
        while True:
            following = table[chain[-1]]
            if following == _END:
                return chain
            if following >= len(table) or following in seen:
                raise _Bad
            seen.add(following)
            chain.append(following)

    # ------------------------------------------------------------ directorio

    def _entry(self, index: int) -> _Entry:
        at = index * 128
        data = self._dir
        name_len = min(_u16(data, at + 0x40), 64)
        units: tuple[int, ...] = ()
        if name_len > 1:
            units = struct.unpack_from(f"<{name_len // 2 - 1}H", data, at)
            # Sin ceros ni sustitutos: en Linux, x2t los pasa a UTF-32 y podrian cambiar.
            if any(u == 0 or 0xD800 <= u <= 0xDFFF for u in units):
                raise _Bad
            if units and units[0] < 32:  # POLE quita el primero si no se imprime (\x01Ole, \x05...)
                units = units[1:]
        elif index:
            raise _Bad  # sin nombre: POLE la da por no valida
        return _Entry(
            "".join(map(chr, units)),
            data[at + 0x42],
            _u32(data, at + 0x44),
            _u32(data, at + 0x48),
            _u32(data, at + 0x4C),
            _u32(data, at + 0x74),
            _u32(data, at + 0x78),
        )

    def _check_tree(self) -> dict[str, _Entry]:
        """Todo el arbol, desde la raiz: sin ciclos, sin entradas compartidas ni
        punteros fuera de sitio y sin nombres repetidos en una carpeta (ni con
        otras mayusculas). Asi, POLE encuentra cada nombre (DirTree::entry,
        primero como arbol de busqueda y luego recorriendolo) donde esta."""
        root = self._entry(0)
        if root.kind != 5:
            raise _Bad
        seen = {0}
        top: dict[str, _Entry] = {}
        folders = [(root, top)]
        while folders:
            folder, names = folders.pop()
            folded: set[str] = set()
            pending = [] if folder.child == _NONE else [folder.child]
            while pending:
                index = pending.pop()
                if not 0 < index < self._count or index in seen:
                    raise _Bad
                seen.add(index)
                entry = self._entry(index)
                if entry.kind not in (1, 2) or entry.name.casefold() in folded:
                    raise _Bad
                folded.add(entry.name.casefold())
                names[entry.name] = entry
                pending.extend(p for p in (entry.prev, entry.next) if p != _NONE)
                if entry.kind == 1:
                    folders.append((entry, {}))
                elif entry.child != _NONE:
                    raise _Bad
                else:
                    self._all_streams.append(entry)
        return top

    def _stream(self, name: str) -> _Entry | None:
        """El flujo ``name`` de la raiz, si lo hay (POLE::Stream sin fail())."""
        entry = self._root.get(name)
        return entry if entry is not None and entry.kind == 2 else None

    def _layout(self, entry: _Entry) -> tuple[list[int], list[int]]:
        """Su cadena (StreamIO) y donde esta cada trozo en el archivo: todo el flujo
        dentro, o POLE leeria menos, o memoria sin inicializar."""
        if entry.size == 0:
            return [], []
        if entry.size >= _THRESHOLD:
            chain, unit = self._follow(self._fat, entry.start), self._bs
        else:
            chain, unit = self._follow(self._minifat, entry.start), _MINI
        if len(chain) * unit < entry.size:
            raise _Bad
        places = []
        for number, block in enumerate(chain[: -(-entry.size // unit)]):
            if unit == self._bs:
                at = (block + 1) * self._bs
            else:
                pos = block * _MINI
                if pos // self._bs >= len(self._ministream):
                    raise _Bad
                at = (self._ministream[pos // self._bs] + 1) * self._bs + pos % self._bs
            if at + min(unit, entry.size - number * unit) > self._size:
                raise _Bad
            places.append(at)
        return chain, places

    def _check_streams(self, system: list[int]) -> None:
        """Todos los flujos bien colocados y sin compartir sectores entre ellos ni
        con las tablas, el directorio y el miniflujo (``system``)."""
        used = set(system)
        if len(used) != len(system):
            raise _Bad
        used_mini: set[int] = set()
        for entry in self._all_streams:
            chain, _places = self._layout(entry)
            taken = used if entry.size >= _THRESHOLD else used_mini
            if taken.intersection(chain):
                raise _Bad
            taken.update(chain)

    def _bytes(self, entry: _Entry | None, length: int) -> bytes:
        """Sus primeros ``length`` bytes, como StreamIO::read."""
        if entry is None or entry.size == 0 or length == 0:
            return b""
        want = min(length, entry.size)
        unit = self._bs if entry.size >= _THRESHOLD else _MINI
        out = bytearray()
        for at in self._layout(entry)[1]:
            if len(out) >= want:
                break
            take = min(unit, want - len(out))
            piece = self._read(at, take)
            if len(piece) != take:
                raise _Bad
            out += piece
        return bytes(out)

    # ------------------------------------------------------------ lo que concluye x2t

    def kind(self) -> str:
        """COfficeFileFormatChecker::isOfficeFile, paso a paso (lo que no es Word,
        Excel, PowerPoint o cifrado, ``OTHER``)."""
        found = self._ole_object()
        if found is not None:
            return found
        word = self._bytes(self._stream("WordDocument"), 64)
        if word and not self._has_children("DataSpaces"):
            return DOC if word[:2] in _WORD_MARKS else OTHER  # si no, una pagina web o nada
        if self._is_xls():
            return XLS
        if self._bytes(self._stream("PowerPoint Document"), 10):
            return PPT
        if "EncryptionInfo" in self._root:
            return ENCRYPTED
        return OTHER  # cifrados de otro tipo, macros sueltas, un solo flujo, HWP...

    def _has_children(self, name: str) -> bool:
        entry = self._root.get(name)
        return entry is not None and entry.kind != 2 and entry.child != _NONE

    def _is_xls(self) -> bool:
        return any(self._bytes(self._stream(name), 10) for name in _WORKBOOK)

    def _ole_object(self) -> str | None:
        """isOleObjectFile: un objeto OLE (con su flujo \\x01Ole). None si no lo es."""
        if self._stream("Ole") is None:
            return None
        comp = self._stream("CompObj")
        if comp is None or comp.size < 28:
            return OTHER if self._stream("LinkInfo") is not None else None
        if comp.size > MAX_COMPOBJ:
            raise _Bad
        data = self._bytes(comp, comp.size)
        user = program = b""
        at = 28
        if _left(data, at) > 4:
            user, at = _ole_string(data, at, _left(data, at))
            if _left(data, at) > 4:
                _clipboard, at = _ole_string(data, at, _left(data, at))
                if _left(data, at) > 4:
                    program, at = _ole_string(data, at, _left(data, at))
        if self._stream("Package") is not None:
            return OTHER  # un paquete incrustado: x2t lo saca y lo convierte, sea lo que sea
        if b"Excel" in program or b"Excel" in user:
            return XLS if self._is_xls() else OTHER
        if b"Word" in program or b"Word" in user:
            word = self._bytes(self._stream("WordDocument"), 64)
            if word and not self._has_children("DataSpaces") and word[:2] in _WORD_MARKS:
                return DOC
            return OTHER
        if b"PowerPoint" in program or b"PowerPoint" in user:
            return PPT if self._bytes(self._stream("PowerPoint Document"), 10) else OTHER
        return OTHER


def _left(data: bytes, at: int) -> int:
    """``(unsigned int)(size - tell())``: si ya se paso del final, ni se sabe."""
    if at > len(data):
        raise _Bad
    return len(data) - at


def _ole_string(data: bytes, at: int, max_size: int) -> tuple[bytes, int]:
    """ReadStringFromOle: una cadena con su longitud delante; devuelve la cadena y la posicion."""
    head = data[at : at + 4]
    at += len(head)
    if len(head) != 4:
        return b"", at
    count = _u32(head, 0)
    result = b""
    if count > max_size:
        # Demasiado larga: x2t busca un cero en lo que lee (y, si no lo hay, en lo que no).
        available = data[at : at + max_size]
        zero = available.find(b"\x00")
        if zero < 0:
            raise _Bad
        at = at + zero - 1
    elif count > 0:
        result = data[at : at + count]
        at += len(result)
    return result, at + 2


def kind(path: Path) -> str | None:
    """Lo que leeria x2t de ``path`` si empieza como un OLE (DOC, XLS, PPT,
    ENCRYPTED u OTHER); None si tiene rarezas o POLE no lo abriria."""
    try:
        with open(path, "rb") as fh:
            return _Storage(fh, os.fstat(fh.fileno()).st_size).kind()
    except (_Bad, OSError, struct.error, ValueError, OverflowError, IndexError, MemoryError):
        return None
