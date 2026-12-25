"""Persistent IMAP IDLE watcher for non-Gmail IMAP senders (Part B).

One IDLE connection (and daemon thread) is maintained per ``(sender_id, folder)``.
When the server sends an untagged ``EXISTS`` push, the worker exits IDLE,
triggers the unified fetch-and-process callback (which routes through
``reply_processor.apply_messages``), and re-enters IDLE.

Safety features:
  - Reissues IDLE at least every ``IMAP_IDLE_REFRESH_SECONDS`` (default 28 min,
    strictly below the RFC 2177 29-minute inactivity timeout).
  - Periodic keep-alive (``NOOP``) between IDLE cycles.
  - Automatic reconnect with exponential backoff on network/protocol failure.
  - Cleanly exposes live per-sender/folder active state so the polling safety
    net adapts between active cadence (~3 min) and fallback cadence (1-5 min).
"""

from __future__ import annotations

import imaplib
import logging
import re
import select
import socket
import ssl
import threading
import time
from typing import Any, Callable

from . import config, outreach

logger = logging.getLogger("email-automation.imap-idle")

IMAP_IDLE_SOCKET_TIMEOUT = 30
MAX_IDLE_REFRESH_SECONDS = 29 * 60  # RFC 2177 hard limit
_WAIT_SLICE_SECONDS = 1.0


def quote_mailbox(name: str) -> str:
    """Quotes a mailbox name for SELECT; imaplib does not do it for us."""
    if re.fullmatch(r"[A-Za-z0-9_./-]+", name):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _open_imap_client(sender: dict[str, Any]) -> imaplib.IMAP4:
    account = outreach.imap_config(sender)
    if not account["host"]:
        raise ConnectionError("IMAP host is not configured for this sender.")
    if not account["username"] or not account["password"]:
        raise PermissionError("IMAP username or password is not configured.")

    if account["security"] == "ssl":
        client: imaplib.IMAP4 = imaplib.IMAP4_SSL(
            account["host"], account["port"], timeout=IMAP_IDLE_SOCKET_TIMEOUT
        )
    else:
        client = imaplib.IMAP4(
            account["host"], account["port"], timeout=IMAP_IDLE_SOCKET_TIMEOUT
        )
        if account["security"] == "starttls":
            client.starttls()
    client.login(account["username"], account["password"])
    return client


def _server_supports_idle(client: Any) -> bool:
    caps = getattr(client, "capabilities", None)
    if not caps:
        try:
            _, data = client.capability()
            joined = b" ".join(item for item in (data or []) if isinstance(item, bytes))
            return b"IDLE" in joined.upper().split()
        except Exception:
            return False
    return any(
        (cap.decode("ascii", "ignore") if isinstance(cap, bytes) else str(cap)).upper()
        == "IDLE"
        for cap in caps
    )


def _send_idle(client: Any) -> bytes:
    """Sends ``<tag> IDLE`` and waits for the server's ``+ idling`` continuation."""
    tag = client._new_tag()
    client.send(tag + b" IDLE\r\n")
    while True:
        line = client.readline()
        if not line:
            raise ConnectionError("IMAP server closed connection while entering IDLE.")
        if line.startswith(b"+"):
            return tag
        if line.startswith(tag):
            raise imaplib.IMAP4.error(f"IMAP server rejected IDLE: {line.decode('utf-8', 'replace').strip()}")


def _send_done(client: Any, tag: bytes) -> None:
    """Exits IDLE cleanly with ``DONE`` and consumes lines until the tagged response."""
    client.send(b"DONE\r\n")
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        line = client.readline()
        if not line:
            raise ConnectionError("IMAP server closed connection on DONE.")
        if line.startswith(tag):
            return
    raise ConnectionError("IMAP server did not acknowledge DONE in time.")


def _wait_for_exists(
    client: Any,
    stop_event: threading.Event,
    refresh_seconds: float,
    *,
    poll_slice: float = _WAIT_SLICE_SECONDS,
) -> str:
    """Blocks inside IDLE until EXISTS arrives, refresh elapses, or stop is set.

    Returns one of ``"exists"``, ``"timeout"``, ``"stop"``, or ``"eof"``.
    """
    sock = client.socket() if hasattr(client, "socket") else None
    deadline = time.monotonic() + min(refresh_seconds, MAX_IDLE_REFRESH_SECONDS)
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        wait_for = min(remaining, poll_slice)
        if sock is None:
            # Test double without a real OS socket: call readline() directly.
            line = client.readline()
            if not line:
                return "eof"
            upper = line.upper()
            if b"EXISTS" in upper or b"RECENT" in upper:
                return "exists"
            continue
        try:
            readable, _, _ = select.select([sock], [], [], wait_for)
        except (OSError, ValueError):
            return "eof"
        if not readable:
            continue
        line = client.readline()
        if not line:
            return "eof"
        upper = line.upper()
        if b"EXISTS" in upper or b"RECENT" in upper:
            return "exists"
        if b"BYE" in upper:
            return "eof"
    return "stop"


