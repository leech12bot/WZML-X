"""Private browser file selection backed by the bot's own API."""
import asyncio
from contextlib import suppress
from pathlib import Path
from time import monotonic

from aiohttp import ClientError, ClientSession, ClientTimeout


class SelectionError(Exception):
    pass


def item(name, size=0, checked=True):
    return {"name": str(name), "size": int(size or 0), "checked": bool(checked)}


async def choose(uid, kind, items, *, cancelled=lambda: False):
    from bot.core.config_manager import Config
    from bot.core.tg_client import TgClient
    from pyrogram.enums import ParseMode
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    base = (Config.BASE_URL or "").rstrip("/")
    key = Config.WEB_ACCESS_PASSWORD or ""
    if not base:
        raise SelectionError("BASE_URL is not configured for the private selector.")
    if not items or len(items) > 5000 or uid <= 0:
        raise SelectionError("Choose between 1 and 5,000 files.")

    bot = TgClient.bot
    session = {}
    prompt = None
    async with ClientSession(timeout=ClientTimeout(total=12)) as http:
        async def call(action, body):
            async with http.post(f"{base}/api/selector/{action}", json=body,
                                 headers={"X-Access-Key": key}, allow_redirects=False) as response:
                if response.status == 410:
                    raise SelectionError("Selection expired. Start again.")
                if response.status != 200:
                    raise SelectionError(f"File selector unavailable ({response.status}).")
                return await response.json()

        try:
            created = await call("create", {"bot": bot.me.id, "owner": uid,
                                             "kind": kind, "items": items})
            session = {"id": created["id"], "secret": created["secret"]}
            end = monotonic() + min(created["ttl"], 600)
            url = f"{base}/select?id={created['id']}&token={created['launch']}"
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                "Open file selector", url=url)]])
            try:
                prompt = await bot.send_message(
                    uid, f"{kind} · {len(items)} files\nOpen this private selector within 10 minutes.\n"
                         f"First file: {items[0]['name'][:120]}", reply_markup=markup,
                    protect_content=True, disable_web_page_preview=True,
                    parse_mode=ParseMode.DISABLED,
                )
            except Exception as exc:
                raise SelectionError("Start the bot in private chat before selecting files.") from exc
            while monotonic() < end and not cancelled():
                await asyncio.sleep(2)
                try:
                    result = (await call("poll", session))["result"]
                except (ClientError, TimeoutError):
                    continue
                if result is None:
                    continue
                if not result or cancelled():
                    raise SelectionError("Selection cancelled.")
                if (not isinstance(result, list) or
                        not all(type(i) is int and 0 <= i < len(items) for i in result) or
                        len(set(result)) != len(result)):
                    raise SelectionError("Invalid selection.")
                return result
            raise SelectionError("Selection cancelled or timed out.")
        except SelectionError:
            raise
        except Exception as exc:
            from bot import LOGGER
            LOGGER.warning("Selector request failed: %s", type(exc).__name__)
            raise SelectionError("File selector unavailable. Try again.") from exc
        finally:
            if session:
                with suppress(Exception):
                    await call("close", session)
            if prompt:
                with suppress(Exception):
                    await prompt.delete()


async def select_for(listener, kind, items):
    return await choose(listener.user_id, kind, items,
                        cancelled=lambda: listener.is_cancelled)


async def select_gofile(listener, details):
    contents = details["contents"]
    indices = await select_for(listener, "GoFile", [
        item(f["filename"], f.get("size", 0)) for f in contents
    ])
    details["contents"] = [contents[i] for i in indices]
    details["total_size"] = sum(int(f.get("size", 0)) for f in details["contents"])
    return details["contents"]


async def select_gdrive(listener, drive, file_id):
    from bot.helper.ext_utils.bot_utils import sync_to_async
    files = await sync_to_async(drive.list_folder_files, file_id)
    if len(files) <= 1:
        return files
    indices = await select_for(listener, "Google Drive", [
        item(entry["path"], entry.get("size", 0)) for entry in files
    ])
    selected = [files[i] for i in indices]
    listener.gdrive_selected = {entry["id"] for entry in selected}
    listener.size = sum(int(entry.get("size", 0)) for entry in selected)
    return selected


