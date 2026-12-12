"""Web-search and Apple Deep Docs tool routes.

The backing services are initialized in the app lifespan and read at call-time
from ``runtime.services`` so these handlers see whatever lifespan published
rather than capturing None at import.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from coding_model_server import runtime
from coding_model_server.runtime import verify_admin_key
from coding_model_server.schemas import DeepDocRequest, SearchRequest

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/v1/tools/search", dependencies=[Depends(verify_admin_key)])
def web_search_endpoint(request: SearchRequest):
    """Perform a web search using DuckDuckGo"""
    if not runtime.services.web_search:
        raise HTTPException(status_code=503, detail="Web search service not initialized")

    result = runtime.services.web_search.search(request.query)
    return {"result": result}


@router.get("/v1/tools/apple_deep_docs", dependencies=[Depends(verify_admin_key)])
def apple_deep_docs_list_endpoint():
    """List the MCP server's tools.

    GET lists, POST calls. Without this the service was unusable despite being
    healthy — POST needs a `tool` name and nothing published the valid names,
    so every guess returned "Unknown tool" (DEV-480).
    """
    if not runtime.services.apple_deep_docs:
        raise HTTPException(status_code=503,
                            detail="Apple Deep Docs service not initialized")
    return {"result": runtime.services.apple_deep_docs.list_tools()}


@router.post("/v1/tools/apple_deep_docs", dependencies=[Depends(verify_admin_key)])
def apple_deep_docs_endpoint(request: DeepDocRequest):
    """Perform an Apple Documentation search using the server-side MCP"""
    if not runtime.services.apple_deep_docs:
        raise HTTPException(status_code=503, detail="Apple Deep Docs service not initialized")

    result = runtime.services.apple_deep_docs.call_tool(request.tool, request.arguments)
    return {"result": result}
