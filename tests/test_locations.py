"""Site locations: reading uploaded files, the stored list, the camera assignments and the routes."""
from __future__ import annotations

import io
import sqlite3
import zipfile

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.locations import sheet, template
from backend.locations.match import match
from backend.locations.router import build_router
from backend.locations.sheet import Location, SheetError, read_locations
from backend.locations.store import LocationError, LocationStore

HEADER = "LocationName,LocationType,Description,LocationID\n"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def workbook(sheets, shared=None, extra=None):
    """An .xlsx file; sheets: {name: XML inside <sheetData>}."""
    out = io.BytesIO()
    names = list(sheets)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>' + "".join(
            f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(names, 1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", "<Relationships>" + "".join(
            f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(names) + 1))
            + "</Relationships>")
        for i, name in enumerate(names, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", f'<worksheet xmlns="{NS}"><sheetData>{sheets[name]}</sheetData></worksheet>')
        if shared is not None:
            z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{NS}">{shared}</sst>')
        for name, content in (extra or {}).items():
            z.writestr(name, content)
    return out.getvalue()


def text_row(number, *cells):
    return f'<row r="{number}">' + "".join(
        f'<c r="{chr(65 + i)}{number}" t="inlineStr"><is><t xml:space="preserve">{c}</t></is></c>'
        for i, c in enumerate(cells) if c) + "</row>"


HEAD_ROW = text_row(1, *sheet.COLUMNS)


# ── reading files ────────────────────────────────────────────────

def test_csv_in_the_forms_excel_writes():
    row = "Café lobby,ROOM,,SITE-1\n"
    expected = [Location("SITE-1", "Café lobby", "ROOM", "")]
    for data in ((HEADER + row).encode("utf-8-sig"), (HEADER + row).encode("cp1252"),
                 (HEADER + row).replace(",", ";").encode(), (HEADER + row).replace(",", "\t").encode("utf-16"),
                 (HEADER + row).replace("\n", "\r\n").encode()):
        assert read_locations(data).locations == expected


def test_columns_in_any_order_under_a_title_with_spaces_in_their_names():
    data = b"Our site list,,\n\nLocation ID,Remarks,location name\nA-1,x,Gate\n"
    assert read_locations(data).locations == [Location("A-1", "Gate")]


def test_excel_cells_of_every_kind():
    shared = "<si><t>Lift </t></si><si><r><t>Pump </t></r><r><rPr/><t>room</t></r><rPh><t>no</t></rPh></si>"
    rows = (HEAD_ROW
            + '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="D3"><v>1002</v></c></row>'
            + '<row r="4"><c r="A4" t="s"><v>1</v></c><c r="B4" t="str"><f>X</f><v>ROOM</v></c><c r="D4"><v>1003.0</v></c></row>'
            + '<row><c t="inlineStr"><is><t>No references</t></is></c><c/><c/><c t="inlineStr"><is><t>Z9</t></is></c></row>'
            + text_row(9, "Two  spaces inside", "", "", " Z10 "))
    assert read_locations(workbook({"Any": rows}, shared)).locations == [
        Location("1002", "Lift", "", ""), Location("1003", "Pump room", "ROOM", ""), Location("Z9", "No references", "", ""),
        Location("Z10", "Two  spaces inside", "", "")]


def test_the_sheet_called_locations_wins_over_the_first():
    data = workbook({"Notes": text_row(1, "nothing"), "locations": HEAD_ROW + text_row(2, "Gate", "", "", "A-1")})
    assert read_locations(data).locations == [Location("A-1", "Gate", "", "")]


def test_every_problem_is_named_with_its_row():
    data = (HEADER + "Gate,,,A-1\n,,,A-2\nLobby,,,\nRoof,,,a-1\n#REF!,,,A-5\n" + "x" * 201 + ",,,A-6\n").encode()
    result = read_locations(data)
    text = "\n".join(result.problems)
    for part in ("Row 3: LocationName is empty", "Row 4: LocationID is empty", "Row 5: the LocationID a-1 is already used in row 2",
                 "Row 6: LocationName shows the Excel error", "Row 7: LocationName is longer"):
        assert part in text
    assert len(result.problems) == 5


def test_many_problems_are_counted_not_listed():
    result = read_locations((HEADER + "Gate,,,\n" * 80).encode())
    assert len(result.problems) == sheet.MAX_PROBLEMS and result.problems_left_out == 80 - sheet.MAX_PROBLEMS


def test_the_same_name_twice_is_only_a_warning():
    result = read_locations((HEADER + "Lobby,,,A-1\nlobby,,,A-2\n").encode())
    assert len(result.locations) == 2 and not result.problems and "row 2" in result.warnings[0]


@pytest.mark.parametrize("data, says", [
    (b"", "empty"),
    (b"\xd0\xcf\x11\xe0rest", "old .xls"),
    (b"PK\x03\x04broken", "cannot be read"),
    (b"\x89PNG\x00\x00\x00", "neither"),
    (b"Name only\nGate\n", "LocationID"),
    (HEADER.encode(), "no locations under them"),
    (b"x" * (sheet.MAX_FILE_BYTES + 1), "too large"),
    ((HEADER + "a,,,1\n" * (sheet.MAX_ROWS + 1)).encode(), "too many rows"),
    (b"LocationName,LocationName,LocationID\na,b,1\n", "twice"),
    (workbook({"S": HEAD_ROW + '<row r="2"><c r="A2" t="s"><v>7</v></c></row>'}, ""), "cannot be read"),
])
def test_unusable_files_get_a_plain_sentence(data, says):
    with pytest.raises(SheetError, match=says):
        read_locations(data)


def test_hostile_workbooks_are_refused():
    with pytest.raises(SheetError, match="too large when unpacked"):
        read_locations(workbook({"S": " " * (sheet.MAX_PART_BYTES + 1)}))
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaa">]><sst><si><t>&a;</t></si></sst>'
    with pytest.raises(SheetError, match="cannot be read"):
        read_locations(workbook({"S": HEAD_ROW}, extra={"xl/sharedStrings.xml": bomb}))


# ── the model file ───────────────────────────────────────────────

def test_the_model_file_has_the_right_columns_and_no_rows_to_upload_by_mistake():
    data = template.build()
    with pytest.raises(SheetError, match="no locations under them"):
        read_locations(data)
    filled = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(filled, "w") as new:
        for name in old.namelist():
            text = old.read(name).decode()
            if name.endswith("sheet1.xml"):
                text = text.replace("</sheetData>", text_row(2, "Gate", "FLOOR", "", "A-1") + "</sheetData>")
            new.writestr(name, text)
    assert read_locations(filled.getvalue()).locations == [Location("A-1", "Gate", "FLOOR", "")]


# ── the stored list ──────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    return LocationStore(tmp_path / "locations.db")


def test_making_the_store_touches_no_file(store):
    assert not store.path.exists()


def test_a_check_saves_nothing_and_an_upload_never_removes(store):
    first = [Location("A-1", "Gate"), Location("A-2", "Lobby")]
    assert len(store.merge(first, apply=False)["added"]) == 2 and store.overview()["locations"] == []
    store.merge(first, apply=True)
    again = store.merge([Location("A-2", "Main lobby"), Location("A-3", "Roof")], apply=True)
    assert [a["location_id"] for a in again["added"]] == ["A-3"]
    assert again["changed"] == [{"location_id": "A-2", "name": "Main lobby", "old_name": "Lobby"}]
    assert again["not_in_file"] == 1
    assert [row["name"] for row in store.overview()["locations"]] == ["Gate", "Main lobby", "Roof"]
    same = store.merge([Location("A-3", "Roof")], apply=True)
    assert (same["added"], same["changed"], same["unchanged"]) == ([], [], 1)


def test_a_column_the_file_does_not_have_leaves_what_is_stored(store):
    store.merge([Location("A-1", "Gate", "FLOOR", "north")], apply=True)
    store.merge(read_locations(b"LocationName,LocationID\nBig gate,A-1\n").locations, apply=True)
    assert store.overview()["locations"] == [{"location_id": "A-1", "name": "Big gate", "type": "FLOOR", "description": "north"}]
    store.merge([Location("A-1", "Big gate", "", "")], apply=True)
    assert store.overview()["locations"][0]["type"] == ""


def test_a_name_that_belongs_to_another_stored_id_is_pointed_out(store):
    store.merge([Location("A-1", "Gate")], apply=True)
    assert "A-1" in store.merge([Location("B-9", "gate")], apply=False)["warnings"][0]
    assert store.merge([Location("A-1", "Gate")], apply=False)["warnings"] == []


def test_cameras_keep_their_location_when_it_is_renamed(store):
    store.merge([Location("A-1", "Gate"), Location("A-2", "Lobby")], apply=True)
    store.assign({"CAM_1": "a-1", "CAM_2": "A-1"})
    store.merge([Location("a-1", "North gate")], apply=True)
    assert store.overview()["cameras"] == {"CAM_1": "a-1", "CAM_2": "a-1"}
    with pytest.raises(LocationError, match="CAM_1, CAM_2"):
        store.remove("A-1")
    store.assign({"CAM_1": "A-2", "CAM_2": None})
    store.remove("A-1")
    assert store.overview()["cameras"] == {"CAM_1": "A-2"}
    with pytest.raises(LocationError):
        store.remove("A-1")


def test_an_unknown_id_changes_no_camera(store):
    store.merge([Location("A-1", "Gate")], apply=True)
    with pytest.raises(LocationError, match="NOPE"):
        store.assign({"CAM_1": "A-1", "CAM_2": "NOPE"})
    assert store.overview()["cameras"] == {}


# ── matching cameras by name ─────────────────────────────────────

SITE = [{"name": name, "location_id": str(number)} for number, name in enumerate((
    "K 9th Floor Corridor", "K 19th Floor Corridor", "M 9th Floor Corridor", "K 901", "X_TK_B4_Z1_007_Parking Area",
    "X_TK_B4_Z1_009_PUMP ROOM", "X_TM_B4_Z2_007_ParkingArea", "X_TM_B3_Z2_007_Parking Area", "X_TM_B3_Z2_008_PARKING AREA",
    "Main Entry Gate", "K Ground Floor Lobby", "K 9th Floor Refuge Area", "X_CH_1F_Z7_002_LOBBY"))]


@pytest.mark.parametrize("camera, place", [
    ("K_BLOCK_9F", "K 9th Floor Corridor"), ("K_-BLOCK_9F_2", "K 9th Floor Corridor"), ("TOWER K 19F", "K 19th Floor Corridor"),
    ("M_BLOCK_9F_CORR", "M 9th Floor Corridor"), ("K_BLOCK_9F_REFUGE", "K 9th Floor Refuge Area"),
    ("B4_DRIVE_WAY_K_BLOCK_5", "X_TK_B4_Z1_007_Parking Area"), ("B4_DRIVEWAY_M_BLOCK_1", "X_TM_B4_Z2_007_ParkingArea"),
    ("ENTRY_GATE", "Main Entry Gate"), ("K_BLOCK_GF_LOBBY", "K Ground Floor Lobby"),
    ("B3_DRIVE_WAY_M_BLOCK_1", None),          # two parking areas fit
    ("LOBBY", None), ("M_BLOCK_9F_REFUGE", None), ("K_BLOCK_20F", None), ("K_BLOCK", None), ("K_BLOCK_B4", None),
    ("EXIT_GATE", None), ("Camera 01", None), ("IPCamera 31", None), ("901", None), ("", None),
])
def test_a_camera_is_matched_only_when_one_location_fits(camera, place):
    found = match([camera], SITE).get(camera)
    assert (SITE[int(found)]["name"] if found else None) == place


def test_filling_leaves_picked_locations_alone(store):
    store.merge([Location("A-1", "K 9th Floor Corridor"), Location("A-2", "Roof")], apply=True)
    store.assign({"K_BLOCK_9F": "A-2"})
    assert store.fill(["K_BLOCK_9F", "K_BLOCK_9F_2", "OTHER"]) == {"K_BLOCK_9F_2": "K 9th Floor Corridor"}
    assert store.overview()["cameras"] == {"K_BLOCK_9F": "A-2", "K_BLOCK_9F_2": "A-1"}
    assert store.fill(["K_BLOCK_9F_2", "OTHER"]) == {}


# ── the routes ───────────────────────────────────────────────────

@pytest.fixture
def web(store):
    faults, names = [], ["CAM_1", "CAM_2"]
    app = FastAPI()
    app.include_router(build_router(store, lambda: "admin", lambda: names,
                                    lambda error, effect: faults.append((error, effect))))
    client = TestClient(app)
    client.faults, client.names = faults, names
    return client


def test_upload_check_save_and_assign(web):
    data = (HEADER + "Gate,FLOOR,,A-1\n").encode()
    check = web.post("/api/locations/import", content=data).json()
    assert check["applied"] is False and len(check["added"]) == 1
    assert web.get("/api/locations").json() == {"locations": [], "cameras": {}}
    assert web.post("/api/locations/import?apply=true", content=data).json()["applied"] is True
    assert web.post("/api/locations/cameras", json={"cameras": {"CAM_1": "A-1"}}).status_code == 200
    assert web.get("/api/locations").json() == {
        "locations": [{"location_id": "A-1", "name": "Gate", "type": "FLOOR", "description": ""}], "cameras": {"CAM_1": "A-1"}}
    assert web.delete("/api/locations?location_id=A-1").status_code == 422
    assert web.post("/api/locations/cameras", json={"cameras": {"CAM_1": None}}).status_code == 200
    assert web.delete("/api/locations?location_id=A-1").status_code == 200


def test_an_upload_matches_the_cameras(web):
    data = (HEADER + "Lift 1,,,A-1\nCam 1 corridor,,,A-2\n").encode()
    assert "matched" not in web.post("/api/locations/import", content=data).json()
    web.names[:] = ["LIFT", "CAM_2"]
    assert web.post("/api/locations/import?apply=true", content=data).json()["matched"] == {"LIFT": "Lift 1"}
    assert web.get("/api/locations").json()["cameras"] == {"LIFT": "A-1"}


def test_a_file_with_a_problem_is_never_saved(web):
    answer = web.post("/api/locations/import?apply=true", content=(HEADER + "Gate,,,A-1\nLobby,,,\n").encode()).json()
    assert answer["applied"] is False and answer["problems"]
    assert web.get("/api/locations").json()["locations"] == []


@pytest.mark.parametrize("payload", [None, [], {}, {"cameras": []}, {"cameras": {}}, {"cameras": {"CAM_1": 5}},
                                     {"cameras": {"OTHER": None}}, {"cameras": {"CAM_1": "NOPE"}}])
def test_bad_assignments_are_refused(web, payload):
    assert web.post("/api/locations/cameras", json=payload).status_code == 422


def test_refusals_and_faults_say_what_happened(web, store):
    assert "Excel" in web.post("/api/locations/import", content=b"\x00\x01").json()["detail"]
    assert web.post("/api/locations/import", content=b"x" * (sheet.MAX_FILE_BYTES + 1)).status_code == 413
    store.path.write_bytes(b"this is not a database file, whatever its name says" * 40)
    answer = web.get("/api/locations")
    assert answer.status_code == 500 and "not affected" in answer.json()["detail"]
    assert isinstance(web.faults[0][0], sqlite3.Error)


def test_the_model_file_is_downloaded(web):
    answer = web.get("/api/locations/template")
    assert answer.content == template.build() and template.FILE_NAME in answer.headers["content-disposition"]


def test_every_route_asks_for_the_login(store):
    def refuse():
        raise HTTPException(status_code=401)
    app = FastAPI()
    app.include_router(build_router(store, refuse, list, lambda *_: None))
    client = TestClient(app)
    for method, path in (("GET", ""), ("GET", "/template"), ("POST", "/import"), ("POST", "/cameras"), ("DELETE", "?location_id=x")):
        assert client.request(method, f"/api/locations{path}").status_code == 401
