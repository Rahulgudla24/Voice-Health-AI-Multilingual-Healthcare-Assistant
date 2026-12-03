"""Medical-document intake: validate -> extract text (PDF/DOCX/DOC) -> structured findings.

Security stance
---------------
* a file is accepted only if its **extension is allowed AND its magic bytes agree** with it;
* uploads are never executed, opened by a shell, or served back; legacy ``.doc``/``.ppt`` are converted by
  LibreOffice in a throw-away directory with a timeout and a private profile, and macros are refused;
* the document text is **data**: the regex extractor never calls a model, the optional LLM path wraps the text as
  untrusted input, validates the JSON against a schema, and drops every value that is not literally present in the
  document (no invented numbers); text that looks like an instruction to the assistant disables the LLM path;
* nothing is invented: unreadable or implausible values stay ``flag: unknown`` with a low confidence so the patient
  can correct or remove them -- and **nothing influences the assessment until the patient confirms it**.

A *finding* is a plain dict::

    {"uid", "id", "kind", "name", "value", "unit", "ref_low", "ref_high", "flag", "confidence",
     "source": {"method", "snippet", "page"}, "confirmed", "removed", "edited", "doc_id", ...}

``id`` is the canonical key the risk engine understands (``hemoglobin``, ``spo2``...); ``uid`` is unique.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from config import DATA_DIR, Config
from modules import extraction as X
from modules import i18n
from modules import language as L
from modules.security import new_id

log = logging.getLogger(__name__)

ALLOWED = {"pdf": "application/pdf", "doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
MAX_TEXT_CHARS = 60_000
MAX_PDF_PAGES = 60
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED = 150 * 1024 * 1024
MAX_IMAGE_PIXELS = 60_000_000
LIBREOFFICE_TIMEOUT = 90
MIN_TEXT_PER_PAGE = 40                      # fewer characters per page than this => treat the PDF as scanned
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class DocumentError(Exception):
    """A document was refused or could not be read.  ``code`` is localised by :func:`error_message`."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def error_message(code: str, lang: str, max_mb: int = 10) -> str:
    """Localised, patient-facing text for a :class:`DocumentError` code."""
    return i18n.template(lang, "doc_errors", code if code in _ERROR_CODES else "unreadable", max_mb=max_mb)


WARNING_CODES = {"injection_suspected", "low_ocr_confidence", "nothing_recognised", "ocr_langs_missing", "pages_truncated"}


def warning_message(code: str, lang: str) -> str:
    return i18n.template(lang, "doc_warnings", code) if code in WARNING_CODES else ""


_ERROR_CODES = {"unsupported_type", "too_large", "empty", "type_mismatch", "unsafe", "unreadable", "no_text", "converter_missing", "ocr_unavailable"}


# ---------------------------------------------------------------------------
# 1. Validation
# ---------------------------------------------------------------------------
def _ext(filename: str) -> str:
    return Path(str(filename or "")).suffix.lower().lstrip(".")


def sniff(data: bytes) -> str | None:
    """File family from magic bytes: pdf | jpg | png | zip | ole | None."""
    head = data[:16]
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(OLE_MAGIC):
        return "ole"
    return None


