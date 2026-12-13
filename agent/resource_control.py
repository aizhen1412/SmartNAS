"""Cooperative cancellation checkpoints for individual jobs and service shutdown."""
import threading

_context = threading.local()
_stopping = threading.Event()


class BackgroundCancelled(Exception):
    pass


def reset_background_shutdown():
    _stopping.clear()


def request_background_shutdown():
    _stopping.set()


def background_stopping():
    return _stopping.is_set()


def set_background_owner(owner=None, cancel=None):
    _context.owner = owner
    _context.cancel = cancel


def wait_background():
    cancel = getattr(_context, "cancel", None)
    if getattr(_context, "owner", None) is not None and (_stopping.is_set() or (cancel and cancel.is_set())):
        raise BackgroundCancelled("后台任务已取消或服务正在关闭")
