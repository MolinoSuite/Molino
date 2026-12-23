"""Freno a los PDF comprimidos con Brotli (CVE-2026-111497).

El MuPDF de Molino PDF (1.28.2) lleva un descompresor Brotli con un fallo de
escritura fuera de limites, arreglado en Brotli 1.2.1 (MuPDF 1.28.6). Molino PDF no
puede pasar aun a esa version: la PyMuPDF que la trae (2.x) mueve el texto que
queda al censurar (ver requirements.in y PLAN-1.0.md). MuPDF solo usa Brotli
para los flujos con el filtro /BrotliDecode o su abreviatura /Br, un formato
muy reciente, asi que MuPDF nunca descomprime Brotli: un PDF que lo use se
reescribe antes sin Brotli, en un proceso aparte y sin MuPDF (``needs_rewrite`` y
brotli_pdf.py), y lo que no se puede reescribir no se abre (A06:2025,
componentes con fallos conocidos; defensa en profundidad sobre el aislamiento
del motor).

Tres comprobaciones, porque el filtro puede aparecer de tres maneras:

1. ``check_file`` (y ``needs_rewrite``), en los bytes del archivo y antes de
   abrirlo. Los diccionarios de los flujos nunca van comprimidos (tampoco el de
   la tabla de referencias ni el de los flujos de objetos), asi que el nombre
   del filtro esta a la vista. Se reconocen tambien sus escapes
   (``/#42rotliDecode``), y cualquier filtro que no este escrito tal cual: en
   otro objeto (``/Filter 12 0 R``, o ``/F 12 0 R``, la forma corta que tambien
   lee MuPDF), en una lista con referencias, tras un comentario... Su nombre
   podria estar guardado dentro de un flujo comprimido, donde no se ve, y un PDF
   normal no lo escribe asi. Pero tiene que ser seguro, porque esas letras
   tambien salen en otros sitios: /F con una referencia es muy normal fuera de
   los flujos (adjuntos, acciones de los campos...), y en los datos comprimidos
   de un PDF grande salen por casualidad "/Br" y "/F[". Un /F asi solo cuenta
   si puede estar en el diccionario de un flujo, una lista solo si lleva una
   referencia, y el nombre de Brotli solo si MuPDF lo usa como filtro: se mira
   en una copia con el nombre cambiado por otro que no descomprime nada
   (``_only_data``).
2. ``check_document``, ya abierto: el filtro de cada flujo, escrito en el
   propio flujo, antes de cargar nada que este dentro de un flujo de objetos
   (que se descomprimiria antes de mirar el suyo).
3. Tambien en ``check_document``, antes de dibujar nada: una imagen escrita
   dentro de un contenido (``BI ... ID``, con ``/F /Br``) no es un flujo, y solo
   se ve con el contenido descomprimido. Se leen descomprimidos, por trozos,
   todos los contenidos que MuPDF puede interpretar (paginas, formularios,
   tramas, glifos Type3, apariencias de anotaciones, mascaras), y si alguno
   tiene una imagen en linea y nombra el filtro Brotli, el PDF no se abre.

Este freno, y la reescritura, se quitan al pasar a una PyMuPDF con MuPDF 1.28.6
o posterior.
"""

from __future__ import annotations

import logging
import mmap
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pymupdf

from .errors import EngineError
from .i18n import _

# Delimitadores de PDF: donde acaba un nombre (ISO 32000-1, 7.2.2).
log = logging.getLogger("molino.brotli")

_END = rb"(?=[\x00\t\n\x0c\r ()<>\[\]{}/%]|\Z)"


def _name(text: str) -> bytes:
    """Patron de un nombre PDF con cualquiera de sus letras escrita con escape #xx."""
    parts = [b"(?:" + re.escape(ch.encode()) + b"|#(?i:" + f"{ord(ch):02x}".encode() + b"))" for ch in text]
    return b"/" + b"".join(parts)


