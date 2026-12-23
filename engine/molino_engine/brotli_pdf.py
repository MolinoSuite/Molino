"""PDF comprimidos con Brotli, reescritos sin Brotli antes de que MuPDF los lea.

El MuPDF de Molino PDF (1.28.2) trae un descompresor Brotli con un fallo de
escritura fuera de limites (CVE-2026-111497, ver brotli_guard.py): MuPDF no debe
descomprimir nunca un flujo Brotli. En vez de dejar sin abrir esos PDF, aqui se
reescriben:

* los lee pyHanko, en Python puro (nada del codigo de MuPDF), con el
  descompresor oficial de Brotli en la version que corrige ese fallo
  (``brotli`` 1.2.1, fijada en requirements.in);
* lo que sale de cada flujo y de todo el documento tiene un maximo (bombas de
  descompresion), y un flujo cortado o con basura es un archivo danado;
* cada flujo con Brotli se vuelve a comprimir con Flate. Sus parametros
  (/DecodeParms: el predictor y lo demas) significan lo mismo con los dos
  filtros, asi que se dejan como estan;
* el PDF que sale no lleva flujos de objetos ni de referencias, y cada
  /Filter va escrito tal cual (nunca en otro objeto): el motor lo vuelve a
  revisar con brotli_guard antes de abrirlo, tambien las imagenes escritas
  dentro de los contenidos (``BI ... ID``), ya descomprimidos del todo.

Se ejecuta en el proceso auxiliar de conversion (convertworker.py, con el tipo
"brotli"), aislado y con tiempo y memoria limitados, como las demas
conversiones.

No se reescriben (y no se abren):

* los PDF con contrasena: habria que quitarsela para reescribirlos;
* los firmados: reescritos, sus firmas dejarian de cuadrar y parecerian
  alteradas.
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import brotli
from pyhanko.pdf_utils import filters, generic
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.pdf_utils.writer import copy_into_new_writer


class RewriteError(Exception):
    """Por que no se ha reescrito: "big", "damaged", "signed" o "locked".

    Los mismos motivos que ``documents.ConversionError`` (convertworker.py los pasa
    al motor por el codigo de salida). Va aparte para no cargar MuPDF aqui.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


BROTLI = frozenset({"/BrotliDecode", "/Br"})
MAX_STREAM_BYTES = 256 * 1024**2  # lo que puede dar un flujo descomprimido
MAX_TOTAL_BYTES = 1024**3  # y todos juntos (tambien los de objetos y referencias)
# Lo que puede ocupar lo reescrito: Flate no llega a comprimir tanto como
# Brotli (su ventana es mucho menor), pero en un PDF normal la diferencia es
# pequena. Una bomba de pocos MB no debe convertirse en un PDF de 1 GB.
GROWTH = 8
MAX_GROWTH_EXTRA = 64 * 1024**2
MAX_PREDICTED_BYTES = 64 * 1024**2  # tablas y flujos de objetos con predictor (nunca son tan grandes)
_STEP = 1024**2  # lo que se descomprime de una vez, para cortar a tiempo
_TRAILING = b"\x00\t\n\x0c\r "

