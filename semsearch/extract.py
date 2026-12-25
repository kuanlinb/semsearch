"""Text extraction for each supported format."""
import codecs
import json
import re
import subprocess
from pathlib import Path

from . import config


def _clean(text: str) -> str:
    # Half an emoji (a lone surrogate, valid in a notebook's JSON) cannot be stored in the index
    text = text.encode("utf-8", "ignore").decode("utf-8")
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


# Where GB18030 has room for characters of one's own, Big5 has everyday ones (，。的). Not its last part:
# that is where 裏 and 恒 are in Windows' Big5, and they alone prove nothing
_USER_DEFINED = re.compile("[\ue000-\ue233\ue4c6-\ue765]")
# Hiragana whose bytes are an everyday Traditional Chinese character in GB18030 (偉, 側, 備, ...)
_ALSO_CHINESE = set("ぇっづなにのばまゃゅゆょわ")
_JAPANESE_LETTER = re.compile("[\u3041-\u30fa\u3400-\u9fff\ue000-\uf8ff\uff66-\uff9d]")


def _legacy_text(raw: bytes, cut=False):
    """Text in an encoding from before UTF-8, or None. `cut`: raw is only the beginning of a file, so
    it may end in the middle of a character.

    Big5 if that gives no error, else GB18030, as in every version so far. Guessing by how common the
    characters are turned correct Chinese files into nonsense, so only the bytes can overrule that."""
    def decode(enc):
        try:
            return codecs.getincrementaldecoder(enc)().decode(raw, final=not cut)
        except UnicodeDecodeError:
            return None

    text = decode("big5")
    if text is not None:
        return text
    text = decode("gb18030")
    if text and _USER_DEFINED.search(text):
        windows = decode("cp950")  # Big5 as Windows wrote it, with 裏, 恒 and the euro sign
        if windows is not None:
            return windows
    japanese = decode("cp932") or ""
    kana = re.findall("[ぁ-ん]", japanese)
    if len(set(kana) - _ALSO_CHINESE) >= 8 and len(kana) >= len(_JAPANESE_LETTER.findall(japanese)) / 4:
        return japanese
    return text


def _read_text(path: Path, limit=None) -> str:
    limit = limit or config.MAX_TEXT_BYTES
    raw = path.open("rb").read(limit)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")  # UTF-16 only with a BOM
    if b"\x00" in raw[:4096]:
        return ""  # actually a binary file
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        # cut in the middle of a multi-byte character, or a few bad bytes: still UTF-8
        if e.start >= len(raw) - 3 or raw.decode("utf-8", "replace").count("\ufffd") < len(raw) / 1000:
            return raw.decode("utf-8", errors="ignore")
    text = _legacy_text(raw, cut=len(raw) == limit)
    return raw.decode("utf-8", errors="ignore") if text is None else text


def _pdf(path: Path) -> str:
    import pypdfium2 as pdfium
    out, total = [], 0
    doc = pdfium.PdfDocument(str(path))
    try:
        for page in doc:
            t = page.get_textpage().get_text_range()
            out.append(t)
            total += len(t)
            if total > config.MAX_CHARS_PER_FILE:
                break
    finally:
        doc.close()
    return "\n".join(out)


def _table_lines(table):
    """One line per row; a table inside a cell follows its row, merged cells are read once."""
    seen, lines = set(), []
    for row in table.rows:
        cells = []
        for c in row.cells:  # a merged cell comes back once for every column and row it covers
            if c._tc not in seen:
                seen.add(c._tc)
                cells.append(c)
        lines.append(" | ".join(c.text for c in cells))
        for c in cells:
            for inner in c.tables:
                lines += _table_lines(inner)
    return lines


def _docx(path: Path) -> str:
    import docx
    d = docx.Document(str(path))
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:
        parts += _table_lines(table)
    # Headers and footers go last and once each: a letterhead should not open every document
    extra = {}
    try:
        for s in d.sections:
            first = [s.first_page_header, s.first_page_footer] if s.different_first_page_header_footer else []
            for part in [*first, s.header, s.footer]:
                if not part.is_linked_to_previous:
                    extra.update(dict.fromkeys(p.text for p in part.paragraphs))
                    for table in part.tables:
                        extra.update(dict.fromkeys(_table_lines(table)))
    except Exception:
        pass  # keep the body
    return "\n".join([*parts, *extra])


def _shape_texts(shapes, texts):
    for shape in shapes:
        if hasattr(shape, "shapes"):  # a group
            _shape_texts(shape.shapes, texts)
            continue
        if shape.has_text_frame:
            texts.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            for row in shape.table.rows:
                texts.append(" | ".join(c.text for c in row.cells))


