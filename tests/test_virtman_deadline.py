"""Bound a Virtman start or restart even when a different worker holds a lock."""

import asyncio
from unittest.mock import patch

from machines.backends.errors import ManagedError
from machines.config import settings
from machines.utils.instances import change_instance, instance_lock
from machines.utils.template_lifecycle import ensure_terminal_state
from tests.test_virtman import VirtmanFixture


class ProvisionDeadlineTests(VirtmanFixture):
    async def test_lock_wait_and_start_share_a_single_budget(self):
        await ensure_terminal_state("t", "user:a")
        key = self.backend._key("t", "user:a")
        for action, blocker in (("start", "template:t"), ("start", key), ("restart", key)):
            with self.subTest(action=action, blocker=blocker):
                started = asyncio.Event()

                async def slow_start(*args):
                    started.set()
                    await asyncio.sleep(.4)
                    return {}

                with (
                    patch.object(settings, "provision_timeout_seconds", .6),
                    patch.object(self.backend, "_ensure_locked", slow_start),
                ):
                    async with instance_lock(blocker):
                        request = (self.backend.ensure_terminal("t", "user:a") if action == "start"
                                   else change_instance(self.backend, "t", "user:a", action))
                        task = asyncio.create_task(request)
                        await asyncio.sleep(.35)
                    with self.assertRaises(ManagedError) as expired:
                        await task
                self.assertTrue(started.is_set())
                self.assertEqual(expired.exception.code, "deadline_exceeded")
                self.assertEqual(expired.exception.status_code, 504)

    async def test_late_retry_does_not_start_even_if_locks_are_free(self):
        with self.assertRaises(ManagedError) as expired:
            await self.backend.ensure_terminal("t", "user:a", deadline=asyncio.get_running_loop().time() - 1)
        self.assertEqual(expired.exception.code, "deadline_exceeded")
        self.assertFalse((self.dir / "argv").exists())