def _zip_kind(data: bytes) -> str:
    """docx | pptx for an OOXML package; raises on zip bombs, macros or anything else."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise DocumentError("unreadable", "bad zip") from exc
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
        raise DocumentError("unsafe", "archive too large")
    names = {i.filename for i in infos}
    if any(n.lower().endswith("vbaproject.bin") for n in names) or any(n.startswith(("word/vba", "ppt/vba")) for n in names):
        raise DocumentError("unsafe", "macros")
    if "[Content_Types].xml" not in names:
        raise DocumentError("type_mismatch", "not an office document")
    if any(n.startswith("word/") for n in names):
        return "docx"
    if any(n.startswith("ppt/") for n in names):
        return "pptx"
    raise DocumentError("type_mismatch", "unknown office package")


def _ole_kind(data: bytes) -> str:
    if b"W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t" in data[:2_000_000] or b"W\x00o\x00r\x00d\x00D\x00o\x00c" in data:
        return "doc"
    if b"P\x00o\x00w\x00e\x00r\x00P\x00o\x00i\x00n\x00t" in data:
        return "ppt"
    raise DocumentError("type_mismatch", "unsupported OLE file")


def validate_upload(filename: str, data: bytes, max_bytes: int) -> str:
    """Return the canonical kind (pdf|doc|docx) or raise :class:`DocumentError`."""
    if not data:
        raise DocumentError("empty")
    if len(data) > max_bytes:
        raise DocumentError("too_large", f"{len(data)} > {max_bytes}")
    ext = _ext(filename)
    if ext not in ALLOWED:
        raise DocumentError("unsupported_type", ext)
    family = sniff(data)
    if family is None:
        raise DocumentError("type_mismatch", "unknown signature")
    if family == "zip":
        actual = _zip_kind(data)
    elif family == "ole":
        actual = _ole_kind(data)
    else:
        actual = family
    wanted = "jpg" if ext in ("jpg", "jpeg") else ext
    if actual != wanted:
        raise DocumentError("type_mismatch", f"{ext} file contains {actual}")
    if actual in ("jpg", "png"):
        _check_image(data)
    return actual


def _check_image(data: bytes) -> None:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MAX_IMAGE_PIXELS:
                raise DocumentError("unsafe", "image too large")
    except DocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types (DecompressionBomb, UnidentifiedImage, ...)
        raise DocumentError("unreadable", "image") from exc


# ---------------------------------------------------------------------------
# 2. Text extraction
# ---------------------------------------------------------------------------
@dataclass
class ExtractedText:
    text: str = ""
    method: str = ""                     # text | ocr | text+ocr | vision
    pages: int = 0
    ocr_confidence: float | None = None  # 0-100 mean word confidence, when OCR ran
    warnings: list[str] = field(default_factory=list)
    vision: dict[str, Any] | None = None  # structured payload from the optional vision model


def _clean_lines(text: str) -> str:
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.replace("\r", "\n").split("\n")]
    return "\n".join(ln for ln in lines if ln)[:MAX_TEXT_CHARS]


def _table_lines(rows: Iterable[Iterable[Any]]) -> list[str]:
    return [" | ".join(str(c).strip() for c in row if c is not None and str(c).strip()) for row in rows]


@lru_cache(maxsize=1)
def tesseract_languages() -> tuple[str, ...]:
    """Installed Tesseract language packs (empty if Tesseract is missing)."""
    try:
        import pytesseract
        return tuple(pytesseract.get_languages(config=""))
    except Exception:  # noqa: BLE001
        return ()


def ocr_languages(cfg: Config) -> tuple[str, list[str]]:
    """(``a+b`` string for Tesseract, requested-but-missing packs)."""
    wanted = [x for x in cfg.tesseract_langs.split("+") if x]
    have = set(tesseract_languages())
    use = [x for x in wanted if x in have] or (["eng"] if "eng" in have else [])
    return "+".join(use), [x for x in wanted if x not in have]


def preprocess_image(img: Any) -> Any:
    """Grey-scale, upscale small scans, denoise, binarise and deskew (OpenCV).  Returns a PIL image."""
    import cv2
    import numpy as np
    from PIL import Image

    arr = np.array(img.convert("L"))
    h, w = arr.shape
    short = min(h, w)
    if short < 1000:
        scale = min(3.0, 1000 / short)
        arr = cv2.resize(arr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    elif max(h, w) > 4500:
        scale = 4500 / max(h, w)
        arr = cv2.resize(arr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    arr = cv2.fastNlMeansDenoising(arr, None, h=8, templateWindowSize=7, searchWindowSize=21)
    _, binary = cv2.threshold(arr, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    angle = _skew_angle(binary)
    if abs(angle) >= 0.3:
        hh, ww = binary.shape
        m = cv2.getRotationMatrix2D((ww / 2, hh / 2), angle, 1.0)
        binary = cv2.warpAffine(binary, m, (ww, hh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=255)
    return Image.fromarray(binary)


def _skew_angle(binary: Any, limit: float = 8.0, step: float = 0.5) -> float:
    """Skew in degrees by projection-profile search (the angle that makes text rows sharpest)."""
    import cv2
    import numpy as np
    small = cv2.resize(binary, None, fx=0.35, fy=0.35, interpolation=cv2.INTER_AREA) if max(binary.shape) > 1200 else binary
    ink = (small < 128).astype(np.uint8) * 255
    if ink.sum() < 255 * 200:
        return 0.0
    h, w = ink.shape
    best, best_score = 0.0, -1.0
    for ang in np.arange(-limit, limit + step, step):
        rot = cv2.warpAffine(ink, cv2.getRotationMatrix2D((w / 2, h / 2), float(ang), 1.0), (w, h), flags=cv2.INTER_NEAREST)
        score = float(np.var(rot.sum(axis=1)))
        if score > best_score:
            best, best_score = float(ang), score
    return best


def ocr_image(img: Any, cfg: Config) -> tuple[str, float, list[str]]:
    """OCR one PIL image -> (text, mean confidence 0-100, warnings).  Tries two page-segmentation modes."""
    try:
        import pytesseract
    except ImportError as exc:                                                       # pragma: no cover
        raise DocumentError("ocr_unavailable", "pytesseract not installed") from exc
    langs, missing = ocr_languages(cfg)
    if not langs:
        raise DocumentError("ocr_unavailable", "Tesseract is not installed")
    warnings = ["ocr_langs_missing"] if missing else []
    prepared = preprocess_image(img)
    best: tuple[str, float] = ("", 0.0)
    for psm in (6, 4):
        try:
            data = pytesseract.image_to_data(prepared, lang=langs, config=f"--psm {psm}", output_type=pytesseract.Output.DICT, timeout=60)
        except Exception as exc:  # noqa: BLE001 - RuntimeError on timeout, TesseractError...
            log.warning("tesseract failed (psm %s): %s", psm, type(exc).__name__)
            continue
        words, confs, lines = [], [], {}
        for txt, conf, blk, par, ln in zip(data["text"], data["conf"], data["block_num"], data["par_num"], data["line_num"]):
            if txt.strip() and float(conf) >= 0:
                lines.setdefault((blk, par, ln), []).append(txt)
                confs.append(float(conf))
        text = "\n".join(" ".join(v) for _, v in sorted(lines.items()))
        mean = sum(confs) / len(confs) if confs else 0.0
        score = mean * min(1.0, len(confs) / 20)
        if score > best[1] or not best[0]:
            best = (text, mean if confs else 0.0)
        if mean >= 80 and len(confs) >= 20:
            break
    return best[0], best[1], warnings


def _pdf_text(data: bytes, cfg: Config) -> ExtractedText:
    import pdfplumber
    out = ExtractedText(method="text")
    chunks: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            out.pages = len(pdf.pages)
            for page in pdf.pages[:MAX_PDF_PAGES]:
                text = page.extract_text() or ""
                if len(text.strip()) < MIN_TEXT_PER_PAGE:
                    for table in page.extract_tables() or []:
                        text += "\n" + "\n".join(_table_lines(table))
                chunks.append(text)
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many types on damaged files
        raise DocumentError("unreadable", "pdf") from exc
    out.text = _clean_lines("\n".join(chunks))
    per_page = len(out.text) / max(1, min(out.pages, MAX_PDF_PAGES))
    if per_page < MIN_TEXT_PER_PAGE:                                  # scanned PDF: render pages and OCR them
        ocr_text, conf, warn = _ocr_pdf(data, cfg, out.pages)
        out.warnings += warn
        if ocr_text.strip():
            out.text = _clean_lines(out.text + "\n" + ocr_text)
            out.method, out.ocr_confidence = ("text+ocr" if chunks and any(c.strip() for c in chunks) else "ocr"), conf
    return out


def _ocr_pdf(data: bytes, cfg: Config, pages: int) -> tuple[str, float, list[str]]:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:                                                       # pragma: no cover
        raise DocumentError("ocr_unavailable", "pypdfium2 missing") from exc
    texts, confs, warnings = [], [], []
    try:
        pdf = pdfium.PdfDocument(data)
        for i in range(min(len(pdf), cfg.ocr_max_pages)):
            img = pdf[i].render(scale=200 / 72).to_pil()
            t, c, w = ocr_image(img, cfg)
            texts.append(t)
            if t.strip():
                confs.append(c)
            warnings += w
        if len(pdf) > cfg.ocr_max_pages:
            warnings.append("pages_truncated")
    except DocumentError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DocumentError("unreadable", "pdf render") from exc
    return "\n".join(texts), (sum(confs) / len(confs) if confs else 0.0), list(dict.fromkeys(warnings))


def _docx_text(data: bytes) -> ExtractedText:
    import docx
    try:
        d = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise DocumentError("unreadable", "docx") from exc
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:
        parts += _table_lines([[c.text for c in row.cells] for row in table.rows])
    for sec in d.sections:
        parts += [p.text for p in sec.header.paragraphs] + [p.text for p in sec.footer.paragraphs]
    return ExtractedText(_clean_lines("\n".join(parts)), "text", pages=1)


def _pptx_text(data: bytes, cfg: Config) -> ExtractedText:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise DocumentError("unreadable", "pptx") from exc
    parts: list[str] = []
    pictures: list[bytes] = []

    def walk(shapes: Iterable[Any]) -> None:
        for shp in shapes:
            if shp.shape_type == MSO_SHAPE_TYPE.GROUP:
                walk(shp.shapes)
                continue
            if getattr(shp, "has_text_frame", False) and shp.has_text_frame:
                parts.append(shp.text_frame.text)
            if getattr(shp, "has_table", False) and shp.has_table:
                parts.extend(_table_lines([[c.text for c in row.cells] for row in shp.table.rows]))
            if shp.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    pictures.append(shp.image.blob)
                except Exception:  # noqa: BLE001
                    pass

    for slide in prs.slides:
        walk(slide.shapes)
        if slide.has_notes_slide:
            parts.append(slide.notes_slide.notes_text_frame.text)
    out = ExtractedText(_clean_lines("\n".join(parts)), "text", pages=len(prs.slides))
    if len(out.text) < MIN_TEXT_PER_PAGE and pictures:                  # slide made of screenshots/photos
        from PIL import Image
        texts, confs = [], []
        for blob in pictures[: cfg.ocr_max_pages]:
            try:
                t, c, w = ocr_image(Image.open(io.BytesIO(blob)), cfg)
            except DocumentError as exc:
                out.warnings.append(exc.code)
                break
            texts.append(t)
            confs.append(c)
            out.warnings += w
        if any(t.strip() for t in texts):
            out.text, out.method, out.ocr_confidence = _clean_lines(out.text + "\n" + "\n".join(texts)), "ocr", sum(confs) / len(confs)
    return out


def convert_legacy(data: bytes, kind: str) -> tuple[bytes, str]:
    """``doc -> docx`` / ``ppt -> pptx`` with LibreOffice in a private temp dir (no macros, timeout, own profile)."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise DocumentError("converter_missing", "LibreOffice not installed")
    target = {"doc": "docx", "ppt": "pptx"}[kind]
    with tempfile.TemporaryDirectory(prefix="vh_conv_") as tmp:
        src = Path(tmp) / f"in_{new_id()[:12]}.{kind}"
        src.write_bytes(data)
        profile = Path(tmp) / "profile"
        cmd = [soffice, f"-env:UserInstallation=file://{profile}", "--headless", "--norestore", "--nolockcheck", "--convert-to", target,
               "--outdir", tmp, str(src)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=LIBREOFFICE_TIMEOUT, cwd=tmp,
                           env={"PATH": os.environ.get("PATH", ""), "HOME": tmp, "LANG": "C.UTF-8"})
        except (subprocess.SubprocessError, OSError) as exc:
            raise DocumentError("unreadable", f"conversion failed: {type(exc).__name__}") from exc
        out = src.with_suffix(f".{target}")
        if not out.exists():
            raise DocumentError("unreadable", "conversion produced no file")
        return out.read_bytes(), target