def _close_quietly(client: Any) -> None:
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass
    try:
        client.logout()
    except Exception:
        pass


class ImapIdleWorker:
    """Maintains a single persistent IMAP IDLE session for one ``(sender_id, folder)``."""

    def __init__(
        self,
        sender_id: str,
        folder: str,
        *,
        sender_loader: Callable[[str], dict[str, Any] | None],
        on_new_mail: Callable[[str, str], Any],
        connection_factory: Callable[[dict[str, Any]], Any] = _open_imap_client,
        refresh_seconds: float | None = None,
        backoff_min: float | None = None,
        backoff_max: float | None = None,
        status_callback: Callable[[str, str, bool, str | None], None] | None = None,
    ) -> None:
        self.sender_id = sender_id
        self.folder = folder
        self._sender_loader = sender_loader
        self._on_new_mail = on_new_mail
        self._connection_factory = connection_factory
        self.refresh_seconds = min(
            float(
                config.IMAP_IDLE_REFRESH_SECONDS
                if refresh_seconds is None
                else refresh_seconds
            ),
            MAX_IDLE_REFRESH_SECONDS,
        )
        self.backoff_min = float(
            config.IMAP_IDLE_BACKOFF_MIN_SECONDS if backoff_min is None else backoff_min
        )
        self.backoff_max = float(
            config.IMAP_IDLE_BACKOFF_MAX_SECONDS if backoff_max is None else backoff_max
        )
        self._status_callback = status_callback
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.active = False
        self.last_error: str | None = None
        self.idle_reissues = 0
        self.exists_events = 0

    def _set_active(self, active: bool, error: str | None = None) -> None:
        self.active = active
        self.last_error = error
        if self._status_callback:
            self._status_callback(self.sender_id, self.folder, active, error)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self.run_forever,
            name=f"imap-idle-{self.sender_id}-{self.folder}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self._set_active(False, self.last_error)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def run_session(self, client: Any) -> str:
        """Runs IDLE cycles on an already-connected client until stop or drop.

        Returns the termination reason (``"stop"``, ``"eof"``, ``"unsupported"``).
        """
        status, _ = client.select(quote_mailbox(self.folder), readonly=True)
        if status != "OK":
            raise imaplib.IMAP4.error(f"Could not SELECT folder {self.folder!r}.")
        if not _server_supports_idle(client):
            logger.warning(
                "IMAP server for sender %s (%s) does not advertise IDLE; falling back to polling",
                self.sender_id,
                self.folder,
            )
            self._set_active(False, "IMAP server does not advertise IDLE capability.")
            return "unsupported"

        self._set_active(True, None)
        logger.info("IMAP IDLE active for sender %s folder %s", self.sender_id, self.folder)
        while not self._stop.is_set():
            tag = _send_idle(client)
            self.idle_reissues += 1
            reason = _wait_for_exists(client, self._stop, self.refresh_seconds)
            if reason == "eof":
                return "eof"
            _send_done(client, tag)
            if reason == "stop":
                return "stop"
            if reason == "exists":
                self.exists_events += 1
                logger.info(
                    "IMAP IDLE push (EXISTS) for sender %s folder %s; fetching new messages",
                    self.sender_id,
                    self.folder,
                )
                try:
                    self._on_new_mail(self.sender_id, self.folder)
                except Exception:
                    logger.exception(
                        "Failed processing IDLE mail for sender %s folder %s",
                        self.sender_id,
                        self.folder,
                    )
            else:
                # Refresh timeout (<= 29 min): issue keep-alive NOOP before re-entering IDLE.
                try:
                    client.noop()
                except Exception:
                    return "eof"
        return "stop"

    def run_forever(self) -> None:
        backoff = self.backoff_min
        while not self._stop.is_set():
            client = None
            try:
                sender = self._sender_loader(self.sender_id)
                if not sender or not sender.get("imap_enabled"):
                    self._set_active(False, None)
                    return
                account = outreach.decrypt_sender_account(dict(sender))
                client = self._connection_factory(account)
                outcome = self.run_session(client)
                if outcome == "stop":
                    return
                if outcome == "unsupported":
                    # Back off heavily instead of reconnecting in a tight loop.
                    if self._stop.wait(self.backoff_max):
                        return
                    continue
                # Clean session drop: reconnect after the minimum backoff, not in a tight loop.
                backoff = self.backoff_min
                self._set_active(False, "IMAP connection dropped; reconnecting.")
                if self._stop.wait(backoff):
                    return
            except (
                imaplib.IMAP4.error,
                OSError,
                ssl.SSLError,
                socket.timeout,
                ConnectionError,
                PermissionError,
            ) as error:
                message = str(error) or error.__class__.__name__
                self._set_active(False, message)
                logger.warning(
                    "IMAP IDLE error for sender %s (%s); reconnecting in %.1fs: %s",
                    self.sender_id,
                    self.folder,
                    backoff,
                    message,
                )
                if self._stop.wait(backoff):
                    return
                backoff = min(self.backoff_max, backoff * 2)
            except Exception as error:
                message = f"Unexpected IMAP IDLE error: {error.__class__.__name__}"
                self._set_active(False, message)
                logger.exception(
                    "Unexpected IMAP IDLE error for sender %s (%s); reconnecting in %.1fs",
                    self.sender_id,
                    self.folder,
                    backoff,
                )
                if self._stop.wait(backoff):
                    return
                backoff = min(self.backoff_max, backoff * 2)
            finally:
                _close_quietly(client)
        self._set_active(False, self.last_error)


