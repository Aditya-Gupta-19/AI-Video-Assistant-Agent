"""Private operational counters for explicitly configured Clerk operators."""

from fastapi import APIRouter, HTTPException, Response

from app.api.conversations import Owner
from app.config import settings
from app.db import operations

router = APIRouter(prefix="/v1/operations", tags=["operations"])


@router.get("/overview")
def overview(account: Owner, response: Response):
    if account not in settings.workspace_operator_subjects:
        raise HTTPException(404, "Not found.")
    response.headers["Cache-Control"] = "no-store"
    return operations.overview()
