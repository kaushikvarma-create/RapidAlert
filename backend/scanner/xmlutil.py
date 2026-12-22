"""Reading XML that a camera or recorder sent.

Devices put a default namespace on everything (and not all the same one), so
every caller would have to spell the namespace out. Here the namespaces are
removed once after parsing and callers ask for plain tag names.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Iterator, Optional, Union


class _NoDoctype(ET.TreeBuilder):
    """Builds the tree and refuses a document type.

    A device answer never needs one; refusing it keeps a hostile or broken
    device from making the parser expand entities. The parser itself reports
    the document type, wherever in the answer and in whatever encoding it is.
    """

    def doctype(self, *_parts: object) -> None:
        raise ValueError("a document type is not accepted")


def _local(tag: object) -> object:
    """'{namespace}name' -> 'name'. Comments have a non-text tag and stay as they are."""
    if isinstance(tag, str) and "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def parse_xml(data: Union[bytes, str, None]) -> Optional[ET.Element]:
    """Parse a device answer; returns None when it is not usable XML.

    Bytes are preferred: the parser then honours the encoding the document
    declares, which is what keeps non-English names intact.
    """
    if not data:
        return None
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    try:
        root = ET.XML(raw, parser=ET.XMLParser(target=_NoDoctype()))
    except (ET.ParseError, ValueError, LookupError):
        # ParseError: not XML. ValueError/LookupError: a document type, a bad or unknown encoding.
        return None
    for element in root.iter():
        element.tag = _local(element.tag)
        if element.attrib:
            # Attributes carry namespaces too (for example xsi:type).
            element.attrib = {str(_local(key)): value for key, value in element.attrib.items()}
    return root


def text_of(element: Optional[ET.Element], path: str, default: str = "") -> str:
    """Trimmed text of the first match of 'a/b/c' under element, or default."""
    if element is None:
        return default
    found = element.find(path)
    if found is None or found.text is None:
        return default
    return found.text.strip()


def first(element: Optional[ET.Element], tag: str) -> Optional[ET.Element]:
    """First element with this tag anywhere below (or at) element."""
    if element is None:
        return None
    if element.tag == tag:
        return element
    return next(element.iter(tag), None)


def every(element: Optional[ET.Element], tag: str) -> Iterator[ET.Element]:
    """All elements with this tag anywhere below element."""
    if element is None:
        return iter(())
    return element.iter(tag)


def deep_text(element: Optional[ET.Element], tag: str, default: str = "") -> str:
    """Trimmed text of the first element with this tag anywhere below element."""
    found = first(element, tag)
    if found is None or found.text is None:
        return default
    return found.text.strip()
