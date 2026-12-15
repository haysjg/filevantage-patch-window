"""List the patch windows the hourly safety net must close.

The collection search index can return stale entries (old versions of an object,
windows already closed) and a Fusion CEL condition on collection outputs did not
filter reliably. So this function searches broadly, re-reads every object and
applies the rule itself:
- status suppress_failed  -> due (retry the suppression)
- status open and timeout_ts in the past -> due (session end never seen)
- anything else -> skipped
Windows are returned oldest first with all their stored fields, so the workflow
can rewrite them (Add object = upsert) without a Get per window.
"""
import json
import time
from logging import Logger
from typing import Any, Dict, List, Optional, Union

from crowdstrike.foundry.function import APIError, Function, Request, Response
from falconpy import CustomStorage

func = Function.instance()

COLLECTION = "patch_windows"
SEARCH_FILTER = "status:['open','suppress_failed']"
PAGE = 100
MAX_CANDIDATES = 1000
DEFAULT_MAX = 25
LOOP_LIMIT = 50              # default Fusion loop iteration limit


def error_text(resp: Dict[str, Any]) -> str:
    errors = (resp.get("body") or {}).get("errors") or []
    return "; ".join(str(e.get("message", e)) for e in errors) or f"HTTP {resp.get('status_code')}"


def search_keys(cs: CustomStorage) -> List[str]:
    """Distinct object keys matching the filter (the index may hold duplicates)."""
    keys, offset = [], 0
    while offset < MAX_CANDIDATES:
        resp = cs.SearchObjects(collection_name=COLLECTION, filter=SEARCH_FILTER, limit=PAGE, offset=offset)
        if resp["status_code"] != 200:
            raise RuntimeError(f"SearchObjects failed: {error_text(resp)}")
        page = resp["body"].get("resources") or []
        for item in page:
            key = item.get("object_key")
            if key and key not in keys:
                keys.append(key)
        if len(page) < PAGE:
            break
        offset += PAGE
    return keys


def get_window(cs: CustomStorage, key: str) -> Optional[Dict[str, Any]]:
    """Current object, or None if it no longer exists. GetObject returns bytes on success."""
    resp = cs.GetObject(collection_name=COLLECTION, object_key=key)
    if isinstance(resp, (bytes, bytearray)):
        return json.loads(resp.decode("utf-8"))
    if resp.get("status_code") == 404:
        return None
    raise RuntimeError(f"GetObject {key} failed: {error_text(resp)}")


def due_reason(window: Dict[str, Any], now: int) -> str:
    status = window.get("status")
    if status == "suppress_failed":
        return "suppress_failed"
    if status == "open" and int(window.get("timeout_ts") or 0) < now:
        return "timeout"
    return ""


def list_due(request: Request, config: Union[Dict[str, Any], None], logger: Logger) -> Response:
    body = request.body or {}
    max_windows = body.get("max_windows") or DEFAULT_MAX
    if not isinstance(max_windows, int) or not 1 <= max_windows <= LOOP_LIMIT:
        return Response(code=400, errors=[APIError(code=400, message=f"max_windows must be 1..{LOOP_LIMIT}")])

    result = {"windows": [], "count": 0, "candidates": 0, "skipped": 0, "more": False, "message": ""}
    now = int(time.time())
    # Build the client inside the handler: context auth only has a token during a request.
    cs = CustomStorage()
    try:
        keys = search_keys(cs)
        result["candidates"] = len(keys)
        due = []
        for key in keys:
            window = get_window(cs, key)
            reason = due_reason(window, now) if window else ""
            if not reason:
                result["skipped"] += 1
                continue
            due.append({"window_key": key, "due_reason": reason, **window})
    except RuntimeError as err:
        logger.error(str(err))
        result["message"] = str(err)
        return Response(code=200, body=result)

    due.sort(key=lambda w: int(w.get("opened_ts") or 0))
    result["windows"] = due[:max_windows]
    result["count"] = len(result["windows"])
    result["more"] = len(due) > max_windows
    logger.info(f"candidates={result['candidates']} due={len(due)} returned={result['count']} skipped={result['skipped']}")
    return Response(code=200, body=result)


@func.handler(method="POST", path="/due")
def on_post(request: Request, config: Union[Dict[str, Any], None], logger: Logger) -> Response:
    return list_due(request, config, logger)


if __name__ == "__main__":
    func.run()
