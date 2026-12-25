
import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from pymumble_py3.errors import UnknownCallbackError
from pymumble_py3.pymumble_constants import (
    PYMUMBLE_CLBK_ACLRECEIVED,
    PYMUMBLE_CLBK_CHANNELCREATED,
    PYMUMBLE_CLBK_CHANNELREMOVED,
    PYMUMBLE_CLBK_CHANNELUPDATED,
    PYMUMBLE_CLBK_CONNECTED,
    PYMUMBLE_CLBK_CONTEXTACTIONRECEIVED,
    PYMUMBLE_CLBK_DISCONNECTED,
    PYMUMBLE_CLBK_PERMISSIONDENIED,
    PYMUMBLE_CLBK_PERMISSIONQUERY,
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
    PYMUMBLE_CLBK_USERCREATED,
    PYMUMBLE_CLBK_USERREMOVED,
    PYMUMBLE_CLBK_USERUPDATED,
)

log = logging.getLogger("PyMumble")
TEXT_CALLBACK_WORKERS = 2
TEXT_CALLBACK_QUEUE_SIZE = 64


class CallBacks(dict):
    """
    Define the callbacks that can be registered by the application.
    Multiple functions can be assigned to a callback using "add_callback"

    The call is done from within the pymumble loop thread, it's important to
    keep processing short to avoid delays on audio transmission
    """
    def __init__(self) -> None:
        super().__init__()
        self._text_queue: queue.Queue[
            tuple[Callable[..., Any], tuple[Any, ...]] | None
        ] = queue.Queue(maxsize=TEXT_CALLBACK_QUEUE_SIZE)
        self._text_workers: list[threading.Thread] = []
        self._text_worker_lock = threading.Lock()
        self._text_workers_started = False
        self._text_shutdown = False
        self._text_drop_logged = False
        self.update({
            PYMUMBLE_CLBK_CONNECTED: None,  # Connection succeeded
            PYMUMBLE_CLBK_DISCONNECTED: None,  # Connection as been dropped
            PYMUMBLE_CLBK_CHANNELCREATED: None,  # send the created channel object as parameter
            PYMUMBLE_CLBK_CHANNELUPDATED: None,  # send the updated channel object and a dict with all the modified fields as parameter
            PYMUMBLE_CLBK_CHANNELREMOVED: None,  # send the removed channel object as parameter
            PYMUMBLE_CLBK_USERCREATED: None,  # send the added user object as parameter
            PYMUMBLE_CLBK_USERUPDATED: None,  # send the updated user object and a dict with all the modified fields as parameter
            PYMUMBLE_CLBK_USERREMOVED: None,  # send the removed user object and the mumble message as parameter
            PYMUMBLE_CLBK_SOUNDRECEIVED: None,  # send the user object that received the sound and the SoundChunk object itself
            PYMUMBLE_CLBK_TEXTMESSAGERECEIVED: None,  # Send the received message
            PYMUMBLE_CLBK_CONTEXTACTIONRECEIVED: None,  # Send the contextaction message
            PYMUMBLE_CLBK_ACLRECEIVED: None, # Send the received ACL permissions object
            PYMUMBLE_CLBK_PERMISSIONDENIED: None, # Permission Denied for some action, send information
            PYMUMBLE_CLBK_PERMISSIONQUERY: None
        })

    def set_callback(self, callback: str, dest: Callable[..., Any]) -> None:
        """Define the function to call for a specific callback.  Suppress any existing callback function"""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        self[callback] = [dest]

    def add_callback(self, callback: str, dest: Callable[..., Any]) -> None:
        """Add the function to call for a specific callback."""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        if self[callback] is None:
            self[callback] = []
        self[callback].append(dest)

    def get_callback(self, callback: str) -> list[Callable[..., Any]] | None:
        """Get the functions assigned to a callback as a list. Return None if no callback defined"""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        return self[callback]

    def remove_callback(self, callback: str, dest: Callable[..., Any]) -> None:
        """Remove a specific function from a specific callback.  Function object must be the one added before."""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        if self[callback] is None or dest not in self[callback]:
            raise UnknownCallbackError(f"Function not registered for callback \"{callback}\".")

        self[callback].remove(dest)
        if len(self[callback]) == 0:
            self[callback] = None

    def reset_callback(self, callback: str) -> None:
        """remove functions for a defined callback"""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        self[callback] = None

    def _ensure_text_workers(self) -> None:
        with self._text_worker_lock:
            if self._text_shutdown:
                return
            if self._text_workers_started:
                return
            self._text_workers_started = True
            for index in range(TEXT_CALLBACK_WORKERS):
                worker = threading.Thread(
                    target=self._text_worker,
                    name=f"pymumble-text-{index}",
                    daemon=True,
                )
                self._text_workers.append(worker)
                worker.start()

    def _text_worker(self) -> None:
        while True:
            work = self._text_queue.get()
            try:
                if work is None:
                    return
                func, parameters = work
                try:
                    func(*parameters)
                except Exception:
                    # A bad command must not kill the bounded worker pool.
                    log.exception("text callback failed")
            finally:
                self._text_queue.task_done()

    def _submit_text_callback(
        self, func: Callable[..., Any], parameters: tuple[Any, ...]
    ) -> None:
        if self._text_shutdown:
            return
        self._ensure_text_workers()
        if self._text_shutdown:
            return
        try:
            self._text_queue.put_nowait((func, parameters))
        except queue.Full:
            # Never block the pymumble control/audio thread on a flood.  Log
            # the first drop; subsequent drops are still bounded by the queue.
            if not self._text_drop_logged:
                self._text_drop_logged = True
                log.warning("text callback queue full; dropping excess messages")

    def call_callback(self, callback: str, *pos_parameters: Any) -> None:
        """Call all the registered function for a specific callback."""
        if callback not in self:
            raise UnknownCallbackError(f"Callback \"{callback}\" does not exists.")

        if self[callback]:
            for func in self[callback]:
                if callback == PYMUMBLE_CLBK_TEXTMESSAGERECEIVED:
                    self._submit_text_callback(func, pos_parameters)
                else:
                    func(*pos_parameters)

    def shutdown(self) -> None:
        """Stop workers without blocking indefinitely on a full queue."""
        with self._text_worker_lock:
            self._text_shutdown = True
            workers = list(self._text_workers)
            self._text_workers = []
            self._text_workers_started = False
        for _ in workers:
            try:
                self._text_queue.put_nowait(None)
            except queue.Full:
                break
        for worker in workers:
            worker.join(timeout=1.0)

    def __call__(self, callback: str, *pos_parameters: Any) -> None:
        """shortcut to be able to call the dict element as a function"""
        self.call_callback(callback, *pos_parameters)

    def get_callbacks_list(self) -> list[str]:
        """Get a list of all callbacks"""
        return list(self.keys())