# Lo que separa dos palabras de PDF: espacios y comentarios (7.2.3 y 7.2.4). Con
# grupos atomicos y repeticiones posesivas: sin vuelta atras, el tiempo es lineal
# aunque el archivo tenga comentarios o huecos enormes.
_WS = rb"[\x00\t\n\x0c\r ]"
_SEP = rb"(?>" + _WS + rb"|%[^\r\n]*+)"
_PLAIN_NAME = rb"/[^\x00\t\n\x0c\r ()<>\[\]{}/%]*+"
_NAMES = rb"\[" + _WS + b"*+(?:" + _PLAIN_NAME + _WS + rb"*+)*+\]"
_NUMBER = rb"[+-]?\d++"
_REFERENCE = _NUMBER + _SEP + b"++" + _NUMBER + _SEP + b"++R" + _END
# MuPDF toma los filtros de /Filter o, si falta, de /F (pdf_dict_geta).
_FILTER = _name("Filter") + _END
_F = _name("F") + _END
_BROTLI_NAME = b"(?:" + _name("BrotliDecode") + b"|" + _name("Br") + b")" + _END

# /F tambien es otras cosas, y con una referencia es muy normal: el archivo de un
# adjunto (/EF << /F 12 0 R >>), la accion de formato de un campo (/AA << /F 12 0 R >>),
# el archivo de un enlace, el primer articulo de un hilo... MuPDF solo lo toma como
# filtro en el diccionario de un flujo, y hay dos formas en que seguro que no lo es:
#
# - Dentro de un diccionario que es el valor de una clave: ``/AA << ... /F 12 0 R``.
#   Ese ``<<`` abre un diccionario dentro de otro (o MuPDF da el objeto por roto y
#   no lo usa), si ``/AA`` no esta en un comentario (``_nested``).
# - Cuando su diccionario acaba en ``>> endobj``: solo es un flujo si lo sigue ``stream``.
#
# En los dos casos, entre medias solo puede haber pares que MuPDF lee igual que
# este patron: nombres, numeros, referencias, true, false, null y listas de eso,
# separados por espacios (sin comentarios, cadenas ni diccionarios). Ojo con
# "numero numero otra-cosa": si no es una referencia, MuPDF se come la palabra
# siguiente (pdf_parse_dict), y por eso aqui no vale.
_PLAIN_REFERENCE = rb"\d++" + _WS + rb"++\d++" + _WS + b"++R" + _END
_PLAIN_NUMBER = rb"[+-]?+(?:\d++(?:\.\d*+)?+|\.\d++)" + _END
_SIMPLE = b"(?>" + _PLAIN_REFERENCE + b"|" + _PLAIN_NUMBER + b"|" + _PLAIN_NAME + b"|(?:true|false|null)" + _END + b")"
_VALUE = b"(?>" + _SIMPLE + rb"|\[(?:" + _WS + b"*+" + _SIMPLE + b")*+" + _WS + rb"*+\])"
_PAIRS = b"(?:" + _WS + b"*+" + _PLAIN_NAME + _WS + b"*+" + _VALUE + b")*+"
_ONLY_PAIRS = re.compile(_PAIRS + _WS + b"*+")
_CLOSED = re.compile(_PAIRS + _WS + b"*+>>" + _WS + b"*+endobj" + _END)
_NEAR = 4096  # hasta donde se busca el << de delante (un diccionario asi es corto)
_REACH = 64 * 1024  # y el final del diccionario, o el principio de la linea
_CHECKS = 100_000  # cuantos /F se miran asi: con mas, se reescribe (mejor de mas que de menos)