def _pptx(path: Path) -> str:
    from pptx import Presentation
    prs = Presentation(str(path))
    parts, found = [], False
    for i, slide in enumerate(prs.slides, 1):
        texts = []
        try:
            _shape_texts(slide.shapes, texts)
            notes = slide.notes_slide.notes_text_frame if slide.has_notes_slide else None
            if notes is not None:
                texts.append(notes.text)
        except Exception:
            pass  # keep what was read of this slide, and the other slides
        found = found or any(t.strip() for t in texts)
        parts.append(f"[slide {i}] " + "\n".join(t for t in texts if t))
    return "\n".join(parts) if found else ""  # a deck of pictures: the labels are not its text


def _xlsx(path: Path) -> str:
    import openpyxl
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    parts, total = [], 0
    for ws in wb.worksheets:
        parts.append(f"[sheet {ws.title}]")
        ws.reset_dimensions()  # some programs write a wrong size, and cells outside it were skipped
        for row in ws.iter_rows(max_row=300, values_only=True):
            line = " | ".join(str(v) for v in row if v is not None)
            if line:
                parts.append(line)
                total += len(line)
            if total > config.MAX_CHARS_PER_FILE:
                break
    wb.close()
    return "\n".join(parts)


def _ipynb(path: Path) -> str:
    nb = json.loads(_read_text(path, limit=50_000_000) or "{}")  # never truncate: the JSON must stay valid
    parts = []
    for cell in nb.get("cells", []):
        src = cell.get("source", "")
        parts.append("".join(src) if isinstance(src, list) else src)
    return "\n".join(parts)


def _textutil(path: Path) -> str:
    # built into macOS; reads .doc / .rtf / .odt
    r = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(path)],
                       capture_output=True, timeout=30, check=True)
    return r.stdout.decode("utf-8", errors="ignore")


def _html(path: Path) -> str:
    t = _read_text(path)
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", t)
    return re.sub(r"<[^>]+>", " ", t)


HANDLERS = {
    ".pdf": _pdf, ".docx": _docx, ".pptx": _pptx, ".xlsx": _xlsx,
    ".ipynb": _ipynb, ".doc": _textutil, ".rtf": _textutil, ".odt": _textutil,
    ".html": _html, ".htm": _html,
}


def garbled(text: str) -> bool:
    """PDFs with broken font encodings yield text like "òðòö@ ðò@"; too many Latin-1 letters means garbage."""
    letters = [c for c in text if not c.isspace()]
    if len(letters) < 20:
        return False
    odd = sum(1 for c in letters if "\u00c0" <= c <= "\u00ff")
    return odd / len(letters) > 0.2


def _joined(chunks):
    """The text these passages were cut from: each starts with the end of the one before (see chunk)."""
    text = ""
    for c in chunks:
        repeated = next((n for n in range(min(len(c), len(text)), 0, -1) if text.endswith(c[:n])), 0)
        text += c[repeated:]
    return text


def only_slide_labels(chunks):
    """Whether these passages are nothing but the labels _pptx adds: older versions stored them for a
    deck of pictures."""
    return not re.sub(r"\[slide \d+\]", "", _joined(chunks)).strip()


def extract(path: Path, ext: str, size: int) -> str:
    """The text, or "" when the file has none. A file that cannot be read (now, or at all) raises."""
    if ext not in config.CONTENT_EXT:
        return ""
    if ext in config.DOC_EXT and size > config.MAX_DOC_BYTES:
        return ""
    text = HANDLERS.get(ext, _read_text)(path)
    text = _clean(text)[: config.MAX_CHARS_PER_FILE]
    return "" if garbled(text) else text


def chunk(text: str):
    """Split into overlapping chunks, preferring to cut at line breaks or sentence ends. A
    leftover under 20 characters is dropped, but a file that short (a phone number, a Wi-Fi
    password) is a chunk of its own."""
    n, size, ov = len(text), config.CHUNK_CHARS, config.CHUNK_OVERLAP
    chunks, start = [], 0
    while start < n and len(chunks) < config.MAX_CHUNKS_PER_FILE:
        end = min(n, start + size)
        if end < n:
            window = text[start + size // 2:end]
            cut = max(window.rfind("\n"), window.rfind("。"), window.rfind(". "))
            if cut > 0:
                end = start + size // 2 + cut + 1
        piece = text[start:end].strip()
        if len(piece) >= 20 or (not chunks and end >= n and sum(map(str.isalnum, piece)) >= 2):
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - ov, start + 1)
    return chunks
