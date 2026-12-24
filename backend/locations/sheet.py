"""Reads a list of locations from an Excel (.xlsx) or CSV file.

Written against the standard library: an .xlsx file is a zip archive of XML files, and only the
cell texts of one sheet are needed. Uploaded files are not trusted: sizes are limited before
anything is unpacked, and a document type (the way to make a parser expand entities) is refused.

A file is taken whole or not at all: read_locations() returns every problem it finds, with the
row number a person sees in Excel, so that all of them can be put right in one go.
"""
from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_PART_BYTES = 32 * 1024 * 1024        # one XML file of the workbook, unpacked
MAX_ROWS = 20000
MAX_COLUMNS = 200
MAX_PROBLEMS = 50                        # shown to the person; the rest is counted
HEADER_SEARCH_ROWS = 10                  # a title may stand above the column names

SHEET_NAME = "Locations"
COLUMNS = ("LocationName", "LocationType", "Description", "LocationID")
_LIMITS = {"name": 200, "type": 60, "description": 500, "location_id": 64}
_LABELS = {"name": "LocationName", "type": "LocationType", "description": "Description", "location_id": "LocationID"}
# Column names as people write them, without spaces, case and punctuation.
_ALIASES = {
    "name": ("locationname", "location", "name"),
    "type": ("locationtype", "type"),
    "description": ("description", "locationdescription", "desc"),
    "location_id": ("locationid", "id", "locationcode", "locid"),
}
_ZIP_MAGIC, _OLD_EXCEL_MAGIC = b"PK\x03\x04", b"\xd0\xcf\x11\xe0"

Row = Tuple[int, List[str]]              # the row number as Excel shows it, the cell texts


class SheetError(ValueError):
    """The file cannot be used at all. The text is a plain sentence for the person who uploaded it."""


@dataclass(frozen=True)
class Location:
    location_id: str
    name: str
    type: Optional[str] = None             # None: the file has no such column
    description: Optional[str] = None


@dataclass
class ReadResult:
    locations: List[Location] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)      # any problem: nothing of the file is used
    problems_left_out: int = 0
    warnings: List[str] = field(default_factory=list)

    def problem(self, text: str) -> None:
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(text)
        else:
            self.problems_left_out += 1


