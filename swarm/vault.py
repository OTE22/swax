"""API keys in the operating system's own store: Windows Credential Manager, Mac Keychain, Linux Secret Service.

    vault.put("openrouter", key)     vault.get("openrouter")     vault.drop("openrouter")

Nothing here writes a key to a file, a log or an error message. A PC without such a store (a server, a container) gets
VaultError, and swax says how to use an environment variable instead.
"""

from __future__ import annotations

import hashlib
import sys
import threading

from swarm import paths as _paths

_lock = threading.Lock()
_store = None


class VaultError(RuntimeError):
    pass


def _open():
    """The store of this system. Picked directly: letting keyring look for one takes longer, and could find an unsafe one."""
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                try:
                    if sys.platform == "win32":
                        from keyring.backends.Windows import WinVaultKeyring as Store
                    elif sys.platform == "darwin":
                        from keyring.backends.macOS import Keyring as Store
                    else:
                        from keyring.backends.SecretService import Keyring as Store
                    Store.priority                              # raises if it can't work here
                    _store = Store()
                except Exception:
                    raise VaultError("This computer has no safe store for keys, so swax does not save them. "
                                     "Set the key as an environment variable instead.") from None
    return _store


def _place() -> str:
    """One set of keys for each swax folder, so another SWAX_HOME never sees or changes the keys of this one."""
    home = _paths.swax_home()
    if home == _paths.default_home():
        return "swax"
    return "swax-" + hashlib.sha256(str(home).encode("utf-8")).hexdigest()[:12]


def name() -> str:
    """What people call it."""
    return {"win32": "Windows Credential Manager", "darwin": "the Mac's Keychain"}.get(sys.platform, "the computer's key store")


def available() -> bool:
    try:
        _open()
        return True
    except VaultError:
        return False


def _do(what: str, name: str, *args):
    store = _open()
    try:
        return getattr(store, what)(_place(), name, *args)
    except Exception as exc:                    # `from None`, and only its kind: the details could hold the key
        raise VaultError(f"The key store of this computer did not answer ({type(exc).__name__}).") from None


def get(name: str) -> str:
    return _do("get_password", name) or ""


def put(name: str, key: str) -> None:
    """Save a key, and read it back: a store that lost it must not go unnoticed."""
    _do("set_password", name, key)
    if get(name) != key:
        raise VaultError("The key store of this computer did not keep the key.")


def drop(name: str) -> None:
    if get(name):
        _do("delete_password", name)
