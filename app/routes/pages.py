"""Front-end page."""

from fastapi import APIRouter
from fastapi.responses import FileResponse

from app.config import STATIC_DIR

router = APIRouter()

NO_SNIFF = {"X-Content-Type-Options": "nosniff"}


@router.get("/")
def front_end() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={**NO_SNIFF, "X-Frame-Options": "DENY"},
    )
