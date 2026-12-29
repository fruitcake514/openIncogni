"""Bridge between the web app and the vendored f*ck_data_brokers engine.

Each identity is an ordinary engine home folder (``data/identities/<id>/``) holding ``state.json``,
``outbox/`` and ``mail.json``.  The engine reads that folder through a ContextVar override, so several
identities can be worked on in one process without touching the engine's command-line behaviour.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterator

from flask import current_app

from .vendor.fuck_data_brokers import coverage, errors as engine_errors, registry, replies as engine_replies, roster, storage

IDENTITY_ID_RE = re.compile(r'^[a-f0-9]{8,32}$')
REF_RE = re.compile(r'^req-[0-9a-f]{8}$')

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


class EngineUnavailable(RuntimeError):
    """The identity's state file cannot be read (for example, it is damaged)."""


def valid_identity_id(identity_id: str) -> bool:
    return bool(identity_id and IDENTITY_ID_RE.fullmatch(str(identity_id)))


def valid_ref(ref: str) -> bool:
    return bool(ref and REF_RE.fullmatch(str(ref)))


def identity_lock(identity_id: str) -> threading.RLock:
    with _locks_guard:
        lock = _locks.get(identity_id)
        if lock is None:
            lock = threading.RLock()
            _locks[identity_id] = lock
        return lock


def identities_root() -> Path:
    root = Path(current_app.config['IDENTITIES_DIR'])
    root.mkdir(parents=True, exist_ok=True)
    return root


def identity_dir(identity_id: str) -> Path:
    if not valid_identity_id(identity_id):
        raise ValueError('Invalid identity id')
    path = identities_root() / identity_id
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def outbox_dir(identity_id: str) -> Path:
    path = identity_dir(identity_id) / 'outbox'
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


@contextlib.contextmanager
def engine_home(home: Path) -> Iterator[Path]:
    """Point the vendored engine at one identity's home for the current context/thread only."""
    token = storage.HOME_OVERRIDE.set(Path(home))
    try:
        yield home
    finally:
        storage.HOME_OVERRIDE.reset(token)


@contextlib.contextmanager
def engine_transaction(identity_id: str, *, commit_on_error: bool = False) -> Iterator[dict[str, Any]]:
    """Lock the identity, load its state, and save it when the block finishes.

    With ``commit_on_error`` changes made before an exception (for example replies already read from a
    mailbox) are still saved; the exception is re-raised afterwards.
    """
    with identity_lock(identity_id):
        home = identity_dir(identity_id)
        with engine_home(home):
            try:
                state = storage.load()
            except engine_errors.Oops as problem:
                raise EngineUnavailable(str(problem)) from problem
            try:
                yield state
            except BaseException:
                if commit_on_error:
                    with contextlib.suppress(Exception):
                        storage.save(state)
                raise
            storage.save(state)


def read_state(identity_id: str) -> dict[str, Any]:
    """Read state without taking the write lock: saves replace the file atomically, so this is safe."""
    home = identity_dir(identity_id)
    with engine_home(home):
        try:
            return storage.load()
        except engine_errors.Oops as problem:
            raise EngineUnavailable(str(problem)) from problem


def try_read_state(identity_id: str) -> tuple[dict[str, Any] | None, str]:
    try:
        return read_state(identity_id), ''
    except EngineUnavailable as problem:
        return None, str(problem)
    except Exception as problem:  # a damaged folder must not take the dashboard down
        return None, str(problem) or type(problem).__name__


def empty_state() -> dict[str, Any]:
    return {'profile': None, 'brokers': {}, 'requests': {}}


def user_message(problem: BaseException) -> str:
    """A message safe and useful to show to the person."""
    if isinstance(problem, (engine_errors.Oops, EngineUnavailable)):
        return str(problem)
    text = str(problem) or type(problem).__name__
    return text[:400]


# --- Broker list ---------------------------------------------------------------------------

def load_shipped_brokers(state: dict[str, Any]) -> dict[str, Any]:
    """Populate an identity from the list bundled with the engine, without any network call.

    ``roster.load_brokers`` fetches the California registry live.  Doing that on identity creation could
    block for up to a minute, so creation uses this offline snapshot and the "refresh registry" job can
    pull the live registry later.  The resulting state is identical to what the engine produces offline.
    """
    shipped_file = registry.BUNDLED_LIST
    shipped = json.loads(shipped_file.read_text(encoding='utf-8')) if shipped_file.exists() else {}
    data, problems = registry.gather(
        shipped,
        fetcher=lambda url, known: (None, known or {}),
        conditional=False,
    )
    found = registry.usable(data['brokers'])
    if not found:
        return {'in_registry': 0, 'new': 0, 'with_email': 0, 'problems': problems}
    found.update(coverage.market_sellers())
    taken = roster.take(state, found)
    return {**taken, 'problems': problems}


def ensure_brokers(state: dict[str, Any]) -> None:
    """An identity should always have the bundled list. Only fills an empty list (no network)."""
    if not state.get('brokers') or not any(not key.startswith('me-') for key in state['brokers']):
        load_shipped_brokers(state)


# --- Mail settings on disk (the engine reads mail.json; passwords are passed explicitly) ----

def write_mail_json(identity_id: str, settings: dict[str, Any] | None) -> None:
    """Write the non-secret half of the mailbox configuration where the engine expects it."""
    home = identity_dir(identity_id)
    path = home / 'mail.json'
    if not settings:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    payload = {
        'email': settings['email'],
        'transport': 'smtp',
        'remember': False,
        'SMTP': {
            'server': settings['smtp_host'] + ':' + str(settings['smtp_port']),
            'security': settings['smtp_security'],
            'user': settings['smtp_user'],
        },
        'IMAP': {
            'server': settings['imap_host'] + ':' + str(settings['imap_port']),
            'security': settings['imap_security'],
            'user': settings['imap_user'],
        },
    }
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def read_mail_json(identity_id: str) -> dict[str, Any] | None:
    path = identity_dir(identity_id) / 'mail.json'
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


# --- Capturing reply text when the engine reads a mailbox --------------------------------
# inbound.read_message reads each message itself and calls replies.read_reply(state, ref, text, ...)
# without returning the text.  AI triage needs that text for replies the engine calls "unclear".
# A thread-local sink wrapped around read_reply records the exact text the engine classified, for
# the current thread only, without changing any engine return shape.

_capture = threading.local()
_original_read_reply = engine_replies.read_reply


def _read_reply_with_capture(state, ref, text, automatic=False, sender=''):
    result = _original_read_reply(state, ref, text, automatic=automatic, sender=sender)
    sink = getattr(_capture, 'sink', None)
    if sink is not None:
        sink.append({'ref': result.get('ref') or ref, 'text': text, 'sender': sender, 'automatic': automatic, 'result': result})
    return result


engine_replies.read_reply = _read_reply_with_capture


@contextlib.contextmanager
def capture_replies() -> Iterator[list[dict[str, Any]]]:
    """Collect (ref, text, sender, result) for every reply the engine reads on this thread inside the block."""
    previous = getattr(_capture, 'sink', None)
    sink: list[dict[str, Any]] = []
    _capture.sink = sink
    try:
        yield sink
    finally:
        _capture.sink = previous
