"""Checks the document engine as Molino PDF runs it: sandboxed, through the broker.

    python scripts/engine-check.py [--packaged EXE] [--expect-emulated]
    python scripts/engine-check.py --packaged EXE --full [--store-cert] [--models DIR [--fetch-models]]
    python scripts/engine-check.py --full --office-piece dist-office/MolinoOffice-<version>[-linux-<arch>]

Quick check: starts the broker, which launches the sandboxed engine, creates a
blank document and renders its page. Fails if the engine is not sandboxed.

--full also runs every part of the engine built from native code, in the
process where Molino PDF runs it: open, edit and save; text and Word export (Word in
its own sandboxed process); Excel, PowerPoint, web page, Markdown, TIFF and SVG
export; text, SVG, e-books and comics opened as PDF (in their own sandboxed
process), and AVIF and JPEG 2000 pictures;
splitting; OCR (Tesseract); password protection;
redaction; forms; signing with a .pfx and validating; photo scanning (OpenCV,
its own sandboxed process). It also checks that the sandbox blocks a file the
user did not choose.

--store-cert also signs with certificates from the Windows store (RSA, ECDSA
and an old CSP key). It creates throwaway certificates in CurrentUser\\My and
always deletes them. On Linux, with throwaway certificates where Molino looks
there, all in a temporary folder: a SoftHSM token seen through p11-kit-proxy
(like the DNIe through OpenSC; RSA and ECDSA, with its PIN), a Chrome NSS
database and a Firefox profile with a primary password. It needs softhsm2,
p11-kit-modules, opensc and libnss3-tools.

--office-piece DIR also runs Documents, Sheets and Presentations with a built
office piece (office/build.py): the font index, and a new document of each kind
saved, opened again and exported to PDF, all by its converter (x2t) in the
sandbox; and a Markdown file opened with its format and saved back.

--models DIR also runs the local AI with the basic models (llama.cpp and ONNX
Runtime, in its own sandboxed process): search by meaning, personal data
detection, a question, a translation and page unwarping. --fetch-models first
downloads them from the addresses in src/main/aicatalog.ts, checking size and
SHA-256.

Used by the GitHub build on Windows x64 and on Windows 11 on Arm, where the x64
engine runs under emulation, and on Linux x64 and Arm64 (from source; there the
sandbox is bubblewrap, when the system allows it, plus Landlock and seccomp).
Needs the engine's virtual environment (engine/.venv).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

from molino_engine.protocol import read_frame  # noqa: E402

TIMEOUT = 300.0
AI_TIMEOUT = 1800.0  # loading a model and generating text are slow under emulation
# Throwaway password: it only protects files made and deleted by this check.
PASSWORD = "check-Pass-7391"
ALL_PERMISSIONS = dict(print=True, modify=True, copy=True, annotate=True, form=True, assemble=True,
                       accessibility=True, printHq=True)


class Failure(Exception):
    pass


class EngineFailure(Failure):
    def __init__(self, method: str, code: str | None, message: str | None) -> None:
        super().__init__(f"{method} failed: {code} ({message})")
        self.code = code


def expect(condition: Any, what: str) -> None:
    if not condition:
        raise Failure(what)


class Engine:
    """The broker as Molino PDF sees it: frames over its standard input and output."""

    def __init__(self, command: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
        self.process = subprocess.Popen(
            command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
        )
        self.notes: list[str] = []
        self._errors = threading.Thread(target=self._read_errors, daemon=True)
        self._errors.start()
        self._next = 1
        header, _ = self.frame(TIMEOUT)
        expect(header.get("event") == "ready", "the engine did not start")
        self.hello: dict[str, Any] = header.get("data") or {}

    def _read_errors(self) -> None:
        for line in self.process.stderr:
            self.notes.append(line.decode("utf-8", "replace").rstrip())

    def frame(self, timeout: float) -> tuple[dict[str, Any], bytes]:
        box: dict[str, Any] = {}
        reader = threading.Thread(target=lambda: box.update(frame=read_frame(self.process.stdout)), daemon=True)
        reader.start()
        reader.join(timeout)
        if reader.is_alive() or box.get("frame") is None:
            raise Failure("the engine did not answer")
        return box["frame"]

    def call(self, method: str, binary: bytes = b"", *, timeout: float = TIMEOUT, **params: Any) -> tuple[dict[str, Any], bytes]:
        rid = self._next
        self._next += 1
        body = json.dumps({"id": rid, "method": method, "params": params}).encode()
        self.process.stdin.write(struct.pack(">II", len(body), len(binary)) + body + binary)
        self.process.stdin.flush()
        while True:
            header, payload = self.frame(timeout)
            if header.get("event"):
                continue  # progress
            expect(header.get("id") == rid, f"{method}: answer to another request")
            if not header.get("ok"):
                error = header.get("error") or {}
                raise EngineFailure(method, error.get("code"), error.get("message"))
            return header["result"], payload

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(10)
        self._errors.join(10)  # everything the engine wrote, before looking at it


# ================================================================ sample files


def make_pdf(path: Path, pages: int = 3, extra: tuple[str, ...] = ()) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for n in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 90), f"Documento de prueba, pagina {n + 1}", fontsize=16)
        for i in range(10):
            page.insert_text((72, 130 + i * 18), f"Linea {i + 1} con algo de texto para buscar: folio {n + 1}.", fontsize=11)
        if n == 0:
            for i, line in enumerate(extra):
                page.insert_text((72, 340 + i * 18), line, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def make_scanned_pdf(path: Path) -> Path:
    """A page that is only a picture of text, like a scan."""
    import pymupdf

    source = pymupdf.open()
    page = source.new_page(width=420, height=300)
    page.insert_text((30, 60), "Murcielago", fontsize=28)
    for i, line in enumerate(("The quick brown fox jumps", "over the lazy dog near", "the old stone bridge.")):
        page.insert_text((30, 110 + i * 32), line, fontsize=20)
    png = page.get_pixmap(matrix=pymupdf.Matrix(200 / 72, 200 / 72), alpha=False).tobytes("png")
    source.close()
    out = pymupdf.open()
    scan = out.new_page(width=420, height=300)
    scan.insert_image(scan.rect, stream=png)
    out.save(str(path))
    out.close()
    return path


def make_photo(path: Path) -> Path:
    """A phone photo of a page: tilted, on a darker background, with noise."""
    import cv2
    import numpy as np
    import pymupdf

    source = pymupdf.open()
    page = source.new_page(width=595, height=842)
    page.insert_text((72, 90), "Presupuesto de obra", fontsize=22)
    for i in range(26):
        page.insert_text((72, 140 + i * 22), f"Partida {i + 1}: materiales y mano de obra, importe {i * 37} euros", fontsize=11)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(900 / 595, 900 / 595), alpha=False)
    source.close()
    rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w, 3)
    paper = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    width, height = 1200, 1600
    corners = [(0.12, 0.08), (0.88, 0.11), (0.9, 0.93), (0.09, 0.9)]
    src = np.float32([[0, 0], [paper.shape[1], 0], [paper.shape[1], paper.shape[0]], [0, paper.shape[0]]])
    matrix = cv2.getPerspectiveTransform(src, np.float32([[x * width, y * height] for x, y in corners]))
    warped = cv2.warpPerspective(paper, matrix, (width, height))
    inside = cv2.warpPerspective(np.full(paper.shape[:2], 255, np.uint8), matrix, (width, height)) > 0
    rng = np.random.default_rng(7)
    photo = np.clip(np.full((height, width, 3), (60, 90, 130), np.int16) + rng.normal(0, 12, (height, width, 3)), 0, 255).astype(np.uint8)
    photo[inside] = warped[inside]
    cv2.imwrite(str(path), photo, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return path


def make_p12(path: Path) -> Path:
    """A new self-signed signing key and certificate, as PKCS#12. Not added to any store."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Molino PDF Check Temporary"),
                      x509.NameAttribute(NameOID.COUNTRY_NAME, "ES")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .sign(key, hashes.SHA256())
    )
    protection = serialization.BestAvailableEncryption(PASSWORD.encode())
    path.write_bytes(pkcs12.serialize_key_and_certificates(b"check", key, cert, None, protection))
    return path


