"""Setup steps completed on each holder's current writer connection.

Shared by eager store initialization and lazy ledger repositories so a step runs
once on each writer, including a writer reopened after restore.
"""
import threading
import weakref
from typing import Any

completed_steps: weakref.WeakKeyDictionary[Any, tuple[Any, set[Any]]] = weakref.WeakKeyDictionary()
setup_lock = threading.Lock()
