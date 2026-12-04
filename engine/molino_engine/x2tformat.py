"""Lo que x2t va a leer de un archivo, para que sea lo que dice su nombre.

x2t (el conversor de ONLYOFFICE 10.0) no hace caso del nombre ni del formato que
se le pide: lo reconoce por el contenido (Common/OfficeFileFormatChecker2.cpp,
``COfficeFileFormatChecker::isOfficeFile``), en este orden:

1. Si es un OLE que se abre (Word, Excel y PowerPoint antiguos, cifrados...).
2. Si tiene un zip, este o no al principio (tambien detras de un RTF, un DjVu o
   un CSV): por lo que dicen dentro [Content_Types].xml, mimetype, el
   manifiesto, Editor.bin, _rels/.rels, OFD.xml o Index/Document.iwa.
3. Por los primeros 4 KB: binarios de ONLYOFFICE, XML de Office, RTF, PDF,
   DjVu, pagina web (y su cierre en los ultimos 4 KB), FB2, OpenDocument de un
   solo archivo, MHT...
4. Si es XML, por su raiz; si no, por la extension.

Asi, un .docx que fuera un libro (EPUB), un DjVu con un libro detras o un XML
que empezara como una pagina se leerian con el lector de paginas web de x2t, sin
pasar por htmlfix.py (y, sin aislamiento, saltandose la regla de broker.py).
Aqui se repiten los pasos 2 y 3 y se exige que salga lo del nombre. El zip lo
lee x2t con minizip, que lo busca y lo recorre a su manera: antes se comprueba
que Python ve exactamente lo mismo (``office.zip_is_safe``). El paso 1 lo
repite ole.py, que lee el OLE como POLE (la biblioteca de x2t).
"""

from __future__ import annotations

import zipfile
import zlib
from pathlib import Path

from . import office, ole

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_BUFFER = 4096  # lo que lee x2t del principio (y, para las paginas, del final)
_MAX_PART = 16 * 1024**2  # [Content_Types].xml, mimetype... mas grandes: no se sabe
UNCLEAR = "?"
# Lo que lleva al lector de paginas web de x2t (o al de FB2, parecido).
WEB = frozenset({"epub", "html", "mht", "fb2"})
IWORK_SUFFIXES = frozenset({".pages", ".numbers", ".key"})
# Los que son un OLE: Word, Excel y PowerPoint 97-2003 (ole.py)...
_OLE_SUFFIXES = {".doc": ole.DOC, ".dot": ole.DOC, ".xls": ole.XLS, ".ppt": ole.PPT}
_OLE_KINDS = {"word": ole.DOC, "cell": ole.XLS, "slide": ole.PPT}
# ... y los modernos cuando llevan contrasena (dentro, el documento cifrado).
ENCRYPTABLE_SUFFIXES = frozenset(
    {
        ".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".xlsb",
        ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm",
    }
)

