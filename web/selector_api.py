"""Short-lived browser-authenticated selector API for WZML-X."""
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe
from time import time
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

TTL = 600
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff"}


def _valid(data):
    items = data.get("items")
    return (all(type(data.get(k)) is int and data[k] > 0 for k in ("bot", "owner"))
            and data.get("kind") in ("Torrent", "GoFile", "MEGA", "Google Drive", "Archive", "Merge", "Files")
            and isinstance(items, list) and 0 < len(items) <= 5000
            and all(isinstance(f, dict) and isinstance(f.get("name"), str)
                    and 0 < len(f["name"]) <= 1024 and type(f.get("size")) is int
                    and 0 <= f["size"] < 2**63 and type(f.get("checked")) is bool for f in items))


def register_selector(app, key):
    router = APIRouter()
    sessions = {}
    page = (Path(__file__).parent / "templates" / "selector.html").read_text(encoding="utf-8")

    def sweep():
        for sid, job in list(sessions.items()):
            if job["created"] + TTL <= time():
                del sessions[sid]

    @router.get("/select", response_class=HTMLResponse)
    async def selector_page():
        return HTMLResponse(page, headers=HEADERS)

    @router.post("/api/selector/{action}")
    async def selector_api(action: str, request: Request):
        if action not in {"create", "poll", "close", "open", "submit", "cancel"}:
            raise HTTPException(status_code=404)
        bot_call = action in {"create", "poll", "close"}
        if bot_call and (not key or not compare_digest(
                request.headers.get("X-Access-Key", "").encode(), str(key).encode())):
            raise HTTPException(status_code=403)
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            raise HTTPException(status_code=400)
        try:
            data = await request.json()
        except (ValueError, RecursionError):
            raise HTTPException(status_code=400) from None
        if not isinstance(data, dict):
            raise HTTPException(status_code=400)
        sweep()
        if action == "create":
            if not _valid(data):
                raise HTTPException(status_code=400)
            if len(sessions) >= 256:
                raise HTTPException(status_code=503)
            sid, secret = token_urlsafe(24), token_urlsafe(32)
            sessions[sid] = {k: data[k] for k in ("owner", "bot", "kind")}
            sessions[sid]["items"] = [{k: entry[k] for k in ("name", "size", "checked")}
                                       for entry in data["items"]]
            launch = token_urlsafe(32)
            sessions[sid].update(created=time(), secret=secret, launch=launch, result=None)
            return JSONResponse({"id": sid, "secret": secret, "launch": launch, "ttl": TTL}, headers=HEADERS)

        sid = data.get("id")
        job = sessions.get(sid) if isinstance(sid, str) else None
        if not job:
            raise HTTPException(status_code=410)
        if bot_call:
            if not compare_digest(str(data.get("secret")).encode(), job["secret"].encode()):
                raise HTTPException(status_code=403)
            if action == "close":
                del sessions[sid]
            return JSONResponse({"result": job["result"]}, headers=HEADERS)
        if not compare_digest(str(data.get("launch", "")).encode(), job["launch"].encode()):
            raise HTTPException(status_code=403)
        if job["result"] is not None:
            raise HTTPException(status_code=409)
        tab = data.get("tab")
        if not isinstance(tab, str) or not 32 <= len(tab) <= 64:
            raise HTTPException(status_code=400)
        if action == "open":
            if "tab" in job and job["tab"] != tab:
                raise HTTPException(status_code=409)
            job["tab"] = tab
            return JSONResponse({"items": job["items"], "kind": job["kind"],
                                 "remaining": int(job["created"] + TTL - time())}, headers=HEADERS)
        if job.get("tab") != tab:
            raise HTTPException(status_code=403)
        ids = data.get("ids")
        if action == "cancel":
            ids = []
        elif (not isinstance(ids, list) or not ids or len(ids) > len(job["items"])
              or not all(type(i) is int and 0 <= i < len(job["items"]) for i in ids)
              or len(set(ids)) != len(ids)):
            raise HTTPException(status_code=400)
        job["result"] = ids
        return JSONResponse({"ok": True}, headers=HEADERS)

    app.include_router(router)
