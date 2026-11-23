import io
import xml.etree.ElementTree as ET

from PIL import Image

from epub_translator.book import SourceRef
from epub_translator.ingestion.epub_reader import parse_document
from epub_translator.ingestion.images import prepare_image
from epub_translator.publishing.epub import rewrite_document, set_html_language, set_opf_language, translate_toc


def _rewrite(doc, translate, labels=None):
    items = [(ref, translate(text)) for _, text, _, ref in parse_document(doc) if ref is not None]
    return rewrite_document(doc, items, labels)


def test_inline_markup_is_replaced_as_a_whole():
    doc = '<html><body><p class="x">Hello <em>dear</em> <a href="#n">friend</a>.</p></body></html>'
    out, fallbacks = _rewrite(doc, lambda t: "Привіт, друже & <ти>.")
    assert out == '<html><body><p class="x">Привіт, друже &amp; &lt;ти&gt;.</p></body></html>'
    assert fallbacks == 0


def test_unbalanced_block_keeps_tags_and_stays_well_formed():
    # "Intro" starts inside <span> and ends at <div>: its span is unbalanced
    doc = "<html><body><div><span>Intro <b>text</b><div>Inner.</div>tail</span></div></body></html>"
    out, _ = _rewrite(doc, lambda t: "UA(" + t + ")")
    ET.fromstring(out)
    assert "<span>UA(Intro text)<b></b><div>UA(Inner.)</div>UA(tail)</span>" in out


def test_merged_headings_are_split_back():
    doc = '<html><body><h1 class="cn"><a href="#">1</a></h1><h1 class="ct">John the Burglar</h1></body></html>'
    out, fallbacks = _rewrite(doc, lambda t: "1. Джон-зломщик")
    assert '<h1 class="cn">1</h1><h1 class="ct">Джон-зломщик</h1>' in out and fallbacks == 0


def test_table_cells_are_filled_one_by_one_or_fall_back():
    doc = "<html><body><table><tr><td>Name</td><td></td><td>Age</td></tr></table></body></html>"
    out, fallbacks = _rewrite(doc, lambda t: "Ім'я | Вік")
    assert "<td>Ім'я</td><td></td><td>Вік</td>" in out and fallbacks == 0
    out, fallbacks = _rewrite(doc, lambda t: "Ім'я і вік")  # model lost the separator
    assert "<td>Ім'я і вік</td><td></td><td></td>" in out and fallbacks == 1


def test_positions_survive_multiline_documents_and_entities():
    doc = '<?xml version="1.0"?>\n<html>\n<body>\n  <p>A &amp;\n   B</p>\n<p>C</p></body></html>'
    out, _ = _rewrite(doc, lambda t: f"[{t}]")
    assert "<p>[A &amp; B]</p>\n<p>[C]</p>" in out


def test_language_and_toc():
    assert set_html_language('<html xmlns="x" lang="en" xml:lang="en-US"><body/></html>', "uk") == (
        '<html xmlns="x" lang="uk" xml:lang="uk"><body/></html>'
    )
    assert set_opf_language("<dc:language>en-US</dc:language>", "be") == "<dc:language>be</dc:language>"
    labels: dict[str, str] = {}
    doc = '<html><body><h1><a href="#">1</a></h1><h1>John the Burglar</h1></body></html>'
    _rewrite(doc, lambda t: "1. Джон-зломщик", labels)
    ncx = "<navLabel><text>1. John the Burglar</text></navLabel><navLabel><text>Other</text></navLabel>"
    assert translate_toc(ncx, labels, "uk") == (
        "<navLabel><text>1. Джон-зломщик</text></navLabel><navLabel><text>Other</text></navLabel>"
    )
    assert translate_toc("<text>1: John the Burglar</text>", labels, "uk") == "<text>1: Джон-зломщик</text>"
    assert translate_toc('<li><a href="c.xhtml">John the Burglar</a></li>', labels, "uk") == (
        '<li><a href="c.xhtml">Джон-зломщик</a></li>'
    )


def test_huge_images_are_downscaled():
    buf = io.BytesIO()
    Image.new("RGB", (5000, 2500), (1, 2, 3)).save(buf, "JPEG")
    data, ext = prepare_image(buf.getvalue(), "jpeg")
    assert ext == "jpg" and Image.open(io.BytesIO(data)).size == (2000, 1000)
    small = io.BytesIO()
    Image.new("RGB", (100, 50)).save(small, "PNG")
    same, _ = prepare_image(small.getvalue(), "png")
    assert same == small.getvalue()  # untouched images are not re-encoded


def test_model_dropping_chapter_number_keeps_number_slot():
    labels: dict[str, str] = {}
    doc = '<html><body><h1 class="cn">1</h1><h1 class="ct">John the Burglar</h1></body></html>'
    out, fallbacks = _rewrite(doc, lambda t: "Джон, Злодій", labels)
    assert '<h1 class="cn">1</h1><h1 class="ct">Джон, Злодій</h1>' in out and fallbacks == 1
    assert translate_toc("<text>1: John the Burglar</text>", labels, "uk") == "<text>1: Джон, Злодій</text>"