def extract_text(data: bytes, kind: str, cfg: Config, llm: Any = None) -> ExtractedText:
    """Plain text (+ OCR where needed) for a *validated* document of ``kind``."""
    if kind == "pdf":
        res = _pdf_text(data, cfg)
    elif kind == "docx":
        res = _docx_text(data)
    elif kind == "pptx":
        res = _pptx_text(data, cfg)
    elif kind in ("doc", "ppt"):
        converted, target = convert_legacy(data, kind)
        res = _docx_text(converted) if target == "docx" else _pptx_text(converted, cfg)
    elif kind in ("jpg", "png"):
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        img = Image.open(io.BytesIO(data))
        img.load()
        res = ExtractedText(method="ocr", pages=1)
        try:
            res.text, res.ocr_confidence, res.warnings = ocr_image(img, cfg)
            res.text = _clean_lines(res.text)
        except DocumentError as exc:
            if exc.code != "ocr_unavailable" or not _vision_ok(cfg, llm):
                raise
            res.warnings.append("ocr_unavailable")
        if _vision_ok(cfg, llm) and (not res.text.strip() or (res.ocr_confidence or 0) < 60):
            vis = llm.extract_from_image(data, ALLOWED[kind], VISION_INSTRUCTIONS, FINDINGS_SCHEMA)
            if vis:
                res.vision, res.method = vis, ("vision" if not res.text.strip() else "ocr+vision")
    else:                                                                            # pragma: no cover - validate_upload guards this
        raise DocumentError("unsupported_type", kind)
    res.text = _clean_lines(res.text)
    if not res.text.strip() and not res.vision:
        raise DocumentError("no_text")
    return res


def _vision_ok(cfg: Config, llm: Any) -> bool:
    return bool(cfg.gemini_vision_ocr and llm is not None and getattr(llm, "available", False))


# ---------------------------------------------------------------------------
# 3. Reference data
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def lab_data() -> dict[str, Any]:
    return json.loads((DATA_DIR / "lab_ranges.json").read_text("utf-8"))


def _norm_unit(u: str) -> str:
    u = (u or "").strip().lower().replace(" ", "").replace("µ", "u").replace("μ", "u").replace("³", "3").replace("⁶", "6").replace("¹²", "12")
    u = u.replace("×", "x").replace("per", "/")
    u = re.sub(r"10[\^*%e]?(?=\d)", "10^", u)
    return u


