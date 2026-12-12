"""External service clients — web search and Apple Deep Docs."""
import json
import logging

import requests

# Module-level session: keepalive across the client's many search and docs
# calls saves TCP+TLS setup per request.
_SESSION = requests.Session()

from coding_model_client.config import config, COLORS, print_colored

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Web search
# ---------------------------------------------------------------------------

def web_search(query):
    """Send a search query to the server."""
    try:
        print_colored(f"Searching web for: {query}", COLORS['CYAN'])
        response = _SESSION.post(config.SEARCH_API_URL, json={"query": query}, headers=config.auth_headers, timeout=config.REQUEST_TIMEOUT)
        if response.status_code == 200:
            result = response.json().get("result", "No results")
            print_colored(f"\n{result}\n", COLORS['GREEN'])
            return f"Search Results:\n{result}"
        else:
            return f"Failed to search: {response.text}"
    except Exception as e:
        return f"Error searching: {str(e)}"

# ---------------------------------------------------------------------------
# Apple Deep Docs (server-side MCP)
# ---------------------------------------------------------------------------

def handle_apple_deep_docs(payload_str):
    """Handle Apple Deep Docs command with proper error handling."""
    try:
        payload = json.loads(payload_str)
        tool = payload.get("tool")
        args = payload.get("arguments", {})
        if not tool:
            return "Error: Missing 'tool' in Apple Deep Docs payload"
        return apple_deep_docs_search(tool, args)
    except json.JSONDecodeError as e:
        logger.error("Invalid JSON in Apple Deep Docs payload: %s", payload_str)
        return f"Error: Invalid JSON in Apple Deep Docs payload: {str(e)}"
    except Exception as e:
        logger.error("Error handling Apple Deep Docs: %s", str(e))
        return f"Error handling Apple Deep Docs: {str(e)}"


def apple_deep_docs_list():
    """List the MCP server's available tools (GET on the same endpoint).

    Exists because the tool names were undiscoverable: POST requires a `tool`
    and nothing published the valid values, so the whole service looked dead
    (DEV-480).
    """
    try:
        response = _SESSION.get(config.DEEP_DOCS_API_URL,
                                headers=config.auth_headers,
                                timeout=config.LONG_REQUEST_TIMEOUT)
        if response.status_code == 200:
            return response.json().get("result", "No tools reported")
        return f"Error listing tools: HTTP {response.status_code}"
    except Exception as e:
        return f"Error listing tools: {e}"


def apple_deep_docs_search(tool, args):
    """Send a deep doc search query to the server."""
    try:
        print_colored(f"Calling Apple Deep Docs ({tool}): {args}", COLORS['CYAN'])
        payload = {"tool": tool, "arguments": args}
        response = _SESSION.post(config.DEEP_DOCS_API_URL, json=payload, headers=config.auth_headers, timeout=config.LONG_REQUEST_TIMEOUT)

        if response.status_code == 200:
            result = response.json().get("result", "No results")
            formatted_result = ""
            if isinstance(result, (dict, list)):
                formatted_result = json.dumps(result, indent=2)
            elif isinstance(result, str):
                try:
                    parsed = json.loads(result)
                    formatted_result = json.dumps(parsed, indent=2)
                except Exception:
                    formatted_result = result
            else:
                formatted_result = str(result)

            return f"Apple Deep Docs Result ({tool}):\n{formatted_result}"
        else:
            return f"Failed to call Deep Docs: {response.text}"
    except Exception as e:
        return f"Error in Deep Docs call: {str(e)}"