# Los tipos de [Content_Types].xml, en el orden en que los busca x2t.
_OOXML = tuple(
    (f"application/vnd.{mark}".encode(), kind)
    for mark, kind in (
        ("openxmlformats-officedocument.wordprocessingml.document.oform", "word"),
        ("openxmlformats-officedocument.wordprocessingml.document.docxf", "word"),
        ("openxmlformats-officedocument.wordprocessingml.document.main+xml", "word"),
        ("ms-word.document.macroEnabled.main+xml", "word"),
        ("openxmlformats-officedocument.wordprocessingml.template.main+xml", "word"),
        ("ms-word.template.macroEnabledTemplate.main+xml", "word"),
        ("openxmlformats-officedocument.spreadsheetml.sheet.main+xml", "cell"),
        ("ms-excel.sheet.macroEnabled.main+xml", "cell"),
        ("openxmlformats-officedocument.spreadsheetml.template.main+xml", "cell"),
        ("ms-excel.template.macroEnabled.main+xml", "cell"),
        ("ms-excel.sheet.binary.macroEnabled.main", "cell"),
        ("openxmlformats-officedocument.presentationml.presentation.main+xml", "slide"),
        ("ms-powerpoint.presentation.macroEnabled.main+xml", "slide"),
        ("ms-powerpoint.slideshow.macroEnabled.main+xml", "slide"),
        ("openxmlformats-officedocument.presentationml.slideshow.main+xml", "slide"),
        ("openxmlformats-officedocument.presentationml.template.main+xml", "slide"),
        ("ms-powerpoint.template.macroEnabled.main+xml", "slide"),
        ("ms-visio.drawing.main+xml", "draw"),
        ("ms-visio.stencil.main+xml", "draw"),
        ("ms-visio.template.main+xml", "draw"),
        ("ms-visio.drawing.macroEnabled.main+xml", "draw"),
        ("ms-visio.stencil.macroEnabled.main+xml", "draw"),
        ("ms-visio.template.macroEnabled.main+xml", "draw"),
    )
)
_ODT = b"application/vnd.oasis.opendocument.text"
_ODS = b"application/vnd.oasis.opendocument.spreadsheet"
_ODP = b"application/vnd.oasis.opendocument.presentation"
# El mimetype de OpenDocument y EPUB: (texto, tamano minimo, tipo), en su orden.
_MIMETYPES = (
    (_ODT + b"-template", 48, "word"),
    (_ODS + b"-template", 55, "cell"),
    (_ODP + b"-template", 56, "slide"),
    (_ODT, 39, "word"),
    (b"application/vnd.sun.xml.writer", 30, "word"),
    (_ODS, 46, "cell"),
    (b"application/vnd.sun.xml.calc", 28, "cell"),
    (_ODP, 47, "slide"),
    (b"application/vnd.sun.xml.impress", 31, "slide"),
    (b"application/vnd.oasis.opendocument.graphics", 43, "slide"),
    (b"application/epub+zip", 20, "epub"),
)
_ODF_FLAT = b'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'


class _Unclear(Exception):
    """Un zip del que no se puede saber que veria x2t."""


def _cstr(data: bytes) -> bytes:
    """Lo que ve ``strstr``: hasta el primer cero."""
    return data.split(b"\0", 1)[0]


