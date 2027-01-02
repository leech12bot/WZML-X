"""Short-lived Telegram-authenticated selector API for the WZML-X WebApp."""
import base64
import json
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe
from time import time
from urllib.parse import parse_qsl

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

TELEGRAM = Ed25519PublicKey.from_public_bytes(bytes.fromhex(
    "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"
))
TTL = 600
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff"}


def _authenticate(raw, session):
    try:
        pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=32)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        signature = base64.b64decode(fields.pop("signature") + "==", altchars=b"-_")
        fields.pop("hash", None)
        signed = f"{session['bot']}:WebAppData\n" + "\n".join(
            f"{key}={fields[key]}" for key in sorted(fields))
        TELEGRAM.verify(signature, signed.encode())
        issued = int(fields["auth_date"])
        if not session["created"] - 30 <= issued <= time() + 30:
            raise ValueError
        if json.loads(fields["user"])["id"] != session["owner"]:
            raise ValueError
        return signature
    except (InvalidSignature, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise HTTPException(status_code=403) from None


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
            sessions[sid].update(created=time(), secret=secret, result=None)
            return JSONResponse({"id": sid, "secret": secret, "ttl": TTL}, headers=HEADERS)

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
        signature = _authenticate(data.get("auth", ""), job)
        if job["result"] is not None:
            raise HTTPException(status_code=409)
        tab = data.get("tab")
        if not isinstance(tab, str) or not 32 <= len(tab) <= 64:
            raise HTTPException(status_code=400)
        if action == "open":
            if "signature" in job and (job["signature"] != signature or job["tab"] != tab):
                raise HTTPException(status_code=409)
            job["signature"], job["tab"] = signature, tab
            return JSONResponse({"items": job["items"], "kind": job["kind"],
                                 "remaining": int(job["created"] + TTL - time())}, headers=HEADERS)
        if job.get("signature") != signature or job.get("tab") != tab:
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