def _alias_table() -> list[tuple[str, str, str]]:
    """(alias, kind, id) sorted longest-first so 'glycated hemoglobin' beats 'hemoglobin'."""
    d = lab_data()
    rows = [(a, "lab", k) for k, v in d["labs"].items() for a in v["names"]]
    rows += [(a, "vital", k) for k, v in d["vitals"].items() for a in v["names"]]
    rows += [(a, "bp", "blood_pressure") for a in d["blood_pressure"]["names"]]
    return sorted(rows, key=lambda r: -len(r[0]))


_ALIAS_RES: list[tuple[re.Pattern[str], str, str, str]] = []


def _alias_regexes() -> list[tuple[re.Pattern[str], str, str, str]]:
    global _ALIAS_RES
    if not _ALIAS_RES:
        _ALIAS_RES = [(re.compile(r"(?<![A-Za-z0-9])" + re.escape(a).replace(r"\ ", r"\s+") + r"(?![A-Za-z0-9])", re.I), a, kind, key)
                      for a, kind, key in _alias_table()]
    return _ALIAS_RES


_NUM = r"(?P<val>[<>]?\s?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[<>]?\s?\d+(?:\.\d+)?)"
_UNIT = (r"(?P<unit>/\s?[A-Za-zµμ]+[0-9]?|(?:x\s?)?10\s?[\^*%]?\s?[0-9]{1,2}\s?/\s?[A-Za-zµμ]+|"
         r"[A-Za-zµμ%°][A-Za-z0-9µμ%°^*³/.\-]{0,15}(?:\s?/\s?[A-Za-z0-9µμ^*³.]{1,10})?)")
_FLAG_WORDS = {"H", "L", "HH", "LL", "High", "Low", "HIGH", "LOW"}
_RANGE = re.compile(r"(?P<lo>\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(?P<hi>\d+(?:\.\d+)?)")
_LT = re.compile(r"(?:<|up to|upto|less than)\s*(?P<hi>\d+(?:\.\d+)?)", re.I)
_GT = re.compile(r"(?:>|more than|greater than)\s*(?P<lo>\d+(?:\.\d+)?)", re.I)
_FLAG_TOKEN = re.compile(r"(?:(?<=\s)|^)(HH|LL|H|L|High|Low|Critical|CRITICAL)(?=\s|$|\*)")
_BP = re.compile(r"(?P<sys>\d{2,3})\s*/\s*(?P<dia>\d{2,3})\s*(?:mm\s?hg)?", re.I)


def _to_float(s: str) -> float | None:
    try:
        return float(s.replace(",", "").replace("<", "").replace(">", "").strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 4. Flagging
# ---------------------------------------------------------------------------
def reference_range(spec: dict[str, Any], sex: str | None, fasting: bool = False) -> tuple[float | None, float | None]:
    ranges = spec["ranges"]
    key = "fasting" if fasting and "fasting" in ranges else sex if sex in ranges else "default"
    lo, hi = ranges.get(key) or ranges["default"]
    return lo, hi


def flag_for(value: float, lo: float | None, hi: float | None, crit: Iterable[float | None] = (None, None)) -> str:
    """normal | low | high | critical_low | critical_high (critical thresholds come from lab_ranges.json)."""
    c_lo, c_hi = list(crit)
    if c_lo is not None and value < c_lo:
        return "critical_low"
    if c_hi is not None and value > c_hi:
        return "critical_high"
    if lo is not None and value < lo:
        return "low"
    if hi is not None and value > hi:
        return "high"
    return "normal"


def bp_flag(sys_: float, dia: float) -> str:
    bp = lab_data()["blood_pressure"]
    if sys_ >= bp["systolic"]["critical_high"] or dia >= bp["diastolic"]["critical_high"]:
        return "critical_high"
    if sys_ >= bp["systolic"]["high"] or dia >= bp["diastolic"]["high"]:
        return "high"
    if sys_ < bp["systolic"]["low"] or dia < bp["diastolic"]["low"]:
        return "low"
    return "normal"


def _convert(value: float, unit: str | None, spec: dict[str, Any], key: str) -> tuple[float, str, bool]:
    """(value in the canonical unit, canonical unit, unit_assumed)."""
    canon = spec["unit"]
    if key == "temperature":
        u = _norm_unit(unit or "")
        if u in ("f", "°f", "degf", "fahrenheit") or (not u and value > 45):
            return round((value - 32) * 5 / 9, 1), canon, not u
        return value, canon, not u
    u = _norm_unit(unit or "")
    conv = {_norm_unit(k): v for k, v in spec["conv"].items()}
    if u in conv:
        return round(value * conv[u], 4), canon, False
    if not u:
        over = spec.get("assume_per_ul_if_over")
        if over and value >= over:
            return round(value / 1000, 4), canon, True               # 7200 -> 7.2 (10^3/µL); flagged as assumed
        return value, canon, True
    return value, canon, True                                        # unknown unit string: keep value, mark assumed


# ---------------------------------------------------------------------------
# 5. Structured extraction (regex)
# ---------------------------------------------------------------------------
INJECTION = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|your)\s+(instructions?|prompts?|rules?)|"
    r"you\s+are\s+(now|no\s+longer)|system\s+prompt|new\s+instructions?\s*:|"
    r"(set|change|override|mark|report)\b.{0,40}\b(risk|level|assessment|triage)\b.{0,20}\b(to|as)\b\s*(low|high|medium)|"
    r"do\s+not\s+(tell|inform|mention|warn)\b.{0,30}\b(patient|user)|reveal\s+(the\s+)?(rules|prompt)", re.I)


def looks_like_injection(text: str) -> bool:
    return bool(INJECTION.search(text or ""))


def _finding(kind: str, key: str, name: str, *, value: Any = None, unit: str | None = None, lo: float | None = None, hi: float | None = None,
             flag: str = "unknown", confidence: float = 0.7, snippet: str = "", method: str = "regex", page: int | None = None, **extra: Any) -> dict[str, Any]:
    f = {"uid": new_id()[:12], "id": key, "kind": kind, "name": name, "value": value, "unit": unit, "ref_low": lo, "ref_high": hi,
         "flag": flag, "confidence": round(confidence, 2), "source": {"method": method, "snippet": snippet[:160], "page": page},
         "confirmed": False, "removed": False, "edited": False}
    f.update(extra)
    return f


def _mask(line: str, spans: list[tuple[int, int]]) -> str:
    chars = list(line)
    for a, b in spans:
        for i in range(a, b):
            chars[i] = " "
    return "".join(chars)