def open_new(engine: Engine, path: Path, **kwargs: Any) -> str:
    make_pdf(path, **kwargs)
    return engine.call("doc.open", path=str(path))[0]["doc"]


def found(engine: Engine, doc: str, text: str) -> int:
    return engine.call("doc.search", doc=doc, query=text)[0]["total"]


# ================================================================ quick check


def check_blank(engine: Engine, _files: Path) -> str:
    created, _ = engine.call("doc.create")
    _, image = engine.call("page.render", doc=created["doc"], page=created["pages"][0]["id"], scale=1.0)
    expect(len(image) > 1000, "the page was not rendered")
    engine.call("doc.close", doc=created["doc"])
    return f"{len(image)} bytes"


# ================================================================ documents


def check_open_edit_save(engine: Engine, files: Path) -> str:
    import pymupdf

    source = make_pdf(files / "Report.pdf")
    opened, _ = engine.call("doc.open", path=str(source))
    doc = opened["doc"]
    info, pixels = engine.call("page.render", doc=doc, page="p1", scale=1.0)
    expect(len(pixels) == info["w"] * info["h"] * 4, "page render")
    engine.call("obj.addShape", doc=doc, page="p1", shape="rect", rect=[50, 50, 120, 90], stroke=None, fill=[1, 0, 0])
    saved, _ = engine.call("doc.save", doc=doc, path=str(source))  # over the original, replaced atomically
    expect(saved["state"]["dirty"] is False and saved["size"] == source.stat().st_size, "save")
    engine.call("doc.close", doc=doc)
    with pymupdf.open(str(source)) as check:
        expect(check.page_count == 3 and check[0].get_drawings(), "the saved file")
    return f"{info['w']}x{info['h']} px"


def check_export_split(engine: Engine, files: Path) -> str:
    doc = open_new(engine, files / "Export.pdf")
    engine.call("tools.exportText", doc=doc, path=str(files / "text.txt"))
    expect("folio" in (files / "text.txt").read_text(encoding="utf-8"), "text export")
    pieces = files / "pieces"
    pieces.mkdir()
    split, _ = engine.call("pages.split", doc=doc, dir=str(pieces), mode="each")
    expect(len(split["files"]) == 3 and len(list(pieces.iterdir())) == 3, "split into pages")
    engine.call("doc.close", doc=doc)
    return "3 pages"


def check_word(engine: Engine, files: Path) -> str:
    doc = open_new(engine, files / "Word.pdf")
    target = files / "report.docx"
    engine.call("tools.exportWord", doc=doc, path=str(target))
    engine.call("doc.close", doc=doc)
    expect(target.read_bytes()[:2] == b"PK", "Word file")
    return f"{target.stat().st_size} bytes"


def check_more_exports(engine: Engine, files: Path) -> str:
    """Excel (xlsxwriter), PowerPoint (python-pptx and its template), web page, Markdown, TIFF and SVG."""
    doc = open_new(engine, files / "More.pdf")
    made = {
        "table.xlsx": ("tools.exportExcel", b"PK"),
        "slides.pptx": ("tools.exportPowerPoint", b"PK"),
        "page.html": ("tools.exportHtml", b"<!DOCTYPE html>"),
        "page.md": ("tools.exportMarkdown", None),
        "pages.tif": ("tools.exportTiff", None),
    }
    for name, (method, head) in made.items():
        engine.call(method, doc=doc, path=str(files / name), pages=["p1"])
        data = (files / name).read_bytes()
        expect(data and (head is None or data.startswith(head)), f"{method}: {name}")
    expect((files / "pages.tif").read_bytes()[:2] in (b"II", b"MM"), "TIFF file")
    expect("folio" in (files / "page.md").read_text(encoding="utf-8").lower(), "Markdown text")
    drawings = files / "drawings"
    drawings.mkdir()
    engine.call("tools.exportImages", doc=doc, dir=str(drawings), pages=["p1"], format="svg")
    svg = list(drawings.glob("*.svg"))
    expect(len(svg) == 1 and b"<svg" in svg[0].read_bytes()[:400], "SVG drawing")
    engine.call("doc.close", doc=doc)
    return "xlsx, pptx, html, md, tif, svg"


