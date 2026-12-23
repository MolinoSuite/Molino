"""El motor de oficina (Documentos, Hojas y Presentaciones) visto desde el motor de Molino.

La pieza (``office/build.py`` la arma; la aplicacion la instala en
``%LOCALAPPDATA%\\Molino\\office\\<version>``) trae los editores y el conversor
de ONLYOFFICE, x2t, que lee y escribe DOCX, XLSX, PPTX, ODF... y el formato de
trabajo de los editores (Editor.bin). x2t es codigo en C++ con V8 que procesa
documentos de fuera, asi que corre como la conversion a Word:

* el **motor aislado** (``ops/office.py``) prepara cada conversion en su
  carpeta: copia el documento, escribe la tarea (un XML con las rutas) y recoge
  el resultado, que entrega como siempre (por la canalizacion);
* el **intermediario** (``broker.py``) solo lanza x2t, el de la pieza que
  configuro la aplicacion, dentro del mismo AppContainer que el motor, con su
  propio objeto de trabajo y tiempo maximo, durante las operaciones que lo
  necesitan y con las rutas de forma fija de este modulo (``x2t_command``).

x2t no gana nada que el motor no tenga: el mismo contenedor, sin red ni
archivos del usuario, y ademas sin poder crear procesos.

Este modulo lo comparten los dos: rutas permitidas, la orden de x2t, la tarea,
la lectura estricta del indice de fuentes y la limpieza de los PDF que escribe
(tambien lo que declaran sus PDF/A).
"""

from __future__ import annotations

import html
import json
import os
import re
import struct
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

