"""Basemap tiles, served by this server only (browsers never talk to a tile provider)."""

from fastapi import APIRouter, HTTPException, Response

from fedisport.domain import maps
from fedisport.web.common import DB

router = APIRouter()


@router.get("/tiles/{z:int}/{x:int}/{y:int}.mvt")
async def tile(db: DB, z: int, x: int, y: int):
    if not (0 <= z <= 22 and 0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(404)
    found = maps.get_tile(z, x, y, await maps.refresh_ready(db))
    if not found:
        return Response(status_code=204, headers={"Cache-Control": "public, max-age=3600"})
    data, gzipped = found
    headers = {"Cache-Control": "public, max-age=86400"}
    if gzipped:
        headers["Content-Encoding"] = "gzip"  # stored compressed; passed through as-is
    return Response(data, media_type="application/vnd.mapbox-vector-tile", headers=headers)