# Cuatro busquedas por separado: juntas, Python pierde su atajo (saltar de "/" en
# "/") y tarda diez veces mas.
_BROTLI_RE = re.compile(_BROTLI_NAME)  # el nombre, escrito como sea: ``_only_data`` mira si MuPDF lo usa
# Un /Filter que no sea un nombre o una lista: guardado en otro objeto (donde no
# se ve), tras un comentario, null...
_ODD_FILTER = re.compile(_FILTER + b"(?!" + _WS + b"*+(?:" + _PLAIN_NAME + _END + rb"|\[))")
_F_REFERENCE = re.compile(_F + _SEP + b"*+" + _REFERENCE)  # /F guardado en otro objeto (salvo ``_nested`` y ``_CLOSED``)
# Una lista de filtros que no sea solo de nombres tal cual: cuenta si lleva una
# referencia (``_list_reference``); los nombres ya se ven.
_LISTS = [re.compile(key + _SEP + rb"*+\[(?!" + _WS + b"*+(?:" + _PLAIN_NAME + _WS + rb"*+)*+\])") for key in (_FILTER, _F)]
_ANY_REFERENCE = re.compile(_REFERENCE)
# Donde puede empezar una tabla de referencias (``_xref_regions``): tras cada
# startxref, y en cada /Prev y /XRefStm. Su valor, si esta en otro objeto, no se sabe.
_STARTXREF = re.compile(rb"startxref" + _WS + rb"*+([+-]?\d++)")
_LINKS = [
    re.compile(_name(key) + _END + _SEP + b"*+(?:(?P<ref>" + _REFERENCE + b")|(?P<number>" + _PLAIN_NUMBER + b"))")
    for key in ("Prev", "XRefStm", "Length")
]
_MAX_SECTIONS = 1000
# Lo que se tolera al recorrer un documento: un objeto roto, que MuPDF tampoco
# podra usar despues. No los fallos que pueden no repetirse al dibujar (falta de
# memoria, limites, interrupciones) ni los de Python: con esos no se deja pasar.
_BROKEN = (
    pymupdf.mupdf.FzErrorGeneric,
    pymupdf.mupdf.FzErrorFormat,
    pymupdf.mupdf.FzErrorSyntax,
    pymupdf.mupdf.FzErrorUnsupported,
    pymupdf.mupdf.FzErrorArgument,
    pymupdf.mupdf.FzErrorLibrary,
    pymupdf.mupdf.FzErrorRepaired,
)
_HEADER = re.compile(rb"%PDF-")
_LIST_SPECIAL = re.compile(rb"[()<>\[\]%]")
_STRING_SPECIAL = re.compile(rb"[()\\]")
_EOL = re.compile(rb"[\r\n]")
_BROTLI_FILTERS = {"BrotliDecode", "Br"}
_WHITE = frozenset(b"\x00\t\n\x0c\r ")
_NAME_END = frozenset(b"\x00\t\n\x0c\r ()<>[]{}/%")
# En la copia de ``_only_data``, cada nombre de Brotli pasa a ser este, del mismo largo.
_SENTINEL = "Q~"
_IN_MEMORY = 64 * 1024**2  # copias mas grandes, a un archivo temporal

# Imagen en linea: el operador BI (ni dentro de otra palabra ni como nombre, /BI).
_BEFORE_OPERATOR = frozenset(b"\x00\t\n\x0c\r ()<>[]{}%")
_AFTER_NAME = _NAME_END
_NAMED_BROTLI = re.compile(_BROTLI_NAME)
_READ = 1024 * 1024  # se lee cada contenido descomprimido de este tamano en este
_TAIL = 64  # con este solape (lo que ocupa como mucho el nombre de Brotli con escapes)
MAX_CONTENT_BYTES = 2 * 1024**3  # lo que se lee como mucho, entre todos los contenidos


def refused() -> EngineError:
    return EngineError(
        "unsupported",
        _("Este PDF usa un tipo de compresión (Brotli) que Molino PDF todavía no abre, por seguridad."),
    )


def check_bytes(data: bytes | mmap.mmap) -> None:
    """Rechaza ``data`` si MuPDF podria descomprimir algo con Brotli.

    Un /F con referencia no cuenta si seguro que no esta en el diccionario de
    un flujo (``_nested`` y ``_CLOSED``), ni una lista de filtros sin
    referencias. El nombre de Brotli tampoco, si MuPDF no lo usa como filtro
    (``_only_data``). Lo de "seguro" importa: en los datos comprimidos de un PDF
    grande salen por casualidad "/Br" (una vez cada 270 MB o asi) y "/F[" (cada
    pocos MB), y esos PDF no se podrian abrir nunca, ni reescritos."""
    if _ODD_FILTER.search(data):
        raise refused()
    lines = _Lines(data)
    checks = 0
    for found in _F_REFERENCE.finditer(data):
        checks += 1
        if checks > _CHECKS or b"%" in found.group():
            raise refused()
        if not (_nested(data, found.start(), lines) or _CLOSED.match(data, found.end(), found.end() + _REACH)):
            raise refused()
    for pattern in _LISTS:
        for found in pattern.finditer(data):
            checks += 1
            if checks > _CHECKS or _list_reference(data, found.end()):
                raise refused()
    names = [found.span() for found in _BROTLI_RE.finditer(data)]
    if names and not _only_data(data, names):
        raise refused()