def mega_files(api, root):
    files = []
    def visit(parent, folder):
        children = api.getChildren(parent)
        for index in range(children.size()):
            child = children.get(index)
            name = child.getName()
            if not name or name in (".", "..") or any(c in name for c in "/\\\0:"):
                raise SelectionError("Unsafe MEGA file name.")
            relative = folder / name
            if child.isFolder():
                visit(child, relative)
            else:
                files.append({"node": child, "path": relative.as_posix(),
                              "size": int(child.getSize() or 0)})
                if len(files) > 5000:
                    raise SelectionError("Choose a smaller MEGA folder.")
    visit(root, Path())
    return files


async def select_mega(listener, api, root):
    files = await asyncio.to_thread(mega_files, api, root)
    if len(files) <= 1:
        return files
    selected = await select_for(listener, "MEGA", [
        item(entry["path"], entry["size"]) for entry in files
    ])
    return [files[i] for i in selected]


def archive_files(root, task_dir):
    root, task_dir = Path(root), Path(task_dir)
    if not root.is_dir() or root.is_symlink() or not root.resolve().is_relative_to(task_dir.resolve()):
        raise SelectionError("Extraction failed or the output is outside this task.")
    result = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise SelectionError("Archive contains an unsafe link.")
        if path.is_file():
            result.append((path, path.stat().st_size))
    return result


async def select_archive(listener, root, task_dir):
    files = await asyncio.to_thread(archive_files, root, task_dir)
    if len(files) <= 1:
        return
    selected = set(await select_for(listener, "Archive", [
        item(path.relative_to(root).as_posix(), size) for path, size in files
    ]))
    for index, (path, _) in enumerate(files):
        if index not in selected:
            path.unlink()


async def apply_torrent(listener, gid, manager):
    if listener.is_qbit:
        api = manager.qbittorrent.torrents
        files = await api.files(gid)
        items = [item(f.name, f.size, f.priority != 0) for f in files]
        ids = [f.index for f in files]
    else:
        api = manager.aria2
        files = await api.getFiles(gid)
        base = (await api.getOption(gid))["dir"].rstrip("/") + "/"
        items = [item(f["path"].removeprefix(base) if f["path"].startswith(base)
                      else Path(f["path"]).name, f["length"], f["selected"] == "true")
                 for f in files]
        ids = [str(f["index"]) for f in files]
    selected = set(await select_for(listener, "Torrent", items))
    wanted = [fid for i, fid in enumerate(ids) if i in selected]
    if not wanted:
        raise SelectionError("Select at least one file.")
    if listener.is_qbit:
        excluded = [fid for i, fid in enumerate(ids) if i not in selected]
        if excluded:
            await api.file_prio(hash=gid, id=excluded, priority=0)
        await api.file_prio(hash=gid, id=wanted, priority=1)
        for _ in range(6):
            if {f.index for f in await api.files(gid) if f.priority} == set(wanted):
                return
            await asyncio.sleep(.5)
    elif await api.changeOption(gid, {"select-file": ",".join(wanted)}) == "OK":
        if {str(f["index"]) for f in await api.getFiles(gid)
                if f["selected"] == "true"} == set(wanted):
            return
    raise SelectionError("Torrent selection could not be verified.")


async def torrent_prompt(task, gid):
    from bot.core.torrent_manager import TorrentManager
    from bot.helper.telegram_helper.message_utils import send_message, send_status_message
    listener = task.listener
    if getattr(listener, "selecting_files", False):
        return False
    listener.selecting_files = True
    try:
        await apply_torrent(listener, gid, TorrentManager)
        if listener.is_cancelled:
            return False
        from bot.helper.ext_utils.task_manager import limit_checker
        if listener.is_qbit:
            files = await TorrentManager.qbittorrent.torrents.files(gid)
            listener.size = sum(f.size for f in files if f.priority)
        else:
            files = await TorrentManager.aria2.getFiles(gid)
            listener.size = sum(int(f['length']) for f in files if f['selected'] == 'true')
        if error := await limit_checker(listener):
            raise SelectionError(error)
        listener.files_selected = True
        if not task.queued:
            if listener.is_qbit:
                await TorrentManager.qbittorrent.torrents.start([gid])
            else:
                await TorrentManager.aria2.unpause(gid)
    except Exception as exc:
        if not listener.is_cancelled:
            await send_message(listener.message, str(exc) if isinstance(exc, SelectionError)
                               else "Could not apply torrent selection.")
            await task.cancel_task()
        return False
    finally:
        listener.selecting_files = False
    with suppress(Exception):
        await send_status_message(listener.message)
    return True