class _Budget:
    """Lo que aun se puede descomprimir en este documento."""

    def __init__(self) -> None:
        self.left = MAX_TOTAL_BYTES
        self.out_left = MAX_GROWTH_EXTRA

    def write(self, size: int) -> None:
        """Lo que se va escribiendo reescrito (ver ``GROWTH``)."""
        self.out_left -= size
        if self.out_left < 0:
            raise RewriteError("big")

    def take(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise RewriteError("big")


_budget = _Budget()


def decompress(data: bytes) -> bytes:
    """Un flujo Brotli completo, sin pasar del maximo por flujo ni de lo que queda del documento."""
    limit = min(MAX_STREAM_BYTES, _budget.left)
    try:
        return _decompress(data, limit)
    except brotli.error:
        # Hay programas que cuentan en /Length el salto de linea de antes de
        # "endstream": lo que sobra tras el final, si es solo eso, no es dano.
        stripped = data.rstrip(_TRAILING)
        if stripped == data:
            raise RewriteError("damaged") from None
        try:
            return _decompress(stripped, limit)
        except brotli.error:
            raise RewriteError("damaged") from None


def _decompress(data: bytes, limit: int) -> bytes:
    # Por trozos: output_buffer_limit es orientativo (cada trozo puede pasarlo
    # un poco), pero lo que se guarda nunca crece mas alla del maximo y un trozo.
    decoder = brotli.Decompressor()
    out = bytearray()
    chunk = decoder.process(data, output_buffer_limit=_STEP)
    while True:
        out += chunk
        if len(out) > limit:
            raise RewriteError("big")
        if decoder.is_finished():
            _budget.take(len(out))
            return bytes(out)
        chunk = decoder.process(b"", output_buffer_limit=_STEP)
        if not chunk and not decoder.is_finished():
            raise RewriteError("damaged")  # el flujo se acaba antes de tiempo


def _inflate(data: bytes) -> bytes:
    """Un flujo Flate, con los mismos maximos (un flujo cortado se lee hasta donde llega, como hace MuPDF)."""
    limit = min(MAX_STREAM_BYTES, _budget.left)
    decoder = zlib.decompressobj()
    try:
        out = decoder.decompress(data, limit + 1)
        if len(out) > limit or decoder.unconsumed_tail:
            raise RewriteError("big")
        out += decoder.flush()
    except zlib.error:
        raise RewriteError("damaged") from None
    if len(out) > limit:
        raise RewriteError("big")
    _budget.take(len(out))
    return out


def _parameter(params: Any, key: str, default: int, low: int, high: int) -> int:
    value = params.get(key, default)
    if isinstance(value, generic.IndirectObject):
        value = value.get_object()
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise RewriteError("damaged")
    return int(value)


def unpredict(data: bytes, params: Any) -> bytes:
    """Deshace el predictor de /DecodeParms (PNG, todos sus tipos de fila, o TIFF de 8 bits).

    Solo para lo que lee pyHanko (flujos de referencias y de objetos): el suyo
    deja a cero las filas sin filtro y no conoce los tipos 3 y 4. Las imagenes
    no pasan por aqui (conservan su predictor, que aplica MuPDF).
    """
    if isinstance(params, generic.IndirectObject):
        params = params.get_object()
    if isinstance(params, generic.ArrayObject):
        params = params[0].get_object() if len(params) else None
    if not isinstance(params, generic.DictionaryObject):
        return data
    predictor = _parameter(params, "/Predictor", 1, 1, 15)
    if predictor == 1:
        return data
    colors = _parameter(params, "/Colors", 1, 1, 32)
    bits = _parameter(params, "/BitsPerComponent", 8, 1, 16)
    columns = _parameter(params, "/Columns", 1, 1, 1 << 24)
    if bits not in (1, 2, 4, 8, 16):
        raise RewriteError("damaged")
    if not data:
        return data
    if len(data) > MAX_PREDICTED_BYTES:
        raise RewriteError("big")
    stride = (colors * bits * columns + 7) // 8
    if stride + 1 > len(data) and predictor >= 10:
        raise RewriteError("damaged")  # ni una fila entera
    bpp = max(1, colors * bits // 8)
    if predictor == 2:
        if bits != 8:
            raise RewriteError("damaged")
        out = bytearray(data)
        for start in range(0, len(out), stride):
            for i in range(start + colors, min(start + stride, len(out))):
                out[i] = (out[i] + out[i - colors]) & 0xFF
        return bytes(out)
    if predictor < 10:
        raise RewriteError("damaged")
    width = stride + 1
    if len(data) % width:
        raise RewriteError("damaged")
    out = bytearray()
    previous = bytearray(stride)
    for start in range(0, len(data), width):
        kind, row = data[start], bytearray(data[start + 1 : start + width])
        if kind == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif kind == 2:
            for i in range(stride):
                row[i] = (row[i] + previous[i]) & 0xFF
        elif kind == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif kind == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = previous[i]
                c = previous[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                row[i] = (row[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        elif kind != 0:
            raise RewriteError("damaged")
        out += row
        previous = row
    return bytes(out)


class _BrotliDecode(filters.Decoder):
    """El filtro /BrotliDecode (y /Br) para el lector de pyHanko: flujos de objetos y de referencias."""

    def decode(self, data: bytes, decode_params: Any) -> bytes:
        return unpredict(decompress(bytes(data)), decode_params)

    def encode(self, data: bytes, decode_params: Any) -> bytes:
        raise NotImplementedError  # nunca se escribe Brotli


class _FlateDecode(filters.Decoder):
    """Flate para el lector de pyHanko, con maximos y con el predictor completo (``unpredict``)."""

    def decode(self, data: bytes, decode_params: Any) -> bytes:
        return unpredict(_inflate(bytes(data)), decode_params)

    def encode(self, data: bytes, decode_params: Any) -> bytes:
        return zlib.compress(data)


@contextmanager
def _decoders() -> Iterator[None]:
    """Los filtros de arriba, solo mientras se lee (pyHanko los guarda en un diccionario global)."""
    saved = dict(filters.DECODERS)
    filters.DECODERS.update({"/BrotliDecode": _BrotliDecode, "/Br": _BrotliDecode, "/FlateDecode": _FlateDecode, "/Fl": _FlateDecode})
    try:
        yield
    finally:
        filters.DECODERS.clear()
        filters.DECODERS.update(saved)


def _names(value: Any) -> list[str]:
    if isinstance(value, generic.NameObject):
        return [str(value)]
    if isinstance(value, generic.ArrayObject):
        return [str(item) for item in value]
    return []


def _mentions(fh: Any, word: bytes) -> bool:
    """Si el archivo abierto ``fh`` contiene ``word`` (por trozos, con solape)."""
    tail = b""
    try:
        while chunk := fh.read(8 * 1024 * 1024):
            if word in tail + chunk:
                return True
            tail = chunk[-len(word) :]
        return False
    finally:
        fh.seek(0)


def _direct(value: Any) -> Any:
    """El valor tal cual, sin referencias a otros objetos (tampoco dentro de una lista)."""
    if isinstance(value, generic.IndirectObject):
        value = value.get_object()
    if isinstance(value, generic.ArrayObject):
        return generic.ArrayObject(_direct(item) for item in value)
    return value


def _rewrite_stream(stream: generic.StreamObject) -> generic.StreamObject:
    """El mismo flujo, con Flate donde llevaba Brotli (o tal cual si no lo llevaba).

    Los filtros, como los lee MuPDF: /Filter o, si falta, /F; y sus parametros,
    /DecodeParms o, si falta, /DP. Se escriben siempre como /Filter y
    /DecodeParms, tal cual (sin referencias a otros objetos)."""
    filters = _direct(stream.raw_get("/Filter") if "/Filter" in stream else stream.raw_get("/F") if "/F" in stream else None)
    params = _direct(stream.raw_get("/DecodeParms") if "/DecodeParms" in stream else stream.raw_get("/DP") if "/DP" in stream else None)
    for key in ("/Filter", "/F", "/DecodeParms", "/DP"):
        stream.pop(key, None)
    if isinstance(filters, (generic.NameObject, generic.ArrayObject)):
        stream[generic.NameObject("/Filter")] = filters
    if params is not None and not isinstance(params, generic.NullObject):
        stream[generic.NameObject("/DecodeParms")] = params
    names = _names(filters)
    if not BROTLI & set(names):
        return stream
    # Brotli solo como el primer filtro (el ultimo con que se comprimio): asi
    # basta con cambiar esa capa. Otra combinacion no la escribe nadie.
    if names[0] not in BROTLI or BROTLI & set(names[1:]):
        raise RewriteError("damaged")
    plain = decompress(stream.encoded_data)
    entries = {key: value for key, value in stream.items() if key != "/Length"}
    flate = generic.NameObject("/FlateDecode")
    rest = list(filters)[1:] if isinstance(filters, generic.ArrayObject) else []
    entries[generic.NameObject("/Filter")] = generic.ArrayObject([flate, *rest]) if rest else flate
    encoded = zlib.compress(plain, 6)
    _budget.write(len(encoded))
    return generic.StreamObject(entries, encoded_data=encoded)


def rewrite(source: Path) -> bytes:
    """El PDF ``source`` sin flujos Brotli, listo para MuPDF; o ``RewriteError``."""
    _budget.left = MAX_TOTAL_BYTES
    try:
        _budget.out_left = GROWTH * source.stat().st_size + MAX_GROWTH_EXTRA
        with _decoders(), open(source, "rb") as fh:
            # Firmado: las firmas del formulario y, por si alguna no esta en el,
            # cualquier diccionario de firma a la vista (su /ByteRange).
            byte_range = _mentions(fh, b"/ByteRange")
            try:
                reader = PdfFileReader(fh, strict=False)
            except Exception:
                if byte_range:
                    raise RewriteError("signed") from None
                raise
            if reader.encrypted:  # (pyHanko pone a los cifrados un codigo de integridad con /ByteRange)
                raise RewriteError("locked")
            if byte_range or reader.embedded_signatures:
                raise RewriteError("signed")
            writer = copy_into_new_writer(reader)
            for key, value in list(writer.objects.items()):
                if isinstance(value, generic.StreamObject):
                    writer.objects[key] = _rewrite_stream(value)
            # Un /Filter guardado en otro objeto ya va escrito en su flujo: ese
            # objeto, suelto, solo dejaria el nombre de Brotli a la vista.
            for key, value in list(writer.objects.items()):
                if BROTLI & set(_names(value)):
                    writer.objects[key] = generic.NullObject()
            out = io.BytesIO()
            writer.write(out)
    except RewriteError:
        raise
    except (MemoryError, RecursionError):
        raise RewriteError("big") from None
    except Exception:  # noqa: BLE001 - cualquier otro fallo al leerlo: danado
        raise RewriteError("damaged") from None
    return out.getvalue()
