"""Fixed container-only PDF text layer reader. Never call main on the host."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import sys
import unicodedata
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

BUNDLE_SHA256 = "c07e260f83a6755ebd8f78f0ccbe4184375cf25e1fcf2d286da4aec01161e55d"
LIMITATIONS = ("pdf-text-layer-only", "pdf-no-ocr", "pdf-layout-unverified")
SEPARATOR = b"\n\f\n"


class UnsupportedPdf(ValueError):
    pass


class TruncatedPdf(ValueError):
    pass


DENIED_NAMES = {"/JavaScript", "/Launch", "/Filespec", "/EmbeddedFile", "/RichMedia", "/GoToR"}
# Names that belong to an action or an attachment wherever they are, also in an object that the document does not use.
ACTION_NAMES = DENIED_NAMES | {"/OpenAction", "/AA", "/JS", "/EmbeddedFiles", "/EF", "/XFA", "/RichMediaContent"}
MAXIMUM_OBJECTS = 10_000
# The header of an object, such as "1 0 obj", with spaces and comments between its parts. It is written backwards and
# searched in the reversed file, because "obj" is rare in other data and digits are not. "objections" is not a header.
_GAP = rb"(?:[\s\0]|[\r\n][^\r\n]*%)"
_OBJECT = re.compile(rb"(?<!ce)jbo(?=" + _GAP + rb"*\d+" + _GAP + rb"+\d)")
_NOT_SPACE = re.compile(rb"[^\s\0]")


def _watch_dictionaries() -> list[int]:
    """From now on, collect the places of dictionaries that pypdf ends before their closing brackets."""
    from pypdf.generic import DictionaryObject

    incomplete: list[int] = []
    read_stream_data = DictionaryObject._read_stream_data

    def watched(*, stream: Any, pdf: Any, data: Any) -> None:
        # pypdf calls this right after each dictionary, to see whether a stream follows.
        end = stream.tell()
        stream.seek(end - 2)
        if stream.read(2) != b">>":
            incomplete.append(end)
        read_stream_data(stream=stream, pdf=pdf, data=data)

    setattr(DictionaryObject, "_read_stream_data", staticmethod(watched))  # noqa: B010
    return incomplete


def _objects(reader: Any, raw: bytes, maximum: int) -> Iterator[Any]:
    """Every object in the file, whether or not a table or another object names it."""
    from pypdf.generic import StreamObject, read_object

    def following(source: io.BytesIO, position: int) -> bool:
        """Go to the next object. False if nothing follows."""
        found = _NOT_SPACE.search(source.getbuffer(), position)
        source.seek(found.start() if found else position)
        return found is not None

    file, unpacked = io.BytesIO(raw), 0
    for count, header in enumerate(_OBJECT.finditer(raw[::-1])):
        if count >= MAXIMUM_OBJECTS:
            raise ValueError("pdf_object_limit")
        if not following(file, len(raw) - header.start()):
            raise ValueError("pdf_object")  # At the very end of a file, ``read_object`` would return a number.
        item = read_object(file, reader)
        yield item
        if isinstance(item, StreamObject) and "/N" in item and "/First" in item:  # An object stream.
            body, position = item.get_data(), cast(int, item["/First"])
            unpacked += len(body)
            if unpacked > maximum:
                raise ValueError("pdf_stream_limit")
            packed = io.BytesIO(body)
            while following(packed, position):
                yield read_object(packed, reader)
                position = packed.tell()


def _check_objects(items: Iterable[Any]) -> None:
    """Refuse an action in any object, because other programs may choose another version of an object than pypdf."""
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject

    for item in items:
        pending = [item]
        while pending:
            item = pending.pop()
            if isinstance(item, DictionaryObject):
                pending.extend(item)
                pending.extend(item.values())
            elif isinstance(item, ArrayObject):
                pending.extend(item)
            # A zero byte ends a name, but pypdf keeps it.
            elif isinstance(item, NameObject) and (item in ACTION_NAMES or "\0" in item):
                raise UnsupportedPdf("pdf_feature_unsupported")


def _check_graph(root: Any) -> None:
    # Additional conservative content restriction; not a PDF security certificate.
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject

    denied_keys = {
        "/OpenAction",
        "/AA",
        "/A",
        "/JS",
        "/JavaScript",
        "/EmbeddedFiles",
        "/EF",
        "/AcroForm",
        "/XFA",
        "/RichMediaContent",
        "/Annots",
        "/XObject",
        "/F",
    }
    pending = [(root, 0)]
    seen: set[tuple[int, int]] = set()
    nodes = 0
    while pending:
        item, depth = pending.pop()
        if isinstance(item, IndirectObject):
            identity = (item.idnum, item.generation)
            if identity in seen:
                continue
            seen.add(identity)
            item = item.get_object()
        nodes += 1
        if nodes > 10_000 or depth > 32:
            raise ValueError("pdf_graph_limit")
        if isinstance(item, DictionaryObject):
            if len(item) > 256:
                raise ValueError("pdf_dictionary_limit")
            if denied_keys.intersection(item):
                raise UnsupportedPdf("pdf_feature_unsupported")
            pending.extend((value, depth + 1) for value in item.values())
        elif isinstance(item, ArrayObject):
            if len(item) > 2048 or len(pending) + len(item) > 10_000:
                raise ValueError("pdf_array_limit")
            pending.extend((value, depth + 1) for value in item)
        elif isinstance(item, NameObject) and item in DENIED_NAMES:
            raise UnsupportedPdf("pdf_feature_unsupported")


def _extract(raw: bytes, maximum: int) -> tuple[bytes, list[list[int]]]:
    # This import exists only in a fresh network-none Docker interpreter with a
    # minimal immutable source/license bundle. No host PDF object parsing.
    sys.path.insert(0, "/runtime/pdf-deps")
    import pypdf

    if pypdf.__version__ != "7.4.2":
        raise ValueError("pdf_version")
    manifest = Path("/runtime/pdf-deps/manifest.json").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != BUNDLE_SHA256:
        raise ValueError("pdf_bundle")
    limit = 2 * 1024 * 1024
    config = pypdf.Configuration(
        maximum_declared_stream_length=limit,
        array_based_stream_maximum_output_length=limit,
        jbig2_maximum_output_length=limit,
        lzw_maximum_output_length=limit,
        run_length_maximum_output_length=limit,
        zlib_maximum_output_length=limit,
        zlib_maximum_recovery_input_length=0,
        brotli_maximum_output_length=limit,
        ascii85_maximum_output_length=limit,
        embedded_files_maximum_output_length=limit,
        flate_maximum_columns=8192,
        flate_maximum_row_length=64 * 1024,
        image_maximum_buffer_size=limit,
        stream_filters_maximum_length=4,
        stream_decoding_work_maximum_length=4 * limit,
        xmp_maximum_input_length=64 * 1024,
        xmp_maximum_element_count=1024,
        outline_maximum_entries=128,
        outline_maximum_depth=16,
        page_tree_maximum_entries=128,
        page_tree_maximum_depth=16,
        xform_maximum_invocations_per_extraction=64,
        jbig2dec_binary=None,
        disable_legacy_handling=True,
    )
    incomplete = _watch_dictionaries()
    with pypdf.apply_configuration(config):
        reader = pypdf.PdfReader(
            io.BytesIO(raw), strict=True, root_object_recovery_limit=64, xref_rebuild_maximum_entries=10_000
        )
        if reader.is_encrypted:
            raise UnsupportedPdf("pdf_encrypted")
        root = reader.trailer["/Root"]
        if not isinstance(root, pypdf.generic.DictionaryObject) or root.get("/Type") != "/Catalog":
            raise ValueError("pdf_catalog")  # pypdf would look for another catalog in the file.
        _check_graph(root)
        _check_objects([reader.trailer])
        _check_objects(_objects(reader, raw, 4 * limit))
        if incomplete:
            raise ValueError("pdf_dictionary")
        count = len(reader.pages)
        if count > 32:
            raise TruncatedPdf("pdf_page_limit")
        if count == 0:
            raise UnsupportedPdf("pdf_no_text")
        result = bytearray()
        spans: list[list[int]] = []
        decoded_total = 0
        for page in reader.pages:
            content = page.get_contents()
            if content is not None:
                decoded = content.get_data()
                decoded_total += len(decoded)
                if len(decoded) > limit or decoded_total > 4 * limit:
                    raise ValueError("pdf_stream_limit")
            canonical = unicodedata.normalize("NFC", page.extract_text(extraction_mode="plain")).encode("utf-8")
            if not canonical.strip():
                raise UnsupportedPdf("pdf_no_text")
            if spans:
                result.extend(SEPARATOR)
            start = len(result)
            if start + len(canonical) > maximum:
                raise TruncatedPdf("text_byte_limit")
            result.extend(canonical)
            spans.append([start, len(result)])
        return bytes(result), spans


def main() -> None:
    # Upstream parse warnings may contain source text. Emit only fixed closed
    # outcomes; strict parsing, bounds and the actual container stay mandatory.
    logging.disable(logging.CRITICAL)
    result: dict[str, object] = {"outcome": "ERROR", "reason": "reader_error"}
    try:
        digest, content_type, raw_length, text_limit = sys.argv[1:]
        maximum = int(text_limit)
        raw = Path("/runtime/source.bin").read_bytes()
        if (
            content_type != "application/pdf"
            or not raw.startswith(b"%PDF-")
            or len(raw) != int(raw_length)
            or len(raw) > 2 * 1024 * 1024
            or hashlib.sha256(raw).hexdigest() != digest
            or unicodedata.unidata_version != "15.0.0"
            or not 1 <= maximum <= 512 * 1024
        ):
            raise ValueError("pdf_input")
        canonical, spans = _extract(raw, maximum)
        result = {
            "outcome": "COMPLETE",
            "reason": "extracted_text_only",
            "raw_sha256": digest,
            "raw_size": len(raw),
            "text_sha256": hashlib.sha256(canonical).hexdigest(),
            "text_size": len(canonical),
            "text_b64": base64.b64encode(canonical).decode("ascii"),
            "extractor_version": "pypdf-7.4.2-text-v1",
            "normalization_version": "nfc-utf8-v1",
            "unicode_version": unicodedata.unidata_version,
            "tokenizer_sha256": BUNDLE_SHA256,
            "pdf_bundle_sha256": BUNDLE_SHA256,
            "page_spans": spans,
            "limitations": LIMITATIONS,
        }
    except UnsupportedPdf as error:
        result = {"outcome": "UNSUPPORTED", "reason": str(error)}
    except TruncatedPdf as error:
        result = {"outcome": "TRUNCATED", "reason": str(error)}
    except Exception:
        pass
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
