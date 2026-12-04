"""Documentos, Hojas y Presentaciones: abrir, guardar y exportar con x2t (ver office.py).

Cada documento abierto es una carpeta del motor (``o`` + 16 cifras) con lo que
leen los editores y x2t:

* ``doc/Editor.bin``: el documento en el formato de trabajo de los editores;
* ``doc/media/``: sus imagenes (las que traia y las que se anaden);
* ``doc/changes/changes0.json``: los cambios que ha hecho el editor desde que
  se abrio, como los apunta el nativo de ONLYOFFICE (``"cambio",`` uno tras
  otro). Al guardar, x2t aplica esos cambios a Editor.bin.
* ``embedded/``: las letras incrustadas de un .docx, para volver a meterlas al
  guardarlo (docfonts.py); ``fonts/`` e ``index/``, las que no estan en el
  equipo y el indice de fuentes propio del documento, con el que se dibuja.

El documento original no se toca hasta guardar: la copia que se abre se borra
en cuanto x2t la ha convertido. Cada conversion va en una subcarpeta propia
(``x-`` + 12 cifras) con su tarea y su temporal, que se borra al terminar.
Tambien de paso, en ``c-`` + 12 cifras y borradas al terminar: una copia que da el
editor, con las imagenes del documento (combinar correspondencia,
``office.saveCopy``), u otro documento convertido para compararlo con este
(``office.readOther``).
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal
from xml.parsers.expat import ExpatError

from pydantic import Field, StringConstraints

from .. import docfonts, documents, htmlfix, office, recovery, x2tformat
from ..errors import EngineError, invalid, not_found, unsupported
from ..i18n import _, language
from ..models import Params, PathStr
from ..server import Ctx, Reply, method

log = logging.getLogger("molino.office")

OfficeDocId = Annotated[str, StringConstraints(pattern=r"^o[0-9a-f]{16}$")]
# La contrasena de un documento cifrado (como las de Word, Excel y PowerPoint): sin
# caracteres de control (va en la tarea de x2t) y como mucho 255.
DocPassword = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")]
# Firmas de los formatos que se abren: comprimidos (OOXML, ODF, EPUB y los de
# Apple), OLE (doc, xls, ppt) y RTF; los de texto y XML se miran aparte
# (office_open). Lo demas no llega a x2t (A05:2025).
# Con que se puede comparar o combinar un documento (lo que ofrece la aplicacion).
COMPARE_SUFFIXES = frozenset({".docx", ".docm", ".dotx", ".dotm", ".doc", ".dot", ".odt", ".ott", ".rtf"})
_MAGIC = (b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"{\\rtf")
# Como empieza el formato de trabajo de cada editor (Editor.bin).
_CANVAS_SIGNATURES = {"word": b"DOCY", "cell": b"XLSY", "slide": b"PPTY"}
# Imagenes que se pueden anadir a un documento: solo de mapa de bits, por su firma.
_IMAGES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".webp": (b"RIFF",),
}
# Codigos de salida de x2t que no son un fallo del motor (ver common/x2t de
# ONLYOFFICE): documento cifrado o con contrasena.
_X2T_PROTECTED = {90, 91}


@dataclass
class OfficeDoc:
    id: str
    kind: str
    folder: Path
    # Donde empieza cada cambio apuntado en changes0.json (para deshacer un tramo).
    offsets: list[int] = field(default_factory=list)
    # Para recuperarlo tras un cierre inesperado (recovery.py): su nombre y si
    # tiene cambios que no se han guardado.
    name: str = ""
    dirty: bool = False
    # El indice de fuentes propio (con sus letras incrustadas), si lo tiene.
    index: Path | None = None
    # Su contrasena, si esta cifrado: solo en memoria, para volver a cifrarlo al guardar.
    password: str | None = field(default=None, repr=False)
    # El archivo del usuario y su tamano y fecha al abrirlo o guardarlo, para no
    # pisar sin avisar lo que otro programa (o la nube) haya cambiado despues.
    source: str | None = field(default=None, repr=False)
    source_stat: tuple[int, int] | None = None

    def note(self) -> None:
        recovery.note_office(self.folder, self.name or "?", self.kind, self.dirty)

    @property
    def doc(self) -> Path:
        return self.folder / "doc"

    @property
    def changes(self) -> Path:
        return self.doc / "changes" / "changes0.json"

    def remove(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def _piece(ctx: Ctx, *, fonts: bool = True) -> office.Piece:
    piece = ctx.engine.office
    if piece is None:
        raise unsupported(_("Documentos, Hojas y Presentaciones no están instalados."))
    if fonts and piece.fonts is None:
        # La aplicacion crea el indice de fuentes al configurar la pieza: sin
        # el, x2t cambiaria todas las letras por otras.
        raise EngineError("office_fonts", _("Las fuentes del equipo aún no están preparadas. Inténtalo dentro de un momento."))
    return piece


def _doc(ctx: Ctx, doc_id: str) -> OfficeDoc:
    try:
        return ctx.engine.office_docs[doc_id]
    except KeyError:
        raise not_found(_("El documento ya no está abierto.")) from None


def _run(ctx: Ctx, piece: office.Piece, job: dict[str, str]) -> int:
    """Lanza x2t (en el motor aislado, a traves del intermediario) y devuelve su codigo."""
    return ctx.engine.host.run_office(ctx.engine.work_root, piece, job, ctx.check_cancel)


def _lcid() -> int:
    return office.LCID.get(language(), office.LCID["en"])


def _convert(ctx: Ctx, piece: office.Piece, folder: Path, fields: dict[str, object], index: Path | None = None) -> None:
    """Una conversion de x2t en su propia subcarpeta de ``folder``; la tarea con ``fields``.

    Con el indice de fuentes del equipo o, si se da, con ``index`` (el propio de
    un documento con letras incrustadas).
    """
    job = folder / f"x-{secrets.token_hex(6)}"
    (job / "tmp").mkdir(parents=True)
    try:
        fonts = index or piece.fonts
        assert fonts is not None
        task = office.task_xml(
            {
                **fields,
                "m_nLcid": _lcid(),
                "m_sThemeDir": piece.themes,
                "m_sFontDir": fonts,
                "m_sAllFontsPath": fonts / "AllFonts.js",
                "m_sTempDir": job / "tmp",
                "m_bDontSaveAdditional": "true",
            }
        )
        (job / "task.xml").write_text(task, encoding="utf-8")
        code = _run(ctx, piece, {"task": (job / "task.xml").relative_to(ctx.engine.work_root).as_posix()})
    finally:
        shutil.rmtree(job, ignore_errors=True)
    if code in _X2T_PROTECTED:
        # Cifrado: sin contrasena, se pide; con una que no vale, se dice.
        if "m_sPassword" in fields:
            raise EngineError("wrong_password", _("La contraseña no es correcta."))
        raise EngineError("protected", _("Este documento está protegido con contraseña."))
    if code != 0:
        # Solo el codigo: los mensajes de x2t podrian citar el documento (A09:2025).
        log.warning("x2t termino con el codigo %s", code)
        raise EngineError("conversion_failed", _("No se pudo convertir el documento."))


def _new_folder(ctx: Ctx) -> tuple[str, Path]:
    doc_id = f"o{secrets.token_hex(8)}"
    folder = ctx.engine.work_root / doc_id
    folder.mkdir()
    return doc_id, folder


def _load(
    ctx: Ctx,
    piece: office.Piece,
    source: Path,
    kind: str,
    doc_id: str,
    folder: Path,
    extra: dict[str, object] | None = None,
    *,
    name: str = "",
    dirty: bool = False,
    fonts: list[str] | None = None,
    password: str | None = None,
) -> Reply:
    """Convierte ``source`` a Editor.bin y deja el documento abierto (``extra``: campos de x2t, como los del CSV)."""
    item = OfficeDoc(doc_id, kind, folder, name=name, dirty=dirty, password=password)
    all_fonts: str | None = None
    embedded: list[str] = []
    try:
        (item.doc / "media").mkdir(parents=True, exist_ok=True)
        (item.doc / "changes").mkdir(exist_ok=True)
        ctx.progress(0, 0, _("Abriendo el documento…"))
        if source.suffix.lower() == ".docx":
            found = docfonts.extract(source)
            if found.fonts:
                docfonts.save(folder / "embedded", found)
                all_fonts, embedded = _doc_index(ctx, piece, item, found)
        _convert(ctx, piece, folder, {"m_sFileFrom": source, "m_sFileTo": item.doc / "Editor.bin", "m_nFormatTo": office.CANVAS, **(extra or {})}, item.index)
        canvas = item.doc / "Editor.bin"
        if not canvas.is_file() or not 0 < canvas.stat().st_size <= office.MAX_CANVAS:
            raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
        data = canvas.read_bytes()
        # Del editor que se abre: x2t reconoce el formato por el contenido (x2tformat.py).
        if not data.startswith(_CANVAS_SIGNATURES[kind]):
            raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
    except BaseException:
        item.remove()
        raise
    finally:
        source.unlink(missing_ok=True)
    ctx.engine.office_docs[doc_id] = item
    item.note()
    media = sorted(p.name for p in (item.doc / "media").iterdir() if p.is_file() and office.MEDIA_NAME.match(p.name))
    reply: dict[str, Any] = {"doc": doc_id, "kind": kind, "media": media, "size": len(data), "fonts": fonts or []}
    if all_fonts is not None:
        reply.update(allFonts=all_fonts, embedded=embedded)
    return Reply(reply, data)


def _doc_index(ctx: Ctx, piece: office.Piece, item: OfficeDoc, found: docfonts.Embedded) -> tuple[str | None, list[str]]:
    """El indice de fuentes propio de un documento cuyas letras incrustadas no estan en el equipo.

    Devuelve su AllFonts.js (reescrito, como el del equipo) y las familias que
    aporta; (None, []) si no hace falta o no se pudo (entonces se dibuja con
    otras, como antes). Las fuentes van en ``fonts/`` del documento, solo para el.
    """
    assert piece.fonts is not None
    try:
        known = office.index_families((piece.fonts / "AllFonts.js").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, []
    use = docfonts.to_render(found, known)
    if not use:
        return None, []
    fonts, index = item.folder / "fonts", item.folder / "index"
    try:
        fonts.mkdir()
        index.mkdir()
        for i, font in enumerate(use):
            (fonts / f"e{i:02d}{font.suffix}").write_bytes(font.data)
        code = _run(ctx, piece, {"fonts": f"{item.id}/index"})
        all_js, selection = index / "AllFonts.js", index / "font_selection.bin"
        if code != 0 or not all_js.is_file() or not selection.is_file():
            raise ValueError(f"x2t no creo el indice (codigo {code})")
        if all_js.stat().st_size > office.MAX_FONT_INDEX or selection.stat().st_size > office.MAX_FONT_INDEX:
            raise ValueError("indice demasiado grande")
        text = office.clean_font_index(all_js.read_text(encoding="utf-8-sig"))
        all_js.write_text(text, encoding="utf-8")
    except (OSError, ValueError, UnicodeDecodeError) as error:
        log.warning("no se pudo preparar el indice con las letras incrustadas (%s)", type(error).__name__)
        shutil.rmtree(fonts, ignore_errors=True)
        shutil.rmtree(index, ignore_errors=True)
        return None, []
    item.index = index
    families = list(dict.fromkeys(f.families[0] if f.families else f.name for f in use))
    return text, families


# ================================================================ operaciones


class ConfigureParams(Params):
    piece: PathStr | None = None
    fonts: PathStr | None = None
    ownFonts: PathStr | None = None  # noqa: N815 (como lo manda el intermediario)


@method("office.configure", ConfigureParams)
def office_configure(ctx: Ctx, p: ConfigureParams) -> dict[str, Any]:
    """La pieza instalada y su indice de fuentes (rutas ya comprobadas por el intermediario)."""
    engine = ctx.engine
    if p.piece is None:
        engine.office = None
        return {"ready": False, "fonts": False}
    root, fonts = Path(p.piece), Path(p.fonts) if p.fonts else None
    own = Path(p.ownFonts) if p.ownFonts else None
    if not root.is_absolute() or (fonts is not None and not fonts.is_absolute()) or (own is not None and not own.is_absolute()):
        raise invalid()
    try:
        own_fonts = own if own is not None and own.is_dir() else None
        engine.office = office.Piece(office.check_piece(root), office.check_fonts(fonts) if fonts else None, own_fonts)
    except office.OfficeUnavailable:
        engine.office = None
        raise unsupported(_("Documentos, Hojas y Presentaciones no están instalados.")) from None
    return {"ready": True, "fonts": engine.office.fonts is not None}


@method("office.fonts")
def office_fonts(ctx: Ctx, _p: Params) -> Reply:
    """Crea el indice de las fuentes de este equipo (AllFonts.js y font_selection.bin).

    Lo guarda la aplicacion y lo pasa despues en ``office.configure``. Se rehace
    cuando cambian las fuentes del equipo.
    """
    piece = _piece(ctx, fonts=False)
    name = f"f{secrets.token_hex(8)}"
    folder = ctx.engine.work_root / name
    folder.mkdir()
    try:
        ctx.progress(0, 0, _("Preparando las fuentes del equipo…"))
        code = _run(ctx, piece, {"fonts": name})
        index, selection = folder / "AllFonts.js", folder / "font_selection.bin"
        if code != 0 or not index.is_file() or not selection.is_file():
            log.warning("x2t no creo el indice de fuentes (codigo %s)", code)
            raise EngineError("conversion_failed", _("No se pudieron preparar las fuentes del equipo."))
        if index.stat().st_size > office.MAX_FONT_INDEX or selection.stat().st_size > office.MAX_FONT_INDEX:
            raise EngineError("conversion_failed", _("No se pudieron preparar las fuentes del equipo."))
        try:
            text = office.clean_font_index(index.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            log.warning("x2t escribio un indice de fuentes que no se entiende")
            raise EngineError("conversion_failed", _("No se pudieron preparar las fuentes del equipo.")) from None
        data = selection.read_bytes()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return Reply({"allFonts": text}, data)


class OfficeOpenParams(Params):
    path: PathStr
    # La de un documento cifrado (la pide la aplicacion si el motor dice «protected»).
    password: DocPassword | None = None


@method("office.open", OfficeOpenParams)
def office_open(ctx: Ctx, p: OfficeOpenParams) -> Reply:
    """Abre un documento del usuario: devuelve Editor.bin (para el editor) y la lista de imagenes."""
    piece = _piece(ctx)
    suffix = Path(p.path).suffix.lower()
    if suffix not in office.OPEN_FORMATS:
        raise EngineError("invalid_file", _("Este tipo de archivo no es compatible."))
    kind = office.OPEN_FORMATS[suffix]
    doc_id, folder = _new_folder(ctx)
    source = folder / f"source{suffix}"
    extra: dict[str, object] | None = None
    damaged = _("El archivo está dañado o no es del tipo que indica su nombre.")
    try:
        fetched = ctx.engine.host.fetch(p.path, source, max_bytes=office.MAX_TEXT_INPUT if suffix in office.TEXT_SUFFIXES else office.MAX_INPUT)
        with open(source, "rb") as fh:
            head = fh.read(office.CSV_SAMPLE)
        if suffix in office.TEXT_SUFFIXES:
            # Texto sin firma (CSV, texto, Markdown, paginas web): su codificacion, y que sea texto.
            encoding = office.csv_encoding(head)
            try:
                sample = office.csv_text(head, encoding)
            except ValueError:
                raise EngineError("invalid_file", damaged) from None
            if suffix in (".csv", ".tsv") and office.text_looks_like_other_format(sample, head):
                raise EngineError("invalid_file", damaged)  # x2t lo leeria como otro formato
            source = _prepare_text(ctx, source, suffix, encoding, sample)
            if suffix in (".csv", ".tsv"):
                # x2t necesita saber su codificacion y su separador (en .tsv, el tabulador).
                delimiter = office.CSV_DELIMITERS["\t"] if suffix == ".tsv" else office.csv_delimiter(sample, ";" if language() == "es" else ",")
                extra = {"m_nCsvTxtEncoding": encoding, "m_nCsvDelimiter": delimiter}
        elif suffix in office.XML_SUFFIXES:
            if not office.looks_xml(head) or not office.xml_root_is(head, suffix) or not office.xml_is_plain(source):
                raise EngineError("invalid_file", damaged)
        elif suffix in office.RTF_SUFFIXES:
            if not head.startswith(b"{\\rtf"):
                raise EngineError("invalid_file", damaged)
        elif not head.startswith(_MAGIC):
            raise EngineError("invalid_file", damaged)
        if suffix in office.HTML_SUFFIXES:
            if not office.archive_is_safe(source, head):
                # Lo descomprime x2t: nada que salga de su carpeta ni que llene el disco.
                raise EngineError("invalid_file", damaged)
        elif not x2tformat.reads_as_named(source, source.suffix.lower(), kind):
            # x2t lo reconoce por el contenido: que lea lo que dice el nombre (x2tformat.py),
            # y que su zip, si lo tiene, sea seguro (office.archive_is_safe).
            raise EngineError("invalid_file", damaged)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    # Las fuentes que nombra, para avisar de las que no estan en el equipo (la aplicacion las compara con el indice).
    # Un Markdown no nombra ninguna: las del .docx que hace Molino estan todas.
    fonts = [] if suffix in office.MARKDOWN_SUFFIXES else office.used_fonts(source, suffix)
    if p.password:
        extra = {**(extra or {}), "m_sPassword": p.password}
    reply = _load(ctx, piece, source, kind, doc_id, folder, extra, name=Path(p.path).name, fonts=fonts, password=p.password)
    item = ctx.engine.office_docs[doc_id]
    item.source, item.source_stat = fetched.path, fetched.stat
    # Descargado de internet: la aplicacion lo abre en vista protegida, hasta que se habilita la edicion.
    reply.result["fromInternet"] = fetched.internet
    return reply


def _prepare_text(ctx: Ctx, source: Path, suffix: str, encoding: int, sample: str) -> Path:
    """Lo que necesita x2t de un texto: una pagina web limpia (htmlfix.py), o un
    texto o un Markdown ya convertidos a .docx (office.text_to_docx, markdown.py)."""
    check_cancel = ctx.check_cancel
    if suffix == ".txt":
        # x2t no ve el texto: lo leeria como otro formato si lo pareciera (office.py).
        converted = source.with_name("source.docx")
        try:
            office.text_to_docx(office.text_of(source.read_bytes(), encoding), converted, check_cancel)
        except office.TextTooLarge:
            converted.unlink(missing_ok=True)
            raise EngineError("io_error", _("El archivo es demasiado grande."), tooLarge=True) from None
        except BaseException:
            converted.unlink(missing_ok=True)
            raise
        finally:
            source.unlink(missing_ok=True)
        return converted
    if suffix in office.HTML_SUFFIXES:
        if source.stat().st_size > office.MAX_HTML:
            raise EngineError("io_error", _("El archivo es demasiado grande."), tooLarge=True)
        source.write_bytes(htmlfix.clean(source.read_bytes(), check_cancel))
        return source
    if suffix in office.MARKDOWN_SUFFIXES:
        if source.stat().st_size > office.MAX_MARKDOWN:
            raise EngineError("io_error", _("El archivo es demasiado grande."), tooLarge=True)
        # En UTF-8 para el proceso aparte que lo convierte (convertworker.py): markdown-it
        # no se puede parar a mitad y hay textos que lo tienen minutos trabajando.
        plain = source.with_name("source-utf8.md")
        converted = source.with_name("source.docx")
        try:
            plain.write_bytes(office.text_of(source.read_bytes(), encoding).encode("utf-8"))
            converted.write_bytes(_markdown_job(ctx, plain, "md"))
        except BaseException:
            converted.unlink(missing_ok=True)
            raise
        finally:
            source.unlink(missing_ok=True)
            plain.unlink(missing_ok=True)
        return converted
    return source


def _markdown_job(ctx: Ctx, path: Path, kind: str) -> bytes:
    """Markdown a .docx (``kind`` «md») o .docx a Markdown («docx»), en el proceso aparte."""
    try:
        return documents.convert_markdown(ctx.engine.host, ctx.engine.work_root, path, kind, ctx.check_cancel)
    except documents.ConversionError as error:
        if error.reason == "tables":
            raise EngineError("invalid_file", _("El documento tiene demasiadas tablas.")) from None
        if error.reason == "slow":
            raise EngineError("conversion_failed", _("El documento tarda demasiado en convertirse y se ha detenido.")) from None
        if error.reason == "big":
            raise EngineError("io_error", _("El archivo es demasiado grande."), tooLarge=True) from None
        raise EngineError("conversion_failed", _("No se pudo convertir el documento.")) from None


class OfficeNewParams(Params):
    kind: Literal["word", "cell", "slide"]


@method("office.new", OfficeNewParams)
def office_new(ctx: Ctx, p: OfficeNewParams) -> Reply:
    """Documento nuevo, desde la plantilla vacia de la pieza en el idioma de Molino."""
    piece = _piece(ctx)
    empty = piece.converter / "empty"
    locale = {"es": "es-ES", "en": "en-US"}.get(language(), "default")
    template = empty / locale / office.NEW_FILES[p.kind]
    if not template.is_file():
        template = empty / "default" / office.NEW_FILES[p.kind]
    doc_id, folder = _new_folder(ctx)
    source = folder / f"source{template.suffix}"
    new_name = {"word": _("Documento"), "cell": _("Hoja de cálculo"), "slide": _("Presentación")}[p.kind] + template.suffix
    try:
        shutil.copyfile(template, source)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise unsupported(_("Documentos, Hojas y Presentaciones no están instalados.")) from None
    return _load(ctx, piece, source, p.kind, doc_id, folder, name=new_name)


class MediaParams(Params):
    doc: OfficeDocId
    name: Annotated[str, StringConstraints(max_length=80)]


@method("office.media", MediaParams)
def office_media(ctx: Ctx, p: MediaParams) -> Reply:
    """Una imagen del documento (las pide el editor por su nombre)."""
    item = _doc(ctx, p.doc)
    if not office.MEDIA_NAME.match(p.name):
        raise invalid()
    path = item.doc / "media" / p.name
    if not path.is_file() or path.is_symlink() or path.stat().st_size > office.MAX_MEDIA:
        raise not_found()
    data = path.read_bytes()
    return Reply({"name": p.name, "size": len(data)}, data)


class FontParams(Params):
    doc: OfficeDocId
    name: Annotated[str, StringConstraints(pattern=r"^e[0-9]{2}\.(ttf|otf)$")]


@method("office.font", FontParams)
def office_font(ctx: Ctx, p: FontParams) -> Reply:
    """Una letra incrustada del documento (la pide su editor, por el indice propio del documento)."""
    item = _doc(ctx, p.doc)
    path = item.folder / "fonts" / p.name
    if item.index is None or not path.is_file() or path.is_symlink() or path.stat().st_size > docfonts.MAX_FONT:
        raise not_found()
    data = path.read_bytes()
    if not docfonts.is_font(data):
        raise not_found()
    return Reply({"name": p.name, "size": len(data)}, data)


class AddMediaParams(Params):
    doc: OfficeDocId
    ext: Literal[".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".mp4", ".m4v", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".ogg"]


def _is_av(ext: str, data: bytes) -> bool:
    """¿Es de verdad un video o un audio de ese tipo? (por su cabecera)."""
    if ext in (".mp4", ".m4v", ".mov", ".m4a"):
        return data[4:8] == b"ftyp" or data[4:8] in (b"moov", b"mdat", b"wide", b"free")
    if ext == ".webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if ext == ".mp3":
        return data.startswith(b"ID3") or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
    if ext == ".wav":
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if ext == ".ogg":
        return data.startswith(b"OggS")
    return False


@method("office.addMedia", AddMediaParams)
def office_add_media(ctx: Ctx, p: AddMediaParams) -> dict[str, Any]:
    """Anade una imagen (la que el usuario elige para insertar) y devuelve su nombre en el documento."""
    item = _doc(ctx, p.doc)
    data = ctx.binary
    if p.ext in office.AV_SUFFIXES:
        # Video o audio (Presentaciones): por su cabecera y con su propio limite.
        if not data or len(data) > office.MAX_AV or not _is_av(p.ext, data):
            raise EngineError("invalid_file", _("Ese vídeo o audio no se puede usar."))
        name = f"media-{secrets.token_hex(6)}{p.ext}"
        target = item.doc / "media" / name
        with open(target, "xb") as out:
            out.write(data)
        # El editor guarda la ruta del medio y x2t lo copia de ahi al .pptx (como en la app de escritorio).
        return {"name": name, "path": str(target)}
    if not data or len(data) > office.MAX_MEDIA or not data.startswith(_IMAGES[p.ext]):
        raise EngineError("invalid_file", _("Esa imagen no se puede usar."))
    if p.ext == ".webp" and data[8:12] != b"WEBP":
        raise EngineError("invalid_file", _("Esa imagen no se puede usar."))
    name = f"image-{secrets.token_hex(6)}{p.ext}"
    # "x": un nombre nuevo, nunca se escribe sobre algo que ya estuviera.
    with open(item.doc / "media" / name, "xb") as out:
        out.write(data)
    return {"name": name}


class ChangesParams(Params):
    doc: OfficeDocId
    # Cuantos cambios habia apuntados cuando el editor hizo esta tanda: si son
    # menos que los apuntados, deshizo y siguio, y lo de despues se descarta.
    index: int | None = Field(default=None, ge=0)
    count: int = Field(ge=0, le=1_000_000)


@method("office.changes", ChangesParams)
def office_changes(ctx: Ctx, p: ChangesParams) -> dict[str, Any]:
    """Apunta una tanda de cambios del editor (uno por linea en la carga binaria)."""
    item = _doc(ctx, p.doc)
    try:
        lines = ctx.binary.decode("ascii").split("\n") if ctx.binary else []
    except UnicodeDecodeError:
        raise invalid() from None
    if len(lines) != p.count or not all(office.CHANGE.match(line) for line in lines):
        raise invalid()
    with open(item.changes, "ab") as out:
        if p.index is not None and p.index < len(item.offsets):
            out.truncate(item.offsets[p.index])
            del item.offsets[p.index:]
        out.seek(0, 2)
        at = out.tell()
        for line in lines:
            item.offsets.append(at)
            chunk = f'"{line}",'.encode("ascii")
            out.write(chunk)
            at += len(chunk)
    if lines and not item.dirty:
        item.dirty = True
        item.note()
    return {"applied": len(item.offsets)}


class SaveParams(Params):
    doc: OfficeDocId
    path: PathStr
    options: dict[str, Any] | None = None
    # Exportar (texto, pagina web, EPUB, .ppsx): una copia; el documento abierto
    # sigue siendo el de antes, con sus cambios sin guardar.
    export: bool = False
    # Sobrescribir aunque el archivo haya cambiado en el disco desde que se abrio
    # (el usuario lo ha confirmado).
    force: bool = False


def _export(
    ctx: Ctx,
    piece: office.Piece,
    item: OfficeDoc,
    code: int,
    suffix: str,
    options: str | None,
    extra: dict[str, object] | None = None,
    source: Path | None = None,
) -> Path:
    """Editor.bin con los cambios apuntados, convertido a ``code``; devuelve el archivo de salida.

    Con ``source``, ese otro documento en el formato de trabajo (una copia que hace
    el editor, con las imagenes al lado, en media/), sin los cambios.
    """
    out = item.folder / f"salida-{secrets.token_hex(6)}{suffix}"
    has_changes = source is None and item.changes.is_file() and item.changes.stat().st_size > 0
    fields: dict[str, object] = {
        "m_sFileFrom": source or item.doc / "Editor.bin",
        "m_sFileTo": out,
        "m_nFormatTo": code,
        "m_bIsNoBase64": "false",
        "m_bFromChanges": "true" if has_changes else "false",
        "m_nDoctParams": 1,
    }
    if options is not None:
        fields["m_sJsonParams"] = options
    fields.update(extra or {})
    _convert(ctx, piece, item.folder, fields, item.index)
    if not out.is_file() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
    if suffix == ".docx":
        # x2t pierde las letras incrustadas: se vuelven a meter tal como venian.
        embedded = docfonts.load(item.folder / "embedded")
        if embedded is not None:
            try:
                docfonts.embed(out, embedded)
            except (OSError, ValueError, zipfile.BadZipFile, ExpatError) as error:
                log.warning("no se pudieron volver a incrustar las fuentes (%s)", type(error).__name__)
    return out


def _options(raw: dict[str, Any] | None) -> str | None:
    try:
        return office.json_options(raw)
    except ValueError:
        raise invalid() from None


@method("office.save", SaveParams)
def office_save(ctx: Ctx, p: SaveParams) -> dict[str, Any]:
    """Guarda el documento con sus cambios en ``path`` (el formato sale de la extension)."""
    piece = _piece(ctx)
    item = _doc(ctx, p.doc)
    dest = ctx.engine.host.check_output(p.path, office.SAVE_SUFFIXES)
    suffix = Path(dest).suffix.lower()
    code = office.SAVE_FORMATS[item.kind].get(suffix)
    if code is None or (suffix in office.EXPORT_ONLY and not p.export):
        raise invalid(_("Este documento no se puede guardar en ese formato."))
    host = ctx.engine.host
    if item.source is not None and item.source_stat is not None and not p.force and host.same_file(dest, item.source):
        # Como en los PDF: si otro programa (o la sincronizacion de una nube) lo ha
        # cambiado desde que se abrio o se guardo aqui, se pregunta antes de pisarlo.
        if host.stat(item.source) != item.source_stat:
            raise EngineError(
                "changed_on_disk",
                _("El archivo ha cambiado en el disco desde que se abrió. ¿Quieres sobrescribirlo?"),
            )
    ctx.progress(0, 0, _("Guardando…"))
    extra: dict[str, object] | None = None
    if code == office.CSV:
        separator = "\t" if suffix == ".tsv" else ";" if language() == "es" else ","
        extra = {"m_nCsvTxtEncoding": office.UTF8, "m_nCsvDelimiter": office.CSV_DELIMITERS[separator]}
    elif suffix == ".txt":
        extra = {"m_nCsvTxtEncoding": office.UTF8}
    # Con contrasena, cifrado (los de Office; las copias exportadas, no).
    if item.password and suffix in office.ENCRYPTABLE and not p.export:
        extra = {**(extra or {}), "m_sSavePassword": item.password}
    if code == office.MARKDOWN:
        out = _markdown_out(ctx, piece, item)
    else:
        out = _export(ctx, piece, item, code, suffix, _options(p.options), extra)
    if suffix in (".pptx", ".ppsx") and not item.password:
        # Los videos y audios de Molino, dentro del archivo (x2t los deja como «maskFile»).
        try:
            office.embed_media(out, item.doc / "media")
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
            log.warning("no se pudieron meter los medios en la presentacion (%s)", type(error).__name__)
    try:
        stamp = host.install(out, dest)
    finally:
        out.unlink(missing_ok=True)
    size = stamp[0]
    if p.export:
        return {"path": dest, "size": size}
    # Guardado: lo que haya ahora ya esta en el archivo del usuario.
    item.source, item.source_stat = dest, stamp
    item.name, item.dirty = Path(dest).name, False
    item.note()
    return {"path": dest, "size": size}


def _markdown_out(ctx: Ctx, piece: office.Piece, item: OfficeDoc) -> Path:
    """El documento en Markdown: x2t lo escribe en .docx y Molino lo pasa a Markdown
    (markdown.py, en el proceso aparte: lo que lleva el documento viene de fuera)."""
    docx = _export(ctx, piece, item, office.SAVE_FORMATS["word"][".docx"], ".docx", None)
    out = item.folder / f"salida-{secrets.token_hex(6)}.md"
    try:
        out.write_bytes(_markdown_job(ctx, docx, "docx"))
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        docx.unlink(missing_ok=True)
    return out


class ExportPdfParams(SaveParams):
    # PDF/A (para archivar): lo escribe x2t y se declara solo el nivel que tiene (office.settle_pdfa).
    pdfa: bool = False


@method("office.exportPdf", ExportPdfParams)
def office_export_pdf(ctx: Ctx, p: ExportPdfParams) -> dict[str, Any]:
    """Exporta el documento a PDF (o PDF/A), sin las ordenes de pintar sin trazado que escribe x2t."""
    piece = _piece(ctx)
    item = _doc(ctx, p.doc)
    dest = ctx.engine.host.check_output(p.path, (".pdf",))
    options = _options(p.options)
    if options is None and item.kind == "cell":
        # Como Excel al guardar como PDF: todo el libro respetando el area de
        # impresion. Sin opciones, x2t saca solo la hoja activa e ignora el area.
        options = office.json_options({"spreadsheetLayout": {"ignorePrintArea": False}})
    ctx.progress(0, 0, _("Exportando a PDF/A…") if p.pdfa else _("Exportando a PDF…"))
    out = _export(ctx, piece, item, office.PDF, ".pdf", options, dict(office.PDFA_TASK) if p.pdfa else None)
    declared: str | None = None
    try:
        if p.pdfa:
            declared = office.settle_pdfa(out)
            if declared is None:
                # x2t no lo ha escrito como PDF/A: no se entrega algo que no es lo que se pidio.
                log.warning("x2t no escribio un PDF/A")
                raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
        cleaned = office.clean_pdf(out)
        size, _mtime = ctx.engine.host.install(out, dest)
    finally:
        out.unlink(missing_ok=True)
    reply: dict[str, Any] = {"path": dest, "size": size, "cleaned": cleaned}
    if p.pdfa:
        reply["pdfa"] = declared
    return reply


# --------------------------------------------- copias que hace el editor

# Un documento que da el editor en su formato de trabajo, como lo escribe al
# guardar: «DOCY;v<version>;<bytes>;<base64>». Es el de una copia de combinar
# correspondencia (cada carta, o todas juntas).
_EDITOR_TEXT = re.compile(rb"^DOCY;v([0-9]{1,3});([0-9]{1,10});")
_BASE64_BODY = re.compile(rb"^[A-Za-z0-9+/]*={0,2}$")
# En que se guarda una copia y con que codigo de x2t.
_COPY_FORMATS = {".docx": office.SAVE_FORMATS["word"][".docx"], ".pdf": office.PDF}
CopyStem = Annotated[str, StringConstraints(min_length=1, max_length=150, pattern=r"^[^\x00-\x1f\x7f]+$")]


def _check_editor_text(data: bytes) -> None:
    """Comprueba entera una copia del editor antes de darsela a x2t: cabecera, base64 y tamano."""
    head = _EDITOR_TEXT.match(data[:40])
    if head is None or len(data) > office.MAX_CANVAS:
        raise invalid(_("La copia no es válida."))
    body = data[head.end():]
    expected = int(head.group(2))
    # El base64 dice cuantos bytes lleva: tienen que ser los de la cabecera.
    if not body or len(body) % 4 or not _BASE64_BODY.match(body) or len(body) // 4 * 3 - body[-2:].count(b"=") != expected:
        raise invalid(_("La copia no es válida."))


def _media_into(item: OfficeDoc, target: Path) -> None:
    """Las imagenes del documento en ``target`` (enlaces duros si se puede; si no, copias)."""
    target.mkdir(parents=True)
    for image in (item.doc / "media").iterdir():
        if image.is_symlink() or not image.is_file() or not office.MEDIA_NAME.match(image.name):
            continue
        try:
            os.link(image, target / image.name)
        except OSError:
            shutil.copyfile(image, target / image.name)


class CopyParams(Params):
    doc: OfficeDocId
    # Un archivo que eligio el usuario (se reemplaza si ya esta: ya lo confirmo)...
    path: PathStr | None = None
    # ...o uno nuevo en una carpeta: «stem.docx» o, si ya hay uno, «stem (2).docx».
    dir: PathStr | None = None
    stem: CopyStem | None = None
    suffix: Literal[".docx", ".pdf"] | None = None


@method("office.saveCopy", CopyParams)
def office_save_copy(ctx: Ctx, p: CopyParams) -> dict[str, Any]:
    """Guarda en .docx o PDF una copia que ha hecho el editor de ``doc`` (en la carga binaria).

    Es lo de combinar correspondencia: el editor pone los datos de cada fila en
    una copia del documento y aqui x2t la escribe. El documento abierto no cambia:
    ni su Editor.bin, ni sus cambios apuntados, ni su archivo, ni su nombre.
    """
    piece = _piece(ctx)
    item = _doc(ctx, p.doc)
    if item.kind != "word" or (p.path is None) == (p.dir is None):
        raise invalid()
    if p.path is not None:
        dest = ctx.engine.host.check_output(p.path, tuple(_COPY_FORMATS))
        suffix = Path(dest).suffix.lower()
    else:
        if p.stem is None or p.suffix is None:
            raise invalid()
        folder = ctx.engine.host.check_output_dir(p.dir)  # type: ignore[arg-type]
        suffix = p.suffix
    data = ctx.binary
    _check_editor_text(data)
    # En una carpeta aparte, con las imagenes del documento (media/, donde las busca
    # x2t) y sin sus cambios: al hacer un PDF, x2t aplica los cambios que encuentre
    # junto al documento (changes/), que son los del abierto y no casan con la copia.
    work = item.folder / f"c-{secrets.token_hex(6)}"
    try:
        _media_into(item, work / "media")
        source = work / "Editor.bin"
        with open(source, "xb") as fh:
            fh.write(data)
        ctx.progress(0, 0, _("Guardando…"))
        out = _export(ctx, piece, item, _COPY_FORMATS[suffix], suffix, None, source=source)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        if suffix == ".pdf":
            office.clean_pdf(out)
        if p.path is not None:
            size, _mtime = ctx.engine.host.install(out, dest)
            path = dest
        else:
            size = out.stat().st_size
            path = ctx.engine.host.create_new(folder, p.stem, suffix, out)  # type: ignore[arg-type]
    finally:
        out.unlink(missing_ok=True)
    return {"path": path, "size": size}


# --------------------------------------------- otro documento, para comparar

MAX_OTHER_IMAGES = 1000


class OtherParams(Params):
    # El documento abierto con el que se compara: las imagenes del otro van con las suyas.
    doc: OfficeDocId
    path: PathStr
    password: DocPassword | None = None


@method("office.readOther", OtherParams)
def office_read_other(ctx: Ctx, p: OtherParams) -> Reply:
    """Otro documento de texto, en el formato de trabajo del editor, para compararlo o combinarlo con ``doc``.

    No se abre como un documento mas: se convierte en una carpeta aparte, que se
    borra. Sus imagenes pasan a las de ``doc`` con nombres nuevos (lo que la
    comparacion traiga de ellas se ve y se guarda con el documento); ``images``
    dice que nombre nuevo tiene cada una («media/image1.png» -> «compare-….png»),
    como el mapa de imagenes de la app de escritorio.
    """
    piece = _piece(ctx)
    item = _doc(ctx, p.doc)
    suffix = Path(p.path).suffix.lower()
    if item.kind != "word" or suffix not in COMPARE_SUFFIXES:
        raise EngineError("invalid_file", _("Este tipo de archivo no es compatible."))
    work = item.folder / f"c-{secrets.token_hex(6)}"
    (work / "media").mkdir(parents=True)
    source = work / f"source{suffix}"
    images: dict[str, str] = {}
    copied: list[Path] = []
    try:
        ctx.engine.host.fetch(p.path, source, max_bytes=office.MAX_INPUT)
        with open(source, "rb") as fh:
            first = fh.read(8)
        if not first.startswith(_MAGIC) or not x2tformat.reads_as_named(source, suffix, "word"):
            raise EngineError("invalid_file", _("El archivo está dañado o no es del tipo que indica su nombre."))
        ctx.progress(0, 0, _("Leyendo el otro documento…"))
        extra: dict[str, object] = {"m_sPassword": p.password} if p.password else {}
        # La tarea va en la carpeta del documento (o<id>/x-…): las otras rutas no las acepta el intermediario.
        _convert(ctx, piece, item.folder, {"m_sFileFrom": source, "m_sFileTo": work / "Editor.bin", "m_nFormatTo": office.CANVAS, **extra})
        canvas = work / "Editor.bin"
        if not canvas.is_file() or not 0 < canvas.stat().st_size <= office.MAX_CANVAS:
            raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
        data = canvas.read_bytes()
        if not data.startswith(b"DOCY;"):
            raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
        for image in sorted((work / "media").iterdir()):
            if len(images) >= MAX_OTHER_IMAGES:
                break
            if image.is_symlink() or not image.is_file() or not office.MEDIA_NAME.match(image.name) or image.stat().st_size > office.MAX_MEDIA:
                continue
            name = f"compare-{secrets.token_hex(6)}{image.suffix.lower()}"
            target = item.doc / "media" / name
            # "x": un nombre nuevo, nunca se escribe sobre una imagen del documento.
            with open(image, "rb") as src, open(target, "xb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            copied.append(target)
            images[f"media/{image.name}"] = name
    except BaseException:
        for target in copied:
            target.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return Reply({"images": images, "size": len(data)}, data)


class CloseParams(Params):
    doc: OfficeDocId


class PasswordParams(Params):
    doc: OfficeDocId
    # Sin contrasena (o vacia): se quita.
    password: DocPassword | None = None


@method("office.setPassword", PasswordParams)
def office_set_password(ctx: Ctx, p: PasswordParams) -> dict[str, Any]:
    """Pone, cambia o quita la contrasena con la que se cifrara el documento al guardarlo."""
    item = _doc(ctx, p.doc)
    item.password = p.password or None
    return {"protected": item.password is not None}


def _recovery_area(ctx: Ctx) -> Path:
    return recovery.area_for(ctx.engine.work_root)


_DEFAULT_SAVE = {"word": (65, ".docx"), "cell": (257, ".xlsx"), "slide": (129, ".pptx")}


@method("office.recoverable")
def office_recoverable(ctx: Ctx, p: Params) -> dict[str, Any]:
    """Documentos de oficina con cambios sin guardar de una ejecucion que termino de golpe."""
    return {"documents": [entry.payload() for entry in recovery.office_entries(_recovery_area(ctx))]}


class RecoverParams(Params):
    id: OfficeDocId


@method("office.recover", RecoverParams)
def office_recover(ctx: Ctx, p: RecoverParams) -> Reply:
    """Abre lo recuperado como documento nuevo, sin archivo propio: Editor.bin con sus cambios, convertido de nuevo."""
    piece = _piece(ctx)
    area = _recovery_area(ctx)
    entry = recovery.find_office(area, p.id)
    if entry is None:
        raise not_found(_("Ese documento ya no se puede recuperar."))
    code, suffix = _DEFAULT_SAVE[entry.kind]
    doc_id, folder = _new_folder(ctx)
    source = folder / f"source{suffix}"
    try:
        ctx.progress(0, 0, _("Recuperando el documento…"))
        shutil.copytree(entry.folder / "doc", folder / "doc")
        if (entry.folder / "embedded").is_dir() and not (entry.folder / "embedded").is_symlink():
            shutil.copytree(entry.folder / "embedded", folder / "embedded")
        out = _export(ctx, piece, OfficeDoc(doc_id, entry.kind, folder), code, suffix, None)
        os.replace(out, source)
        shutil.rmtree(folder / "doc")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    stem = Path(entry.name).stem or entry.name
    shutil.rmtree(folder / "embedded", ignore_errors=True)  # _load las vuelve a sacar del documento
    reply = _load(ctx, piece, source, entry.kind, doc_id, folder, name=_("{stem} (recuperado){suffix}", stem=stem, suffix=suffix), dirty=True)
    recovery.discard(area, p.id)
    return reply


@method("office.discardRecovery", RecoverParams)
def office_discard_recovery(ctx: Ctx, p: RecoverParams) -> dict[str, Any]:
    recovery.discard(_recovery_area(ctx), p.id)
    return {}


@method("office.close", CloseParams)
def office_close(ctx: Ctx, p: CloseParams) -> dict[str, Any]:
    item = ctx.engine.office_docs.pop(p.doc, None)
    if item is not None:
        item.remove()
    return {"closed": item is not None}