def _brotli_pdf() -> bytes:
    """A one-page PDF 2.0 whose page content is compressed with Brotli."""
    import brotli

    content = brotli.compress(b"BT /F1 20 Tf 20 150 Td (Molino) Tj ET")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d /Filter /BrotliDecode >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-2.0\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


def check_convert_on_open(engine: Engine, files: Path) -> str:
    """Documents that the engine turns into PDF when opening them: text, SVG, FictionBook, a comic
    and a Brotli PDF (rewritten without Brotli before MuPDF reads it, brotli_pdf.py)."""
    import pymupdf

    page = pymupdf.open()
    page.new_page(width=200, height=200).insert_text((20, 40), "Molino", fontsize=20)
    png = page[0].get_pixmap(dpi=36).tobytes("png")
    page.close()
    sources = {
        "notes.txt": "Molino\nSecond line\n".encode("utf-8"),
        "drawing.svg": b'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"><rect width="200" height="100" fill="#c4505a"/></svg>',
        "book.fb2": (
            '<?xml version="1.0" encoding="utf-8"?><FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
            "<body><section><title><p>Molino</p></title><p>Once upon a time.</p></section></body></FictionBook>"
        ).encode("utf-8"),
    }
    with zipfile.ZipFile(files / "comic.cbz", "w") as comic:
        comic.writestr("001.png", png)
        comic.writestr("002.png", png)
    sources["brotli.pdf"] = _brotli_pdf()
    for name, data in sources.items():
        (files / name).write_bytes(data)
    pages = {}
    for name in (*sources, "comic.cbz"):
        opened, _ = engine.call("doc.open", path=str(files / name))
        pages[name] = len(opened["pages"])
        expect(pages[name] >= 1, f"{name} opened as a PDF")
        engine.call("doc.close", doc=opened["doc"])
    expect(pages["comic.cbz"] == 2, "a page for each picture of the comic")
    # AVIF and JPEG 2000, read by Pillow with its own libraries (libavif, OpenJPEG).
    from PIL import Image

    pictures = []
    for name, fmt in (("photo.avif", "AVIF"), ("photo.jp2", "JPEG2000")):
        Image.new("RGB", (64, 48), (196, 80, 90)).save(files / name, format=fmt)
        pictures.append(str(files / name))
    made, _ = engine.call("doc.fromImages", paths=pictures)
    expect(len(made["pages"]) == 2, "AVIF and JPEG 2000 pictures")
    engine.call("doc.close", doc=made["doc"])
    pages["avif + jp2"] = 2
    return ", ".join(f"{name} {count} p." for name, count in pages.items())


def check_ocr(engine: Engine, files: Path) -> str:
    status, _ = engine.call("tools.ocrStatus")
    expect(status.get("available") and {"spa", "eng"} <= set(status.get("languages", [])), "OCR language data")
    doc = engine.call("doc.open", path=str(make_scanned_pdf(files / "Scan.pdf")))[0]["doc"]
    expect(found(engine, doc, "Murcielago") == 0, "the page should be only a picture")
    out, _ = engine.call("tools.ocr", doc=doc)
    expect(out["recognized"] == 1 and out["words"] >= 10, f"recognition ({out.get('words')} words)")
    expect(found(engine, doc, "Murcielago") == 1, "recognized word")
    engine.call("doc.close", doc=doc)
    return f"{out['words']} words"


def check_protect(engine: Engine, files: Path) -> str:
    import pymupdf

    doc = open_new(engine, files / "Protect.pdf")
    engine.call("tools.protect", doc=doc, userPassword=PASSWORD, ownerPassword=PASSWORD + "-owner", permissions=ALL_PERMISSIONS)
    target = files / "protected.pdf"
    engine.call("doc.save", doc=doc, path=str(target))
    engine.call("doc.close", doc=doc)
    try:
        engine.call("doc.open", path=str(target))
        raise Failure("opened without its password")
    except EngineFailure as exc:
        expect(exc.code == "needs_password", f"asks for the password ({exc.code})")
    again = engine.call("doc.open", path=str(target), password=PASSWORD)[0]
    expect(len(again["pages"]) == 3, "opens with its password")
    engine.call("doc.close", doc=again["doc"])
    with pymupdf.open(str(target)) as check:
        expect(check.needs_pass and check.authenticate(PASSWORD), "the saved file needs its password")
        method = (check.metadata or {}).get("encryption") or ""
    expect("AES" in method, f"encryption ({method})")
    return method


def check_redaction(engine: Engine, files: Path) -> str:
    import pymupdf

    secret = "4471-SECRETO"
    doc = open_new(engine, files / "Redact.pdf", extra=(f"Codigo de acceso: {secret}",))
    marked, _ = engine.call("redact.find", doc=doc, query=secret)
    expect(marked["total"] == 1, "find the text to redact")
    engine.call("redact.apply", doc=doc)
    expect(found(engine, doc, secret) == 0, "the text is gone")
    target = files / "redacted.pdf"
    engine.call("doc.save", doc=doc, path=str(target))
    engine.call("doc.close", doc=doc)
    with pymupdf.open(str(target)) as check:
        expect(secret not in check[0].get_text() and "folio 1" in check[0].get_text(), "the saved file")
    return "removed"


def check_forms(engine: Engine, files: Path) -> str:
    import pymupdf

    doc = open_new(engine, files / "Form.pdf")
    out, _ = engine.call("form.addFields", doc=doc, page="p1", fields=[{"type": "text", "rect": [300, 40, 520, 62], "name": "nombre"}])
    engine.call("form.setValue", doc=doc, page="p1", id=out["widgets"][0]["id"], value="Molino PDF check")
    target = files / "form-filled.pdf"
    engine.call("doc.save", doc=doc, path=str(target))
    engine.call("doc.close", doc=doc)
    with pymupdf.open(str(target)) as check:
        values = {w.field_name: w.field_value for w in check[0].widgets()}
    expect(values.get("nombre") == "Molino PDF check", f"the field value ({values})")
    return "filled"


