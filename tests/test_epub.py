import io
import zipfile

import pytest
from PIL import Image

from epub_translator.book import BlockKind
from epub_translator.cli import main
from epub_translator.ingestion import EpubBook, IngestionError

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""

OPF = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>The Test Book</dc:title></metadata>
  <manifest>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="text/ch%202.xhtml" media-type="application/xhtml+xml"/>
    <item id="img" href="img/pic.png" media-type="image/png"/>
    <item id="css" href="style.css" media-type="text/css"/>
  </manifest>
  <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""

CH1 = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>ignored</title><style>p{}</style></head>
<body>
  <h1>Chapter One</h1>
  <p>Frodo walked <em>slowly</em> along the
     road.<br/>He was tired.</p>
  <div><p>Nested paragraph.</p></div>
  <img src="../img/pic.png" alt="a picture"/>
  <pre>def f():
    return 1</pre>
  <h2>A section</h2>
  <ul><li>First item</li><li>Second item</li></ul>
  <table><tr><td>a</td><td>b</td></tr></table>
  <script>var x = "do not translate";</script>
</body></html>"""

CH2 = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
  <h1>Chapter Two</h1><p>The end &amp; more.</p>
</body></html>"""


def make_epub(path, drm=False):
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), (10, 120, 200)).save(buf, "PNG")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        if drm:
            z.writestr("META-INF/encryption.xml",
                       '<encryption><EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/></encryption>')
        z.writestr("OEBPS/content.opf", OPF)
        z.writestr("OEBPS/text/ch1.xhtml", CH1)
        z.writestr("OEBPS/text/ch 2.xhtml", CH2)
        z.writestr("OEBPS/img/pic.png", buf.getvalue())
        z.writestr("OEBPS/style.css", "p {}")
    return path


@pytest.fixture
def epub(tmp_path):
    return make_epub(tmp_path / "book.epub")


def test_structure(epub, tmp_path):
    with EpubBook(epub, image_dir=tmp_path / "images") as book:
        assert book.title == "The Test Book"
        blocks = list(book.blocks())
    got = [(b.kind, b.text, b.page, b.level) for b in blocks if b.kind is not BlockKind.IMAGE]
    assert got == [
        (BlockKind.HEADING, "Chapter One", 1, 1),
        (BlockKind.PARAGRAPH, "Frodo walked slowly along the road.\nHe was tired.", 1, 0),
        (BlockKind.PARAGRAPH, "Nested paragraph.", 1, 0),
        (BlockKind.CODE, "def f():\n    return 1", 1, 0),
        (BlockKind.HEADING, "A section", 1, 2),
        (BlockKind.PARAGRAPH, "First item", 1, 0),
        (BlockKind.PARAGRAPH, "Second item", 1, 0),
        (BlockKind.PARAGRAPH, "a | b", 1, 0),
        (BlockKind.HEADING, "Chapter Two", 2, 1),
        (BlockKind.PARAGRAPH, "The end & more.", 2, 0),
    ]
    (img,) = [b for b in blocks if b.kind is BlockKind.IMAGE]
    assert blocks.index(img) == 3  # after "Nested paragraph."
    assert (tmp_path / img.text).exists()


def test_drm_is_rejected(tmp_path):
    with pytest.raises(IngestionError, match="DRM"):
        EpubBook(make_epub(tmp_path / "drm.epub", drm=True))


def test_cli_translates_epub_to_epub_and_md(epub, tmp_path):
    out = tmp_path / "out" / "b"
    assert main(["translate", str(epub), "--engine", "fake", "-o", str(out)]) == 0
    md = (tmp_path / "out" / "b.md").read_text()
    stem = epub.stem
    assert "# [UK] Chapter One" in md and f"![](images/{stem}/" in md
    assert any((tmp_path / "out" / "images" / stem).iterdir())  # one image folder per book
    with zipfile.ZipFile(tmp_path / "out" / "b.epub") as z, zipfile.ZipFile(epub) as src:
        assert z.namelist()[0] == "mimetype"
        assert z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert sorted(z.namelist()) == sorted(src.namelist())
        assert z.read("OEBPS/img/pic.png") == src.read("OEBPS/img/pic.png")  # original image kept
        ch1 = z.read("OEBPS/text/ch1.xhtml").decode()
        ch2 = z.read("OEBPS/text/ch 2.xhtml").decode()
    assert "<h1>[UK] Chapter One</h1>" in ch1
    assert "<p>[UK] Frodo walked slowly along the road.<br/>He was tired.</p>" in ch1
    assert "<td>[UK] a</td><td>b</td>" in ch1  # fake keeps " | ": cells filled one by one
    assert "<pre>def f():\n    return 1</pre>" in ch1  # code untouched
    assert 'var x = "do not translate"' in ch1
    assert "<p>[UK] The end &amp; more.</p>" in ch2
    import xml.etree.ElementTree as ET
    ET.fromstring(ch1)  # still well-formed XML
    ET.fromstring(ch2)


def test_epub_only_writes_no_images_folder(epub, tmp_path):
    out = tmp_path / "o" / "b"
    assert main(["translate", str(epub), "--engine", "fake", "-f", "epub", "-o", str(out)]) == 0
    assert (tmp_path / "o" / "b.epub").exists() and not (tmp_path / "o" / "images").exists()


def _blocks(html, heading_classes=None):
    from epub_translator.ingestion.epub_reader import parse_document

    return [(kind, text, level) for kind, text, level, _ in parse_document(html, heading_classes)]


def test_code_laid_out_as_table_rows_becomes_one_code_block():
    html = """<table class="processedcode">
      <tr><td class="codeprefix">\u200b</td><td><code>if (a || b) {</code></td></tr>
      <tr><td class="codeprefix">\u200b</td><td><code>    return 1;</code></td></tr>
      <tr><td class="codeprefix">\u200b</td><td><code>}</code></td></tr>
    </table><p>Some <code>inline</code> code in prose.</p>"""
    assert _blocks(html) == [
        (BlockKind.CODE, "if (a || b) {\n    return 1;\n}", 0),
        (BlockKind.PARAGRAPH, "Some inline code in prose.", 0),
    ]


def test_invisible_chars_and_empty_rows_are_dropped():
    html = "<p>\u200b</p><table><tr><td>\u200b</td><td></td></tr></table><p>Real\u00adtext</p>"
    assert _blocks(html) == [(BlockKind.PARAGRAPH, "Realtext", 0)]


def test_consecutive_headings_are_merged():
    html = '<h1 class="cn"><a href="#">1</a></h1><h1 class="ct">John the Burglar</h1><p>Text.</p>'
    assert _blocks(html)[0] == (BlockKind.HEADING, "1. John the Burglar", 1)
    html = '<h2>Part One</h2><h2>In the Beginning</h2>'
    assert _blocks(html) == [(BlockKind.HEADING, "Part One. In the Beginning", 2)]


def test_css_classes_make_paragraphs_headings():
    from epub_translator.ingestion.epub_reader import _Css

    css = _Css.parse([
        "/* c */ p.pn { font-size: 2em; text-align: center } .pt{font-size:150%} "
        "p { text-indent: 1.2em; text-align: justify } span.dropcap { font-size: 3em }"
    ])
    assert css.heading_classes == {"pn": 1, "pt": 2}
    html = '<p class="pn">Part One</p><p class="pt">In the Beginning…</p><p><span class="dropcap">M</span>y father.</p>'
    assert _blocks(html, css.heading_classes) == [
        (BlockKind.HEADING, "Part One. In the Beginning…", 1),
        (BlockKind.PARAGRAPH, "My father.", 0),
    ]
