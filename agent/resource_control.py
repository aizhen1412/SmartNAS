"""Cooperative, user-scoped background pause; foreground requests stay usable."""
import threading

_condition = threading.Condition()
_paused = set()
_context = threading.local()
_stopping = False


class BackgroundCancelled(Exception):
    pass


def reset_background_shutdown():
    global _stopping
    with _condition:
        _stopping = False
        _paused.clear()


def request_background_shutdown():
    global _stopping
    with _condition:
        _stopping = True
        _condition.notify_all()


def background_stopping():
    with _condition:
        return _stopping


def set_background_owner(owner=None, cancel=None):
    _context.owner = owner
    _context.cancel = cancel


def background_status(owner):
    with _condition:
        return {"paused": owner in _paused}


def set_background_paused(owner, paused):
    with _condition:
        if paused:
            _paused.add(owner)
        else:
            _paused.discard(owner)
        _condition.notify_all()
        return {"paused": owner in _paused}


def wait_background():
    owner = getattr(_context, "owner", None)
    cancel = getattr(_context, "cancel", None)
    with _condition:
        while owner is not None:
            if _stopping or (cancel and cancel.is_set()):
                raise BackgroundCancelled("后台任务已取消或服务正在关闭")
            if owner not in _paused:
                return
            _condition.wait(.25)