def sign_and_validate(engine: Engine, files: Path, name: str, source: dict[str, Any]) -> None:
    doc = open_new(engine, files / f"{name}.pdf")
    signed, _ = engine.call("sign.sign", doc=doc, source=source)
    expect(signed["signature"]["field"], "signature field")
    checked, _ = engine.call("sign.validate", doc=doc)
    expect(checked["signatures"] and checked["signatures"][0]["intact"] is True, "the signature is intact")
    engine.call("doc.close", doc=doc)


def check_sign_pfx(engine: Engine, files: Path) -> str:
    pfx = make_p12(files / "check.p12")
    info, _ = engine.call("sign.pfxInfo", path=str(pfx), password=PASSWORD)
    expect(info["subject"]["cn"] == "Molino PDF Check Temporary", "certificate details")
    sign_and_validate(engine, files, "Signed-pfx", {"type": "pfx", "path": str(pfx), "password": PASSWORD})
    return "signed and intact"


def check_scan(engine: Engine, files: Path) -> str:
    photo = make_photo(files / "photo.jpg")
    added, _ = engine.call("scan.add", paths=[str(photo)])
    expect(added["detected"] is True, "the paper was found in the photo")
    info, jpeg = engine.call("scan.preview", job=added["job"], page="s1", size=300)
    expect(jpeg[:2] == b"\xff\xd8" and max(info["w"], info["h"]) == 300, "preview")
    built, _ = engine.call("scan.build", job=added["job"], pages=["s1"], style="gray")
    expect(len(built["pages"]) == 1, "the page in a PDF")
    engine.call("doc.close", doc=built["doc"])
    return "paper found, PDF built"


def check_sandbox_blocks(_engine: Engine, files: Path) -> str:
    """A file the user did not choose: a sandboxed process may not read it, even if it tries."""
    from molino_engine import sandbox

    secret = make_pdf(files / "not-chosen.pdf", pages=1)
    probe = (
        "import sys\n"
        "try:\n"
        "    open(sys.argv[1], 'rb').read(4)\n"
        "    print('READ')\n"
        "except OSError:\n"
        "    print('DENIED')\n"
    )
    base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    container = sandbox.open_container()
    try:
        # The probe is this machine's Python: the container may read (only read)
        # its folder, as the broker allows when it runs the engine from source
        # (on Linux, also its prefix, where the standard library is, and the
        # engine's folder, where the code that sets Landlock and seccomp is).
        for folder in {base.parent, *(() if os.name == "nt" else (Path(sys.base_prefix).resolve(), ROOT / "engine"))}:
            sandbox.ensure_read_access(folder, container)
        job = sandbox.Job(memory_limit=None)
        run = container.folder / ("c" * 16)
        run.mkdir(exist_ok=True)
        try:
            if os.name == "nt":
                env = {name: os.environ[name] for name in ("SystemRoot", "LOCALAPPDATA", "USERPROFILE")}
                env.update(TEMP=str(run), TMP=str(run))
            else:
                env = {"PATH": "/usr/bin:/bin", "HOME": str(run), "TMPDIR": str(run), "LANG": "C.UTF-8"}
            child = sandbox.spawn([str(base), "-I", "-c", probe, str(secret)], cwd=str(run), env=env, container=container, job=job)
            child.stdin.close()
            output = child.stdout.read().decode("ascii", "replace").strip()
            output = output or child.stderr.read().decode("utf-8", "replace").strip()[-300:]
            child.wait(60)
            child.close()
        finally:
            job.close()
            with contextlib.suppress(OSError):
                run.rmdir()
    finally:
        container.close()
    expect(output in ("DENIED", "READ"), f"the probe did not run in the sandbox ({output[:200]!r})")
    expect(output == "DENIED", "the sandboxed process read the file")
    return "denied"


# ================================================================ office


def office_root(piece: Path, parent: Path) -> tuple[Path, str]:
    """An office folder like the app's (office/<version>) with the built piece in it."""
    version = json.loads((piece / "manifest.json").read_text(encoding="utf-8"))["version"]
    root = parent / "office"

    def link_or_copy(source: str, dest: str) -> None:
        try:
            os.link(source, dest)  # same disk: no copy
        except OSError:
            shutil.copy2(source, dest)

    shutil.copytree(piece, root / version, copy_function=link_or_copy)
    return root, version


def check_office(root: Path, version: str) -> Callable[[Engine, Path], str]:
    def run(engine: Engine, files: Path) -> str:
        configured, _ = engine.call("office.configure", piece=version)
        expect(configured == {"ready": True, "fonts": False}, f"the office piece is ready ({configured})")
        # The font index, made by x2t in the sandbox from this machine's fonts.
        info, selection = engine.call("office.fonts")
        expect(isinstance(info.get("allFonts"), str) and len(selection) > 1000, "the font index")
        index = root / "fonts" / "0123456789abcdef"
        index.mkdir(parents=True)
        (index / "AllFonts.js").write_text(info["allFonts"], encoding="utf-8")
        (index / "font_selection.bin").write_bytes(selection)
        configured, _ = engine.call("office.configure", piece=version, fonts=index.name)
        expect(configured == {"ready": True, "fonts": True}, "the piece with its font index")
        for kind, suffix, canvas_mark in (("word", ".docx", b"DOCY"), ("cell", ".xlsx", b"XLSY"), ("slide", ".pptx", b"PPTY")):
            made, canvas = engine.call("office.new", kind=kind)
            expect(canvas.startswith(canvas_mark), f"a new {kind} document")
            dest = files / f"Office{suffix}"
            engine.call("office.save", doc=made["doc"], path=str(dest))
            expect(zipfile.is_zipfile(dest), f"{dest.name} saved")
            opened, canvas = engine.call("office.open", path=str(dest))
            expect(canvas.startswith(canvas_mark), f"{dest.name} opened again")
            pdf = files / f"Office-{kind}.pdf"
            exported, _ = engine.call("office.exportPdf", doc=opened["doc"], path=str(pdf))
            expect(exported["size"] == pdf.stat().st_size > 0, f"{dest.name} exported to PDF")
            for doc in (made["doc"], opened["doc"]):
                engine.call("office.close", doc=doc)
        # Markdown: opened with its format (markdown-it and python-docx) and saved back as Markdown.
        notes = files / "Notes.md"
        notes.write_text("# Title\n\nSome **bold** text.\n\n- one\n- two\n", encoding="utf-8")
        opened, canvas = engine.call("office.open", path=str(notes))
        expect(canvas.startswith(b"DOCY"), "Notes.md opened")
        engine.call("office.save", doc=opened["doc"], path=str(notes), force=True)
        engine.call("office.close", doc=opened["doc"])
        back = notes.read_text(encoding="utf-8")
        expect("# Title" in back and "**bold**" in back and "- one" in back, f"Notes.md saved as Markdown ({back[:200]!r})")
        return f"piece {version}: font index; .docx, .xlsx and .pptx saved, opened and exported to PDF; Markdown opened and saved"

    return run


