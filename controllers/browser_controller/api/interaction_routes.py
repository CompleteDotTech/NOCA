"""
Interaction API endpoints for browser use.
"""

import logging

from core.lifespan import get_session
from fastapi import APIRouter, HTTPException
from models.schemas import (
    ElementRequest,
    InputTextRequest,
    ScrollRequest,
    SelectDropdownOptionRequest,
)
from services.browser_controller import BrowserOpsResult

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/interaction", tags=["interaction"])


def _indexed_action_response(result: BrowserOpsResult):
    if result.error:
        headers = {"X-NOCA-Browser-Rejection": result.rejection} if result.rejection else None
        raise HTTPException(status_code=result.status_code, detail=result.error, headers=headers)
    return {"result": result.output}


@router.post("/click_element")
async def click_element(request: ElementRequest):
    """Click on an element by its index."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        return _indexed_action_response(await browser_use.click_element(request.index))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error clicking element: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to click element: {str(e)}"
        )


@router.post("/input_text")
async def input_text(request: InputTextRequest):
    """Input text into an element by its index."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        return _indexed_action_response(await browser_use.input_text(request.index, request.text))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error inputting text: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to input text: {str(e)}")


@router.post("/scroll")
async def scroll(request: ScrollRequest):
    """Scroll the page by specified amount."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        result = await browser_use.scroll(request.x, request.y)
        if result.error:
            raise HTTPException(status_code=result.status_code, detail=result.error)

        return {"result": result.output}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error scrolling: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to scroll: {str(e)}")


@router.post("/get_dropdown_options")
async def get_dropdown_options(request: ElementRequest):
    """Get dropdown options for an element by its index."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        result = await browser_use.get_dropdown_options(request.index)
        if result.error:
            raise HTTPException(status_code=result.status_code, detail=result.error)

        return {"result": result.output}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting dropdown options: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get dropdown options: {str(e)}"
        )


@router.post("/select_dropdown_option")
async def select_dropdown_option(request: SelectDropdownOptionRequest):
    """Select a dropdown option by index."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        result = await browser_use.select_dropdown_option(
            request.index, request.option_index
        )
        return _indexed_action_response(result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error selecting dropdown option: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to select dropdown option: {str(e)}"
        )


@router.post("/copy_element_text")
async def copy_element_text(request: ElementRequest):
    """Copy text content from an element to clipboard."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        return _indexed_action_response(await browser_use.copy_element_text(request.index))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error copying element text: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to copy element text: {str(e)}"
        )


@router.post("/paste_text")
async def paste_text(request: ElementRequest):
    """Paste previously copied text to an element."""
    try:
        browser_use = get_session(request.session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        return _indexed_action_response(await browser_use.paste_text(request.index))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error pasting text: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to paste text: {str(e)}")


@router.get("/clipboard/{session_id}")
async def get_clipboard(session_id: str):
    """Get current clipboard content."""
    try:
        browser_use = get_session(session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        result = await browser_use.get_clipboard()
        if result.error:
            raise HTTPException(status_code=result.status_code, detail=result.error)

        return {"result": result.output}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting clipboard: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get clipboard: {str(e)}"
        )


@router.delete("/clipboard/{session_id}")
async def clear_clipboard(session_id: str):
    """Clear the clipboard content."""
    try:
        browser_use = get_session(session_id)
        if not browser_use:
            raise HTTPException(status_code=404, detail="Session not found")

        result = await browser_use.clear_clipboard()
        if result.error:
            raise HTTPException(status_code=result.status_code, detail=result.error)

        return {"result": result.output}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error clearing clipboard: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to clear clipboard: {str(e)}"
        )
