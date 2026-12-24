"""Makes the model Excel file: the column names on the sheet 'Locations', and a second sheet that
explains them with invented examples (on a sheet of their own, so they are never uploaded by mistake)."""
from __future__ import annotations

import io
import zipfile
from functools import lru_cache
from typing import List, Sequence, Tuple
from xml.sax.saxutils import escape

from backend.locations.sheet import COLUMNS, SHEET_NAME

FILE_NAME = "Locations_Model.xlsx"
TYPES = ("APARTMENT", "BASEMENT", "CORRIDOR", "FLOOR", "ROOM", "SERVANT QUARTERS", "WASHROOM")
_WIDTHS = (44, 22, 44, 26)
_LAST_ROW = 5000                          # how far the type list reaches

# Cell styles, by their place in _STYLES
_NORMAL, _HEADER, _HEADER_OPTIONAL, _TEXT, _TITLE, _WRAP, _BOLD = range(7)

_GUIDE: Tuple[Tuple[str, str, str], ...] = (
    ("LocationName", "Yes", "The name exactly as it is in the ticket system."),
    ("LocationType", "No", "Pick one from the list, or type a new one."),
    ("Description", "No", "Any extra text."),
    ("LocationID", "Yes", "The ID from the ticket system. Each ID may be used only once in the file."),
)
_EXAMPLES: Tuple[Tuple[str, str, str, str], ...] = (
    ("Tower A 5th Floor Corridor", "CORRIDOR", "Corridor outside the lifts", "SITE-LOC1001"),
    ("Basement 1 Parking Area", "BASEMENT", "Parking under Tower A", "SITE-LOC1002"),
    ("Main Entry Gate", "FLOOR", "", "SITE-LOC1003"),
)
_NOTES = (
    "Fill in the sheet 'Locations', one location in each row. Do not rename the columns.",
    "Upload it on the dashboard: Settings > Locations. You see what will change before anything is saved.",
    "A new ID adds a location. An ID that is already stored gets the new name, type and description.",
    "Locations that are not in the file stay as they are. You can send only the new ones.",
    "You can also upload a CSV file with the same column names.",
)

_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"

_STYLES = f"""{_XML}<styleSheet xmlns="{_MAIN}">
<fonts count="4"><font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
<font><b/><sz val="14"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E79"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF7F7F7F"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="7"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="49" fontId="1" fillId="2" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1"/>
<xf numFmtId="49" fontId="1" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1"/>
<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""

Cell = Tuple[str, int]


def _row(number: int, cells: Sequence[Cell]) -> str:
    made = "".join(f'<c r="{chr(65 + i)}{number}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}'
                   "</t></is></c>" for i, (text, style) in enumerate(cells) if text)
    return f'<row r="{number}">{made}</row>'


def _columns(widths: Sequence[int], style: int) -> str:
    return "<cols>" + "".join(f'<col min="{i}" max="{i}" width="{width}" style="{style}" customWidth="1"/>'
                              for i, width in enumerate(widths, 1)) + "</cols>"


def _list_sheet() -> str:
    header = [(name, _HEADER if name in ("LocationName", "LocationID") else _HEADER_OPTIONAL) for name in COLUMNS]
    # showErrorMessage is off: the list only helps, another type may be typed.
    return (f'{_XML}<worksheet xmlns="{_MAIN}"><sheetViews><sheetView workbookViewId="0" tabSelected="1">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            f"{_columns(_WIDTHS, _TEXT)}<sheetData>{_row(1, header)}</sheetData>"
            '<dataValidations count="1"><dataValidation type="list" allowBlank="1" showErrorMessage="0" '
            f'sqref="B2:B{_LAST_ROW}"><formula1>"{",".join(TYPES)}"</formula1></dataValidation></dataValidations>'
            "</worksheet>")


def _guide_sheet() -> str:
    rows: List[List[Cell]] = [[("How to fill in this file", _TITLE)], []]
    rows += [[(f"{number}. {note}", _NORMAL)] for number, note in enumerate(_NOTES, 1)]
    rows += [[], [("Column", _HEADER), ("Must be filled in?", _HEADER), ("What to write", _HEADER)]]
    rows += [[(name, _BOLD), (needed, _NORMAL), (text, _WRAP)] for name, needed, text in _GUIDE]
    rows += [[], [("Examples", _TITLE)], [(name, _HEADER) for name in COLUMNS]]
    rows += [[(text, _TEXT) for text in example] for example in _EXAMPLES]
    body = "".join(_row(number, cells) for number, cells in enumerate(rows, 1))
    return (f'{_XML}<worksheet xmlns="{_MAIN}"><sheetViews><sheetView workbookViewId="0" showGridLines="0"/></sheetViews>'
            f"{_columns((34, 22, 44, 22), _NORMAL)}<sheetData>{body}</sheetData></worksheet>")


@lru_cache(maxsize=1)
def build() -> bytes:
    """The model file. The same bytes every time."""
    parts = {
        "[Content_Types].xml": f'{_XML}<Types xmlns="{_PACKAGE}/content-types">'
                               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/>'
                               f'<Override PartName="/xl/workbook.xml" ContentType="{_TYPE}.sheet.main+xml"/>'
                               f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_TYPE}.worksheet+xml"/>'
                               f'<Override PartName="/xl/worksheets/sheet2.xml" ContentType="{_TYPE}.worksheet+xml"/>'
                               f'<Override PartName="/xl/styles.xml" ContentType="{_TYPE}.styles+xml"/></Types>',
        "_rels/.rels": f'{_XML}<Relationships xmlns="{_PACKAGE}/relationships">'
                       f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'{_XML}<workbook xmlns="{_MAIN}" xmlns:r="{_REL}"><sheets>'
                           f'<sheet name="{SHEET_NAME}" sheetId="1" r:id="rId1"/>'
                           '<sheet name="How to fill in" sheetId="2" r:id="rId2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'{_XML}<Relationships xmlns="{_PACKAGE}/relationships">'
                                      f'<Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                                      f'<Relationship Id="rId2" Type="{_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
                                      f'<Relationship Id="rId3" Type="{_REL}/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": _STYLES,
        "xl/worksheets/sheet1.xml": _list_sheet(),
        "xl/worksheets/sheet2.xml": _guide_sheet(),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text.encode("utf-8"))
    return out.getvalue()