# Formatos que se abren: extension -> editor. x2t reconoce el formato por su
# contenido; antes, el motor comprueba que el archivo es de su familia
# (ops/office.py: comprimido, OLE, RTF, XML o texto).
OPEN_FORMATS: dict[str, str] = {
    # Word y OpenDocument, con macros (se conservan; Molino no las ejecuta) y plantillas.
    **dict.fromkeys((".docx", ".doc", ".odt", ".rtf", ".docm", ".dotx", ".dotm", ".ott", ".fodt"), "word"),
    # Texto, Markdown (lo convierte Molino: markdown.py), paginas web, libros electronicos y Pages de Apple.
    **dict.fromkeys((".txt", ".md", ".markdown", ".html", ".htm", ".epub", ".fb2", ".pages"), "word"),
    **dict.fromkeys((".xlsx", ".xls", ".ods", ".csv", ".xlsm", ".xltx", ".xltm", ".xlsb", ".ots", ".fods", ".tsv", ".numbers"), "cell"),
    **dict.fromkeys((".pptx", ".ppt", ".odp", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm", ".otp", ".fodp", ".key"), "slide"),
}
# Las familias de los que no son comprimidos ni OLE: RTF, XML (los OpenDocument
# de un solo archivo y FictionBook) y texto (con su codificacion).
RTF_SUFFIXES = frozenset({".rtf"})
XML_SUFFIXES = frozenset({".fodt", ".fods", ".fodp", ".fb2"})
TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown", ".html", ".htm", ".csv", ".tsv"})
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
HTML_SUFFIXES = frozenset({".html", ".htm"})
# Markdown no lo escribe x2t: guarda un .docx y Molino lo pasa a Markdown (markdown.py).
MARKDOWN = -1
# Formatos en los que se guarda cada editor: extension -> codigo de x2t.
SAVE_FORMATS: dict[str, dict[str, int]] = {
    # Ademas de los de siempre, para exportar: pagina web y libro electronico.
    "word": {
        ".docx": 65, ".odt": 67, ".rtf": 68, ".txt": 69, ".html": 70, ".epub": 72,
        ".docm": 75, ".dotx": 76, ".dotm": 77, ".ott": 79, ".md": MARKDOWN, ".markdown": MARKDOWN,
    },
    "cell": {
        ".xlsx": 257, ".xls": 258, ".ods": 259, ".csv": 260, ".tsv": 260,
        ".xlsm": 261, ".xltx": 262, ".xltm": 263, ".xlsb": 264, ".ots": 266,
    },
    # .ppsx y .ppsm: se abren presentando.
    "slide": {".pptx": 129, ".odp": 131, ".ppsx": 132, ".pptm": 133, ".ppsm": 134, ".potx": 135, ".potm": 136, ".otp": 138},
}
SAVE_SUFFIXES: tuple[str, ...] = tuple(sorted({s for formats in SAVE_FORMATS.values() for s in formats}))
# Los que solo sirven para exportar una copia (el documento sigue siendo el de antes).
EXPORT_ONLY = frozenset({".html", ".epub"})
# Se pueden guardar cifrados con contrasena (los de Office).
ENCRYPTABLE = frozenset({".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm"})
MAX_TEXT_INPUT = 50 * 1024**2  # un texto, CSV o pagina web mas grande no se abre
MAX_MARKDOWN = 4 * 1024**2  # Markdown: lo convierte Molino a .docx (python-docx, unos segundos por mega)
MAX_HTML = 32 * 1024**2  # una pagina web: la limpia Molino antes (htmlfix.py), unos segundos por mega
# Documento nuevo: la plantilla vacia de la pieza para cada editor.
NEW_FILES = {"word": "new.docx", "cell": "new.xlsx", "slide": "new.pptx"}
CANVAS = 8192  # Editor.bin, el formato de trabajo de los editores
PDF = 513
# Idioma de x2t (numeros, fechas): sin el escribe «1850.0 €» en vez de «1850,0 €».
LCID = {"es": 3082, "en": 1033}

MAX_INPUT = 512 * 1024**2  # un documento de oficina mas grande no se abre
MAX_CANVAS = 700 * 1024**2  # Editor.bin cabe en una trama de la canalizacion (768 MB)
MAX_MEDIA = 256 * 1024**2  # una imagen del documento
MAX_FONT_INDEX = 16 * 1024**2  # AllFonts.js y font_selection.bin, cada uno
MAX_OPTIONS = 64 * 1024  # opciones de la conversion (m_sJsonParams)
X2T_TIMEOUT = 10 * 60  # pasado este tiempo x2t se da por colgado

# Rutas de los trabajos de x2t dentro de la carpeta del motor: las genera el
# motor con nombres de forma fija, y solo esas acepta el intermediario.
TASK_PATH = re.compile(r"^o[0-9a-f]{16}/x-[0-9a-f]{12}/task\.xml$")
FONTS_PATH = re.compile(r"^f[0-9a-f]{16}$")
# El indice propio de un documento con letras incrustadas (o<id>/index), con las de o<id>/fonts.
DOC_INDEX_PATH = re.compile(r"^(o[0-9a-f]{16})/index$")
# Cada cambio que manda el editor: «longitud;base64» (asi los escribe el nativo).
CHANGE = re.compile(r"^[0-9]{1,10};[A-Za-z0-9+/]*={0,2}$")
MEDIA_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}\.(png|jpe?g|gif|bmp|tiff?|svg|webp|emf|wmf|wdp|mp4|m4v|mov|webm|mp3|wav|m4a|ogg)$", re.IGNORECASE)
# Video y audio de Presentaciones: sus extensiones y su tamano maximo.
AV_SUFFIXES = (".mp4", ".m4v", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".ogg")
MAX_AV = 300 * 1024 * 1024


# --------------------------------------------------------------- CSV

CSV = 260
# Separadores de x2t (TCsvDelimiter): tabulador, punto y coma, dos puntos, coma.
CSV_DELIMITERS = {"\t": 1, ";": 2, ":": 3, ",": 4}
# Codificaciones, con el numero que les da x2t (su tabla, AscCommon.c_oAscEncodings;
# no son paginas de codigos de Windows): UTF-8 (65001), UTF-16 LE y BE (1200,
# 1201) y Windows occidental (1252). Con una pagina de codigos, x2t se cae.
UTF8, UTF16LE, UTF16BE, WINDOWS_1252 = 46, 48, 49, 44
CSV_SAMPLE = 64 * 1024


def csv_encoding(head: bytes) -> int:
    """La codificacion de un CSV, como la deduce una hoja de calculo: su marca, UTF-8 valido o Windows-1252."""
    if head.startswith(b"\xef\xbb\xbf"):
        return UTF8
    if head.startswith(b"\xff\xfe"):
        return UTF16LE
    if head.startswith(b"\xfe\xff"):
        return UTF16BE
    try:
        head.decode("utf-8")
        return UTF8
    except UnicodeDecodeError as error:
        # La muestra puede cortar un caracter por la mitad al final: eso no cuenta.
        if error.start >= len(head) - 3 and error.reason in ("unexpected end of data",):
            return UTF8
        return WINDOWS_1252


def csv_text(head: bytes, encoding: int) -> str:
    """El texto de la muestra (para buscar el separador). ValueError si no parece texto."""
    codec = {UTF8: "utf-8-sig", UTF16LE: "utf-16", UTF16BE: "utf-16", WINDOWS_1252: "cp1252"}[encoding]
    text = head.decode(codec, errors="ignore")
    if "\x00" in text:
        raise ValueError("no es un CSV")
    return text


def text_of(data: bytes, encoding: int) -> str:
    """Todo el texto de un archivo con la codificacion de ``csv_encoding`` (lo que no encaje, como un rombo)."""
    codec = {UTF8: "utf-8-sig", UTF16LE: "utf-16", UTF16BE: "utf-16", WINDOWS_1252: "cp1252"}[encoding]
    return data.decode(codec, errors="replace")


# x2t reconoce el formato por el contenido, no por el nombre, y no hace caso de
# m_nFormatFrom (con el, ademas, no abre ni textos ni CSV). En sus primeros KB, un
# texto con «<html» seria una pagina web (sin pasar por htmlfix.py); con las
# cabeceras de una pagina guardada (MHT), «%PDF-», un XML (FB2, hojas de Excel
# 2003...) o un RTF, otra cosa. Se mira en el texto y en los bytes tal cual.
_OTHER_FORMAT_ANYWHERE = (
    "<html", "<!doctype html", "<body", "content-type:", "mime-version:", "%pdf-", "<?xml", "<workbook",
    "<fictionbook", "{\\rtf", "hwp document file", "onlyofficeform",
)
_OTHER_FORMAT_START = ("<", "docy;", "xlsy;", "ppty;", "at&tform")
# Como empieza un XML que libxml2 reconoce solo, sin marca (EBCDIC, UCS-4,
# UTF-16): si x2t no viera otra cosa, lo leeria como XML, y con «<html», como pagina.
_XML_AUTODETECT = (
    b"\x4c\x6f\xa7\x94", b"\x00\x00\x00\x3c", b"\x3c\x00\x00\x00", b"\x00\x00\x3c\x00", b"\x00\x3c\x00\x00",
    b"\x00\x3c\x00\x3f", b"\x3c\x00\x3f\x00",
)
_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"
_BLANK = _BOM + " \t\r\n\x0b\x0c"


def text_looks_like_other_format(sample: str, raw: bytes = b"") -> bool:
    """Un texto (CSV) que x2t leeria como otro formato (ver arriba)."""
    if raw[:4] in _XML_AUTODETECT:
        return True
    for head in (sample[: 16 * 1024].lower(), raw[: 16 * 1024].decode("latin-1").lower()):
        if any(mark in head for mark in _OTHER_FORMAT_ANYWHERE) or head.lstrip(_BLANK).startswith(_OTHER_FORMAT_START):
            return True
    return False


# Un .txt lo escribe Molino como .docx, como lo abre x2t (cada linea un parrafo en
# Courier New, sin espacio despues, con sus tabuladores), y x2t ya no ve el texto.
# Ese formato va una vez, en lo predeterminado del documento: una linea vacia es
# «<w:p></w:p>» y un tabulador «<w:tab/>»; todo se escribe por partes.
MAX_TEXT_LINES = 2_000_000
MAX_TEXT_TABS = 2_000_000
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_TEXT_TOKENS = re.compile(r"\r\n|\r|\n|\t|[^\t\r\n]{1,65536}")
_TEXT_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f" + chr(0xFFFE) + chr(0xFFFF) + "]")
_TEXT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    "</Types>"
)
_TEXT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)
_TEXT_DOCUMENT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    "</Relationships>"
)
_TEXT_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:styles xmlns:w="{_W}"><w:docDefaults>'
    '<w:rPrDefault><w:rPr><w:rFonts w:ascii="Courier New" w:hAnsi="Courier New" w:cs="Courier New"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
    "</w:docDefaults>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    "</w:styles>"
)


class TextTooLarge(ValueError):
    """Un texto con demasiadas lineas o tabuladores para abrirlo como documento."""