class ImapIdleManager:
    """Supervises one ``ImapIdleWorker`` per non-Gmail IMAP sender mailbox/folder."""

    def __init__(
        self,
        *,
        on_new_mail: Callable[[str, str], Any],
        sender_loader: Callable[[str], dict[str, Any] | None],
        connection_factory: Callable[[dict[str, Any]], Any] = _open_imap_client,
    ) -> None:
        self._on_new_mail = on_new_mail
        self._sender_loader = sender_loader
        self._connection_factory = connection_factory
        self._lock = threading.Lock()
        self._workers: dict[tuple[str, str], ImapIdleWorker] = {}
        self._status: dict[tuple[str, str], dict[str, Any]] = {}

    def _on_status(
        self, sender_id: str, folder: str, active: bool, error: str | None
    ) -> None:
        with self._lock:
            self._status[(sender_id, folder)] = {
                "active": active,
                "error": error,
                "updated_at": outreach._iso(),
            }

    def is_active(self, sender_id: str, folder: str | None = None) -> bool:
        with self._lock:
            if folder is not None:
                entry = self._status.get((sender_id, folder))
                return bool(entry and entry.get("active"))
            entries = [
                val
                for (sid, _), val in self._status.items()
                if sid == sender_id
            ]
            return bool(entries) and all(entry.get("active") for entry in entries)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                f"{sid}:{folder}": dict(info)
                for (sid, folder), info in self._status.items()
            }

    def _folders_for_sender(self, sender: dict[str, Any]) -> list[str]:
        configured = sender.get("imap_folders")
        if isinstance(configured, list) and configured:
            return [str(f).strip() for f in configured if str(f).strip()]
        return list(config.IMAP_IDLE_FOLDERS)

    def reconcile(self, senders: list[dict[str, Any]]) -> None:
        """Starts workers for newly enabled non-Gmail IMAP senders and stops removed ones."""
        if not config.IMAP_IDLE_ENABLED:
            self.stop_all()
            return
        desired: set[tuple[str, str]] = set()
        for sender in senders:
            if not sender.get("imap_enabled"):
                continue
            provider = str(sender.get("provider") or "").strip().lower()
            if provider == "gmail":
                # Gmail senders use API push (Part A) rather than IMAP IDLE.
                continue
            sender_id = str(sender.get("id") or "")
            if not sender_id:
                continue
            for folder in self._folders_for_sender(sender):
                desired.add((sender_id, folder))

        with self._lock:
            to_stop = [
                self._workers.pop(key)
                for key in list(self._workers.keys())
                if key not in desired
            ]
            for key in list(self._status.keys()):
                if key not in desired:
                    self._status.pop(key, None)
            to_start: list[ImapIdleWorker] = []
            for key in desired:
                existing = self._workers.get(key)
                if existing and existing.is_alive():
                    continue
                sender_id, folder = key
                worker = ImapIdleWorker(
                    sender_id,
                    folder,
                    sender_loader=self._sender_loader,
                    on_new_mail=self._on_new_mail,
                    connection_factory=self._connection_factory,
                    status_callback=self._on_status,
                )
                self._workers[key] = worker
                to_start.append(worker)

        for worker in to_stop:
            worker.stop()
        with self._lock:
            # stop() reports inactive; drop that entry so a removed folder cannot
            # keep is_active() false for the sender's remaining workers.
            for worker in to_stop:
                self._status.pop((worker.sender_id, worker.folder), None)
        for worker in to_start:
            worker.start()

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()
        with self._lock:
            self._status.clear()
