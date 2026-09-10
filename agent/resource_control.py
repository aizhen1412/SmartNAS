"""Cooperative, user-scoped background pause; foreground requests stay usable."""
import threading

_condition = threading.Condition()
_paused = set()
_context = threading.local()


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
        while owner in _paused:
            if cancel and cancel.is_set():
                return
            _condition.wait(.25)