def text_to_docx(text: str, dest: Path, check_cancel: Callable[[], None] | None = None) -> None:
    """Escribe en ``dest`` el .docx de un texto (ver arriba): en tiempo lineal y
    con la memoria acotada (por partes de 1 MB). ``TextTooLarge`` si se pasa de
    ``MAX_TEXT_LINES`` lineas o ``MAX_TEXT_TABS`` tabuladores."""
    lines, tabs, pending = 1, 0, 0
    run = False  # dentro de un <w:r>
    out: list[str] = ["<w:p>"]
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _TEXT_TYPES)
        archive.writestr("_rels/.rels", _TEXT_RELS)
        archive.writestr("word/_rels/document.xml.rels", _TEXT_DOCUMENT_RELS)
        archive.writestr("word/styles.xml", _TEXT_STYLES)
        with archive.open("word/document.xml", "w") as document:
            document.write(f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{_W}"><w:body>'.encode())
            for match in _TEXT_TOKENS.finditer(text, 1 if text.startswith(_BOM) else 0):
                token = match.group()
                if token[0] in "\r\n":
                    lines += 1
                    if lines > MAX_TEXT_LINES:
                        raise TextTooLarge()
                    out.append("</w:r></w:p><w:p>" if run else "</w:p><w:p>")
                    run = False
                elif token == "\t":
                    tabs += 1
                    if tabs > MAX_TEXT_TABS:
                        raise TextTooLarge()
                    out.append("<w:tab/>" if run else "<w:r><w:tab/>")
                    run = True
                else:
                    clean = _TEXT_INVALID.sub("", token)
                    if clean:
                        out.append(("" if run else "<w:r>") + '<w:t xml:space="preserve">' + html.escape(clean, quote=False) + "</w:t>")
                        run = True
                pending += len(token) + 16
                if pending >= 1024**2:
                    if check_cancel is not None:
                        check_cancel()
                    document.write("".join(out).encode("utf-8"))
                    out.clear()
                    pending = 0
            out.append("</w:r></w:p></w:body></w:document>" if run else "</w:p></w:body></w:document>")
            document.write("".join(out).encode("utf-8"))


# La raiz de cada XML de un solo archivo, con el espacio de nombres de su formato:
# con otra, x2t lo leeria como el formato que reconociera por su contenido (una
# hoja de Excel 2003 en un .fods, por ejemplo). Y en sus primeros KB, nada de lo
# que x2t reconoce de otros formatos (paginas web y guardadas, PDF, XML de Office 2003).
_ODF = ("<office:document", re.compile(r"""\sxmlns:office\s*=\s*["']urn:oasis:names:tc:opendocument:xmlns:office:1\.0["']"""))
_FB2 = ("<FictionBook", re.compile(r"""\sxmlns\s*=\s*["']http://www\.gribuser\.ru/xml/fictionbook/2\.0["']"""))
XML_ROOTS = {".fodt": _ODF, ".fods": _ODF, ".fodp": _ODF, ".fb2": _FB2}
_XML_OTHER = (
    "content-type:", "mime-version:", "%pdf-", "mso-application", "schemas-microsoft-com", "2003/wordml", "xmlpackage",
    "<html", "<!doctype html", "hwp document file", "onlyofficeform",
)
_XML_PROLOG = re.compile(r"(?:\s|<\?[^>]{0,500}\?>|<!--.{0,4000}?-->)*", re.DOTALL)


def xml_root_is(head: bytes, suffix: str) -> bool:
    """Que tras la declaracion, los comentarios y las instrucciones, la raiz sea la
    de ``suffix`` (``XML_ROOTS``), y que no haya nada de otros formatos (``_XML_OTHER``)."""
    root, namespace = XML_ROOTS[suffix]
    for mark, codec in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if head.startswith(mark):
            text = head[len(mark):].decode(codec, "ignore")
            break
    else:
        codec = "utf-16-le" if head[1:2] == b"\x00" else "utf-16-be" if head[:1] == b"\x00" else "utf-8"
        text = head.decode(codec, "ignore")
    lowered = text[: 8 * 1024].lower()
    if any(mark in lowered for mark in _XML_OTHER) or (suffix != ".fb2" and "<body" in lowered):
        return False
    rest = text[_XML_PROLOG.match(text).end():]  # type: ignore[union-attr]
    if not rest.startswith(root) or rest[len(root) : len(root) + 1] not in (" ", "\t", "\r", "\n"):
        return False
    tag_end = rest.find(">")
    return tag_end > 0 and namespace.search(rest[:tag_end]) is not None


MAX_ZIP_ENTRIES = 100_000
MAX_ZIP_TOTAL = 4 * 1024**3  # lo que x2t descomprime en disco, como mucho
# Lo que en un XML de un solo archivo (OpenDocument plano, FictionBook) podria
# hacer que su lector leyera otros archivos o la red, o se multiplicara: en
# UTF-8 y en UTF-16. Esos formatos no lo usan.
_XML_DECLS = tuple(
    word.encode(codec) for word in ("<!ENTITY", "<!DOCTYPE") for codec in ("utf-8", "utf-16-le", "utf-16-be")
)


_MINIZIP_BACK = 0xFFFF  # lo que mira minizip desde el final para encontrar el fin del indice
MAX_ZIP_DIRECTORY = 16 * 1024**2  # un indice mas grande (cientos de miles de entradas) no se lee
_MASK64 = (1 << 64) - 1  # minizip cuenta las posiciones con 64 bits, y dan la vuelta
_CENTRAL = struct.Struct("<4s6H3L5H2L")  # una entrada del indice, sin su nombre ni sus extras
_LOCAL = struct.Struct("<4s5H3L2H")  # la cabecera local de una entrada


@dataclass(frozen=True)
class ZipIndex:
    """El indice de un zip como lo ve minizip: donde empieza en el archivo, donde
    esta lo que lo cierra (el fin de indice, o el de zip64), cuantas entradas dice
    tener y cuanto hay delante del zip."""

    start: int
    end: int
    count: int
    before: int


@dataclass(frozen=True)
class ZipEntry:
    """Una entrada del indice como la lee minizip (la cabecera local, donde esta en el archivo)."""

    name: bytes
    flag: int
    method: int
    crc: int
    compressed: int
    size: int
    local: int


def _last_signature(fh: BinaryIO, size: int, signature: bytes) -> int | None:
    """Como minizip: la ultima ``signature`` de los ultimos 0xFFFF bytes (la del
    principio del archivo no cuenta)."""
    back = min(_MINIZIP_BACK, size)
    fh.seek(size - back)
    found = fh.read(back).rfind(signature)
    if found < 0 or size - back + found == 0:
        return None
    return size - back + found


def _zip_index(end: int, offset: int, size: int, count: int) -> ZipIndex | None:
    if end < (offset + size) & _MASK64:
        return None
    before = end - ((offset + size) & _MASK64)
    return ZipIndex((offset + before) & _MASK64, end, count, before)


def minizip_index(path: Path) -> ZipIndex | None:
    """El zip que abre el minizip de x2t (``unzOpen`` de minizip 1.1, el de zlib
    1.2.11 en ONLYOFFICE), o None si no lo ve como zip.

    Primero un localizador de zip64 en los ultimos 0xFFFF bytes (aunque no haya
    fin de indice normal) que apunte a un registro de zip64; si no, el ultimo fin
    de indice normal de esos bytes. Un disco, y tantas entradas en el como en total.
    """
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        locator = _last_signature(fh, size, b"PK\x06\x07")
        if locator is not None:
            fh.seek(locator)
            data = fh.read(20)
            if len(data) == 20:
                _sig, disk, record, disks = struct.unpack("<4sLQL", data)
                # Un registro en la posicion 0 tampoco cuenta (minizip lo toma por «no hay»).
                if disk == 0 and disks == 1 and 0 < record < size:
                    fh.seek(record)
                    data = fh.read(56)
                    if data[:4] == b"PK\x06\x06":
                        if len(data) < 56:
                            return None
                        _sig, _size, _made, _needed, disk, disk_cd, count_disk, count, cd_size, cd_offset = struct.unpack("<4sQ2H2L4Q", data)
                        if disk or disk_cd or count_disk != count:
                            return None
                        return _zip_index(record, cd_offset, cd_size, count)
        end = _last_signature(fh, size, b"PK\x05\x06")
        if end is None:
            return None
        fh.seek(end)
        data = fh.read(22)
        if len(data) < 22:
            return None
        _sig, disk, disk_cd, count_disk, count, cd_size, cd_offset, _comment = struct.unpack("<4s4H2LH", data)
        if disk or disk_cd or count_disk != count:
            return None
        return _zip_index(end, cd_offset, cd_size, count)


def minizip_entries(path: Path, index: ZipIndex) -> list[ZipEntry] | None:
    """Las entradas que recorre minizip (``unzGoToFirstFile`` y ``unzGoToNextFile``):
    desde el principio del indice, tantas como dice (con 0 o 0xFFFF, hasta la
    primera que no es una entrada), con sus extras de zip64 leidos a su manera.

    None si para eso tendria que leer fuera del indice (un zip normal nunca lo
    hace: su indice acaba justo donde lo que lo cierra) o hay demasiadas.
    """
    limit = index.end - index.start
    if not 0 <= limit <= MAX_ZIP_DIRECTORY:
        return None
    with open(path, "rb") as fh:
        fh.seek(index.start)
        data = fh.read(limit + 4)
    if len(data) < limit + 4:
        return None
    found: list[ZipEntry] = []
    pos = 0
    while True:
        if data[pos : pos + 4] != b"PK\x01\x02":
            return found  # minizip para aqui (lo normal: en lo que cierra el indice)
        if pos + _CENTRAL.size > limit:
            return None
        (_sig, _made, _needed, flag, method, _time, _date, crc, compressed, size,
         name_size, extra_size, comment_size, _disk, _internal, _external, offset) = _CENTRAL.unpack_from(data, pos)
        following = pos + _CENTRAL.size + name_size + extra_size + comment_size
        if following > limit:
            return None
        name = data[pos + _CENTRAL.size : pos + _CENTRAL.size + name_size]
        # Los extras: del de zip64 (0x0001) lee lo que haga falta y sigue desde ahi,
        # aunque el bloque diga que ocupa otra cosa.
        at, read = pos + _CENTRAL.size + name_size, 0
        while read < extra_size:
            if at + 4 > limit:
                return None
            header, length = struct.unpack_from("<2H", data, at)
            at += 4
            if header == 0x0001:
                values = [size, compressed, offset]
                for i, value in enumerate(values):
                    if value == 0xFFFFFFFF:
                        if at + 8 > limit:
                            return None
                        (values[i],) = struct.unpack_from("<Q", data, at)
                        at += 8
                size, compressed, offset = values
            else:
                at += length
            read += 4 + length
        found.append(ZipEntry(name, flag, method, crc, compressed, size, (offset + index.before) & _MASK64))
        if len(found) > MAX_ZIP_ENTRIES:
            return None
        if index.count != 0xFFFF and len(found) == index.count:
            return found
        pos = following


def _raw_name(info: zipfile.ZipInfo) -> bytes:
    """El nombre tal cual esta en el zip (Python lo leyo en UTF-8 o en cp437, segun la marca)."""
    return info.orig_filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437")


def _same_entries(entries: list[ZipEntry], infos: list[zipfile.ZipInfo]) -> bool:
    """Que minizip y Python leen las mismas entradas: nombre, metodo, tamanos y
    donde empieza cada una."""
    if len(entries) != len(infos):
        return False
    return all(
        (entry.name, entry.flag, entry.method, entry.crc, entry.compressed, entry.size, entry.local)
        == (_raw_name(info), info.flag_bits, info.compress_type, info.CRC, info.compress_size, info.file_size, info.header_offset)
        for entry, info in zip(entries, infos)
    )


def minizip_opens(path: Path, info: zipfile.ZipInfo) -> bool:
    """Si minizip abre la entrada (``unz64local_CheckCurrentFileCoherencyHeader``):
    su cabecera local dice lo mismo que el indice. Si no, x2t la da por leida con
    lo que hubiera en la memoria."""
    with open(path, "rb") as fh:
        fh.seek(info.header_offset)
        head = fh.read(_LOCAL.size)
    if len(head) < _LOCAL.size:
        return False
    signature, _needed, flags, method, _time, _date, crc, compressed, size, name_size, _extra = _LOCAL.unpack(head)
    if signature != b"PK\x03\x04" or method != info.compress_type or method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return False
    if not flags & 0x8 and (
        crc != info.CRC
        or compressed not in (0xFFFFFFFF, info.compress_size)
        or size not in (0xFFFFFFFF, info.file_size)
    ):
        return False
    return name_size == len(_raw_name(info))


def _python_directory(path: Path) -> int | None:
    """Cuanto indice va a leer zipfile, que lo lee entero al abrir el zip: lo que
    dice el fin de indice que encuentra el (``_EndRecData``, el mismo que usa ZipFile)."""
    with open(path, "rb") as fh:
        end = zipfile._EndRecData(fh)  # noqa: SLF001
    return int(end[zipfile._ECD_SIZE]) if end else None  # noqa: SLF001


def zip_is_safe(path: Path, prefix_allowed: bool = False) -> bool:
    """Un zip que x2t va a leer: el mismo para minizip y para Python, nada delante
    (salvo ``prefix_allowed``), un indice, un numero de entradas y un tamano total
    razonables, y ningun nombre que salga de su carpeta (``..``, absoluto, con
    unidad) o lleve un cero (x2t lo corta ahi).

    minizip y Python buscan el indice de distinta manera (hasta donde miran desde
    el final, el zip64, cuantas entradas leen, los extras de zip64): un zip hecho
    a proposito haria que cada uno viera otro, y x2t leeria uno sin comprobar.
    Asi que se recorre como minizip y tiene que salir lo mismo que en Python.
    """
    try:
        seen = minizip_index(path)
        if seen is None or seen.count > MAX_ZIP_ENTRIES or (seen.before and not prefix_allowed):
            return False
        entries = minizip_entries(path, seen)
        if entries is None:
            return False
        # Si Python ve otro indice, no se acepta; pero antes de leerlo, que no sea enorme.
        python = _python_directory(path)
        if python is None or python > MAX_ZIP_DIRECTORY:
            return False
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            start = archive.start_dir
        size = path.stat().st_size
    except (zipfile.BadZipFile, OSError, ValueError, struct.error, EOFError, NotImplementedError, OverflowError):
        return False
    if start != seen.start or not _same_entries(entries, infos):
        return False
    total = 0
    for info in infos:
        name = info.orig_filename.replace("\\", "/")
        if "\x00" in name or name.startswith("/") or (len(name) > 1 and name[1] == ":") or ".." in name.split("/"):
            return False
        if info.header_offset + _LOCAL.size > size:
            return False  # su cabecera local, fuera del archivo
        total += info.file_size
        if total > MAX_ZIP_TOTAL:
            return False
    return True


def archive_is_safe(path: Path, head: bytes) -> bool:
    """Lo que x2t podria leer como zip, sea cual sea su nombre o su principio (un
    zip admite cualquier cosa delante, como un RTF; y minizip lo ve aunque Python
    no): si lo es para alguno de los dos, que sea seguro (``zip_is_safe``). Si
    empieza como un zip, sin nada delante."""
    if head.startswith(b"PK\x03\x04"):
        return zip_is_safe(path)
    if minizip_index(path) is None and not zipfile.is_zipfile(path):
        return True
    return zip_is_safe(path, prefix_allowed=True)


# Las codificaciones en las que ``_XML_DECLS`` se ve tal cual: UTF-8, UTF-16 y
# las de un byte que dejan igual lo ASCII (las de los libros FB2 en ruso, por
# ejemplo). Con otra (UTF-7, UCS-4, EBCDIC, las que cambian de modo como ISO-2022),
# un «<!DOCTYPE» se podria escribir sin esos bytes.
_XML_ENCODINGS = re.compile(
    r"^(utf-?8|utf-?16(le|be)?|(us-)?ascii|iso[-_]?8859-\d{1,2}|latin-?\d{1,2}|(windows|cp)-?125\d|koi8-[ru])$",
    re.IGNORECASE,
)
_XML_ENCODING = re.compile(r"""encoding\s*=\s*(["'])([^"']{0,40})\1""")
_UCS4 = (b"<\x00\x00\x00", b"\x00\x00\x00<", b"\x00<\x00\x00", b"\x00\x00<\x00")


def _plain_encoding(head: bytes) -> bool:
    """Que la declaracion del XML (si la tiene) diga una codificacion de ``_XML_ENCODINGS``."""
    if head.startswith(_UCS4) or head.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        return False
    for mark, codec in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if head.startswith(mark):
            text = head[len(mark):].decode(codec, "ignore")
            break
    else:
        # Sin marca: UTF-16 se ve por los ceros del «<».
        codec = "utf-16-le" if head[1:2] == b"\x00" else "utf-16-be" if head[:1] == b"\x00" else "utf-8"
        text = head.decode(codec, "ignore")
    text = text.lstrip()
    if not text.startswith("<?xml"):
        return True  # sin declaracion: UTF-8 o UTF-16
    end = text.find("?>")
    if end < 0:
        return False
    declared = _XML_ENCODING.search(text[:end])
    if "encoding" in text[:end] and declared is None:
        return False
    return declared is None or _XML_ENCODINGS.match(declared.group(2).strip()) is not None


def xml_is_plain(path: Path) -> bool:
    """Un XML sin declaraciones de tipo ni entidades (ver ``_XML_DECLS``), leido
    por partes, y en una codificacion en la que se vean (``_plain_encoding``)."""
    overlap = max(len(d) for d in _XML_DECLS) - 1
    tail = b""
    try:
        with open(path, "rb") as fh:
            if not _plain_encoding(fh.read(1024)):
                return False
            fh.seek(0)
            while chunk := fh.read(1024**2):
                block = tail + chunk
                if any(d in block for d in _XML_DECLS):
                    return False
                tail = block[-overlap:]
    except OSError:
        return False
    return True


def looks_xml(head: bytes) -> bool:
    """El principio de un XML (OpenDocument de un solo archivo, FictionBook): «<» tras la marca y los espacios."""
    for mark, codec in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if head.startswith(mark):
            return head[len(mark):].decode(codec, "ignore").lstrip().startswith("<")
    return head.lstrip().startswith(b"<")


def csv_delimiter(text: str, fallback: str = ",") -> int:
    """El separador de un CSV: el que aparece en todas las lineas y lo mismo en cada una.

    Se cuenta fuera de las comillas en las primeras lineas; gana el que esta en
    mas lineas con el mismo numero de apariciones (y, a igualdad, el que mas
    sale). Sin ninguno, el de ``fallback`` (punto y coma en espanol, como Excel).
    """
    lines = [line for line in text.splitlines()[:50] if line.strip()][:-1] or text.splitlines()[:1]
    best: tuple[int, int, int] | None = None
    best_char = fallback
    for char in CSV_DELIMITERS:
        counts = []
        for line in lines:
            inside, count = False, 0
            for c in line:
                if c == '"':
                    inside = not inside
                elif c == char and not inside:
                    count += 1
            counts.append(count)
        present = [n for n in counts if n > 0]
        if not present:
            continue
        common = max(set(present), key=present.count)
        score = (sum(1 for n in counts if n == common), common, sum(present))
        if best is None or score > best:
            best, best_char = score, char
    return CSV_DELIMITERS[best_char]


# ------------------------------------------------- fuentes que usa un documento

# Partes de cada formato donde se nombran las fuentes, y como.
_FONT_PARTS = re.compile(
    r"^(word/fontTable\.xml|word/theme/theme\d+\.xml|xl/styles\.xml|xl/theme/theme\d+\.xml"
    r"|ppt/theme/theme\d+\.xml|ppt/slides/slide\d+\.xml|ppt/slideMasters/slideMaster\d+\.xml|ppt/slideLayouts/slideLayout\d+\.xml"
    r"|content\.xml|styles\.xml)$"
)
_FONT_PATTERNS = (
    re.compile(r'<w:font\s+w:name="([^"]{1,200})"'),
    re.compile(r'<a:latin\s+typeface="([^"]{1,200})"'),
    re.compile(r'<name\s+val="([^"]{1,200})"'),
    re.compile(r'<style:font-face\b[^>]*?\bsvg:font-family="([^"]{1,200})"'),
)
_RTF_FONT = re.compile(r"\\f\d+(?:\\[a-z]+-?\d*\s?)*\s*([^\\;{}]{1,200});")
MAX_FONT_PART = 32 * 1024**2
MAX_FONTS = 60


def _font_name(raw: str) -> str | None:
    name = html.unescape(raw).strip().strip("'\"").strip()
    # Las del tema («+mn-lt») no son nombres de fuente; tampoco los raros.
    if not name or name.startswith("+") or len(name) > 64 or any(ord(c) < 32 for c in name):
        return None
    return name


# Los comprimidos de Office y OpenDocument (con macros y plantillas), donde se buscan.
_ZIPPED_WITH_FONTS = frozenset({
    ".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm",
    ".odt", ".ott", ".ods", ".ots", ".odp", ".otp",
})


def used_fonts(source: Path, suffix: str) -> list[str]:
    """Las fuentes que nombra un documento (las de su tabla, su tema, sus estilos). Sin errores: si no se puede, ninguna."""
    found: list[str] = []
    try:
        if suffix == ".rtf":
            with open(source, "rb") as handle:
                head = handle.read(512 * 1024).decode("latin-1")
            start = head.find("{\\fonttbl")
            texts = [head[start : start + 64 * 1024]] if start >= 0 else []
            patterns: tuple[re.Pattern[str], ...] = (_RTF_FONT,)
        elif suffix in _ZIPPED_WITH_FONTS:
            texts = []
            with zipfile.ZipFile(source) as archive:
                for info in archive.infolist()[:20_000]:
                    if not _FONT_PARTS.match(info.filename) or info.file_size > MAX_FONT_PART:
                        continue
                    with archive.open(info) as part:
                        texts.append(part.read(MAX_FONT_PART).decode("utf-8", "ignore"))
            patterns = _FONT_PATTERNS
        else:
            return []
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError, EOFError):
        return []
    seen: set[str] = set()
    for text in texts:
        for pattern in patterns:
            for match in pattern.finditer(text):
                name = _font_name(match.group(1))
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    found.append(name)
                    if len(found) >= MAX_FONTS:
                        return found
    return found