def _entries(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Las entradas por su nombre en minusculas y con «/». Dos que coinciden asi:
    cada lector podria coger una (x2t busca el nombre exacto, y al sacarlas a
    una carpeta en Windows no distingue mayusculas)."""
    found: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        key = info.orig_filename.replace("\\", "/").lower()
        if key in found:
            raise _Unclear()
        found[key] = info
    return found


def _read(path: Path, archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo], name: str, limit: int = _MAX_PART) -> bytes | None:
    """La entrada ``name`` (hasta ``limit`` bytes, como x2t), o None si no esta."""
    info = entries.get(name.lower())
    if info is None:
        return None
    if info.orig_filename != name:
        raise _Unclear()  # x2t busca el nombre exacto: este solo coincide en minusculas o con «\\»
    if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise _Unclear()  # cifrada o comprimida de un modo que x2t no lee
    if info.file_size > limit and limit == _MAX_PART:
        raise _Unclear()
    with archive.open(info) as fh:
        data = fh.read(limit)
    # Si minizip no la abre, o da menos de lo que dice, x2t la da por leida igual,
    # con lo que hubiera en la memoria: no se puede saber que veria.
    if not office.minizip_opens(path, info) or len(data) != min(limit, info.file_size):
        raise _Unclear()
    return data


def _zip_kind(path: Path, suffix: str) -> str | None:
    """El paso 2 de x2t: que reconoce en el zip (None: nada; sigue mirando)."""
    try:
        with zipfile.ZipFile(path) as archive:
            entries = _entries(archive)
            types = _read(path, archive, entries, "[Content_Types].xml")
            if types is not None:
                for mark, kind in _OOXML:
                    if mark in types:
                        return kind
            mimetype = _read(path, archive, entries, "mimetype")
            if mimetype is not None:
                if not mimetype:
                    raise _Unclear()
                text = _cstr(mimetype)
                for mark, size, kind in _MIMETYPES:
                    if len(mimetype) >= size and mark in text:
                        return kind
            else:
                manifest = _read(path, archive, entries, "META-INF/manifest.xml")
                if manifest is not None:
                    found = [(manifest.find(mark), kind) for mark, kind in ((_ODT, "word"), (_ODS, "cell"), (_ODP, "slide")) if mark in manifest]
                    if found:
                        return min(found)[1]
            editor = _read(path, archive, entries, "Editor.bin", 128)
            if editor is not None and editor[:4] in (b"DOCY", b"XLSY", b"PPTY", b"VSDY"):
                return "other"
            rels = _read(path, archive, entries, "_rels/.rels")
            if rels is not None:
                text = _cstr(rels)
                if (len(rels) >= 19 and b"fixedrepresentation" in text and b"/xps/" in text) or (len(rels) >= 6 and b"/oxps/" in text):
                    return "other"
            elif "_rels/.rels/[0].piece" in entries:
                return "other"
            ofd = _read(path, archive, entries, "OFD.xml")
            if ofd is not None and len(ofd) >= 19 and b"ofd:OFD" in _cstr(ofd):
                return "other"
            # iWork: por su indice o, si no, por la extension (asi lo hace x2t).
            if "index/document.iwa" in entries or suffix in IWORK_SUFFIXES:
                return "iwork"
            if mimetype is not None and len(mimetype) >= 19 and b"application/hwp+zip" in _cstr(mimetype):
                return "other"
    except (_Unclear, zipfile.BadZipFile, OSError, ValueError, RuntimeError, EOFError, NotImplementedError, OverflowError, zlib.error):
        return UNCLEAR
    return None


def _tag_word(buf: bytes | bytearray, word: bytes, *, nocase: bool) -> bool:
    """Como x2t con paginas web y FB2: ``word`` dentro de una etiqueta abierta, en los primeros 100 bytes."""
    size = len(word)
    tag_open = False
    for i in range(min(len(buf) - size, 100)):
        byte = buf[i]
        if byte == 0x3C:
            tag_open = True
        elif byte == 0x3E:
            tag_open = False
        elif tag_open:
            piece = bytes(buf[i : i + size])
            if (piece.lower() if nocase else piece) == word:
                return True
    return False


def _html_close(buf: bytes | bytearray, size: int) -> bool:
    """El cierre de una pagina (``</html``, sin mayusculas o con ellas, o ``</body>``)."""
    data = bytes(buf[:size])
    for i in range(max(0, size - 6)):
        if data[i : i + 2] == b"</" and (data[i + 2 : i + 6].lower() == b"html" or data[i + 2 : i + 7] == b"body>"):
            return True
    return False


def _ooxml_flat(buf: bytearray) -> bool:
    """XML de Office (2003 y paquete en un solo archivo). Como x2t, da la vuelta a
    los bytes del UTF-16 big-endian, y lo que sigue los ve asi."""
    if len(buf) < 8:
        return False
    if buf[:2] == b"\xff\xfe":
        text = bytes(buf[: len(buf) // 2 * 2]).decode("utf-16-le", "replace").encode("utf-8")
    elif buf[:2] == b"\xfe\xff":
        even = len(buf) // 2 * 2
        buf[0:even:2], buf[1:even:2] = buf[1:even:2], buf[0:even:2]
        text = bytes(buf[:even]).decode("utf-16-le", "replace").encode("utf-8")
    else:
        text = bytes(buf)
    if b'xmlns:w="http://schemas.microsoft.com/office/word/2003/wordml"' in text:
        return True
    if b'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"' in text and (b"<Workbook" in text or b"<html" not in text):
        return True
    if b'xmlns:pkg="http://schemas.microsoft.com/office/2006/xmlPackage"' in text:
        return any(p in text for p in (b'progid="Word.Document"', b'progid="Excel.Sheet"', b'progid="PowerPoint.Show"'))
    return False


def _buffer_kind(first: bytes, tail: bytes | None, *, zeroed: bool = False) -> str | None:
    """El paso 3 de x2t: que reconoce en los primeros 4 KB (None: nada). Con
    ``zeroed``, el ultimo byte ya a cero (lo hace x2t al buscar un PDF en un zip)."""
    buf = bytearray(first)
    size = len(buf)
    if zeroed:
        buf[-1] = 0
    if buf[:4] in (b"DOCY", b"XLSY", b"PPTY", b"VSDY"):
        return "other"
    if _ooxml_flat(buf):
        return "other"
    if buf[:5] == b"{\\rtf":
        return "rtf"
    if size >= 5 and buf[:2] != b"PK":
        buf[-1] = 0  # x2t lo pone a cero al buscar el PDF
        if b"%PDF-" in buf:
            return "pdf"
    if buf[:8] == b"AT&TFORM":
        return "djvu"
    if size >= 4 and _tag_word(buf, b"html", nocase=True):
        # Una pagina si tambien se cierra (en los ultimos 4 KB); si no, x2t ya no mira lo demas.
        return "html" if _html_close(tail if tail is not None else buf, size) else None
    if size >= 11 and _tag_word(buf, b"FictionBook", nocase=False):
        return "fb2"
    if size >= 78 and b"office:document" in buf and _ODF_FLAT in buf:
        for mark, kind in ((_ODT, "odf-word"), (_ODS, "odf-cell"), (_ODP, "odf-slide")):
            if mark in buf:
                return kind
    if size >= 2 and buf[:2] in (b"\xec\xa5", b"\xdc\xa5", b"\xdb\xa5"):
        return "other"
    if size >= 2 and buf[0] == 0x09 and (buf[1] in (0x08, 0x04, 0x02) or (size >= 4 and buf[1] == 0 and buf[2] == 0x04 and buf[3] == 0)):
        return "other"
    if b"Content-Type: multipart/related" in buf and b"Content-Type: text/html" in buf:
        return "mht"
    if b"<!DOCTYPE HWPML" in buf or b"<HWPML" in buf:
        return "other"
    return None


def x2t_reads(path: Path, suffix: str) -> str | None:
    """Lo que reconoceria x2t en ``path`` llamado ``source<suffix>`` (pasos 2 y 3):
    word, cell, slide, epub, iwork, rtf, pdf, djvu, html, fb2, mht, odf-word...,
    other, ``UNCLEAR`` o None (nada: iria por su raiz XML o su extension)."""
    with open(path, "rb") as fh:
        first = fh.read(_BUFFER)
        fh.seek(0, 2)
        end = fh.tell()
        tail = None
        if end > _BUFFER:
            fh.seek(end - _BUFFER)
            tail = fh.read(_BUFFER)
    # Antes, el zip (lo haya o no, para minizip o para Python): el mismo para los
    # dos y razonable. Si no, no se sabe que veria x2t.
    if not office.archive_is_safe(path, first):
        return UNCLEAR
    # El paso 2, si minizip lo ve como zip y no parece un PDF (x2t lo mira asi).
    zeroed = False
    if office.minizip_index(path) is not None:
        zeroed = first[:2] != b"PK" and len(first) >= 5
        if not (zeroed and b"%PDF-" in first[:-1]):
            kind = _zip_kind(path, suffix)
            if kind is not None:
                return kind
    return _buffer_kind(first, tail, zeroed=zeroed)


def _allowed(suffix: str, kind: str) -> frozenset[str | None]:
    """Lo que puede leer x2t de un archivo con esa extension (``kind``: su editor)."""
    if suffix == ".epub":
        return frozenset({"epub"})
    if suffix in IWORK_SUFFIXES:
        return frozenset({"iwork"})
    if suffix == ".rtf":
        return frozenset({"rtf"})
    if suffix in (".fodt", ".fods", ".fodp"):
        return frozenset({f"odf-{kind}"})
    if suffix == ".fb2":
        return frozenset({"fb2"})
    if suffix in (".csv", ".tsv"):
        return frozenset({None})
    if suffix in (".djvu", ".djv"):
        return frozenset({"djvu"})
    # Word, Excel, PowerPoint y OpenDocument (un RTF con otro nombre, en Documentos).
    return frozenset({kind, "rtf"} if kind == "word" else {kind})


def reads_as_named(path: Path, suffix: str, kind: str) -> bool:
    """Que x2t lea ``path`` (llamado ``source<suffix>``) como lo que dice su nombre.

    Lo que empieza como un OLE lo abre x2t como tal (paso 1) y no mira nada mas:
    tiene que ser un Word, Excel o PowerPoint 97-2003 con ese nombre, o un
    documento moderno cifrado (ole.py). Lo demas, ni con rarezas, no se abre."""
    with open(path, "rb") as fh:
        head = fh.read(len(OLE))
    if head == OLE:
        found = ole.kind(path)
        if suffix in _OLE_SUFFIXES:
            return found == _OLE_SUFFIXES[suffix] == _OLE_KINDS.get(kind)
        return suffix in ENCRYPTABLE_SUFFIXES and found == ole.ENCRYPTED
    return x2t_reads(path, suffix) in _allowed(suffix, kind)
