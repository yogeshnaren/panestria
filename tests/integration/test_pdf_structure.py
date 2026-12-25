"""PDF files written byte by byte, read by the real reader in Docker.

The reader accepts a file only if it can judge all of it. So a file that other programs may understand in another way
is refused, and a file that is merely unusual is read.
"""

from __future__ import annotations

import hashlib
import zlib

import pytest

from panestria.brokers.research.pdf_worker import ACTION_NAMES
from panestria.brokers.research.reader import IsolatedTextReader

TEXT = b"Hello static PDF"
CATALOG = b"<< /Type /Catalog /Pages 2 0 R >>"
PAGES = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
PAGE = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
SCRIPT = b"<< /Type /Action /S /JavaScript /JS (app.alert) >>"
# Shows the first page when the file is opened. It is refused like every /OpenAction.
OPENS = b"/OpenAction [3 0 R /Fit]"


def stream(data: bytes, entries: bytes = b"") -> bytes:
    return b"<< /Length %d %s >>\nstream\n%s\nendstream" % (len(data), entries, data)


def page(text: bytes = TEXT) -> bytes:
    return b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text


def objects(**changed: bytes) -> dict[int, bytes]:
    """One page of text. ``changed`` names another object by its role, or adds one, as in ``o6``."""
    roles = {"catalog": 1, "pages": 2, "page": 3, "content": 4, "font": 5}
    found = {1: CATALOG, 2: PAGES, 3: PAGE, 4: stream(page()), 5: FONT}
    return found | {roles.get(name) or int(name[1:]): value for name, value in changed.items()}


def write(items: dict[int, bytes], *, before: bytes = b"%PDF-1.7\n", trailer: bytes = b"/Root 1 0 R") -> bytes:
    """The objects and a table of them, after ``before``, which may be a file that this one updates."""
    raw, places = bytearray(before), {}
    for number, value in items.items():
        places[number] = len(raw)
        raw += b"%d 0 obj\n%s\nendobj\n" % (number, value)
    table = len(raw)
    raw += b"xref\n"
    for number, place in places.items():
        raw += b"%d 1\n%010d 00000 n \n" % (number, place)
    raw += b"trailer\n<< /Size 20 %s >>\nstartxref\n%d\n%%%%EOF\n" % (trailer, table)
    return bytes(raw)


def write_compressed(outer: dict[int, bytes], inner: dict[int, bytes]) -> bytes:
    """The ``inner`` objects are in object stream 10, the table is stream 11, as in most files since PDF 1.5."""
    raw, rows = bytearray(b"%PDF-1.7\n"), {0: (0, 0, 65535)}
    body, index = bytearray(), bytearray()
    for position, (number, value) in enumerate(inner.items()):
        index += b"%d %d " % (number, len(body))
        body += value + b"\n"
        if number < 15:  # The table does not name the others.
            rows[number] = (2, 10, position)
    packed = zlib.compress(bytes(index + body))
    outer = outer | {
        10: stream(packed, b"/Type /ObjStm /N %d /First %d /Filter /FlateDecode" % (len(inner), len(index)))
    }
    for number, value in outer.items():
        rows[number] = (1, len(raw), 0)
        raw += b"%d 0 obj\n%s\nendobj\n" % (number, value)
    rows[11] = (1, len(raw), 0)
    table = b"".join(kind.to_bytes(1) + a.to_bytes(4) + b.to_bytes(2) for _, (kind, a, b) in sorted(rows.items()))
    numbers = b" ".join(b"%d 1" % number for number in sorted(rows))
    entries = b"/Type /XRef /Size 20 /Root 1 0 R /W [1 4 2] /Index [%s] /Filter /FlateDecode" % numbers
    start = len(raw)
    raw += b"11 0 obj\n%s\nendobj\nstartxref\n%d\n%%%%EOF\n" % (stream(zlib.compress(table), entries), start)
    return bytes(raw)


def read(raw: bytes) -> tuple[str, str, bytes | None]:
    result = IsolatedTextReader().extract(
        raw, expected_sha256=hashlib.sha256(raw).hexdigest(), content_type="application/pdf"
    )
    return result.outcome, result.reason, result.text and result.text.get_secret_value().encode()