class OfficeUnavailable(Exception):
    """La pieza no esta instalada o no es una pieza de Molino."""


# El conversor de la pieza: el de Windows o el de Linux (office/build.py arma
# cada una en su sistema).
X2T_NAME = "x2t.exe" if os.name == "nt" else "x2t"


@dataclass(frozen=True)
class Piece:
    """Una pieza instalada y, si ya existe, el indice de fuentes de este equipo."""

    root: Path
    fonts: Path | None = None
    # Las fuentes instaladas «solo en Molino» (office\own-fonts), si hay.
    own_fonts: Path | None = None

    @property
    def converter(self) -> Path:
        return self.root / "converter"

    @property
    def x2t(self) -> Path:
        return self.converter / X2T_NAME

    @property
    def themes(self) -> Path:
        return self.root / "editors" / "sdkjs" / "slide" / "themes"

    @property
    def engine_fonts(self) -> Path:
        return self.root / "fonts"


def check_piece(root: Path) -> Path:
    """``root`` resuelta si es una pieza de Molino entera (manifiesto y conversor); si no, OfficeUnavailable."""
    try:
        resolved = root.resolve(strict=True)
        manifest = json.loads((resolved / "manifest.json").read_text(encoding="utf-8"))
        ok = isinstance(manifest, dict) and manifest.get("piece") == "office" and (resolved / "converter" / X2T_NAME).is_file()
    except (OSError, ValueError):
        ok = False
    if not ok:
        raise OfficeUnavailable(str(root))
    return resolved