# ================================================================ Windows store

_POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
_STORE_PREFIX = "CN=Molino PDF Check Temporary"
# label -> New-SelfSignedCertificate options. Constants only: nothing from outside reaches PowerShell.
_STORE_KEYS = {
    "RSA": "-KeyAlgorithm RSA -KeyLength 2048",
    "ECDSA": "-KeyAlgorithm ECDSA_nistP256",
    "CSP": "-KeyAlgorithm RSA -KeyLength 2048 -KeySpec Signature -Provider 'Microsoft Enhanced RSA and AES Cryptographic Provider'",
}


def _powershell(script: str) -> str:
    # Windows PowerShell 5.1 has the PKI module; PSModulePath from PowerShell 7 would break it.
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    done = subprocess.run([str(_POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=240, env=env, check=False)
    return done.stdout


def remove_store_certificates() -> int:
    """Deletes the check certificates (and their keys) and returns how many are left."""
    match = "{ $_.Subject -like '" + _STORE_PREFIX + "*' }"
    out = _powershell(
        "$ErrorActionPreference = 'SilentlyContinue';"
        f"Get-ChildItem Cert:\\CurrentUser\\My | Where-Object {match} | ForEach-Object {{ Remove-Item -Path $_.PSPath -DeleteKey }};"
        f"Get-ChildItem Cert:\\CurrentUser\\CA | Where-Object {match} | ForEach-Object {{ Remove-Item -Path $_.PSPath }};"
        "$left = 0;"
        "foreach ($store in (Get-ChildItem Cert:\\CurrentUser | ForEach-Object Name)) {"
        f" $left += @(Get-ChildItem \"Cert:\\CurrentUser\\$store\" | Where-Object {match}).Count }};"
        "\"left=$left\""
    )
    left = re.search(r"left=(\d+)", out)
    return int(left.group(1)) if left else -1


def create_store_certificates() -> dict[str, str]:
    parts = ["$ErrorActionPreference = 'Stop'"]
    for label, options in _STORE_KEYS.items():
        parts.append(
            f"$c = New-SelfSignedCertificate -Type Custom -Subject '{_STORE_PREFIX} {label}, C=ES' "
            f"-KeyUsage DigitalSignature,NonRepudiation {options} -CertStoreLocation Cert:\\CurrentUser\\My "
            f"-NotAfter (Get-Date).AddDays(1); '{label}=' + $c.Thumbprint"
        )
    made = dict(re.findall(r"^(\w+)=([0-9A-F]{40})\s*$", _powershell("; ".join(parts)), flags=re.M))
    expect(set(made) == set(_STORE_KEYS), "could not create the test certificates")
    return made


def linux_confined_engine(broker_pid: int) -> str | None:
    """Linux: the engine process under the broker, with its own seccomp filter and no way to gain privileges.

    Seen from outside, in /proc (Landlock leaves no trace there). The engine is
    the last process of the tree (prlimit and bubblewrap come before it); it must
    have one more seccomp filter than the broker (there may already be some, as
    in a container). Says whether it also has its own process namespace (bubblewrap).
    """

    def status(pid: int) -> dict[str, str]:
        try:
            return {k: v.strip() for k, v in (line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)}
        except OSError:
            return {}

    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parent = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
    leaves: list[int] = []
    pending = list(children.get(broker_pid, []))
    while pending:
        pid = pending.pop()
        below = children.get(pid, [])
        pending.extend(below)
        if not below:
            leaves.append(pid)
    before = int(status(broker_pid).get("Seccomp_filters", "0") or 0)
    for pid in leaves:
        state = status(pid)
        filters = state.get("Seccomp_filters")
        own_filter = filters is None or int(filters) > before  # no count before Linux 5.9
        if state.get("Seccomp") == "2" and state.get("NoNewPrivs") == "1" and own_filter:
            try:
                own = os.readlink(f"/proc/{pid}/ns/pid") != os.readlink("/proc/self/ns/pid")
            except OSError:
                own = True  # another user namespace: its links cannot be read from here
            return "seccomp" + (", own process namespace" if own else "")
    return None


def check_store(engine: Engine, files: Path, sources: dict[str, dict[str, str]]) -> Callable[[Engine, Path], str]:
    def run(_engine: Engine, _files: Path) -> str:
        listed, _ = engine.call("sign.certificates")
        mine = {c["thumbprint"] for c in listed["certificates"]}
        expect({source["thumbprint"] for source in sources.values()} <= mine, "the store certificates are listed")
        for label, source in sources.items():
            sign_and_validate(engine, files, f"Signed-{label}", {"type": "store", **source})
        return ", ".join(sources)
    return run


# ================================================================ Linux: cards and browsers

_LINUX_PIN = "12345678"
_LINUX_PRIMARY = "primary-check-Ñ"
_LINUX_TOKEN = "Molino Check"


def _tool(*command: str) -> None:
    done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    expect(done.returncode == 0, f"{command[0]} failed: {(done.stdout + done.stderr)[-300:]}")


def create_linux_certificates(base: Path) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Throwaway certificates where Molino looks on Linux, all inside ``base``.

    A SoftHSM token (seen through p11-kit-proxy like the DNIe through OpenSC),
    with an RSA and an ECDSA key; a Chrome NSS database without a password; and
    a Firefox profile with a primary password. Returns the environment for the
    engine (HOME and SOFTHSM2_CONF pointing there) and the sources to sign with.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID

    module = next((p for p in ("/usr/lib/softhsm/libsofthsm2.so", "/usr/lib64/pkcs11/libsofthsm2.so") if os.path.isfile(p)), None)
    expect(module is not None, "SoftHSM is not installed")
    home, tokens = base / "home", base / "tokens"
    home.mkdir(parents=True)
    tokens.mkdir()
    conf = base / "softhsm2.conf"
    conf.write_text(f"directories.tokendir = {tokens}\nobjectstore.backend = file\nlog.level = ERROR\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "SOFTHSM2_CONF": str(conf)}
    env.pop("XDG_CONFIG_HOME", None)
    os.environ["SOFTHSM2_CONF"] = str(conf)  # softhsm2-util, here
    now = datetime.now(timezone.utc)
    sources: dict[str, dict[str, str]] = {}
    _tool("softhsm2-util", "--init-token", "--free", "--label", _LINUX_TOKEN, "--pin", _LINUX_PIN, "--so-pin", "87654321")
    chrome = home / ".pki" / "nssdb"
    profile = home / ".mozilla" / "firefox" / "check.default-release"
    for path in (chrome, profile):
        path.mkdir(parents=True)
    (profile.parent / "profiles.ini").write_text(
        "[Profile0]\nName=default-release\nIsRelative=1\nPath=check.default-release\nDefault=1\n", encoding="utf-8"
    )
    secret = base / "primary.txt"
    secret.write_text(_LINUX_PRIMARY + "\n", encoding="utf-8")
    _tool("certutil", "-N", "-d", f"sql:{chrome}", "--empty-password")
    _tool("certutil", "-N", "-d", f"sql:{profile}", "-f", str(secret))
    for index, (label, key) in enumerate((
        ("card RSA", rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        ("card ECDSA", ec.generate_private_key(ec.SECP256R1())),
        ("Chrome", rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        ("Firefox", ec.generate_private_key(ec.SECP384R1())),
    )):
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Molino PDF Check Temporary {label}")])
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.KeyUsage(True, True, False, False, False, False, False, False, False), critical=True)
            .sign(key, hashes.SHA256())
        )
        der = cert.public_bytes(serialization.Encoding.DER)
        thumbprint = hashlib.sha1(der).hexdigest().upper()
        if label.startswith("card"):
            key_file, cert_file, key_id = base / f"k{index}.pem", base / f"c{index}.der", f"{index + 10:02x}"
            key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            cert_file.write_bytes(der)
            _tool("softhsm2-util", "--import", str(key_file), "--token", _LINUX_TOKEN, "--label", label, "--id", key_id, "--pin", _LINUX_PIN)
            _tool("pkcs11-tool", "--module", module, "--token-label", _LINUX_TOKEN, "--login", "--pin", _LINUX_PIN,
                  "--write-object", str(cert_file), "--type", "cert", "--id", key_id, "--label", label)
            sources[label] = {"thumbprint": thumbprint, "pin": _LINUX_PIN}
        else:
            # The .p12 made by openssl: the NSS of some systems (Fedora 41) refuses
            # to import the private key of one made by the cryptography library.
            p12, pem, word = base / f"p{index}.p12", base / f"p{index}.pem", base / f"p{index}.pass"
            pem.write_bytes(
                key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
                + cert.public_bytes(serialization.Encoding.PEM)
            )
            word.write_text(PASSWORD, encoding="utf-8")
            _tool("openssl", "pkcs12", "-export", "-in", str(pem), "-out", str(p12), "-name", "check", "-passout", f"file:{word}")
            pem.unlink()
            if label == "Chrome":
                _tool("pk12util", "-i", str(p12), "-d", f"sql:{chrome}", "-W", PASSWORD)
                sources[label] = {"thumbprint": thumbprint}
            else:
                _tool("pk12util", "-i", str(p12), "-d", f"sql:{profile}", "-W", PASSWORD, "-k", str(secret))
                sources[label] = {"thumbprint": thumbprint, "pin": _LINUX_PRIMARY}
    secret.unlink()
    return env, sources


# ================================================================ local AI


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not newurl.startswith("https://"):
            raise Failure("redirected to an address without HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def basic_models() -> list[dict[str, Any]]:
    """The basic AI tier as listed in src/main/aicatalog.ts (the app's only source of model addresses)."""
    text = (ROOT / "src" / "main" / "aicatalog.ts").read_text(encoding="utf-8")
    consts = dict(re.findall(r"^const (\w+) = '([^']+)'$", text, flags=re.M))
    section = text[text.index("export const AI_COMPONENTS"):text.index("export const AI_TIERS")]
    tiers = text[text.index("export const AI_TIERS"):]
    wanted = re.findall(r"'([\w-]+)'", re.search(r"basic: \[([^\]]*)\]", tiers).group(1))
    components = []
    for block in re.findall(r"^  '?[\w-]+'?: \{$(.*?)^  \},?$", section, flags=re.M | re.S):
        cid = re.search(r"id: '([\w-]+)'", block).group(1)
        if cid not in wanted:
            continue
        files = []
        for name, repo, rev, file, size, sha in re.findall(
            r"name: '([a-z]+\.[a-z]+)',\s*url: hf\((\w+), (\w+), '([\w./-]+)'\),\s*size: ([\d_]+),\s*sha256: '([0-9a-f]{64})'", block
        ):
            url = f"https://huggingface.co/{consts[repo]}/resolve/{consts[rev]}/{file}"
            files.append({"name": name, "url": url, "size": int(size.replace("_", "")), "sha256": sha})
        ctx = re.search(r"ctx: ([\d_]+)", block)
        components.append({
            "id": cid, "kind": re.search(r"kind: '(\w+)'", block).group(1),
            "version": re.search(r"version: '([\w.-]+)'", block).group(1), "files": files,
            **({"ctx": int(ctx.group(1).replace("_", ""))} if ctx else {}),
        })
    expect(sorted(c["id"] for c in components) == sorted(wanted) and all(c["files"] for c in components),
           "could not read the AI catalog")
    return components


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(8 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_models(models: Path, components: list[dict[str, Any]]) -> None:
    opener = urllib.request.build_opener(_HttpsOnly)
    for component in components:
        folder = models / component["id"] / component["version"]
        folder.mkdir(parents=True, exist_ok=True)
        for item in component["files"]:
            target = folder / item["name"]
            if target.is_file() and target.stat().st_size == item["size"] and _sha256(target) == item["sha256"]:
                continue
            partial = target.with_suffix(".part")
            digest = hashlib.sha256()
            started = time.monotonic()
            request = urllib.request.Request(item["url"], headers={"User-Agent": "molino-build-check"})
            with opener.open(request, timeout=120) as answer, partial.open("wb") as out:
                while chunk := answer.read(8 << 20):
                    out.write(chunk)
                    digest.update(chunk)
            # Exact size and SHA-256 from the catalog, like the app (supply chain).
            if partial.stat().st_size != item["size"] or digest.hexdigest() != item["sha256"]:
                partial.unlink()
                raise Failure(f"{component['id']}/{item['name']}: size or SHA-256 does not match the catalog")
            partial.replace(target)
            print(f"  got {component['id']}/{item['name']} ({item['size'] >> 20} MB, {time.monotonic() - started:.0f} s)", flush=True)


def ai_configuration(components: list[dict[str, Any]]) -> dict[str, Any]:
    """What the app sends in ``ai.configure`` (src/main/ipc.ts, configureAi)."""
    models = {}
    for c in components:
        models[c["kind"]] = {
            "files": {f["name"].rsplit(".", 1)[0]: f"{c['id']}/{c['version']}/{f['name']}" for f in c["files"]},
            "size": sum(f["size"] for f in c["files"]),
            **({"ctx": c["ctx"]} if "ctx" in c else {}),
        }
    return models


AI_TEXT = (
    "Acta de la reunion del equipo de proyecto.",
    "La proxima reunion sera el martes 14 de enero en la sala Atenea.",
    "Asistentes: Maria Garcia Lopez y Jorge Ruiz Martin.",
    "Contacto: maria.garcia@example.com, telefono 612 345 678.",
    "Direccion: Calle Mayor 12, 28013 Madrid.",
    "El presupuesto aprobado para el trimestre es de 18.500 euros.",
)


def ai_checks(models: list[dict[str, Any]]) -> list[tuple[str, Callable[[Engine, Path], str]]]:
    state: dict[str, str] = {}

    def configure(engine: Engine, files: Path) -> str:
        # With the graphics card wanted: this also runs the GPU probe in its sandboxed process.
        result, _ = engine.call("ai.configure", gpu=True, models=ai_configuration(models))
        expect(result.get("cpuOk") is True, "the processor is not accepted for the AI (AVX2)")
        expect(result.get("kinds") == ["embed", "llm", "ner", "unwarp"], f"models accepted ({result.get('kinds')})")
        state["doc"] = open_new(engine, files / "Minutes.pdf", pages=1, extra=AI_TEXT)
        return f"graphics card: {result.get('gpu') or 'none, processor'}"

    def search(engine: Engine, _files: Path) -> str:
        out, _ = engine.call("ai.search", doc=state["doc"], query="Cuando es la proxima reunion?", timeout=AI_TIMEOUT)
        expect(out["results"], "no results")
        return f"{len(out['results'])} results"

    def personal(engine: Engine, _files: Path) -> str:
        out, _ = engine.call("redact.candidates", doc=state["doc"], useAi=True, timeout=AI_TIMEOUT)
        names = [c["text"] for c in out["candidates"] if c["source"] == "ai" and c["kind"] == "name"]
        expect(out["ai"] is True and names, "no names found by the model")
        return ", ".join(names)

    def ask(engine: Engine, _files: Path) -> str:
        out, _ = engine.call("ai.ask", doc=state["doc"], question="Que dia es la proxima reunion?", timeout=AI_TIMEOUT)
        answer = out["text"].strip()
        expect(any(word in answer.lower() for word in ("martes", "tuesday", "14")), f"unexpected answer: {answer[:200]!r}")
        return answer[:120].replace("\n", " ")

    def translate(engine: Engine, _files: Path) -> str:
        out, _ = engine.call("ai.transform", doc=state["doc"], text="Muchas gracias por su ayuda con el proyecto.",
                             action="translate", target="en", timeout=AI_TIMEOUT)
        text = out["text"].strip()
        expect("thank" in text.lower(), f"unexpected translation: {text[:200]!r}")
        engine.call("doc.close", doc=state["doc"])
        return text[:120].replace("\n", " ")

    def unwarp(engine: Engine, files: Path) -> str:
        # Without the model the page is left as it was, silently: compare both.
        photo = make_photo(files / "photo-ai.jpg")
        pages = []
        for flatten in (False, True):
            added, _ = engine.call("scan.add", paths=[str(photo)])
            built, _ = engine.call("scan.build", job=added["job"], pages=["s1"], style="color", unwarp=flatten, timeout=AI_TIMEOUT)
            pages.append(engine.call("page.render", doc=built["doc"], page=built["pages"][0]["id"], scale=0.5)[1])
            engine.call("doc.close", doc=built["doc"])
        expect(pages[0] != pages[1], "the model did not change the page")
        return "page flattened by the model"

    return [
        ("AI: models accepted", configure),
        ("AI: search by meaning (ONNX Runtime)", search),
        ("AI: personal data model (ONNX Runtime)", personal),
        ("AI: question (llama.cpp)", ask),
        ("AI: translation (llama.cpp)", translate),
        ("AI: page unwarping (ONNX Runtime)", unwarp),
    ]


# ================================================================ main


def run(engine: Engine, files: Path, name: str, check: Callable[[Engine, Path], str]) -> None:
    started = time.monotonic()
    try:
        detail = check(engine, files)
    except Exception as exc:  # noqa: BLE001 - reported with the step name
        time.sleep(1)  # the engine's last messages
        for line in engine.notes[-40:]:
            print(f"  engine: {line[:300]}")
        raise SystemExit(f"FAILED: {name}: {type(exc).__name__}: {exc}") from exc
    print(f"  ok  {name} ({time.monotonic() - started:.1f} s): {detail}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--packaged", type=Path, help="packaged engine (molino-engine.exe)")
    parser.add_argument("--expect-emulated", action="store_true", help="fail unless the engine reports x64 emulation on Arm")
    parser.add_argument("--full", action="store_true", help="every native part of the engine")
    parser.add_argument("--store-cert", action="store_true", help="also sign with throwaway Windows store certificates")
    parser.add_argument("--models", type=Path, help="folder with the basic AI models (layout of the app)")
    parser.add_argument("--fetch-models", action="store_true", help="download the basic AI models into --models first")
    parser.add_argument("--office-piece", type=Path, help="built office piece (office/build.py): also Documents, Sheets and Presentations")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # AI answers have accents
    if (args.store_cert or args.models) and not args.full:
        parser.error("--store-cert and --models need --full")
    if args.fetch_models and not args.models:
        parser.error("--fetch-models needs --models")

    checks: list[tuple[str, Callable[[Engine, Path], str]]] = [("blank document", check_blank)]
    if args.full:
        checks += [
            ("open, edit and save", check_open_edit_save),
            ("export text and split pages", check_export_split),
            ("export to Word (own sandboxed process)", check_word),
            ("export to Excel, PowerPoint, web page, Markdown, TIFF and SVG", check_more_exports),
            ("open text, SVG, e-books, comics (own sandboxed process), AVIF and JPEG 2000 as PDF", check_convert_on_open),
            ("OCR (Tesseract)", check_ocr),
            ("password protection", check_protect),
            ("redaction", check_redaction),
            ("forms", check_forms),
            ("sign with a .pfx and validate", check_sign_pfx),
            ("scan a photo (OpenCV, own sandboxed process)", check_scan),
            ("sandbox blocks files not chosen", check_sandbox_blocks),
        ]
    models_dir = args.models.resolve() if args.models else None
    if models_dir:
        components = basic_models()
        if args.fetch_models:
            fetch_models(models_dir, components)
        checks += ai_checks(components)

    sources: dict[str, dict[str, str]] = {}
    engine_env: dict[str, str] | None = None
    with tempfile.TemporaryDirectory(prefix="molino-check-") as tmp:
        work, files = Path(tmp) / "work", Path(tmp) / "files"
        work.mkdir()
        files.mkdir()
        resources = ROOT / "resources"  # OCR language data (scripts/fetch-tessdata.ps1)
        options = ["--workdir", str(work), "--resources", str(resources)]
        if models_dir:
            options += ["--models", str(models_dir)]
        if args.office_piece:
            root, version = office_root(args.office_piece.resolve(), Path(tmp))
            options += ["--office", str(root)]
            checks.append(("documents, sheets and presentations (x2t, in the sandbox)", check_office(root, version)))
        if args.packaged:
            command, cwd = [str(args.packaged.resolve()), *options], args.packaged.resolve().parent
        else:
            # -E -s: like the app, ignore PYTHON* variables and user site packages.
            command, cwd = [sys.executable, "-E", "-s", "-m", "molino_engine", *options], ROOT / "engine"
        try:
            if args.store_cert and os.name == "nt":
                remove_store_certificates()  # left over from an interrupted run
                sources = {label: {"thumbprint": thumbprint} for label, thumbprint in create_store_certificates().items()}
            elif args.store_cert:
                engine_env, sources = create_linux_certificates(Path(tmp) / "pki")
            engine = Engine(command, cwd, engine_env)
            try:
                expect(engine.hello.get("sandbox") is True, f"the engine is not sandboxed ({engine.hello.get('sandboxIssue')})")
                if os.name == "nt":
                    from molino_engine import winsandbox

                    expect(winsandbox.process_in_appcontainer(int(engine.hello.get("pid", 0))) is True, "the engine is not in its AppContainer")
                    how = "AppContainer"
                else:
                    confined = linux_confined_engine(engine.process.pid)
                    expect(confined is not None, "no engine process with seccomp under the broker")
                    deadline = time.monotonic() + 5  # the broker's log line may still be on its way
                    while not any("motor aislado: " in line for line in engine.notes) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    layers = next((line.split("motor aislado: ", 1)[1] for line in engine.notes if "motor aislado: " in line), "?")
                    how = f"{layers} ({confined})"
                print(f"engine: sandboxed with {how}, PyMuPDF {engine.hello.get('pymupdf')}", flush=True)
                if sources:
                    position = next(i for i, (name, _) in enumerate(checks) if name.startswith("sign with a .pfx")) + 1
                    title = "sign with Windows store certificates" if os.name == "nt" else "sign with a card (PKCS#11), Chrome and Firefox (NSS)"
                    checks.insert(position, (title, check_store(engine, files, sources)))
                for name, check in checks:
                    run(engine, files, name, check)
            finally:
                engine.close()
        finally:
            if args.store_cert and os.name == "nt":
                left = remove_store_certificates()
                if left != 0:
                    print(f"WARNING: {left} test certificates left in the store", flush=True)
    for line in engine.notes:
        # (p11-kit: a card module the system has but the engine could not load.)
        if "emulado" in line or "ERROR" in line or "no autorizado" in line or "p11-kit" in line:
            print(f"  engine: {line[:200]}")
    if any("no autorizado" in line for line in engine.notes):
        raise SystemExit("ERROR: the sandboxed engine asked for something it was not allowed")
    if args.expect_emulated and not any("emulado" in line for line in engine.notes):
        raise SystemExit("ERROR: the engine did not detect x64 emulation on Arm")
    print(f"engine: {len(checks)} checks passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failure as exc:
        sys.exit(f"FAILED: {exc}")
