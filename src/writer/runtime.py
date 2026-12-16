"""Explicit execution gate for a GUI served before its updated worker is connected."""
import os

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/writer", tags=["writer runtime"])


def get_runtime():
    enabled = os.environ.get("WRITER_EXECUTION_ENABLED", "0") == "1"
    return {
        "execution_enabled": enabled,
        "message": "Writer execution enabled for the configured worker." if enabled else
            "Writer model execution is disabled by default. "
            "You can read and edit your project; new model jobs are disabled.",
    }


def require_execution():
    runtime = get_runtime()
    if not runtime["execution_enabled"]:
        raise HTTPException(503, runtime["message"])


@router.get("/runtime")
def writer_runtime():
    return get_runtime()
