import re
import zipfile

import pytest

from semsearch import extract, indexer


def test_decodes_common_encodings(tmp_path):
    text = "中文測試，汽車保險。" * 10
    cases = {
        "utf8.txt": text.encode(),
        "truncated.txt": text.encode()[:-1],          # cut inside a multi-byte char
        "big5.txt": b"hello " + text.encode("big5"),
        "bom.txt": text.encode("utf-16"),
    }
    for name, data in cases.items():
        p = tmp_path / name
        p.write_bytes(data)
        assert "汽車保險" in extract._read_text(p), name


def test_binary_is_skipped(tmp_path):
    p = tmp_path / "x.txt"
    p.write_bytes(b"\x00\x01\x02" * 100)
    assert extract._read_text(p) == ""


def test_garbled_pdf_text_is_detected():
    assert extract.garbled("òðòö@ ðò@ ðôð ðððððððñðôøòôðò ðòøðòóùðøø öðkñðøKðð")
    assert not extract.garbled("Das Mädchen fährt über die Brücke nach München.")
    assert not extract.garbled("汽車保險續約重點整理" * 5)


def test_chunks_overlap_and_respect_limits():
    text = "。".join(f"第{i}句話，內容是關於汽車保險的條款" for i in range(200))
    chunks = extract.chunk(text)
    assert 1 < len(chunks) <= extract.config.MAX_CHUNKS_PER_FILE
    assert all(20 <= len(c) <= extract.config.CHUNK_CHARS for c in chunks)


def test_a_broken_file_is_not_an_empty_one(tmp_path):
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    (tmp_path / "empty.txt").write_text("")
    cfg = {"roots": [str(tmp_path)], "exclude_substrings": [], "names_only_roots": []}
    for name, passages in (("broken.pdf", None), ("missing.txt", None), ("empty.txt", [])):
        p = tmp_path / name
        assert indexer._extract_job((str(p), p.suffix, 30, cfg)) == (str(p), passages)


# ---- text files from before UTF-8 ----

CHINESE = "房東電話請打給王先生。\n明天下午三點開會，記得帶筆電。\n冰箱保固到明年六月，發票在抽屜裡。\n汽車保險續約資料整理"
JAPANESE = "明日の会議は午後三時からです。\n冷蔵庫の保証書は引き出しの中にあります。\n家賃は毎月八万円です。\nカレーライスの作り方"


@pytest.mark.parametrize("enc, text", [
    ("big5", CHINESE),
    ("big5", "【機票】 TPE—KIX 2026-04-02 08:35\n┌──┬──┐\n│姓名│８８│\n①牛腩切塊\nありがとう 謝謝\n紫薯薄餅 65"),
    ("gb18030", "房东电话请打给王先生。\n明天下午三点开会，记得带电脑。\n冰箱保修到明年六月，发票在抽屉里。"),
    ("gb18030", "偉 側 偵 偽 傑 傘 備 傢 傚 傖 偺 偯 偭"),  # the bytes of Japanese hiragana
    ("gb18030", "總計\u3000NT$898"),  # one of the characters is hiragana in Shift-JIS
    ("gb18030", "姓名：张\ue2c9\n电话：13800138000\n地址：上海市中山路 12 号"),  # with a character of one's own
    ("cp950", CHINESE + "\n這件毛衣裏面是羊毛，在恒春買的，€30。"),  # only in Windows' Big5
    ("cp932", JAPANESE)])
def test_older_chinese_and_japanese_files_are_read_in_their_own_encoding(tmp_path, enc, text):
    p = tmp_path / "note.txt"
    p.write_bytes(text.encode(enc))
    assert extract._read_text(p) == text


@pytest.mark.parametrize("enc", ["cp1252", "mac_roman"])
def test_older_western_text_does_not_become_japanese(tmp_path, enc):
    p = tmp_path / "note.txt"
    p.write_bytes("Der Käufer erklärte: „Für die Prüfung der Verträge brauchen wir Zeit.“".encode(enc))
    assert not re.search("[ぁ-んァ-ヶｦ-ﾝ]", extract._read_text(p))


@pytest.mark.parametrize("enc, text", [("big5", CHINESE), ("cp932", JAPANESE)])
def test_a_long_older_file_cut_inside_a_character_is_still_read(tmp_path, enc, text):
    p = tmp_path / "long.txt"
    p.write_bytes((text * 20).encode(enc))
    for limit in (1001, 1002):
        got = extract._read_text(p, limit=limit)
        assert (text * 20).startswith(got) and len(got.encode(enc)) >= limit - 1


