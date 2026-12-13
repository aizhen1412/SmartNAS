"""One-use, session-bound file proposals. Only a separate UI decision can commit."""
import hashlib
import secrets
import threading
import time

import requests
from fastapi import HTTPException

from .config import NAS_CORE_API
from .core_client import fetch_all_user_files


def _core(token, method, endpoint, **params):
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(method, NAS_CORE_API + endpoint, params=params,
                                       headers={"Authorization": token}, timeout=12, allow_redirects=False)
    except requests.RequestException as exc:
        raise HTTPException(502, "网盘连接中断，请检查操作记录。") from exc
    if response.status_code != 200:
        if response.status_code == 409:
            raise HTTPException(409, "文件或目录已变更，或目标有同名文件。")
        raise HTTPException(502, "网盘请求失败，请刷新文件列表。")
    return response.json()


def activity(token, kind="", query="", offset=0):
    return _core(token, "GET", "/api/v1/activity", kind=kind, q=query[:200], offset=offset)


def directories(token):
    return {"/", *(folder["path"] for folder in _core(token, "GET", "/api/folders"))}


_pending = {}
_lock = threading.Lock()


def _session(token):
    return hashlib.sha256(token.encode()).digest()


def _prune(now):
    for key, item in list(_pending.items()):
        if item["expiry"] <= now:
            del _pending[key]


def discard_actions(token):
    with _lock:
        for key, item in list(_pending.items()):
            if item["session"] == _session(token):
                del _pending[key]


def _remember(token, **fields):
    key = secrets.token_urlsafe(24)
    with _lock:
        now = time.monotonic()
        _prune(now)
        if len(_pending) >= 128:
            del _pending[next(iter(_pending))]
        _pending[key] = dict(session=_session(token), expiry=now + 300, **fields)
    return key


def propose_folder(token, requested, current=None):
    if not isinstance(requested, str) or not requested.strip().strip("/"):
        raise ValueError("不能删除根目录。")
    name = requested.strip().rstrip("/")
    if any(part in {".", "..", ""} for part in name.lstrip("/").split("/")) or name.startswith("//"):
        raise ValueError("请指定网盘内的完整文件夹路径。")
    folders = directories(token) - {"/"}
    if name.startswith("/"):
        matches = [name] if name in folders else []
    else:
        local = (current or "/").rstrip("/") + "/" + name
        matches = [local] if local in folders else sorted(p for p in folders if p.endswith("/" + name))
    if not matches:
        raise ValueError("没有找到这个文件夹，请确认目录名称。")
    if len(matches) > 1:
        raise ValueError("有多个同名文件夹，请指定完整路径。" + "、".join(matches[:8]))
    path = matches[0]
    snapshot = _core(token, "GET", "/api/folders/trash", path=path)
    key = _remember(token, action="delete_folder", target=path, version=snapshot["version"])
    return {"id": key, "action": "delete_folder", "target": path, "fileCount": snapshot["files"],
            "folderCount": snapshot["folders"] - 1, "files": []}


def propose(token, action, files, target=None):
    if action not in {"move", "delete"} or not files:
        raise ValueError("缺少操作或文件")
    snapshots = [{k: f[k] for k in ("hash", "name", "directory", "uploadTime")} for f in files]
    create = False
    if action == "move":
        if not isinstance(target, str) or not target.strip():
            raise ValueError("请指定目标文件夹")
        relative = not target.strip().startswith("/")
        target = "/" + target.strip().strip("/")
        if ".." in target or "//" in target or "\\" in target or any(ord(c) < 32 for c in target):
            raise ValueError("目标目录无效")
        folders = directories(token)
        if relative and target not in folders:
            candidates = [p for p in folders if p.endswith(target)]
            if len(candidates) > 1:
                raise ValueError("有多个同名目录，请提供完整目标路径")
            if candidates:
                target = candidates[0]
        create = target not in folders
        if create and (target.rsplit("/", 1)[0] or "/") not in folders:
            raise ValueError("父目录不存在，请先选择已有的父目录")
        if any(f["directory"] == target for f in snapshots):
            raise ValueError("所选文件已有部分在目标目录，请排除后再提交")
    else:
        target = None
    key = _remember(token, files=snapshots, action=action, target=target, create=create)
    return {"id": key, "action": action, "target": target, "create": create,
            "files": [{"name": f["name"], "directory": f["directory"]} for f in snapshots]}


def decide(token, key, confirmed):
    with _lock:
        _prune(time.monotonic())
        item = _pending.get(key)
        if not item or item["session"] != _session(token):
            raise HTTPException(409, "操作已失效，请重新提出请求。")
        del _pending[key]
    if not confirmed:
        return {"message": "已取消，文件未改动。", "count": 0}
    if item["action"] == "delete_folder":
        result = _core(token, "POST", "/api/folders/trash", path=item["target"], version=item["version"])
        return {"message": f'已将 {item["target"]} 和其中的 {result["files"]} 个文件移入回收站。',
                "count": result["folders"] + result["files"], "removedFolder": item["target"]}
    current = {f["hash"]: f for f in fetch_all_user_files(token)}
    files, target = item["files"], item["target"]
    if any(any(current.get(f["hash"], {}).get(k) != v for k, v in f.items()) for f in files):
        raise HTTPException(409, "文件发生变化，已取消本次操作。请刷新后重试。")
    if target:
        names = [f["name"] for f in files]
        if len(set(names)) != len(names) or any(f["name"] in names and f["directory"] == target for f in current.values()):
            raise HTTPException(409, "目标目录将出现同名文件，请先重命名。")
        folders = directories(token)
        if target not in folders:
            if not item["create"] or (target.rsplit("/", 1)[0] or "/") not in folders:
                raise HTTPException(409, "目标目录已变更，请重新选择。")
            _core(token, "POST", "/api/folders", path=target)
    count = 0
    errors = []
    for f in files:
        try:
            params = dict(hash=f["hash"], ifUploaded=f["uploadTime"], ifName=f["name"], ifDir=f["directory"])
            if target:
                params["dir"] = target
            _core(token, "POST", "/api/move" if target else "/api/delete", **params)
            count += 1
        except HTTPException as exc:
            errors.append(f'{f["name"]}：{exc.detail}')
            break
    destination = f"移动到 {target}" if target else "移入回收站"
    message = f"已将 {count} 个文件{destination}。" if count else ""
    if errors:
        message += f"有 {len(files)-count} 个文件未确认完成，已停止操作。" + errors[0]
    return {"message": message, "count": count, "incomplete": bool(errors), "moved": bool(target and count)}