def _list_reference(data: bytes | mmap.mmap, start: int) -> bool:
    """Si la lista que empieza en ``start`` (justo tras su "[") puede llevar una referencia.

    Hasta su "]", como la lee MuPDF: cadenas (con parentesis dentro y "\\"),
    cadenas hexadecimales, comentarios, listas y diccionarios dentro. Ante la
    duda se sigue de largo (asi se mira de mas, nunca de menos), y una lista
    sin final cerca cuenta."""
    limit = min(len(data), start + _REACH)
    nesting = [b"["]
    at = start
    while nesting:
        found = _LIST_SPECIAL.search(data, at, limit)
        if found is None:
            return True
        at = found.end()
        char = found.group()
        if char == b"(":
            at = _string_end(data, at, limit)
            if at < 0:
                return True
        elif char == b"%":
            eol = _EOL.search(data, at, limit)
            if eol is None:
                return True
            at = eol.end()
        elif char == b"<":
            if data[at : at + 1] == b"<":
                nesting.append(b"<<")
                at += 1
            else:
                end = data.find(b">", at, limit)
                if end < 0:
                    return True
                at = end + 1
        elif char == b">":
            if data[at : at + 1] == b">":
                at += 1
                if nesting[-1] == b"<<":
                    nesting.pop()
        elif char == b"[":
            nesting.append(b"[")
        elif char == b"]" and nesting[-1] == b"[":
            nesting.pop()
    return _ANY_REFERENCE.search(data, start, at) is not None


def _string_end(data: bytes | mmap.mmap, at: int, limit: int) -> int:
    """Donde acaba la cadena que empieza en ``at`` (justo tras su "("), o -1."""
    depth = 1
    while True:
        found = _STRING_SPECIAL.search(data, at, limit)
        if found is None:
            return -1
        at = found.end()
        char = found.group()
        if char == b"\\":
            at += 1  # lo que sigue va tal cual
        elif char == b"(":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return at


class _Lines:
    """Si hay un ``%`` en la linea antes de una posicion: hacia delante, sin volver a mirar lo ya mirado."""

    def __init__(self, data: bytes | mmap.mmap) -> None:
        self.data = data
        self.at = 0  # hasta donde se ha mirado
        self.percent = False  # y si desde el principio de esa linea hay un %

    def comment_before(self, where: int) -> bool:
        data = self.data
        if where < self.at:  # hacia atras (raro): se mira de nuevo, con limite
            low = max(0, where - _REACH)
            eol = max(data.rfind(b"\n", low, where), data.rfind(b"\r", low, where))
            if eol < 0 and low > 0:
                return True  # una linea tan larga: sin saber, cuenta
            return data.find(b"%", eol + 1, where) >= 0
        eol = max(data.rfind(b"\n", self.at, where), data.rfind(b"\r", self.at, where))
        if eol >= 0:
            self.percent = data.find(b"%", eol + 1, where) >= 0
        elif not self.percent:
            self.percent = data.find(b"%", self.at, where) >= 0
        self.at = where
        return self.percent


def _nested(data: bytes | mmap.mmap, start: int, lines: _Lines) -> bool:
    """Si el /F de ``start`` esta en un diccionario que es el valor de una clave (``/Clave << ... /F``)."""
    low = max(0, start - _NEAR)
    opening = data.rfind(b"<<", low, start)
    if opening < 0 or not _ONLY_PAIRS.fullmatch(data, opening + 2, start):
        return False
    end = opening
    while end > low and data[end - 1] in _WHITE:
        end -= 1
    begin = end
    while begin > low and data[begin - 1] not in _NAME_END:
        begin -= 1
    if begin <= low or data[begin - 1] != 0x2F:  # la clave: "/" y su nombre
        return False
    return not lines.comment_before(begin - 1)


def _only_data(data: bytes | mmap.mmap, names: list[tuple[int, int]]) -> bool:
    """Si MuPDF no usa como filtro ninguno de esos nombres de Brotli (``names``, donde estan).

    Se le da a MuPDF una copia con cada uno cambiado por otro nombre del mismo
    largo (``/Br`` por ``/Q~``): la copia se lee igual, palabra por palabra, y
    con ese nombre MuPDF no descomprime nada. Si en la copia algun flujo lo
    tiene de filtro, o MuPDF lo intenta usar al leerla (y lo cuenta en sus avisos:
    la tabla de referencias en un flujo no tiene por que estar en la tabla), en
    el original habria usado Brotli. Cualquier filtro guardado en otro objeto
    ya se ha rechazado antes; aun asi, si aparece, cuenta."""
    # Pero la copia solo se lee igual si ningun nombre cae en una tabla de
    # referencias: alli sus bytes son numeros (donde esta cada objeto), y la
    # copia apuntaria a otro sitio.
    regions = _xref_regions(data)
    if regions is None or any(start < high and end > low for start, end in names for low, high in regions):
        return False
    with _sentinel_copy(data, names) as copy:
        return _sentinel_unused(copy)