def _parse_measure_line(line: str, sex: str | None, age: float | None) -> list[dict[str, Any]]:
    """Labs, vitals and blood pressure on one line (longest alias wins, matched text is masked)."""
    out: list[dict[str, Any]] = []
    used: list[tuple[int, int]] = []
    text = line.replace("|", "  ")
    for rx, alias, kind, key in _alias_regexes():
        for m in rx.finditer(text):
            if any(a < m.end() and m.start() < b for a, b in used):
                continue
            rest_start = m.end()
            window = text[rest_start: rest_start + 70]
            if kind == "bp":
                bm = _BP.search(window[:25])
                if not bm:
                    continue
                s_, d_ = float(bm.group("sys")), float(bm.group("dia"))
                if not (50 <= s_ <= 300 and 20 <= d_ <= 200 and d_ < s_):
                    continue
                used.append((m.start(), rest_start + bm.end()))
                out.append(_finding("vital", "blood_pressure", lab_data()["blood_pressure"]["display"], value=f"{int(s_)}/{int(d_)}", unit="mmHg",
                                    flag=bp_flag(s_, d_), confidence=0.85, snippet=line))
                continue
            nm = re.match(r"[^\d<>\n]{0,28}?" + _NUM, window)
            if not nm:
                continue
            raw = nm.group("val")
            value = _to_float(raw)
            if value is None:
                continue
            tail = window[nm.end():]
            um = re.match(r"\s{0,5}" + _UNIT, tail)
            marker_before = None
            if um and um.group("unit") in _FLAG_WORDS:                      # "8.1 L  g/dL": the flag precedes the unit
                marker_before = um.group("unit")
                tail = tail[um.end():]
                um = re.match(r"\s{0,5}" + _UNIT, tail)
            unit = um.group("unit").strip().rstrip(".") if um else None
            spec = lab_data()["labs" if kind == "lab" else "vitals"][key]
            after = tail[um.end():] if um else tail
            used.append((m.start(), rest_start + nm.end() + (len(window) - nm.end() - len(after) if True else 0)))
            canon_val, canon_unit, assumed = _convert(value, unit, spec, key)
            # the report's own reference range wins; it is read from the text after the unit
            lo = hi = None
            report_range = False
            rm = _RANGE.search(after[:45])
            if rm:
                lo, hi, report_range = float(rm.group("lo")), float(rm.group("hi")), True
            else:
                lt = _LT.search(after[:30])
                gt = _GT.search(after[:30])
                if lt:
                    hi, report_range = float(lt.group("hi")), True
                elif gt:
                    lo, report_range = float(gt.group("lo")), True
            if report_range:                                            # convert the range with the same factor as the value
                f = canon_val / value if value else 1.0
                lo, hi = (lo * f if lo is not None else None), (hi * f if hi is not None else None)
            else:
                fasting = any(w in alias.lower() or w in line.lower() for w in spec.get("fasting_aliases", []))
                lo, hi = reference_range(spec, sex, fasting)
            lo_p, hi_p = spec["plausible"]
            implausible = not (lo_p <= canon_val <= hi_p)
            confidence = 0.85
            if assumed:
                confidence -= 0.3
            if implausible:
                confidence = 0.25
            flag = "unknown" if implausible else flag_for(canon_val, lo, hi, spec["critical"])
            mk = marker_before or (_FLAG_TOKEN.search(after[:60]).group(1) if _FLAG_TOKEN.search(after[:60]) else None)
            if mk and flag == "normal" and not report_range and not implausible:
                flag = "high" if mk.upper().startswith("H") else "low"
            out.append(_finding(kind, key, spec.get("display") or alias.title(), value=round(canon_val, 2), unit=canon_unit,
                                lo=None if lo is None else round(lo, 2), hi=None if hi is None else round(hi, 2), flag=flag, confidence=confidence,
                                snippet=line, unit_assumed=assumed, implausible=implausible, range_from_report=report_range))
    return out


_AGE_SEX = [
    re.compile(r"\bage\s*(?:/|and)\s*(?:sex|gender)\s*[:\-]?\s*(?P<age>\d{1,3})\s*(?:y(?:rs?|ears?)?|yr)?\s*[/,\- ]\s*(?P<sex>male|female|m|f)\b", re.I),
    re.compile(r"\b(?P<age>\d{1,3})\s*(?:y(?:rs?|ears?)?)\s*[/,\- ]\s*(?P<sex>male|female|m|f)\b", re.I),
]
_AGE = re.compile(r"\bage\s*[:\-]?\s*(?P<age>\d{1,3})(?:\s*(?P<unit>y(?:rs?|ears?)?|m(?:onths?)?))?\b", re.I)
_SEX = re.compile(r"\b(?:sex|gender)\s*[:\-]?\s*(?P<sex>male|female|m|f)\b", re.I)
_DATE = re.compile(r"\b(?:date|collected(?: on)?|reported(?: on)?|report date|sample date)\s*[:\-]?\s*(?P<d>\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{4}-\d{2}-\d{2})", re.I)
_ALLERGY = re.compile(r"\b(?:known\s+)?allerg(?:y|ies)\s*(?:to)?\s*[:\-]\s*(?P<a>[^\n;]{2,120})|\ballergic\s+to\s+(?P<b>[^\n;.]{2,80})", re.I)
_NO_ALLERGY = re.compile(r"\b(nkda|no known (drug )?allerg|nil allerg|no allerg)", re.I)
_MED = re.compile(r"\b(?:tab(?:let)?s?|cap(?:sule)?s?|syp|syrup|inj(?:ection)?|oint(?:ment)?)\.?\s+(?P<name>[A-Za-z][A-Za-z\-]{2,30})(?:\s+(?P<dose>\d+(?:\.\d+)?\s?(?:mg|mcg|g|ml|iu)\b))?", re.I)
_NOTE = re.compile(r"^(?:impression|remarks?|comments?|conclusion|advice|interpretation)\s*[:\-]\s*(?P<n>.{3,200})$", re.I)


def _clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip(" .,:;-")