def piece_version(root: Path) -> str | None:
    """La version que dice el manifiesto de la pieza de ``root`` (None si no hay pieza o no se puede leer)."""
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = manifest.get("version") if isinstance(manifest, dict) and manifest.get("piece") == "office" else None
    return version if isinstance(version, str) else None


def check_fonts(folder: Path) -> Path:
    """``folder`` resuelta si tiene el indice de fuentes (AllFonts.js y font_selection.bin)."""
    try:
        resolved = folder.resolve(strict=True)
        ok = all((resolved / name).is_file() for name in ("AllFonts.js", "font_selection.bin"))
    except OSError:
        ok = False
    if not ok:
        raise OfficeUnavailable(str(folder))
    return resolved


OWN_FONTS = "own-fonts"


def own_fonts(office_root: Path) -> Path | None:
    """La carpeta de las fuentes instaladas solo en Molino (``office\\own-fonts``), resuelta; None si no hay.

    La crea la aplicacion al instalar la primera (fontcatalog.ts). Tiene que
    estar dentro de ``office_root``: un enlace que lleve a otro sitio no vale.
    """
    folder = office_root / OWN_FONTS
    try:
        if folder.is_symlink() or not folder.is_dir():
            return None
        resolved = folder.resolve(strict=True)
        return resolved if resolved.is_relative_to(office_root.resolve(strict=True)) else None
    except OSError:
        return None


