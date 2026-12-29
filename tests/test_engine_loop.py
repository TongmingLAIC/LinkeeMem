"""Tool calls reuse one event loop per thread instead of creating a new one for every call.

Every call used to run asyncio.run(), which builds a new event loop. On Windows a new loop needs
a pair of sockets on the loopback interface, and in about one out of ten thousand calls that
creation hung in accept() for good: the call never returned while handshakes kept succeeding.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.memory_port import EnginePlane, run_on_own_loop  # noqa: E402


def plane_with(engine):
    plane = EnginePlane.__new__(EnginePlane)
    plane._mcp = engine
    return plane


class EngineLoopTests(unittest.TestCase):
    def test_calls_from_one_thread_share_a_loop_and_threads_do_not_share(self):
        seen = []

        class Engine:
            async def execute(self, name, arguments):
                import threading

                await asyncio.sleep(0)
                # Keep the objects, not their ids: CPython reuses a thread's OS id
                # once the thread has exited, and id() of a freed loop can be reused
                # too, which made this assertion flaky when workers finished fast.
                seen.append((threading.current_thread(), asyncio.get_running_loop()))
                return {"name": name}

        plane = plane_with(Engine())
        self.assertEqual(plane.call("a", {}), {"name": "a"})
        self.assertEqual(plane.call("b", {}), {"name": "b"})
        self.assertEqual(len({loop for _thread, loop in seen}), 1)

        answers, errors = [], []

        def worker():
            try:
                answers.append(plane.call("t", {}))
            except Exception as exc:  # noqa: BLE001 - reported through the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(answers, [{"name": "t"}] * 3)
        # one loop for the main thread and one for each worker thread
        self.assertEqual(len({loop for _thread, loop in seen}), 4)
        self.assertEqual(len({thread for thread, _loop in seen}), 4)

    def test_an_exception_in_one_call_does_not_break_the_next(self):
        class Engine:
            async def execute(self, name, arguments):
                if name == "boom":
                    raise ValueError("bad")
                await asyncio.sleep(0)
                return {"value": 1}

        plane = plane_with(Engine())
        with self.assertRaises(ValueError):
            plane.call("boom", {})
        self.assertEqual(plane.call("fine", {}), {"value": 1})

    def test_the_caller_sees_its_own_settings_inside_the_engine(self):
        from linkeemem.memory_port import current_profile

        class Engine:
            async def execute(self, name, arguments):
                await asyncio.sleep(0)
                return {"profile": current_profile.get()}

        plane = plane_with(Engine())
        token = current_profile.set("team-a")
        try:
            self.assertEqual(plane.call("x", {}), {"profile": "team-a"})
        finally:
            current_profile.reset(token)
        self.assertIsNone(plane.call("x", {})["profile"])

    def test_run_on_own_loop_returns_values_and_propagates_errors(self):
        async def answer():
            await asyncio.sleep(0)
            return 42

        async def fail():
            raise KeyError("missing")

        self.assertEqual(run_on_own_loop(answer()), 42)
        with self.assertRaises(KeyError):
            run_on_own_loop(fail())
        self.assertEqual(run_on_own_loop(answer()), 42)


if __name__ == "__main__":
    unittest.main()