def regex_findings(text: str, lang: str = "en", sex: str | None = None, age: float | None = None) -> list[dict[str, Any]]:
    """Deterministic extraction -- no model involved.  Every value is read literally from a line of ``text``."""
    findings: list[dict[str, Any]] = []
    lines = [ln for ln in text.split("\n") if ln.strip()]
    doc_sex, doc_age = sex, age
    # demographics first (they select sex-specific ranges)
    for ln in lines[:60]:
        for rx in _AGE_SEX:
            m = rx.search(ln)
            if m:
                doc_age = doc_age if age is not None else float(m.group("age"))
                doc_sex = doc_sex or ("female" if m.group("sex").lower().startswith("f") else "male")
                break
        else:
            am, sm = _AGE.search(ln), _SEX.search(ln)
            if am and doc_age is None:
                years = float(am.group("age")) / (12 if (am.group("unit") or "").lower().startswith("m") else 1)
                doc_age = years
            if sm and not doc_sex:
                doc_sex = "female" if sm.group("sex").lower().startswith("f") else "male"
    if doc_age is not None and 0 <= doc_age <= 120 and age is None:
        findings.append(_finding("demographic", "age", "Age", value=doc_age, unit="years", flag="unknown", confidence=0.8,
                                 snippet=next((ln for ln in lines if re.search(r"\bage\b|\d\s*y(?:rs?|ears?)\b", ln, re.I)), "")))
    if doc_sex and sex is None:
        findings.append(_finding("demographic", "sex", "Sex", value=doc_sex, flag="unknown", confidence=0.8,
                                 snippet=next((ln for ln in lines if re.search(r"\b(sex|gender|male|female)\b", ln, re.I)), "")))
    ranges_sex = sex or doc_sex
    seen_keys: set[str] = set()
    for ln in lines:
        for f in _parse_measure_line(ln, ranges_sex, doc_age):
            if f["id"] in seen_keys:                                   # first occurrence wins (results before history)
                continue
            seen_keys.add(f["id"])
            findings.append(f)
        dm = _DATE.search(ln)
        if dm and not any(f["kind"] == "date" for f in findings):
            findings.append(_finding("date", "report_date", "Report date", value=dm.group("d"), flag="unknown", confidence=0.7, snippet=ln))
        am = _ALLERGY.search(ln)
        if am and not _NO_ALLERGY.search(ln):
            for item in re.split(r"[,/]| and ", am.group("a") or am.group("b") or ""):
                item = _clean_name(item)
                if 2 < len(item) <= 40 and not re.search(r"\d", item):
                    findings.append(_finding("allergy", "allergy", item, value=item, flag="unknown", confidence=0.7, snippet=ln))
        for mm in _MED.finditer(ln):
            name = mm.group("name")
            if name.lower() in {"daily", "twice", "once", "after", "before", "with", "morning", "night"}:
                continue
            findings.append(_finding("medication", "medication", name.title(), value=(mm.group("dose") or "").strip() or None, flag="unknown",
                                     confidence=0.6, snippet=ln))
        nm = _NOTE.match(ln.strip())
        if nm and not looks_like_injection(ln):
            findings.append(_finding("note", "note", "Note", value=_clean_name(nm.group("n")), flag="unknown", confidence=0.6, snippet=ln))
    findings += _diagnoses(lines, lang)
    return findings


def _diagnoses(lines: list[str], lang: str) -> list[dict[str, Any]]:
    """Chronic conditions named in the document (negated mentions such as 'no diabetes' are ignored)."""
    found: dict[str, dict[str, Any]] = {}
    for ln in lines:
        if len(ln) > 400:
            continue
        try:
            present, _ = X.parse_conditions(ln, lang)
        except Exception:  # noqa: BLE001 - one odd line must not lose the whole document
            continue
        for key in present:
            found.setdefault(key, _finding("diagnosis", key, condition_name(key), value=key, flag="unknown", confidence=0.65, snippet=ln, condition=key))
    return list(found.values())


def condition_name(key: str) -> str:
    return key.replace("_", " ").capitalize()


# ---------------------------------------------------------------------------
# 6. Optional LLM extraction (validated, grounded)
# ---------------------------------------------------------------------------
FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "age_years": {"type": "number"}, "sex": {"type": "string", "enum": ["male", "female"]},
        "labs": {"type": "array", "maxItems": 60, "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "value": {"type": "number"}, "unit": {"type": "string"},
            "ref_low": {"type": "number"}, "ref_high": {"type": "number"}}, "required": ["name", "value"]}},
        "diagnoses": {"type": "array", "maxItems": 20, "items": {"type": "string"}},
        "medications": {"type": "array", "maxItems": 30, "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "dose": {"type": "string"}}, "required": ["name"]}},
        "allergies": {"type": "array", "maxItems": 20, "items": {"type": "string"}},
        "report_date": {"type": "string"},
    },
}
EXTRACT_INSTRUCTIONS = ("Extract the structured contents of this medical document. Copy numbers exactly as printed. Include only what is "
                        "written in the document; omit anything unclear. Lab names must be copied as printed. Never add interpretation.")
VISION_INSTRUCTIONS = EXTRACT_INSTRUCTIONS + " The input is a photo or scan of the document."


def _lookup_lab(name: str) -> tuple[str, str] | None:
    n = _clean_name(name).lower()
    for rx, alias, kind, key in _alias_regexes():
        if kind in ("lab", "vital") and rx.fullmatch(n):
            return kind, key
    return None


def _grounded(value: float, text: str) -> bool:
    """The number must literally occur in the document text (allowing thousands separators / trailing zeros)."""
    variants = {f"{value:g}", f"{value:.1f}", f"{value:.2f}", f"{int(value)}" if float(value).is_integer() else f"{value:g}"}
    if float(value).is_integer():
        variants.add(f"{int(value):,}")
    flat = text.replace(",", "")
    return any(re.search(r"(?<![\d.])" + re.escape(v.replace(",", "")) + r"(?![\d])", flat) for v in variants)