def read_locations(data: bytes) -> ReadResult:
    """The locations of an uploaded file. Raises SheetError when it is not a usable file."""
    if not data:
        raise SheetError("The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise SheetError(f"The file is too large (at most {MAX_FILE_BYTES // (1024 * 1024)} MB).")
    if data.startswith(_OLD_EXCEL_MAGIC):
        raise SheetError("This is an old .xls file or a file with a password. "
                         "Save it in Excel as .xlsx without a password and upload it again.")
    rows = list(_xlsx_rows(data) if data.startswith(_ZIP_MAGIC) else _csv_rows(data))
    return _locations_from(rows)


# ── from rows to locations ───────────────────────────────────────

def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _find_header(rows: Sequence[Row]) -> Tuple[int, Dict[str, int]]:
    """(index of the row with the column names, field -> column). Raises SheetError without one."""
    for index, (_number, cells) in enumerate(rows[:HEADER_SEARCH_ROWS]):
        titles = [_plain(cell) for cell in cells]
        found: Dict[str, int] = {}
        for name, aliases in _ALIASES.items():
            column = next((titles.index(alias) for alias in aliases if alias in titles), None)
            if column is not None:
                found[name] = column
        if "name" in found and "location_id" in found:
            twice = [title for title in (_plain(rows[index][1][c]) for c in found.values()) if titles.count(title) > 1]
            if twice:
                raise SheetError("A column name stands in the file twice. Keep one of the two columns.")
            return index, found
    raise SheetError("The columns LocationName and LocationID were not found. The first row must hold the "
                     f"column names: {', '.join(COLUMNS)}. Download the model file to see the format.")


def _locations_from(rows: Sequence[Row]) -> ReadResult:
    if not rows:
        raise SheetError("The file has no rows.")
    header, columns = _find_header(rows)
    result = ReadResult()
    seen_ids: Dict[str, int] = {}
    seen_names: Dict[str, int] = {}
    for number, cells in rows[header + 1:]:
        values = {name: cells[column].strip() if column < len(cells) else "" for name, column in columns.items()}
        if not any(values.values()):
            continue
        before = len(result.problems) + result.problems_left_out
        for name in ("name", "location_id"):
            if not values[name]:
                result.problem(f"Row {number}: {_LABELS[name]} is empty.")
        for name, value in values.items():
            if len(value) > _LIMITS[name]:
                result.problem(f"Row {number}: {_LABELS[name]} is longer than {_LIMITS[name]} characters.")
            elif any(ord(char) < 32 or ord(char) == 127 for char in value):
                result.problem(f"Row {number}: {_LABELS[name]} has a line break or another invisible character in it.")
            elif value.startswith("#") and value.rstrip("!?").upper() in _EXCEL_ERRORS:
                result.problem(f"Row {number}: {_LABELS[name]} shows the Excel error {value}.")
        location_id, name = values["location_id"], values["name"]
        if location_id:
            first = seen_ids.setdefault(location_id.casefold(), number)
            if first != number:
                result.problem(f"Row {number}: the LocationID {location_id} is already used in row {first}.")
        if name:
            first = seen_names.setdefault(name.casefold(), number)
            if first != number and len(result.warnings) < MAX_PROBLEMS:
                result.warnings.append(f"Row {number}: the name {name} is also in row {first}, with another ID.")
        if len(result.problems) + result.problems_left_out == before:
            result.locations.append(Location(location_id, name, values.get("type"), values.get("description")))
    if not result.locations and not result.problems:
        raise SheetError("The file has the column names but no locations under them.")
    return result


_EXCEL_ERRORS = frozenset({"#REF", "#N/A", "#VALUE", "#NAME", "#DIV/0", "#NUM", "#NULL"})


# ── CSV ──────────────────────────────────────────────────────────

def _csv_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)                      # Excel's "Unicode text"
    else:
        encodings = ("utf-8-sig", "cp1252")          # "CSV UTF-8", and Excel's plain "CSV"
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    raise SheetError("This file is neither an Excel (.xlsx) file nor a CSV file.")


def _csv_rows(data: bytes) -> Iterator[Row]:
    text = _csv_text(data)
    top = "\n".join(text.splitlines()[:HEADER_SEARCH_ROWS])
    delimiter = max(",;\t", key=top.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    count = 0
    try:
        for cells in reader:
            if any(cell.strip() for cell in cells):
                count += 1
                _check_count(count)
                yield reader.line_num, cells[:MAX_COLUMNS]
    except csv.Error as exc:
        raise SheetError(f"The CSV file cannot be read near line {reader.line_num} ({exc}).") from None


def _check_count(count: int) -> None:
    if count > MAX_ROWS:
        raise SheetError(f"The file has too many rows (at most {MAX_ROWS}).")


# ── Excel ────────────────────────────────────────────────────────

_BROKEN = "This Excel file cannot be read. Open it in Excel, save it as .xlsx and upload it again."


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, *_parts: object) -> None:
        raise ValueError("a document type is not accepted")


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _part(archive: zipfile.ZipFile, name: str) -> Optional[ET.Element]:
    """One XML file of the workbook, or None when it is not there."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_PART_BYTES:
        raise SheetError("The Excel file is too large when unpacked.")
    with archive.open(info) as handle:
        raw = handle.read(MAX_PART_BYTES + 1)        # the size in the archive's own list may be false
    if len(raw) > MAX_PART_BYTES:
        raise SheetError("The Excel file is too large when unpacked.")
    return ET.XML(raw, parser=ET.XMLParser(target=_NoDoctype()))


def _children(element: ET.Element, tag: str) -> Iterator[ET.Element]:
    return (child for child in element if _local(child.tag) == tag)


def _text(element: ET.Element) -> str:
    """The text of a string: its own <t> and those of its formatted runs, without phonetic hints."""
    parts: List[str] = []
    for child in element:
        if _local(child.tag) == "t":
            parts.append(child.text or "")
        elif _local(child.tag) == "r":
            parts.extend(run.text or "" for run in _children(child, "t"))
    return "".join(parts)


def _sheet_part(archive: zipfile.ZipFile) -> str:
    """The file of the sheet called 'Locations', else of the first sheet."""
    workbook, relations = _part(archive, "xl/workbook.xml"), _part(archive, "xl/_rels/workbook.xml.rels")
    if workbook is None or relations is None:
        raise SheetError("This is not an Excel (.xlsx) file.")
    targets = {rel.get("Id"): rel.get("Target") or "" for rel in relations}
    sheets: List[Tuple[str, str]] = []
    for element in workbook.iter():
        if _local(element.tag) == "sheet":
            relation = next((value for key, value in element.attrib.items() if key.endswith("}id")), None)
            target = targets.get(relation, "")
            if "worksheets/" in target:
                path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
                sheets.append((element.get("name") or "", path))
    if not sheets:
        raise SheetError("The Excel file has no sheet with cells.")
    return next((path for name, path in sheets if name.strip().lower() == SHEET_NAME.lower()), sheets[0][1])


def _column_index(reference: str) -> Optional[int]:
    """'C7' -> 2"""
    letters = re.match(r"[A-Z]{1,3}", reference)
    if letters is None:
        return None
    index = 0
    for letter in letters.group(0):
        index = index * 26 + ord(letter) - 64
    return index - 1


def _number_text(text: str) -> str:
    """A number as a person sees it: 1002, not 1002.0 or 1.002E3."""
    try:
        value = float(text)
    except ValueError:
        return text
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else text


def _cell_text(cell: ET.Element, shared: Sequence[str]) -> str:
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        inline = next(_children(cell, "is"), None)
        return _text(inline) if inline is not None else ""
    value = next(_children(cell, "v"), None)
    text = (value.text or "") if value is not None else ""
    if kind == "s" and text:
        return shared[int(text)]
    return _number_text(text) if kind == "n" else text


def _xlsx_rows(data: bytes) -> List[Row]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            strings = _part(archive, "xl/sharedStrings.xml")
            shared = [_text(item) for item in _children(strings, "si")] if strings is not None else []
            sheet = _part(archive, _sheet_part(archive))
        if sheet is None:
            raise SheetError(_BROKEN)
        rows: List[Row] = []
        number = 0
        for part in _children(sheet, "sheetData"):
            for row in _children(part, "row"):
                number = int(row.get("r") or number + 1)
                cells: List[str] = []
                column = -1
                for cell in _children(row, "c"):
                    given = _column_index(cell.get("r") or "")
                    column = column + 1 if given is None else given
                    if column >= MAX_COLUMNS:
                        break
                    text = _cell_text(cell, shared)
                    if text:
                        cells.extend([""] * (column + 1 - len(cells)))
                        cells[column] = text
                if any(cell.strip() for cell in cells):
                    rows.append((number, cells))
                    _check_count(len(rows))
        return rows
    except SheetError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ET.ParseError, ValueError, LookupError, OSError, EOFError,
            RuntimeError, NotImplementedError, zlib.error):
        # RuntimeError: a password on the archive; NotImplementedError: an unknown way of packing.
        raise SheetError(_BROKEN) from None
