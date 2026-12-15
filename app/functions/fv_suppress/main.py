"""Suppress FileVantage changes for a closed patch window.

Called from the patch window workflows with the change IDs of the patch session
(any text that contains 32-hex IDs, e.g. the ids_inner CQL output) and an audit comment.

- Re-reads the changes first: already suppressed ones are skipped (no 400
  "Changes already processed" on mixed batches), unknown ones are counted as not_found.
- FileVantage runs one action at a time per CID: each batch of 100 waits for the
  previous action to finish, and a 409 "Action already in progress" is retried.
- Uses the app's own API client (context auth), scope fim:write. Never purges.
"""
import re
import time
from logging import Logger
from typing import Any, Dict, List, Union

from crowdstrike.foundry.function import APIError, Function, Request, Response
from falconpy import FileVantage

func = Function.instance()

ID_RE = re.compile(r"[0-9a-f]{32}")
BATCH = 100                 # startActions limit
MAX_IDS = 5000              # one call handles at most 50 batches
RETRY_409 = 6               # retries on "Action already in progress"
RETRY_WAIT = 15             # seconds between retries and before giving up a busy CID
POLL_WAIT = 5               # seconds between action status polls
POLL_MAX = 120              # seconds to wait for one action to finish
DEADLINE = 540              # stop starting new batches after this (timeout is 600 s)
DONE = "DONE"


def chunks(items: List[str], size: int) -> List[List[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def error_text(resp: Dict[str, Any]) -> str:
    errors = resp.get("body", {}).get("errors") or []
    return "; ".join(str(e.get("message", e)) for e in errors) or f"HTTP {resp.get('status_code')}"


def split_status(fv: FileVantage, ids: List[str], logger: Logger) -> Dict[str, List[str]]:
    """Sort the IDs into pending (to suppress), already suppressed and not found."""
    pending, already, seen = [], [], set()
    for part in chunks(ids, BATCH):
        resp = fv.get_changes(ids=part)
        if resp["status_code"] not in (200, 404):
            raise RuntimeError(f"getChanges failed: {error_text(resp)}")
        for change in resp["body"].get("resources") or []:
            cid = change.get("id")
            seen.add(cid)
            (already if change.get("is_suppressed") else pending).append(cid)
    not_found = [i for i in ids if i not in seen]
    logger.info(f"pending={len(pending)} already={len(already)} not_found={len(not_found)}")
    return {"pending": pending, "already": already, "not_found": not_found}


def wait_action(fv: FileVantage, action_id: str, logger: Logger) -> str:
    """Poll the action until it leaves the pending states; return its last status."""
    status, waited = "", 0
    while waited <= POLL_MAX:
        resp = fv.get_actions(ids=[action_id])
        resources = resp["body"].get("resources") or []
        status = (resources[0].get("status") if resources else "") or ""
        if status.upper() in (DONE, "ERROR", "FAILED", "CANCELED", "CANCELLED"):
            break
        time.sleep(POLL_WAIT)
        waited += POLL_WAIT
    logger.info(f"action {action_id} status={status}")
    return status.upper()


def suppress_batch(fv: FileVantage, ids: List[str], comment: str, logger: Logger) -> Dict[str, Any]:
    """Start one suppress action (with retries on 409) and wait for it."""
    for attempt in range(RETRY_409 + 1):
        resp = fv.start_actions(change_ids=ids, operation="suppress", comment=comment)
        code = resp["status_code"]
        if code in (200, 201, 202):
            # startActions answers {"action_id": ..., "meta": ...} (no resources list)
            action_id = resp["body"].get("action_id") or ""
            status = wait_action(fv, action_id, logger) if action_id else ""
            return {"ok": status == DONE, "action_id": action_id,
                    "message": "" if status == DONE else f"action {action_id} ended {status or 'unknown'}"}
        if code == 400 and "already processed" in error_text(resp).lower():
            # is_suppressed is updated a few seconds after the action is DONE: a quick rerun
            # can resend changes another action has just suppressed.
            logger.info("400 changes already processed, counted as suppressed")
            return {"ok": True, "action_id": "", "message": ""}
        if code == 409 and attempt < RETRY_409:
            logger.info(f"409 action in progress, retry {attempt + 1} in {RETRY_WAIT}s")
            time.sleep(RETRY_WAIT)
            continue
        return {"ok": False, "action_id": "", "message": f"startActions: {error_text(resp)}"}
    return {"ok": False, "action_id": "", "message": "startActions: FileVantage busy"}


def suppress(request: Request, config: Union[Dict[str, Any], None], logger: Logger) -> Response:
    started = time.monotonic()
    body = request.body or {}
    raw = body.get("change_ids")
    comment = (body.get("comment") or "").strip()
    if not isinstance(raw, str) or not comment:
        return Response(code=400, errors=[APIError(code=400, message="change_ids (string) and comment are required")])

    ids = sorted(set(ID_RE.findall(raw.lower())))
    if len(ids) > MAX_IDS:
        return Response(code=400, errors=[APIError(code=400, message=f"more than {MAX_IDS} change IDs")])

    result = {"status": "ok", "requested": len(ids), "already_suppressed": 0, "not_found": 0,
              "suppressed": 0, "failed": 0, "action_ids": "", "message": ""}
    if not ids:
        return Response(code=200, body=result)

    # Build the client inside the handler: context auth only has a token during a request.
    fv = FileVantage()
    try:
        groups = split_status(fv, ids, logger)
    except RuntimeError as err:
        logger.error(str(err))
        result.update(status="failed", failed=len(ids), message=str(err))
        return Response(code=200, body=result)

    result["already_suppressed"] = len(groups["already"])
    result["not_found"] = len(groups["not_found"])
    action_ids, messages = [], []
    batches = chunks(groups["pending"], BATCH)
    for n, batch in enumerate(batches):
        if time.monotonic() - started > DEADLINE:
            left = sum(len(b) for b in batches[n:])
            result["failed"] += left
            messages.append(f"deadline reached, {left} changes not sent")
            break
        out = suppress_batch(fv, batch, comment, logger)
        if out["action_id"]:
            action_ids.append(out["action_id"])
        if out["ok"]:
            result["suppressed"] += len(batch)
        else:
            result["failed"] += len(batch)
            messages.append(out["message"])

    result["action_ids"] = ",".join(action_ids)
    result["message"] = " | ".join(messages)
    if result["failed"]:
        result["status"] = "partial" if result["suppressed"] else "failed"
    logger.info(f"result {result}")
    return Response(code=200, body=result)


@func.handler(method="POST", path="/suppress")
def on_post(request: Request, config: Union[Dict[str, Any], None], logger: Logger) -> Response:
    return suppress(request, config, logger)


if __name__ == "__main__":
    func.run()
