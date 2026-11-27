"""Closing the experience store while the background sedimentation thread is using it.

EvolutionStore.close() used to close the SQLite connection without the lock every
other method takes. A close that landed while the dream thread was running a
statement on the same connection crashed the interpreter with a native access
violation, which is how it showed up: the whole test process died.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.evolution.config import Settings
from linkeemem.evolution.pipeline import EvolutionService
from linkeemem.evolution.store import EvolutionStore


class _Memory:
    _profile = "shared"


class _ConfiguredLLM:
    """Configured, so the service starts its background thread; there is nothing to generate."""
    configured = True

    def complete(self, prompt, *, max_tokens=1500):
        raise AssertionError("the background thread has nothing to generate here")


def build_service(root: Path, service_class=EvolutionService) -> EvolutionService:
    settings = Settings(data_dir=root, llm_base_url="http://llm", llm_api_key="key", llm_model="m")
    service = service_class(EvolutionStore(root), _Memory(), _ConfiguredLLM(), settings)
    service.configure_dream({"intervalSeconds": 1})
    return service


def query_until_closed(store: EvolutionStore, started: threading.Event) -> None:
    while True:
        try:
            store.dream_timing()
        except sqlite3.ProgrammingError:
            return
        started.set()


class StoreCloseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_closing_under_a_running_query_raises_instead_of_crashing(self):
        for index in range(40):
            store = EvolutionStore(self.root / f"s{index}")
            started = threading.Event()
            reader = threading.Thread(target=query_until_closed, args=(store, started), daemon=True)
            reader.start()
            self.assertTrue(started.wait(5), "the reader never got a query in")
            store.close()
            reader.join(5)
            self.assertFalse(reader.is_alive(), "the reader kept going after the store was closed")

    def test_closing_twice_is_harmless_and_the_store_reports_it_closed(self):
        store = EvolutionStore(self.root / "twice")
        store.close()
        store.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            store.dream_timing()


class _ObservedService(EvolutionService):
    """Records how its background loop ended: "returned", or the exception it died with."""

    ended = None

    def _dream_loop(self) -> None:
        try:
            super()._dream_loop()
        except BaseException as exc:  # noqa: BLE001 - recorded, then raised as usual
            type(self).ended = exc
            raise
        type(self).ended = "returned"


class ServiceCloseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)

    def test_close_stops_the_background_thread(self):
        service = build_service(Path(self._tmp.name))
        service.start_dreaming()
        thread = service._dream_thread
        self.assertTrue(thread.is_alive())
        service.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(service._dream_stop.is_set())

    def test_the_loop_leaves_quietly_when_only_the_store_is_closed(self):
        # Many tests close evolution.store directly. The loop must then end on its own,
        # by returning, instead of dying with an exception or spinning on a closed store.
        service = build_service(Path(self._tmp.name), _ObservedService)
        service.start_dreaming()
        thread = service._dream_thread
        service._default_store.close()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(_ObservedService.ended, "returned")


if __name__ == "__main__":
    unittest.main()
