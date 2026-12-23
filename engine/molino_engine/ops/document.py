"""Abrir, describir, guardar y cerrar documentos; deshacer y rehacer."""

from __future__ import annotations

import re
import secrets
import shutil
from pathlib import Path
from typing import Any

import pymupdf

from .. import brotli_guard, documents
from ..errors import EngineError
from ..geometry import Geom
from ..i18n import _
from ..imaging import images_to_pdf, sniff
from ..models import DocParams, Params, PathStr, Secret, ShortText
from ..server import Ctx, method
from ..session import _PERMISSION_BITS, DocSession

_PDF_DATE = re.compile(r"^D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?([Zz+\-])?(\d{2})?'?(\d{2})?")


def pdf_date_to_iso(value: str | None) -> str | None:
    """Convierte una fecha PDF (``D:20240131120000+01'00'``) a ISO 8601."""
    if not value:
        return None
    m = _PDF_DATE.match(value.strip())
    if not m:
        return None
    year, month, day, hour, minute, second, sign, tzh, tzm = m.groups()
    out = f"{year}-{month or '01'}-{day or '01'}T{hour or '00'}:{minute or '00'}:{second or '00'}"
    if sign in ("Z", "z"):
        out += "Z"
    elif sign in ("+", "-") and tzh:
        out += f"{sign}{tzh}:{tzm or '00'}"
    return out


def _has_xfa(doc: pymupdf.Document) -> bool:
    try:
        catalog = doc.pdf_catalog()
        kind, value = doc.xref_get_key(catalog, "AcroForm")
        if kind == "xref":
            kind, _ = doc.xref_get_key(int(value.split()[0]), "XFA")
        elif kind == "dict":
            kind, _ = doc.xref_get_key(catalog, "AcroForm/XFA")
        else:
            return False
        return kind not in ("null", "")
    except Exception:  # noqa: BLE001
        return False


def describe(session: DocSession) -> dict[str, Any]:
    doc = session.doc
    meta = doc.metadata or {}
    return {
        "doc": session.id,
        "pages": session.pages_payload(),
        "state": session.state(),
        "meta": {
            "title": meta.get("title") or "",
            "author": meta.get("author") or "",
            "subject": meta.get("subject") or "",
            "keywords": meta.get("keywords") or "",
            "creator": meta.get("creator") or "",
            "producer": meta.get("producer") or "",
            "created": pdf_date_to_iso(meta.get("creationDate")),
            "modified": pdf_date_to_iso(meta.get("modDate")),
        },
        "info": {
            "format": meta.get("format") or "PDF",
            "encrypted": session.encrypted,
            "owner": session.is_owner,
            "permissions": {name: session.allowed(name) for name in _PERMISSION_BITS},
            "hasForm": bool(doc.is_form_pdf),
            "hasXfa": _has_xfa(doc),
            "repaired": bool(doc.is_repaired),
            "fileSize": session.revisions[session.cur].length,
        },
    }


class OpenParams(Params):
    path: PathStr
    password: Secret | None = None


# Lo mas que puede ocupar el PDF que sale de un DjVu (lo escribe x2t).
MAX_DJVU_PDF = 1024**3


def _document_to_pdf(ctx: Ctx, local: Path, kind: str) -> bytes:
    """Un documento de los que lee MuPDF (documents.py), ya comprobado, como PDF."""
    message = _("Convirtiendo el documento a PDF…")
    ctx.progress(0, 0, message)
    # En un proceso aparte, con tiempo y memoria limitados (convertworker.py).
    return documents.convert(ctx.engine.host, ctx.engine.work_root, local, kind, ctx.check_cancel)


