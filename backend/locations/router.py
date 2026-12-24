"""The web routes under /api/locations. Every one of them needs the administrator's login."""
from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Callable, Dict, Iterable, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from backend.locations import template
from backend.locations.sheet import MAX_FILE_BYTES, SheetError, read_locations
from backend.locations.store import LocationError, LocationStore

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_MAX_CAMERAS = 2000


def build_router(store: LocationStore, require_admin: Callable[..., Any], camera_names: Callable[[], Iterable[str]],
                 report: Callable[[Exception, str], None]) -> APIRouter:
    """camera_names() lists the configured cameras; report(error, effect) writes a fault to the error log."""
    router = APIRouter(prefix="/api/locations", tags=["locations"], dependencies=[Depends(require_admin)])

    def run(what: str, work: Callable[..., Any], *args: Any) -> Any:
        try:
            return work(*args)
        except (LocationError, SheetError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (sqlite3.Error, OSError) as exc:
            report(exc, what)
            raise HTTPException(status_code=500, detail=f"{what} ({type(exc).__name__}). "
                                                        "The cameras and alerts are not affected.") from exc

    @router.get("")
    def list_locations() -> Dict[str, Any]:
        return run("The locations could not be read", store.overview)

    @router.get("/template")
    def model_file() -> Response:
        return Response(template.build(), media_type=_XLSX,
                        headers={"Content-Disposition": f'attachment; filename="{template.FILE_NAME}"'})

    # The file is the request body itself. apply=false only says what would change; the page sends
    # the same file again with apply=true once the person has agreed.
    @router.post("/import")
    async def import_locations(request: Request, apply: bool = Query(False)) -> Dict[str, Any]:
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_FILE_BYTES:
                raise HTTPException(status_code=413, detail="The file is too large (at most "
                                                            f"{MAX_FILE_BYTES // (1024 * 1024)} MB).")

        def work() -> Dict[str, Any]:
            result = run("The file could not be read", read_locations, bytes(data))
            answer: Dict[str, Any] = {"applied": False, "rows": len(result.locations), "problems": result.problems,
                                      "problems_left_out": result.problems_left_out, "warnings": result.warnings}
            if not result.problems:
                changes = run("The locations could not be saved", store.merge, result.locations, apply)
                answer.update(changes, applied=apply, warnings=result.warnings + changes["warnings"])
                if apply:
                    answer["matched"] = run("The cameras could not be matched", lambda: store.fill(camera_names()))
            return answer

        return await asyncio.to_thread(work)

    @router.post("/cameras")
    def set_camera_locations(payload: Any = Body(None)) -> Dict[str, Any]:
        cameras = payload.get("cameras") if isinstance(payload, dict) else None
        if not isinstance(cameras, dict) or not cameras or len(cameras) > _MAX_CAMERAS:
            raise HTTPException(status_code=422, detail="The request needs 'cameras': camera name to location ID.")
        wanted: Dict[str, Optional[str]] = {}
        known = set(camera_names())
        for camera, location_id in cameras.items():
            if location_id is not None and not isinstance(location_id, str):
                raise HTTPException(status_code=422, detail="A location ID must be text.")
            if camera not in known:
                raise HTTPException(status_code=422, detail=f"There is no camera called {camera}.")
            wanted[camera] = (location_id or "").strip() or None
        run("The camera's location could not be saved", store.assign, wanted)
        return {"status": "ok"}

    @router.delete("")
    def remove_location(location_id: str = Query(..., min_length=1)) -> Dict[str, Any]:
        run("The location could not be removed", store.remove, location_id)
        return {"status": "ok"}

    return router