def _xref_regions(data: bytes | mmap.mmap) -> list[tuple[int, int]] | None:
    """Donde puede haber una tabla de referencias (de mas, nunca de menos); None si no se sabe.

    Empieza tras cualquier startxref del archivo (MuPDF usa el ultimo) o en
    cualquier /Prev o /XRefStm, y llega hasta el ``endstream`` siguiente o hasta
    donde diga su /Length, lo que este mas lejos; sin flujo cerca (una tabla
    escrita como texto), hasta ``_REACH`` mas alla."""
    prev, stm, length = _LINKS
    starts = {int(found.group(1)) for found in _STARTXREF.finditer(data)}
    for pattern in (prev, stm):
        for found in pattern.finditer(data):
            if found.group("ref") is not None or len(starts) > _MAX_SECTIONS:
                return None
            starts.add(int(float(found.group("number"))))
    # Con algo delante de "%PDF-", hay lectores que cuentan desde ahi: las dos.
    biases = {0} | {found.start() for found in _HEADER.finditer(data, 0, _REACH)}
    if len(biases) > 16:
        return None
    starts = {start + bias for start in starts for bias in biases}
    regions = []
    for start in starts:
        if not 0 <= start < len(data):
            continue
        keyword = data.find(b"stream", start, start + _REACH)
        if keyword < 0:
            regions.append((start, min(len(data), start + _REACH)))
            continue
        end = data.find(b"endstream", keyword)
        end = len(data) if end < 0 else end
        for found in length.finditer(data, start, keyword):
            if found.group("ref") is not None:
                return None
            end = max(end, keyword + 8 + max(0, int(float(found.group("number")))))
        regions.append((start, min(len(data), end + len(b"endstream"))))
    return regions


def _sentinel_unused(copy: bytes | str) -> bool:
    # Aparte, para que al volver no quede nada de MuPDF con la copia abierta
    # (un objeto suelto la mantiene abierta, y en Windows no se podria borrar).
    pymupdf.TOOLS.mupdf_warnings(reset=True)
    try:
        doc = pymupdf.open(copy) if isinstance(copy, str) else pymupdf.open(stream=copy, filetype="pdf")
    except Exception:  # noqa: BLE001 - si no se lee, no se sabe: cuenta
        return False
    try:
        m = pymupdf.mupdf
        pdf = m.pdf_document_from_fz_document(doc.this)
        for filters in [_filters(m, m.pdf_trailer(pdf)), *_stream_filters(m, pdf, doc.xref_length())]:
            if filters is None or any(name.startswith(_SENTINEL) or name in _BROTLI_FILTERS for name in filters):
                return False
        del pdf
    except Exception:  # noqa: BLE001 - sin mirarla entera no se sabe: cuenta (y se reescribe)
        return False
    finally:
        doc.close()
    return _SENTINEL not in pymupdf.TOOLS.mupdf_warnings(reset=True)