def _djvu_to_pdf(ctx: Ctx, local: Path) -> bytes:
    """Un DjVu como PDF, con x2t (el conversor de Documentos): solo con Molino Suite.

    Como cualquier conversion de x2t (ops/office.py): en una carpeta ``o…`` del
    motor con su tarea, y lanzado por el intermediario dentro del contenedor.
    """
    from . import office as office_ops  # tarde: solo hace falta con DjVu
    from .. import office, x2tformat

    try:
        piece = office_ops._piece(ctx)
    except EngineError as exc:
        if exc.code == "unsupported":
            raise EngineError("unsupported", _("Para abrir archivos DjVu hace falta Molino Suite.")) from None
        raise
    _doc_id, folder = office_ops._new_folder(ctx)
    try:
        source = folder / "source.djvu"
        shutil.copyfile(local, source)
        # x2t mira antes si lleva un zip (un libro detras, por ejemplo): que lea un DjVu (x2tformat.py).
        if not x2tformat.reads_as_named(source, ".djvu", "djvu"):
            raise EngineError("invalid_file", _("El archivo está dañado o no es del tipo que indica su nombre."))
        out = folder / "salida.pdf"
        ctx.progress(0, 0, _("Convirtiendo el documento a PDF…"))
        try:
            office_ops._convert(ctx, piece, folder, {"m_sFileFrom": source, "m_sFileTo": out, "m_nFormatTo": office.PDF})
        except EngineError as exc:
            if exc.code == "conversion_failed":
                raise EngineError("invalid_file", _("El archivo está dañado o no se puede leer.")) from None
            raise
        if not out.is_file() or not 0 < out.stat().st_size <= MAX_DJVU_PDF:
            raise EngineError("invalid_file", _("El archivo está dañado o no se puede leer."))
        office.clean_pdf(out)  # como todo PDF que escribe x2t
        data = out.read_bytes()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if not data.startswith(b"%PDF-"):
        raise EngineError("invalid_file", _("El archivo está dañado o no se puede leer."))
    return data


@method("doc.open", OpenParams)
def doc_open(ctx: Ctx, p: OpenParams) -> dict[str, Any]:
    return _open(ctx, p.path, p.password, djvu=False)


class OpenDjvuParams(Params):
    path: PathStr


@method("doc.openDjvu", OpenDjvuParams)
def doc_open_djvu(ctx: Ctx, p: OpenDjvuParams) -> dict[str, Any]:
    """Abre un DjVu convertido a PDF. Aparte de ``doc.open``: solo esta puede
    pedir al intermediario que lance x2t (abrir un PDF, lo mas expuesto a
    archivos hechos para atacar, no gana ese permiso; broker.py)."""
    return _open(ctx, p.path, None, djvu=True)


def _open(ctx: Ctx, path: str, password: str | None, *, djvu: bool) -> dict[str, Any]:
    engine = ctx.engine
    # Copia privada del archivo del usuario (host.fetch valida la ruta): el
    # motor solo trabaja sobre ella y, aislado, es lo unico que puede leer.
    local = engine.work_root / f"entrada-{secrets.token_hex(8)}"
    try:
        fetched = engine.host.fetch(path, local)
        # Por contenido y antes de que MuPDF lo vea: lo que no empieza como un
        # PDF ni es una imagen admitida no llega a ningun analizador (A05:2025).
        kind = sniff(local)
        name = Path(fetched.name).stem + ".pdf"
        document = documents.document_kind(fetched.name) if kind == "unknown" else None
        if djvu:
            # Solo DjVu, comprobado por su contenido.
            if document != "djvu":
                raise EngineError("invalid_file", _("El archivo está dañado o no es del tipo que indica su nombre."))
            documents.check_document(local, document)
            session = DocSession.from_bytes(engine.work_root, _djvu_to_pdf(ctx, local), name, engine.host)
        elif kind == "pdf":
            if brotli_guard.needs_rewrite(local):
                # Comprimido con Brotli: MuPDF no lo lee tal cual (brotli_guard.py).
                # La copia privada pasa a ser la reescrita; el archivo del usuario
                # no se toca, y al guardar se escribe ya sin Brotli.
                local.write_bytes(documents.without_brotli(ctx, local))
            session = DocSession.from_fetched(engine.work_root, local, fetched, password, engine.host)
        elif kind == "image":
            session = DocSession.from_bytes(engine.work_root, images_to_pdf([local]), name, engine.host)
        elif document is not None and document != "djvu":
            # XPS, libros, comics, SVG o texto: un PDF nuevo, sin archivo propio (como las imagenes).
            documents.check_document(local, document)
            session = DocSession.from_bytes(engine.work_root, _document_to_pdf(ctx, local, document), name, engine.host)
        else:
            raise EngineError("invalid_file", _("Este tipo de archivo no es compatible. Abre un PDF o una imagen."))
    finally:
        local.unlink(missing_ok=True)  # un PDF ya se ha movido a la carpeta de su sesion
    engine.sessions[session.id] = session
    return describe(session)