def user_font_dirs() -> list[Path]:
    """Carpetas de fuentes del usuario que el contenedor no puede leer por si solo.

    Las de Windows (C:\\Windows\\Fonts) se leen sin permiso. Estas no: las
    instaladas solo para el usuario y las que descarga Office (Aptos, en
    ``FontCache\\4\\CloudFonts``). Sin permiso, x2t no las ve y las cambia por
    otras (Aptos sale en Arial).

    En Linux, las de la carpeta personal (``~/.local/share/fonts`` y
    ``~/.fonts``); las del sistema estan en /usr, que el aislado ya lee.
    """
    if os.name != "nt":
        home = Path.home()
        data = os.environ.get("XDG_DATA_HOME", "")
        data_home = Path(data) if data and os.path.isabs(data) else home / ".local" / "share"
        return [p for p in (data_home / "fonts", home / ".fonts") if p.is_dir()]
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return []
    base = Path(local) / "Microsoft"
    return [p for p in (base / "Windows" / "Fonts", base / "FontCache" / "4" / "CloudFonts") if p.is_dir()]


def x2t_command(piece: Piece, work_root: Path, job: dict[str, Any]) -> list[str]:
    """La orden de x2t para un trabajo del motor: ``{"task": ruta}`` o ``{"fonts": carpeta}``.

    Las rutas van relativas a la carpeta del motor y solo valen las de forma
    fija; si no, ValueError. Nada mas que estas dos formas de llamar a x2t.
    El indice de fuentes lleva las del equipo (x2t las busca solo), las de la
    pieza, las instaladas solo en Molino y, el propio de un documento
    (``o<id>/index``), sus letras incrustadas (``o<id>/fonts``).
    """
    task, fonts = job.get("task"), job.get("fonts")
    if isinstance(task, str) and TASK_PATH.match(task) and fonts is None:
        return [str(piece.x2t), str(work_root / task)]
    if isinstance(fonts, str) and task is None:
        own = [str(piece.own_fonts)] if piece.own_fonts else []
        if FONTS_PATH.match(fonts):
            return [str(piece.x2t), "-create-allfonts", str(work_root / fonts), str(piece.engine_fonts), *own]
        doc = DOC_INDEX_PATH.match(fonts)
        if doc:
            return [str(piece.x2t), "-create-allfonts", str(work_root / fonts), str(piece.engine_fonts), *own, str(work_root / doc.group(1) / "fonts")]
    raise ValueError("trabajo de x2t no valido")


def x2t_environment(temp: Path) -> dict[str, str]:
    """Entorno minimo de x2t (sin las variables del usuario)."""
    if os.name != "nt":
        # Linux: x2t busca sus bibliotecas en su carpeta (RPATH $ORIGIN) y las
        # fuentes del equipo a partir de HOME.
        env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(temp), "LANG": "C.UTF-8"}
        home = os.environ.get("HOME")
        if home and os.path.isabs(home):
            env["HOME"] = home
        return env
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    env = {
        "SystemRoot": system_root,
        "windir": os.environ.get("windir", system_root),
        "PATH": f"{system_root}\\System32;{system_root}",
        "TEMP": str(temp),
        "TMP": str(temp),
    }
    # Windows las necesita para preparar el proceso en el contenedor (sin
    # ellas, error 203); x2t no puede abrir esas carpetas.
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def _escape(value: object) -> str:
    text = str(value)
    if any(ord(c) < 32 and c not in "\t\n\r" for c in text):
        raise ValueError("caracter de control en la tarea de x2t")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")