ERROR = ("ERROR", "reader_error", None)
UNSUPPORTED = ("UNSUPPORTED", "pdf_feature_unsupported", None)


def unnamed(items: dict[int, bytes]) -> bytes:
    """The table does not name the last object."""
    raw = write(items)
    number = b"%d 1\n" % max(items)
    start = raw.index(number, raw.index(b"xref\n"))
    return raw[:start] + raw[start + len(number) + 20 :]


def two_versions() -> bytes:
    """The table names neither of the two catalogs, but a place inside of the second one's header."""
    first = b"%%PDF-1.7\n1 0 obj\n%s\nendobj\n" % CATALOG
    raw = write(objects(catalog=CATALOG[:-2] + OPENS + b" >>"), before=first)
    return raw.replace(b"xref\n1 1\n%010d" % len(first), b"xref\n1 1\n%010d" % (len(first) + 2))


# An object stream of almost 2 MiB, which is the limit for one.
LARGE = stream(
    zlib.compress(b"20 0 " + b" " * 2_000_000 + b"null"), b"/Type /ObjStm /N 1 /First 5 /Filter /FlateDecode"
)

REFUSED = {
    "null-as-a-key": (write(objects(catalog=CATALOG[:-2] + b"null " + OPENS + b" >>")), ERROR),
    "endobj-as-a-key": (write(objects(catalog=CATALOG[:-2] + b"endobj " + OPENS + b" >>")), ERROR),
    "one-closing-bracket": (write(objects(catalog=CATALOG[:-2] + b"> " + OPENS + b" >>")), ERROR),
    "null-as-a-key-further-inside": (
        write(objects(page=PAGE[:-2] + b"/Group << /S /Transparency null /K true >> >>")),
        ERROR,
    ),
    "null-as-a-key-of-a-stream": (write(objects(o6=stream(b"", b"null /K true"))), ERROR),
    "null-as-a-key-of-the-trailer": (write(objects(), trailer=b"/Root 1 0 R null /Prev 5"), ERROR),
    "null-as-a-key-in-an-object-stream": (
        write_compressed(
            {4: stream(page())},
            {1: CATALOG[:-2] + b"null " + OPENS + b" >>", 2: PAGES, 3: PAGE, 5: FONT},
        ),
        UNSUPPORTED,
    ),
    "a-root-that-is-no-catalog": (
        write(objects(catalog=b"<< /Pages 2 0 R " + OPENS + b" >>", o7=CATALOG)),
        ERROR,
    ),
    "a-root-of-another-type": (
        write(objects(catalog=b"<< /Type /Catalogue /Pages 2 0 R >>", o7=CATALOG)),
        ERROR,
    ),
    "a-zero-byte-after-a-name": (
        write(
            objects(catalog=CATALOG[:-2] + b"/AA\x00<< /O 6 0 R >> >>", o6=b"<< /S /JavaScript\x00/JS\x00(alert) >>")
        ),
        UNSUPPORTED,
    ),
    "a-zero-byte-in-the-trailer": (write(objects(), trailer=b"/Root 1 0 R /Encrypt\x00<< >>"), UNSUPPORTED),
    "an-escaped-name": (write(objects(catalog=CATALOG[:-2] + b"/Open#41ction 5 0 R >>")), UNSUPPORTED),
    "two-versions-of-an-object-and-a-wrong-table": (two_versions(), UNSUPPORTED),
    "an-object-that-the-table-does-not-name": (unnamed(objects(o6=SCRIPT)), UNSUPPORTED),
    "the-same-with-a-line-end-in-its-header": (
        unnamed(objects(o6=SCRIPT)).replace(b"6 0 obj\n", b"6 0\nobj\n"),
        UNSUPPORTED,
    ),
    "the-same-with-a-comment-in-its-header": (
        unnamed(objects(o6=SCRIPT)).replace(b"6 0 obj\n", b"6 0%\nobj"),
        UNSUPPORTED,
    ),
    "the-same-with-zero-bytes-in-its-header": (
        unnamed(objects(o6=SCRIPT)).replace(b"6 0 obj\n", b"6\x000\x00obj\n"),
        UNSUPPORTED,
    ),
    # This could be an object, so the reader does not guess. In a compressed page it is only text.
    "text-that-looks-like-an-object": (write(objects(content=stream(page(b"see 4 0 obj here")))), ERROR),
    "nothing-after-a-header": (write(objects()) + b"9 0 obj\n", ERROR),
    "an-action-further-inside-an-unused-object": (
        write(objects(o6=b"<< /Annots [<< /A << /S /GoToR >> >>] >>")),
        UNSUPPORTED,
    ),
    "an-object-in-a-stream-that-the-table-does-not-name": (
        write_compressed({4: stream(page())}, {1: CATALOG, 2: PAGES, 3: PAGE, 5: FONT, 16: SCRIPT}),
        UNSUPPORTED,
    ),
    "more-objects-than-the-limit": (
        write(objects(), before=b"%PDF-1.7\n" + b"30 0 obj\nnull\nendobj\n" * 10_000),
        ERROR,
    ),
    "object-streams-that-are-too-large-together": (
        write(objects() | {number: LARGE for number in range(12, 17)}),
        ERROR,
    ),
}


