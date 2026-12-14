import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandfab import config
from sandfab.terminal.pty import PtySession, _job_env, _parse_state


class JobEnvironmentTest(unittest.TestCase):
    def test_home_comes_from_container_environment(self):
        with patch.dict(os.environ, {"HOME": "/home/sandfab"}):
            env = _job_env("/tmp/job")

        self.assertEqual(env["HOME"], "/home/sandfab")

    def test_legacy_handoff_variables_removed(self):
        env = _job_env("/tmp/job", {"RESULT": "/tmp/job/result.md"})

        self.assertEqual(env["RESULT"], "/tmp/job/result.md")
        for legacy in ("PREV", "CONTEXT", "CONTEXT_RAW", "CONTEXT_DIR"):
            self.assertNotIn(legacy, env)


class StateParserTest(unittest.TestCase):
    def test_plain_comm(self):
        self.assertEqual(_parse_state("1234 (bash) R 1 0 0 0"), "R")

    def test_comm_with_space_and_paren(self):
        # comm contains both a space and a ')'; a naive line.split()[2] would
        # read ')' as the state, the exact bug rpartition(')') avoids.
        line = "4242 (weird ) name) S 1 0 0 0"
        naive = line.split()[2]
        self.assertEqual(naive, ")")
        self.assertEqual(_parse_state(line), "S")

    def test_comm_ending_with_paren(self):
        self.assertEqual(_parse_state("9 (proc)name) D 1 0"), "D")


class BackpressureTest(unittest.TestCase):
    def _session(self):
        # No spawn: exercise fan-out directly against the subscriber set.
        return PtySession(["true"], "/tmp/x-data", "/tmp/x-ctrl")

    def test_over_byte_subscriber_dropped_others_intact(self):
        session = self._session()
        slow = session.subscribe()
        fast = session.subscribe()
        slow.bytes = config.QUEUE_MAX_BYTES  # next chunk overflows the budget

        session._fan_out(b"payload")

        self.assertTrue(slow.overflowed)
        self.assertEqual(slow.close_code, 4408)
        self.assertNotIn(slow, session._subscribers)
        self.assertTrue(slow.closed.is_set())

        # The healthy subscriber received the chunk and is untouched.
        self.assertIn(fast, session._subscribers)
        self.assertFalse(fast.overflowed)
        self.assertEqual(fast.queue.get_nowait(), b"payload")

    def test_full_queue_subscriber_dropped(self):
        session = self._session()
        full = session.subscribe()
        for _ in range(config.QUEUE_MAX_CHUNKS):
            full.queue.put_nowait(b"x")
        self.assertTrue(full.queue.full())

        session._fan_out(b"more")

        self.assertTrue(full.overflowed)
        self.assertNotIn(full, session._subscribers)


class PtySessionIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.data_dir = root / "data"
        self.control_dir = root / "control"
        self._sessions: list[PtySession] = []

    def tearDown(self):
        for session in self._sessions:
            session.kill()
            session.close()
        self._tmp.cleanup()

    async def _start(self, script):
        session = PtySession(script, self.data_dir, self.control_dir)
        self._sessions.append(session)
        await session.start()
        return session

    async def test_wait_returns_real_exit_code(self):
        session = await self._start(["exit 7"])
        rc = await asyncio.wait_for(session.wait(), timeout=10)
        self.assertEqual(rc, 7)
        self.assertEqual(session.exit_code, 7)
        # re-awaitable after resolution
        self.assertEqual(await session.wait(), 7)

    async def test_spawn_succeeds_no_eperm(self):
        session = await self._start(["true"])
        self.assertIsNotNone(session._proc)
        self.assertGreater(session.pgid, 0)
        rc = await asyncio.wait_for(session.wait(), timeout=10)
        self.assertEqual(rc, 0)

    async def test_grandchild_holding_slave_does_not_hang_wait(self):
        # A backgrounded grandchild keeps the slave fd open after bash exits;
        # wait() must still resolve on the bash exit, not on PTY EOF.
        session = await self._start(["sleep 5 &", "exit 0"])
        rc = await asyncio.wait_for(session.wait(), timeout=10)
        self.assertEqual(rc, 0)

    async def test_console_log_matches_streamed_bytes(self):
        session = PtySession(["printf 'hello world'"], self.data_dir, self.control_dir)
        self._sessions.append(session)
        sub = session.subscribe()
        await session.start()
        await asyncio.wait_for(session.wait(), timeout=10)
        await asyncio.sleep(0.2)  # let the read loop drain to EOF

        streamed = b""
        while not sub.queue.empty():
            streamed += sub.queue.get_nowait()

        logged = self.control_dir.joinpath("console.log").read_bytes()
        self.assertEqual(logged, b"hello world")
        self.assertEqual(streamed, logged)

    async def test_resize_takes_effect(self):
        session = await self._start(["sleep 0.5", "stty size"])
        session.resize(40, 100)
        await asyncio.wait_for(session.wait(), timeout=10)
        await asyncio.sleep(0.2)
        logged = self.control_dir.joinpath("console.log").read_bytes()
        self.assertIn(b"40 100", logged)


if __name__ == "__main__":
    unittest.main()
