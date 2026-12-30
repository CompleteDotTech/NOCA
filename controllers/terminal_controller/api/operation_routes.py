"""
Operation management API endpoints for terminal use.
"""

import logging
import time

from core.lifespan import get_terminal_service
from fastapi import APIRouter, HTTPException
from models.schemas import (
    ActiveOperationsResponse,
    OperationStatusResponse,
    TerminalResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/operation", tags=["operation"])


@router.get("/{operation_id}", response_model=OperationStatusResponse)
async def get_operation_status(operation_id: str):
    """Get status of an asynchronous operation."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        operation = terminal_service.get_operation_status(operation_id)
        if not operation:
            raise HTTPException(
                status_code=404, detail=f"Operation {operation_id} not found"
            )

        return OperationStatusResponse(
            operation_id=operation.operation_id,
            command=operation.command,
            status=operation.status,
            started_at=operation.started_at,
            completed_at=operation.completed_at,
            timeout=operation.timeout,
            result=operation.result,
            working_directory=operation.working_directory,
            elapsed_time=time.time() - operation.started_at,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting operation status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/", response_model=ActiveOperationsResponse)
async def get_active_operations():
    """Get all active operations."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        operations = terminal_service.get_active_operations()

        # Convert to serializable format
        ops_dict = {}
        for op_id, operation in operations.items():
            ops_dict[op_id] = {
                "operation_id": operation.operation_id,
                "command": operation.command,
                "status": operation.status,
                "started_at": operation.started_at,
                "completed_at": operation.completed_at,
                "timeout": operation.timeout,
                "working_directory": operation.working_directory,
                "elapsed_time": time.time() - operation.started_at,
            }

        return ActiveOperationsResponse(operations=ops_dict, count=len(ops_dict))

    except Exception as e:
        logger.error(f"Error getting active operations: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{operation_id}")
async def cancel_operation(operation_id: str):
    """Cancel an asynchronous operation."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        if not terminal_service.cancel_operation(operation_id):
            raise HTTPException(
                status_code=404,
                detail=f"Operation {operation_id} not found or already completed",
            )

        return {"message": f"Operation {operation_id} cancelled successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error cancelling operation: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Additional utility endpoints to match user's implementation
@router.post("/output", response_model=TerminalResponse)
async def get_output():
    """Get the latest output from the terminal."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        return TerminalResponse(
            success=True,
            output=terminal_service._last_output,
            output_truncated=terminal_service._last_output_tail is not None,
            output_tail=terminal_service._last_output_tail,
            working_directory=terminal_service.get_working_directory(),
        )

    except Exception as e:
        logger.error(f"Error getting output: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/state", response_model=TerminalResponse)
async def get_state():
    """Get the current state of the terminal operator."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        state_info = {
            "working_directory": terminal_service.get_working_directory(),
            "active_operations": len(terminal_service.get_active_operations()),
            "process_alive": (
                terminal_service._process is not None
                and terminal_service._process.poll() is None
            ),
        }

        return TerminalResponse(
            success=True,
            output=str(state_info),
            working_directory=terminal_service.get_working_directory(),
        )

    except Exception as e:
        logger.error(f"Error getting state: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cleanup")
async def cleanup():
    """Clean up any resources and reset the terminal operator."""
    try:
        terminal_service = get_terminal_service()
        if not terminal_service:
            raise HTTPException(
                status_code=503, detail="Terminal service not initialized"
            )

        # Clean up completed operations
        removed = terminal_service.cleanup_completed_operations(
            0
        )  # Remove all completed

        return TerminalResponse(
            success=True,
            output=f"Terminal operator cleanup completed. Removed {removed} completed operations.",
            working_directory=terminal_service.get_working_directory(),
        )

    except Exception as e:
        logger.error(f"Error during cleanup: {e}")
        raise HTTPException(status_code=500, detail=str(e))