@pytest.mark.docker_boundary
@pytest.mark.parametrize("raw,expected", REFUSED.values(), ids=list(REFUSED))
def test_a_file_that_cannot_be_judged_completely_is_refused(raw, expected):
    assert read(raw) == expected


@pytest.mark.docker_boundary
def test_each_name_of_an_action_is_refused_by_itself():
    assert len(ACTION_NAMES) == 13
    for name in sorted(ACTION_NAMES):
        assert read(write(objects(o6=b"<< %s null >>" % name.encode()))) == UNSUPPORTED, name


old = write(objects())
READ = {
    "plain": old,
    "object-stream": write_compressed({4: stream(page())}, {1: CATALOG, 2: PAGES, 3: PAGE, 5: FONT}),
    "update-with-another-catalog": write(
        {1: CATALOG[:-2] + b"/Lang (en) >>"}, before=old, trailer=b"/Root 1 0 R /Prev %d" % old.rindex(b"xref\n1 1")
    ),
    "update-that-uses-another-catalog": write(
        {7: CATALOG}, before=old, trailer=b"/Root 7 0 R /Prev %d" % old.rindex(b"xref\n1 1")
    ),
    "comments-and-null-values": write(objects(catalog=b"<< /Type % a comment >>\n/Catalog /Lang null /Pages 2 0 R>>")),
    "empty-and-simple-objects": write(objects(o6=b"", o7=b"null", o8=b"12", o9=b"(text) % a comment")),
    "words-in-the-title": write(
        objects(o6=b"<< /Title (CSS/JavaScript and /OpenAction) >>"), trailer=b"/Root 1 0 R /Info 6 0 R"
    ),
    "unused-link": write(objects(o6=b"<< /Annots [<< /A << /S /URI /URI (https://example.com) >> >>] >>")),
    "words-that-begin-like-an-object": write(
        objects(o6=b"<< /Title (Chapter 3 2 objectives) >>"), trailer=b"/Root 1 0 R /Info 6 0 R"
    ),
    "a-zero-byte-before-an-object": write(objects(o6=b"\0null")),
    "no-spaces": write(objects(catalog=b"<</Type/Catalog/Pages 2 0 R>>", font=FONT.replace(b" /", b"/"))),
}


@pytest.mark.docker_boundary
@pytest.mark.parametrize("raw", READ.values(), ids=list(READ))
def test_an_unusual_but_complete_file_is_read(raw):
    assert read(raw) == ("COMPLETE", "extracted_text_only", TEXT)


@pytest.mark.docker_boundary
@pytest.mark.parametrize("packed", [False, True])
def test_names_in_the_text_of_a_page_are_text(packed):
    text = b"HTML/JavaScript, /OpenAction and /JS are words here, as are 1 0 R, null and endobj"
    if packed:
        text += b", and 4 0 obj"
    content = zlib.compress(page(text)) if packed else page(text)
    raw = write(objects(content=stream(content, b"/Filter /FlateDecode" if packed else b"")))
    assert read(raw) == ("COMPLETE", "extracted_text_only", text)