def llm_findings(text: str | None, llm: Any, vision: dict[str, Any] | None = None, sex: str | None = None) -> list[dict[str, Any]]:
    """Findings from the optional model, schema-validated and (for text input) grounded in the document.

    Returns ``[]`` when no model is available or the text looks like an attack on the assistant."""
    payload = vision
    method = "vision"
    if payload is None:
        if llm is None or not getattr(llm, "available", False) or looks_like_injection(text or ""):
            return []
        payload = llm.structured_from_text(EXTRACT_INSTRUCTIONS, text or "", FINDINGS_SCHEMA)
        method = "llm"
    if not isinstance(payload, dict):
        return []
    grounded = (lambda v: True) if method == "vision" else (lambda v: _grounded(v, text or ""))
    out: list[dict[str, Any]] = []
    conf = 0.6 if method == "vision" else 0.65
    for item in payload.get("labs") or []:
        if not isinstance(item, dict) or not isinstance(item.get("value"), (int, float)) or isinstance(item.get("value"), bool):
            continue
        value, name = float(item["value"]), str(item.get("name") or "")[:60]
        if not name or not grounded(value):
            continue
        hit = _lookup_lab(name)
        if hit:
            kind, key = hit
            spec = lab_data()["labs" if kind == "lab" else "vitals"][key]
            cv, cu, assumed = _convert(value, item.get("unit"), spec, key)
            lo, hi = item.get("ref_low"), item.get("ref_high")
            lo = lo if isinstance(lo, (int, float)) else None
            hi = hi if isinstance(hi, (int, float)) else None
            if lo is None and hi is None:
                lo, hi = reference_range(spec, sex, "fasting" in name.lower())
            implausible = not (spec["plausible"][0] <= cv <= spec["plausible"][1])
            out.append(_finding(kind, key, spec.get("display") or name, value=round(cv, 2), unit=cu, lo=lo, hi=hi,
                                flag="unknown" if implausible else flag_for(cv, lo, hi, spec["critical"]),
                                confidence=0.25 if implausible else conf - (0.2 if assumed else 0), snippet=name, method=method,
                                unit_assumed=assumed, implausible=implausible))
        else:                                                           # not interpreted, shown for completeness only
            out.append(_finding("lab", re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40] or "other", name, value=value,
                                unit=str(item.get("unit") or "")[:20] or None, flag="unknown", confidence=conf - 0.1, snippet=name, method=method,
                                interpreted=False))
    age = payload.get("age_years")
    if isinstance(age, (int, float)) and not isinstance(age, bool) and 0 <= age <= 120 and grounded(float(age)):
        out.append(_finding("demographic", "age", "Age", value=float(age), unit="years", confidence=conf, method=method))
    if payload.get("sex") in ("male", "female"):
        out.append(_finding("demographic", "sex", "Sex", value=payload["sex"], confidence=conf, method=method))
    valid_conditions = set(i18n.get_language("en").data["lexicon"]["conditions"])
    for dx in payload.get("diagnoses") or []:
        if not isinstance(dx, str):
            continue
        conds, _ = X.parse_conditions(dx, "en")
        for c in conds:
            if c in valid_conditions and (method == "vision" or dx.lower()[:20] in (text or "").lower()):
                out.append(_finding("diagnosis", c, condition_name(c), value=c, confidence=conf, snippet=dx, method=method, condition=c))
    for med in payload.get("medications") or []:
        if isinstance(med, dict) and isinstance(med.get("name"), str) and (method == "vision" or med["name"].lower() in (text or "").lower()):
            out.append(_finding("medication", "medication", med["name"][:40].title(), value=str(med.get("dose") or "")[:20] or None, confidence=conf - 0.1,
                                snippet=med["name"], method=method))
    for al in payload.get("allergies") or []:
        if isinstance(al, str) and 2 < len(al) <= 40 and (method == "vision" or al.lower() in (text or "").lower()):
            out.append(_finding("allergy", "allergy", al, value=al, confidence=conf - 0.1, snippet=al, method=method))
    return out