def task_xml(fields: dict[str, object]) -> str:
    """La tarea de x2t (TaskQueueDataConvert) con los campos dados, escapados."""
    body = "".join(f"<{name}>{_escape(value)}</{name}>" for name, value in fields.items())
    return f'<?xml version="1.0" encoding="utf-8"?><TaskQueueDataConvert>{body}</TaskQueueDataConvert>'


def json_options(raw: Any) -> str | None:
    """Opciones de la conversion (m_sJsonParams): un objeto JSON pequeno, vuelto a escribir."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("opciones no validas")
    text = json.dumps(raw, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(text) > MAX_OPTIONS:
        raise ValueError("opciones demasiado grandes")
    return text


# ------------------------------------------------------- indice de fuentes

_ASSIGNMENT = re.compile(r'\s*window\["([A-Za-z_]+)"\]\s*=\s*')
_INDEX_KEYS = ("__all_fonts_js_version__", "__fonts_files", "__fonts_infos", "__fonts_ranges", "g_fonts_selection_bin")
_BASE64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")


def clean_font_index(text: str) -> str:
    """Lee AllFonts.js como datos y lo vuelve a escribir: asi no puede llevar codigo.

    Los editores lo cargan como JavaScript. Lo escribe x2t, que podria haber
    leido una fuente maliciosa; por eso no se entrega tal cual: se leen sus
    cinco asignaciones (numeros, rutas, nombres y una cadena en base64) como
    JSON, se comprueban los tipos y se escriben de nuevo. Si algo no encaja,
    ValueError.
    """
    values = _index_values(text)
    files, infos, ranges = values["__fonts_files"], values["__fonts_infos"], values["__fonts_ranges"]

    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=True, separators=(",", ":"))

    lines = [f'window["__all_fonts_js_version__"] = {values["__all_fonts_js_version__"]};']
    lines.append('window["__fonts_files"] = [\n' + ",\n".join(dump(f) for f in files) + "\n];")
    lines.append('window["__fonts_infos"] = [\n' + ",\n".join(dump(i) for i in infos) + "\n];")
    lines.append(f'window["__fonts_ranges"] = {dump(ranges)};')
    lines.append(f'window["g_fonts_selection_bin"] = {dump(values["g_fonts_selection_bin"])};')
    return "\n\n".join(lines) + "\n"


def index_families(text: str) -> set[str]:
    """Las familias de un indice de fuentes (AllFonts.js), en minusculas. ValueError si no es un indice."""
    return {info[0].lower() for info in _index_values(text)["__fonts_infos"]}


def _index_values(text: str) -> dict[str, Any]:
    """Las cinco asignaciones de AllFonts.js, leidas como JSON y con sus tipos comprobados."""
    values: dict[str, Any] = {}
    decoder = json.JSONDecoder()
    at = 0
    text = text.lstrip("\ufeff")
    while at < len(text) and text[at:].strip():
        match = _ASSIGNMENT.match(text, at)
        if not match or match.group(1) not in _INDEX_KEYS or match.group(1) in values:
            raise ValueError("indice de fuentes no valido")
        value, end = decoder.raw_decode(text, match.end())
        values[match.group(1)] = value
        rest = re.compile(r"\s*;").match(text, end)
        if not rest:
            raise ValueError("indice de fuentes no valido")
        at = rest.end()
    if set(values) != set(_INDEX_KEYS):
        raise ValueError("indice de fuentes incompleto")
    files, infos, ranges = values["__fonts_files"], values["__fonts_infos"], values["__fonts_ranges"]
    ok = (
        values["__all_fonts_js_version__"] in (1, 2)
        and isinstance(files, list) and all(isinstance(f, str) and 0 < len(f) < 1024 for f in files)
        and isinstance(infos, list)
        and all(
            isinstance(i, list) and len(i) == 9 and isinstance(i[0], str) and len(i[0]) < 512
            and all(isinstance(n, int) and not isinstance(n, bool) and -1 <= n < 1_000_000 for n in i[1:])
            for i in infos
        )
        and isinstance(ranges, list) and all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 2**31 for n in ranges)
        and isinstance(values["g_fonts_selection_bin"], str) and _BASE64.match(values["g_fonts_selection_bin"]) is not None
    )
    if not ok:
        raise ValueError("indice de fuentes no valido")
    return values


# ------------------------------------------------------- PDF que escribe x2t

# Una orden de color seguida directamente de una de pintar: pintar sin trazado.
# En PDF, entre el trazado y la orden que lo pinta no puede ir nada mas (ISO
# 32000-1, 8.5.1), asi que esa orden no tiene forma y no dibuja nada. x2t
# escribe una orden por linea.
_PAINT_WITHOUT_PATH = re.compile(
    rb"(?m)^((?:[^\n%]*[ \t\]])?(?:scn|SCN|sc|SC|rg|RG|g|G|k|K|cs|CS)\r?\n)(?:[fF]\*?|[bB]\*?|[sS])\r?\n"
)


def clean_pdf(path: Path) -> int:
    """Quita de un PDF de x2t las ordenes de pintar sin trazado. Devuelve cuantas.

    x2t escribe a veces un relleno sin forma (graficos de Excel con relleno de
    trama: ``/Pattern cs /P5 scn f``), que el formato PDF no permite. No dibuja
    nada, pero cuelga a MuPDF 1.28.2 (el de Molino PDF; ver paint_guard.py) y a
    otros lectores que usan esa version. Quitarlo no cambia lo que se ve.

    Solo lee y reescribe los flujos de contenido (paginas, formularios XObject y
    tramas), sin interpretar ninguno, y guarda de forma incremental. Va en el
    motor aislado: el PDF sale de un documento de fuera.
    """
    import pymupdf

    from . import brotli_guard

    # x2t no escribe Brotli, pero el PDF sale de un documento de fuera: antes de
    # que MuPDF lo lea (y aqui se descomprimen sus contenidos), el freno de siempre.
    brotli_guard.check_file(path)
    doc = pymupdf.open(path)
    try:
        brotli_guard.check_document(doc)
        streams = {x for page in doc for x in page.get_contents()}
        for x in range(1, doc.xref_length()):
            if doc.xref_is_stream(x) and (
                doc.xref_get_key(x, "Subtype") == ("name", "/Form") or doc.xref_get_key(x, "PatternType") == ("int", "1")
            ):
                streams.add(x)
        removed = 0
        for x in sorted(streams):
            cleaned, n = _PAINT_WITHOUT_PATH.subn(rb"\1", doc.xref_stream(x))
            if n:
                doc.update_stream(x, cleaned)
                removed += n
        if removed:
            if doc.can_save_incrementally():
                doc.save(path, incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            else:
                temp = path.with_name(path.name + ".limpio")
                doc.save(temp, garbage=0, deflate=True)
                doc.close()
                temp.replace(path)
        return removed
    finally:
        if not doc.is_closed:
            doc.close()


# Con esta orden en la tarea, x2t escribe PDF/A (m_nFormatTo sigue siendo PDF;
# con el codigo de PDF/A, 521, x2t no convierte desde Editor.bin).
PDFA_TASK = {"m_bIsPDFA": "true"}
_LEVEL_A = b"<pdfaid:conformance>A</pdfaid:conformance>"
_LEVEL_B = b"<pdfaid:conformance>B</pdfaid:conformance>"


def settle_pdfa(path: Path) -> str | None:
    """Deja que un PDF/A de x2t diga solo lo que es de verdad. Devuelve lo que declara al final («2B»).

    x2t (ONLYOFFICE 10) declara PDF/A-2a, el nivel «accesible», pero en ese
    modo no escribe la estructura del documento (etiquetas), que ese nivel
    exige: lo que tiene es el nivel basico, PDF/A-2b. Se rebaja la declaracion
    cambiando una letra en los metadatos XMP, que x2t escribe sin comprimir:
    ningun byte del archivo se mueve. Si no se encuentra asi, se reescriben
    los metadatos con PyMuPDF en una actualizacion incremental (sin comprimir,
    como exige PDF/A).

    Solo se cambia lo que se declara: lo demas (perfil de salida, letras
    incrustadas…) es como lo escribe x2t. Ver pdfcheck.py: no es una
    validacion completa de la norma.
    """
    import pymupdf

    from . import pdfcheck

    with pymupdf.open(path) as doc:
        claim = pdfcheck.pdfa_claim(doc)
        if claim is None or not claim.endswith("A") or pdfcheck.is_tagged(doc):
            return claim
    data = path.read_bytes()
    if data.count(_LEVEL_A) == 1:
        at = data.index(_LEVEL_A)
        with open(path, "r+b") as handle:
            handle.seek(at)
            handle.write(_LEVEL_B)
    else:
        with pymupdf.open(path) as doc:
            xmp = doc.get_xml_metadata()
            fixed = re.sub(r"(pdfaid:conformance\s*(?:>|=\s*[\"'])\s*)[Aa]", r"\1B", xmp, count=1)
            doc.set_xml_metadata(fixed)
            doc.save(path, incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
    with pymupdf.open(path) as doc:
        return pdfcheck.pdfa_claim(doc)


# --------------------------------------------------------------- video y audio

# Al guardar un .pptx con video o audio, x2t escribe sus referencias como
# «maskFile.mp4» sin el archivo (la app de escritorio de ONLYOFFICE lo pone
# despues). Molino lo arregla aqui: la portada de cada medio lleva su nombre
# (un fragmento tEXt «molino-media» del PNG, src/main/officewin.ts) y con eso se
# mete el archivo en ppt/media y se corrigen sus relaciones.

AV_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}
_AV_NAME = re.compile(r"^media-[0-9a-f]{12}\.(mp4|m4v|mov|webm|mp3|wav|m4a|ogg)$")
_PIC = re.compile(r"<p:pic>.*?</p:pic>", re.DOTALL)
_MEDIA_LINK = re.compile(r'<a:(?:videoFile|audioFile) r:link="(rId\d+)"')
_MEDIA_EMBED = re.compile(r'<p14:media [^>]*r:embed="(rId\d+)"')
_BLIP = re.compile(r'<a:blip r:embed="(rId\d+)"')


def _png_media_name(data: bytes) -> str | None:
    """El nombre del medio que lleva una portada de Molino (tEXt «molino-media»), o None."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    at = 8
    while at + 8 <= len(data):
        length = int.from_bytes(data[at : at + 4], "big")
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        if kind == b"tEXt" and body.startswith(b"molino-media\x00"):
            name = body[len(b"molino-media\x00") :].decode("latin-1", "replace")
            return name if _AV_NAME.match(name) else None
        if kind == b"IEND":
            break
        at += 12 + length
    return None