@method("doc.describe", DocParams)
def doc_describe(ctx: Ctx, p: DocParams) -> dict[str, Any]:
    return describe(ctx.engine.session(p.doc))


class UnlockParams(DocParams):
    password: Secret


@method("doc.unlock", UnlockParams)
def doc_unlock(ctx: Ctx, p: UnlockParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    if not session.unlock(p.password):
        raise EngineError("wrong_password", _("Esa no es la contraseña de propietario."))
    return describe(session)


@method("doc.close", DocParams)
def doc_close(ctx: Ctx, p: DocParams) -> dict[str, Any]:
    session = ctx.engine.sessions.pop(p.doc, None)
    if session is not None:
        session.close()
    return {}


class SaveParams(DocParams):
    path: PathStr
    force: bool = False


@method("doc.save", SaveParams)
def doc_save(ctx: Ctx, p: SaveParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    dest = ctx.engine.host.check_output(p.path, (".pdf",))
    return session.save(dest, force=p.force)


@method("doc.undo", DocParams)
def doc_undo(ctx: Ctx, p: DocParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    rev = session.undo()
    return session.result(rev.dirty, structural=rev.structural, label=rev.label)


@method("doc.redo", DocParams)
def doc_redo(ctx: Ctx, p: DocParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    rev = session.redo()
    return session.result(rev.dirty, structural=rev.structural, label=rev.label)


class MetaParams(DocParams):
    title: ShortText = ""
    author: ShortText = ""
    subject: ShortText = ""
    keywords: ShortText = ""


@method("doc.setMetadata", MetaParams)
def doc_set_metadata(ctx: Ctx, p: MetaParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    session.require("modify")
    with session.edit(_("Editar propiedades")):
        meta = dict(session.doc.metadata or {})
        meta.pop("format", None)
        meta.pop("encryption", None)
        meta.update(title=p.title, author=p.author, subject=p.subject, keywords=p.keywords)
        session.doc.set_metadata(meta)
    return session.result(meta=describe(session)["meta"])


@method("doc.outline", DocParams)
def doc_outline(ctx: Ctx, p: DocParams) -> dict[str, Any]:
    session = ctx.engine.session(p.doc)
    doc = session.doc
    items: list[dict[str, Any]] = []
    try:
        toc = doc.get_toc(simple=False)
    except Exception:  # noqa: BLE001 - marcadores corruptos: se muestra el documento sin ellos
        toc = []
    for entry in toc:
        level, title, page_no = entry[0], entry[1], entry[2]
        dest = entry[3] if len(entry) > 3 and isinstance(entry[3], dict) else {}
        target: str | None = None
        top: float | None = None
        if isinstance(page_no, int) and 1 <= page_no <= len(session.page_ids):
            target = session.page_ids[page_no - 1]
            point = dest.get("to")
            if point is not None:
                try:
                    geom = Geom(doc[page_no - 1])
                    top = max(0.0, geom.point_d((point.x, point.y))[1])
                except Exception:  # noqa: BLE001
                    top = None
        items.append(
            {
                "level": int(level),
                "title": str(title)[:500],
                "page": target,
                "y": top,
                "bold": bool(dest.get("bold")),
                "italic": bool(dest.get("italic")),
            }
        )
    return {"items": items}