@contextmanager
def _sentinel_copy(data: bytes | mmap.mmap, names: list[tuple[int, int]]) -> Iterator[bytes | str]:
    """La copia de ``_only_data``: en memoria o, si es grande, en un archivo temporal (su ruta)."""
    if len(data) <= _IN_MEMORY:
        copy = bytearray(data)
        for start, end in names:
            copy[start:end] = _sentinel(end - start)
        yield bytes(copy)
        return
    # (si algo la dejara abierta, que no rompa: el sistema limpia su carpeta temporal)
    with tempfile.TemporaryDirectory(prefix="molino-", ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "copia.pdf"
        with open(path, "wb") as out:
            at = 0
            for start, end in [*names, (len(data), len(data))]:
                while at < start:
                    step = min(start, at + 8 * 1024**2)
                    out.write(data[at:step])
                    at = step
                if end > start:
                    out.write(_sentinel(end - start))
                at = end
        yield str(path)


def _sentinel(size: int) -> bytes:
    return b"/" + _SENTINEL.encode() + b"~" * (size - 1 - len(_SENTINEL))


def _stream_filters(m: Any, pdf: Any, count: int) -> Iterator[list[str] | None]:
    """Los filtros de cada flujo con su propio sitio en el archivo (los de los flujos de objetos, incluidos).

    Sin cargar ningun objeto guardado dentro de un flujo de objetos: eso lo
    descomprimiria antes de mirar su filtro."""
    for xref in range(1, count):
        try:
            if m.ll_pdf_get_xref_entry_no_null(pdf.m_internal, xref).type != "n" or not m.pdf_obj_num_is_stream(pdf, xref):
                continue
            obj = m.pdf_load_object(pdf, xref)
        except _BROKEN:  # un objeto roto: MuPDF tampoco lo usara
            continue
        yield _filters(m, obj)


def _filters(m: Any, obj: Any) -> list[str] | None:
    """Los filtros de un flujo, como los lee MuPDF (/Filter o, si no hay, /F); None si alguno esta en otro objeto.

    Sin resolver las referencias: pdf_is_name y los demas las resuelven, y
    resolverla podria descomprimir un flujo de objetos."""
    for key in ("Filter", "F"):
        value = m.pdf_dict_gets(obj, key)
        if m.pdf_is_indirect(value):
            return None
        if m.pdf_is_name(value):
            return [m.pdf_to_name(value)]
        if m.pdf_is_array(value):
            names = []
            for i in range(m.pdf_array_len(value)):
                item = m.pdf_array_get(value, i)
                if m.pdf_is_indirect(item):
                    return None
                if m.pdf_is_name(item):
                    names.append(m.pdf_to_name(item))
            return names
    return []


def needs_rewrite(path: Path) -> bool:
    """Si el archivo no se le puede dar a MuPDF tal cual (``check_file``).

    Entonces se reescribe antes sin Brotli (``documents.without_brotli``, en el
    proceso aparte de brotli_pdf.py)."""
    try:
        check_file(path)
    except EngineError as exc:
        if exc.code != "unsupported":
            raise
        return True
    return False


def check_file(path: Path) -> None:
    """``check_bytes`` del archivo, todo de una vez (mapeado, sin cargarlo en memoria).

    Por trozos, un comentario o un hueco mas largo que el solape partiria una coincidencia."""
    with open(path, "rb") as fh:
        try:
            view = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:  # vacio: nada que mirar
            return
        with view:
            check_bytes(view)


def check_document(doc: pymupdf.Document) -> None:
    """Ya abierto y antes de dibujar: ningun flujo usa Brotli ni lo usa ninguna imagen en linea.

    Con la interfaz de bajo nivel de MuPDF, sin descomprimir nada mas que lo
    que MuPDF ya descomprime al abrir. Si al mirar MuPDF repara el archivo
    (porque algun objeto no se podia leer), los objetos pueden ser otros: se
    vuelve a mirar."""
    m = pymupdf.mupdf
    repaired = doc.is_repaired
    try:
        _check_document(m, doc)
        if doc.is_repaired and not repaired:
            _check_document(m, doc)
    except EngineError:
        raise
    except Exception:  # noqa: BLE001 - sin mirarlo todo no se deja pasar
        log.warning("no se pudo comprobar si un PDF usa Brotli", exc_info=True)
        raise EngineError("invalid_file", _("No se pudo comprobar este PDF con seguridad, así que no se abre.")) from None


def _check_document(m: Any, doc: pymupdf.Document) -> None:
    pdf = m.pdf_document_from_fz_document(doc.this)
    # Primero los filtros de todos los flujos, sin cargar aun nada de dentro de
    # un flujo de objetos (asi ninguno se descomprime antes de mirar el suyo).
    # Uno guardado en otro objeto ya no llega: se reescribe antes (check_file).
    for filters in _stream_filters(m, pdf, doc.xref_length()):
        if filters is None or _BROTLI_FILTERS & set(filters):
            raise refused()
    units: list[list[int]] = []
    # Una imagen en linea si puede llevar su filtro en otro objeto (/F 12 0 R),
    # y ese objeto puede estar en un flujo de objetos: cuenta que algun objeto
    # sea el nombre de Brotli, o una lista con el.
    named = False
    for xref in range(1, doc.xref_length()):
        try:
            obj = m.pdf_load_object(pdf, xref)
        except _BROKEN:  # un objeto que no se lee: MuPDF tampoco lo usara
            continue
        named = named or _brotli_value(m, obj)
        try:
            if m.pdf_obj_num_is_stream(pdf, xref) and _is_form(m, obj):
                units.append([xref])
        except _BROKEN:  # igual
            pass
        _walk(m, obj, units, 0)
    _check_contents(m, pdf, units, named)


def _brotli_value(m: Any, obj: Any) -> bool:
    """Si el valor de un objeto es el nombre de Brotli o una lista con el (sus referencias, aparte)."""
    if m.pdf_is_indirect(obj):
        return False  # el objeto al que apunta se mira por su cuenta
    if m.pdf_is_name(obj):
        return m.pdf_to_name(obj) in _BROTLI_FILTERS
    if m.pdf_is_array(obj):
        for i in range(m.pdf_array_len(obj)):
            item = m.pdf_array_get(obj, i)
            if not m.pdf_is_indirect(item) and m.pdf_is_name(item) and m.pdf_to_name(item) in _BROTLI_FILTERS:
                return True
    return False


# ------------------------------------------------------- imagenes en linea

# Donde un flujo es un contenido que MuPDF interpreta (y puede llevar imagenes en
# linea). Se buscan en todos los objetos, no solo desde las paginas: asi no hace
# falta seguir la herencia de recursos ni saber quien usa cada cosa.
_FORMS = ("XObject",)  # aqui, solo los que no son imagenes
_ALWAYS = ("Contents", "CharProcs", "Pattern", "G")  # y siempre: paginas, glifos, tramas y mascaras
_APPEARANCE = "AP"  # apariencias: /N, /R y /D, flujos o diccionarios de estados
_DEPTH = 256  # anidado mas que esto, escrito dentro de un mismo objeto, no lo escribe nadie


def _check_contents(m: Any, pdf: Any, units: list[list[int]], named: bool) -> None:
    left = [MAX_CONTENT_BYTES]
    done: set[int] = set()
    buffer = bytearray(_READ)
    pointer = m.python_mutable_buffer_data(buffer)
    for unit in units:
        if not unit or (len(unit) == 1 and unit[0] in done):
            continue
        done.update(unit)
        if _inline_brotli(m, pdf, unit, left, buffer, pointer, named):
            raise refused()


def _is_form(m: Any, obj: Any) -> bool:
    subtype = m.pdf_dict_gets(obj, "Subtype")
    return (m.pdf_is_name(subtype) and m.pdf_to_name(subtype) == "Form") or bool(m.pdf_is_int(m.pdf_dict_gets(obj, "PatternType")))


def _walk(m: Any, obj: Any, units: list[list[int]], depth: int) -> None:
    """Busca, en un objeto y en lo que lleva escrito dentro (no en otros objetos), donde hay contenidos."""
    if depth > _DEPTH:  # sin mirar no se deja pasar
        raise EngineError("invalid_file", _("Este PDF es demasiado grande para abrirlo con seguridad."))
    if m.pdf_is_array(obj):
        for i in range(m.pdf_array_len(obj)):
            try:
                item = m.pdf_array_get(obj, i)
                if (m.pdf_is_dict(item) or m.pdf_is_array(item)) and not m.pdf_is_indirect(item):
                    _walk(m, item, units, depth + 1)
            except _BROKEN:  # ese elemento roto: MuPDF tampoco lo usara; los demas, si
                continue
        return
    if not m.pdf_is_dict(obj):
        return
    for i in range(m.pdf_dict_len(obj)):
        try:
            _walk_entry(m, obj, i, units, depth)
        except _BROKEN:  # esa clave rota: MuPDF tampoco la usara; las demas, si
            continue


def _walk_entry(m: Any, obj: Any, i: int, units: list[list[int]], depth: int) -> None:
    """Una clave de un diccionario: si lleva contenidos, se apuntan; y se sigue por dentro."""
    key = m.pdf_to_name(m.pdf_dict_get_key(obj, i))
    value = m.pdf_dict_get_val(obj, i)
    # Cada parte por su cuenta: si una no se puede leer (MuPDF tampoco la
    # usara), las demas se miran igual. _streams y _streams_in no fallan por eso.
    if key == "Contents":
        units.append(_streams(m, value))
    elif key in _ALWAYS:
        units.extend([x] for x in _streams(m, value) + _streams_in(m, value))
    elif key in _FORMS:
        units.extend([x] for x in _streams_in(m, value, skip_images=True))
    elif key == _APPEARANCE:
        for state in _values(m, value):
            units.extend([x] for x in _streams(m, state) + _streams_in(m, state))
    try:
        inside = (m.pdf_is_dict(value) or m.pdf_is_array(value)) and not m.pdf_is_indirect(value)
    except _BROKEN:
        return
    if inside:
        _walk(m, value, units, depth + 1)


def _values(m: Any, value: Any) -> list[Any]:
    """Los valores del diccionario ``value`` (o al que apunta); los que no se pueden leer, no."""
    try:
        found = m.pdf_resolve_indirect(value)
        count = m.pdf_dict_len(found) if m.pdf_is_dict(found) else 0
    except _BROKEN:
        return []
    out = []
    for i in range(count):
        try:
            out.append(m.pdf_dict_get_val(found, i))
        except _BROKEN:
            continue
    return out


def _streams(m: Any, value: Any) -> list[int]:
    """El flujo (o la lista de flujos, en orden) que hay en ``value``; nada, si no se puede leer."""
    try:
        if m.pdf_is_indirect(value) and m.pdf_is_stream(value):
            return [m.pdf_to_num(value)]
        found = m.pdf_resolve_indirect(value)
        count = m.pdf_array_len(found) if m.pdf_is_array(found) else 0
    except _BROKEN:  # MuPDF tampoco lo podra dibujar
        return []
    out = []
    for i in range(count):
        try:
            item = m.pdf_array_get(found, i)
            if m.pdf_is_indirect(item) and m.pdf_is_stream(item):
                out.append(m.pdf_to_num(item))
        except _BROKEN:  # ese flujo roto: MuPDF tampoco lo dibujara; los demas, si
            continue
    return out


def _streams_in(m: Any, value: Any, *, skip_images: bool = False) -> list[int]:
    """Los flujos que hay como valores del diccionario ``value`` (sin las imagenes, si se pide)."""
    out = []
    for item in _values(m, value):
        try:
            if not (m.pdf_is_indirect(item) and m.pdf_is_stream(item)):
                continue
            if skip_images:
                subtype = m.pdf_dict_gets(item, "Subtype")
                if m.pdf_is_name(subtype) and m.pdf_to_name(subtype) == "Image":
                    continue
            out.append(m.pdf_to_num(item))
        except _BROKEN:  # ese flujo roto: MuPDF tampoco lo dibujara; los demas, si
            continue
    return out


def _inline_image(window: bytes) -> int:
    """Donde hay un operador BI en ``window`` (o -1). Al principio, sin saber lo de
    antes, cuenta: mejor de mas que de menos."""
    at = window.find(b"BI")
    while at >= 0:
        before = window[at - 1] if at else None
        after = window[at + 2] if at + 2 < len(window) else None
        if (before is None or before in _BEFORE_OPERATOR) and (after is None or after in _AFTER_NAME):
            return at
        at = window.find(b"BI", at + 1)
    return -1


def _inline_brotli(
    m: Any, pdf: Any, unit: list[int], left: list[int], buffer: bytearray, pointer: Any, named: bool
) -> bool:
    """Si ese contenido, descomprimido y leido seguido, tiene una imagen en linea que puede usar Brotli.

    Basta con que el nombre aparezca despues de un BI, en cualquier sitio: no
    hace falta (ni conviene) entender el diccionario de la imagen, que se puede
    disfrazar. Y con ``named`` (algun objeto es el nombre de Brotli, al que la
    imagen podria apuntar), basta con el BI. Se lee por trozos, con un maximo
    entre todos los contenidos."""
    tail = b""
    inline = False
    for xref in unit:
        try:
            stream = m.pdf_open_stream_number(pdf, xref)
        except _BROKEN:  # un flujo que no se abre: MuPDF tampoco lo dibujara
            continue
        boundary = bool(tail)  # entre dos flujos de una misma lista
        while True:
            try:
                count = stream.fz_read(pointer, _READ)
            except _BROKEN:  # dañado: hasta aqui llega tambien MuPDF
                break
            if count <= 0:
                break
            left[0] -= count
            if left[0] < 0:
                raise EngineError("invalid_file", _("Este PDF es demasiado grande para abrirlo con seguridad."))
            data = bytes(buffer[:count])
            window = tail + data
            # En la union, de las dos formas: seguidos (un nombre partido entre
            # los dos se junta) y con un espacio (MuPDF lo pone: "q" | "BI" es "q BI").
            windows = (window, tail + b"\n" + data) if boundary else (window,)
            boundary = False
            for view in windows:
                if not inline:
                    found = _inline_image(view)
                    if found >= 0:
                        inline = True
                        if named or _NAMED_BROTLI.search(view, found):
                            return True
                elif _NAMED_BROTLI.search(view):
                    return True
            tail = window[-_TAIL:]
            if count < _READ:  # fz_read solo da menos de lo pedido al llegar al final
                break
    return False