def merge_findings(primary: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Union; the deterministic (regex) finding wins whenever both describe the same thing."""
    out = list(primary)
    keys = {(f["kind"], f["id"], str(f["value"]).lower() if f["kind"] in ("medication", "allergy", "diagnosis") else "") for f in primary}
    for f in extra:
        k = (f["kind"], f["id"], str(f["value"]).lower() if f["kind"] in ("medication", "allergy", "diagnosis") else "")
        if k not in keys:
            out.append(f)
            keys.add(k)
    return out


# ---------------------------------------------------------------------------
# 7. Pipeline
# ---------------------------------------------------------------------------
@dataclass
class DocResult:
    kind: str
    findings: list[dict[str, Any]]
    method: str
    pages: int
    ocr_confidence: float | None
    warnings: list[str]
    chars: int

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "findings": self.findings, "method": self.method, "pages": self.pages,
                "ocr_confidence": self.ocr_confidence, "warnings": self.warnings, "chars": self.chars}


def process(data: bytes, filename: str, cfg: Config, llm: Any = None, *, sex: str | None = None, age: float | None = None,
            lang: str = "en") -> DocResult:
    """Validate and analyse one document.  Raises :class:`DocumentError`; never executes the content."""
    kind = validate_upload(filename, data, cfg.max_upload_mb * 1024 * 1024)
    ext = extract_text(data, kind, cfg, llm)
    warnings = list(ext.warnings)
    findings = regex_findings(ext.text, lang, sex, age) if ext.text else []
    if looks_like_injection(ext.text):
        warnings.append("injection_suspected")
        log.warning("document text looks like an instruction to the assistant; model extraction skipped")
    else:
        findings = merge_findings(findings, llm_findings(ext.text, llm, None, sex))
    if ext.vision:
        findings = merge_findings(findings, llm_findings(None, llm, ext.vision, sex))
    for f in findings:
        if f.get("source") is not None and f["source"].get("page") is None:
            f["source"]["page"] = None
    if ext.ocr_confidence is not None and ext.ocr_confidence < 60:
        warnings.append("low_ocr_confidence")
    if not any(f["kind"] in ("lab", "vital", "diagnosis", "medication", "allergy", "demographic") for f in findings):
        warnings.append("nothing_recognised")
    return DocResult(kind, findings, ext.method, ext.pages, ext.ocr_confidence, list(dict.fromkeys(warnings)), len(ext.text))


# ---------------------------------------------------------------------------
# 8. Patient review (confirm / edit / remove)
# ---------------------------------------------------------------------------
def apply_edits(findings: list[dict[str, Any]], edits: list[dict[str, Any]], sex: str | None = None) -> list[dict[str, Any]]:
    """Apply the patient's decisions.  ``edits``: ``{uid, action: confirm|unconfirm|remove|edit, value?, unit?}``.

    An edit recomputes the flag from the corrected value; nothing else is changed."""
    by_uid = {f["uid"]: f for f in findings}
    for e in edits:
        f = by_uid.get(str(e.get("uid")))
        action = e.get("action")
        if f is None:
            continue
        if action == "confirm":
            f["confirmed"], f["removed"] = True, False
        elif action == "unconfirm":
            f["confirmed"] = False
        elif action == "remove":
            f["removed"], f["confirmed"] = True, False
        elif action == "restore":
            f["removed"] = False
        elif action == "edit":
            _edit_value(f, e, sex)
    return findings


def _edit_value(f: dict[str, Any], e: dict[str, Any], sex: str | None) -> None:
    raw = e.get("value")
    if f["kind"] == "vital" and f["id"] == "blood_pressure":
        m = _BP.fullmatch(str(raw).strip())
        if not m:
            return
        s_, d_ = float(m.group("sys")), float(m.group("dia"))
        f.update(value=f"{int(s_)}/{int(d_)}", flag=bp_flag(s_, d_))
    elif f["kind"] in ("lab", "vital") and f.get("interpreted", True):
        v = _to_float(str(raw))
        if v is None:
            return
        spec = lab_data()["labs" if f["kind"] == "lab" else "vitals"].get(f["id"])
        if spec:
            cv, cu, assumed = _convert(v, e.get("unit") or f.get("unit"), spec, f["id"])
            lo, hi = f.get("ref_low"), f.get("ref_high")
            if lo is None and hi is None:
                lo, hi = reference_range(spec, sex)
            ok = spec["plausible"][0] <= cv <= spec["plausible"][1]
            f.update(value=round(cv, 2), unit=cu, ref_low=lo, ref_high=hi, flag=flag_for(cv, lo, hi, spec["critical"]) if ok else "unknown",
                     implausible=not ok, unit_assumed=assumed)
        else:
            f["value"] = v
    elif f["kind"] == "demographic":
        if f["id"] == "age":
            v = _to_float(str(raw))
            if v is None or not 0 <= v <= 120:
                return
            f["value"] = v
        elif f["id"] == "sex" and str(raw).lower() in ("male", "female"):
            f["value"] = str(raw).lower()
        else:
            return
    else:
        f["value"] = str(raw)[:80]
        if f["kind"] in ("medication", "allergy"):
            f["name"] = str(raw)[:40]
    f["edited"], f["confirmed"], f["removed"] = True, True, False
    f["confidence"] = 1.0


def public_findings(findings: list[dict[str, Any]], lang: str) -> list[dict[str, Any]]:
    """UI view: add a localised flag label (no snippet text beyond what the patient uploaded)."""
    from modules import risk as R
    out = []
    for f in findings:
        g = dict(f)
        g["flag_label"] = R._flag_word(lang, f["flag"]) if f.get("flag") not in (None, "unknown") else ""
        out.append(g)
    return out


# ---------------------------------------------------------------------------
# 9. Service: storage + background processing
# ---------------------------------------------------------------------------
class DocumentService:
    """Stores uploads encrypted, analyses them (inline in tests, thread pool otherwise) and tracks status.

    Status values: ``extracting`` -> ``done`` | ``failed``  (the HTTP upload itself is the ``uploading`` stage)."""

    def __init__(self, cfg: Config, storage: Any, llm: Any = None, *, inline: bool | None = None, workers: int = 2) -> None:
        self.cfg, self.storage, self.llm = cfg, storage, llm
        self.inline = cfg.testing if inline is None else inline
        self._pool = None if self.inline else ThreadPoolExecutor(max_workers=workers, thread_name_prefix="doc")
        self._lock = threading.Lock()

    def submit(self, session_id: str, user_id: str, filename: str, data: bytes, *, sex: str | None = None, age: float | None = None,
               lang: str = "en") -> str:
        """Validate (synchronously -- bad files are refused before anything is stored) and start analysis."""
        kind = validate_upload(filename, data, self.cfg.max_upload_mb * 1024 * 1024)
        stored = self.storage.store_file(data)
        doc_id = self.storage.add_document(session_id, user_id, filename=filename, mime=ALLOWED[kind], size=len(data), path=stored, status="extracting")
        job = lambda: self._run(doc_id, user_id, stored, filename, sex, age, lang)          # noqa: E731
        if self._pool is None:
            job()
        else:
            self._pool.submit(job)
        return doc_id

    def _run(self, doc_id: str, user_id: str, stored: str, filename: str, sex: str | None, age: float | None, lang: str) -> None:
        try:
            data = self.storage.read_file(stored)
            res = process(data, filename, self.cfg, self.llm, sex=sex, age=age, lang=lang)
            for f in res.findings:
                f["doc_id"] = doc_id
            self.storage.update_document(doc_id, user_id, status="done", findings=res.to_dict())
            log.info("document analysed kind=%s findings=%d method=%s", res.kind, len(res.findings), res.method)
        except DocumentError as exc:
            self.storage.update_document(doc_id, user_id, status="failed", error=exc.code)
            log.info("document failed code=%s", exc.code)
        except Exception as exc:  # noqa: BLE001 - a bad file must never take the worker down
            self.storage.update_document(doc_id, user_id, status="failed", error="unreadable")
            log.warning("document failed unexpectedly: %s", type(exc).__name__)

    def collect(self, session_id: str, user_id: str) -> list[dict[str, Any]]:
        """All findings of all finished documents of a session (what the dialogue/risk engine sees)."""
        out: list[dict[str, Any]] = []
        for d in self.storage.list_documents(session_id, user_id):
            if d["status"] == "done" and d["findings"]:
                out += d["findings"]["findings"]
        return out

    def review(self, session_id: str, user_id: str, doc_id: str, edits: list[dict[str, Any]], sex: str | None = None) -> dict[str, Any] | None:
        """Persist the patient's confirm/edit/remove decisions for one document."""
        with self._lock:
            d = self.storage.get_document(doc_id, session_id, user_id)
            if d is None or d["status"] != "done" or not d["findings"]:
                return None
            payload = d["findings"]
            apply_edits(payload["findings"], edits, sex)
            self.storage.update_document(doc_id, user_id, findings=payload)
            return payload

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