def embed_media(pptx: Path, media_dir: Path) -> int:
    """Mete en el .pptx los videos y audios de Molino que x2t dejo como «maskFile». Devuelve cuantos."""
    with zipfile.ZipFile(pptx) as z:
        names = z.namelist()
        if not any("maskFile." in z.read(n).decode("utf-8", "replace") for n in names if n.endswith(".rels") and n.startswith("ppt/slides/_rels/")):
            return 0
        parts = {n: z.read(n) for n in names}
    added: dict[str, bytes] = {}
    fixed = 0
    for slide in [n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)]:
        rels_name = f"ppt/slides/_rels/{slide.rsplit('/', 1)[1]}.rels"
        if rels_name not in parts:
            continue
        xml = parts[slide].decode("utf-8")
        rels = parts[rels_name].decode("utf-8")
        targets = dict(re.findall(r'<Relationship Id="(rId\d+)"[^>]*Target="([^"]*)"', rels))
        for pic in _PIC.findall(xml):
            links = _MEDIA_LINK.findall(pic) + _MEDIA_EMBED.findall(pic)
            blip = _BLIP.search(pic)
            if not links or not blip or blip.group(1) not in targets:
                continue
            image = "ppt/" + targets[blip.group(1)].replace("../", "")
            name = _png_media_name(parts.get(image, b""))
            if not name or not (media_dir / name).is_file():
                # Un medio que venia en el archivo (al abrirlo, x2t lo saca con otro nombre): el
                # unico de esa clase que quede sin usar.
                wanted = Path(targets.get(links[0], "")).suffix.lower()
                spare = [p.name for p in sorted(media_dir.glob(f"*{wanted}")) if wanted in AV_TYPES and f"ppt/media/{p.name}" not in added]
                name = spare[0] if len(spare) == 1 and _SAFE_MEDIA.match(spare[0]) else None
            source = media_dir / name if name else None
            if not name or source is None or not source.is_file() or source.is_symlink():
                continue
            added[f"ppt/media/{name}"] = source.read_bytes()
            for rid in links:
                # Una relacion interna al archivo del medio (como las que escribe PowerPoint).
                rels = re.sub(
                    rf'(<Relationship Id="{rid}"[^>]*?)Target="[^"]*"( TargetMode="External")?',
                    lambda m: f'{m.group(1)}Target="../media/{name}"',
                    rels,
                )
            fixed += 1
        parts[rels_name] = rels.encode("utf-8")
    if not fixed:
        return 0
    types = parts["[Content_Types].xml"].decode("utf-8")
    for ext in {Path(n).suffix.lower() for n in added}:
        if f'Extension="{ext[1:]}"' not in types:
            types = types.replace("<Default ", f'<Default Extension="{ext[1:]}" ContentType="{AV_TYPES[ext]}"/><Default ', 1)
    parts["[Content_Types].xml"] = types.encode("utf-8")
    parts.update(added)
    # Sin los «maskFile» que ya no se usan.
    temp = pptx.with_suffix(".tmp")
    with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in parts.items():
            if "/maskFile." in name:
                continue
            compress = zipfile.ZIP_STORED if Path(name).suffix.lower() in AV_TYPES else zipfile.ZIP_DEFLATED
            out.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), data, compress_type=compress)
    temp.replace(pptx)
    return fixed
