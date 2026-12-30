"""
File operation API endpoints for terminal use.
"""

import logging

from core.lifespan import get_terminal_service
from fastapi import APIRouter, HTTPException
from models.schemas import (
    FileReadRequest,
    FileWriteRequest,
    PathCheckRequest,
    TerminalResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/file", tags=["file"])


@router.post(
    "/read", response_model=TerminalResponse,
    responses={413: {"description": "File or decoded text exceeds the 1 MiB limit."}},
)
async def read_file(request: FileReadRequest):
    """Read content from a file."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        result = await terminal_service.read_file(request.path, request.encoding)

        if not result.success:
            raise HTTPException(
                status_code=413 if result.output_truncated else 404, detail=result.error
            )

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error reading file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/write", response_model=TerminalResponse)
async def write_file(request: FileWriteRequest):
    """Write content to a file."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        result = await terminal_service.write_file(
            request.path, request.content, request.encoding
        )

        if not result.success:
            raise HTTPException(status_code=400, detail=result.error)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error writing file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/is-directory", response_model=TerminalResponse)
async def is_directory(request: PathCheckRequest):
    """Check if a path is a directory."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        result = await terminal_service.is_directory(request.path)

        return result

    except Exception as e:
        logger.error(f"Error checking directory: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/exists", response_model=TerminalResponse)
async def exists(request: PathCheckRequest):
    """Check if a path exists."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        result = await terminal_service.exists(request.path)

        return result

    except Exception as e:
        logger.error(f"Error checking path existence: {e}")
        raise HTTPException(status_code=500, detail=str(e))