def test_half_a_character_at_the_end_of_a_whole_file_rules_an_encoding_out(tmp_path):
    p = tmp_path / "note.txt"
    p.write_bytes("Résumé12".encode("mac_roman"))
    assert extract._read_text(p) == "Rsum12"


def test_broken_emoji_is_dropped(tmp_path):
    """Half of an emoji (a lone surrogate) is valid in a notebook's JSON but cannot be stored."""
    p = tmp_path / "nb.ipynb"
    p.write_text('{"cells": [{"source": ["Plot the sales figures \\ud83d by region"]}]}')
    assert extract.extract(p, ".ipynb", p.stat().st_size) == "Plot the sales figures by region"


def test_a_short_file_is_one_chunk():
    for text in ("WiFi密碼：abcd1234", "B2"):
        assert extract.chunk(text) == [text]
    assert extract.chunk("--- * ---") == []
    long = "a" * extract.config.CHUNK_CHARS + " tail"
    assert all(len(c) >= 20 for c in extract.chunk(long)), "leftovers of a longer text are not"


# ---- Office files ----

def test_powerpoint_reads_grouped_shapes_and_slides_after_an_odd_one(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.slide import Slide
    p = tmp_path / "deck.pptx"
    prs = Presentation()
    for i in (1, 2):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        group = slide.shapes.add_group_shape()
        group.shapes.add_textbox(0, 0, 99, 99).text_frame.text = f"grouped label {i}"
        group.shapes.add_group_shape().shapes.add_textbox(0, 0, 99, 99).text_frame.text = f"nested label {i}"
        slide.notes_slide.notes_text_frame.text = f"speaker note {i}"
    for shape in list(prs.slides[0].notes_slide.placeholders):  # a notes page with no text box
        shape._element.getparent().remove(shape._element)
    prs.save(str(p))
    text = extract.extract(p, ".pptx", p.stat().st_size)
    for want in ("grouped label 1", "nested label 1", "grouped label 2", "nested label 2", "speaker note 2"):
        assert want in text
    monkeypatch.setattr(Slide, "has_notes_slide", property(lambda s: 1 / 0))  # odd in another way
    assert "nested label 2" in extract.extract(p, ".pptx", p.stat().st_size)


def test_slide_labels_are_not_text(tmp_path):
    """A picture-only deck was found by "slide 1", as if it said so."""
    from pptx import Presentation
    p = tmp_path / "pictures.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    for text, want in ((" \n", ""), ("A", "[slide 1] \nA")):
        slide.shapes.add_textbox(0, 0, 99, 99).text_frame.text = text
        prs.save(str(p))
        assert extract.extract(p, ".pptx", p.stat().st_size).split() == want.split()


def test_word_reads_headers_footers_and_nested_tables(tmp_path):
    import docx
    p = tmp_path / "form.docx"
    d = docx.Document()
    d.add_paragraph("body text")
    d.sections[0].header.paragraphs[0].text = "HEADER ACME"
    d.sections[0].footer.paragraphs[0].text = "Acme Ltd, 1 Example Road"
    d.add_section().header.is_linked_to_previous = False
    d.sections[1].header.paragraphs[0].text = "HEADER ACME"  # the same letterhead again
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "merged title"
    inner = table.cell(1, 1).add_table(rows=1, cols=2)
    inner.cell(0, 0).text = "Policy number"
    inner.cell(0, 1).text = "PN-4471"
    d.save(str(p))
    text = extract.extract(p, ".docx", p.stat().st_size)
    for once in ("merged title", "Policy number | PN-4471", "HEADER ACME", "Acme Ltd, 1 Example Road"):
        assert text.count(once) == 1, once
    assert text.index("PN-4471") < text.index("HEADER ACME"), "letterheads go after the body"


def test_excel_with_a_wrong_size_header_is_read_whole(tmp_path):
    """Some export tools write <dimension ref="A1"/> whatever the sheet holds."""
    import openpyxl
    good, bad = tmp_path / "good.xlsx", tmp_path / "bad.xlsx"
    wb = openpyxl.Workbook()
    for i in range(400):
        wb.active.append([f"item {i}", i * 10, "in stock"])
    wb.save(good)
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(bad, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "xl/worksheets/sheet1.xml":
                data, count = re.subn(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', data)
                assert count == 1
            dst.writestr(n, data)
    text = extract.extract(bad, ".xlsx", bad.stat().st_size)
    assert "item 7 | 70 | in stock" in text and "item 299 |" in text and "item 300" not in text


def test_slide_labels_are_recognized_across_passages():
    """Passages overlap, so a long text is cut inside a line."""
    assert extract.only_slide_labels(extract.chunk("\n".join(f"[slide {i}] " for i in range(200))))
