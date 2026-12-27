"""Bound a Virtman start or restart even when a different worker holds a lock."""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from machines.backends.errors import ManagedError
from machines.config import Settings, settings
from machines.main import app
from machines.models.template import TemplateLifecycleState
from machines.utils.instances import change_instance, instance_lock
from machines.utils.template_lifecycle import BOOT_KEY, ensure_terminal_state
from tests.test_virtman import VirtmanFixture


class DeadlineSettingsTests(unittest.TestCase):
    def test_positive_finite_webui_limits(self):
        with patch.dict(os.environ, {}, clear=True):
            defaults = Settings(_env_file=None)
            self.assertEqual(defaults.virtman_lifecycle_timeout_seconds, 170)
            self.assertEqual(defaults.virtman_proxy_timeout_seconds, 285)
            for field in ("virtman_lifecycle_timeout_seconds", "virtman_proxy_timeout_seconds"):
                key = "MACHINES_" + field.upper()
                os.environ[key] = "0.25"
                self.assertEqual(getattr(Settings(_env_file=None), field), .25)
                for invalid in ("0", "-1", "inf", "nan"):
                    with self.subTest(field=field, invalid=invalid), self.assertRaises(ValidationError):
                        os.environ[key] = invalid
                        Settings(_env_file=None)
                del os.environ[key]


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


class LifecycleDeadlineTests(VirtmanFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = self.backend._key("t", "user:a")
        self.enterContext(patch("machines.routers.templates.async_session", self.sessions))
        self.enterContext(patch.object(app.state, "backend", self.backend, create=True))
        self.enterContext(patch.object(settings, "api_key", "test-only"))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app),
            headers={"Authorization": "Bearer test-only"},
        ))

    async def post(self, action, status=200):
        response = await asyncio.wait_for(
            self.client.post(f"/api/v1/terminals/templates/t/{action}", json={"user_id": "a"}), 4,
        )
        self.assertEqual(response.status_code, status, response.text)
        if status == 504:
            data = response.json()
            self.assertEqual(data["code"], "deadline_exceeded")
            self.assertEqual(data["request_id"], response.headers["x-request-id"])
            self.assertIn("readiness", data["detail"])
            self.assertNotIn(str(self.dir), response.text)
            if action == "restart":
                self.assertIn("new boot", data["detail"])
                self.assertIn("Do not repeat", data["detail"])

    async def boot(self):
        async with self.sessions() as session:
            return (await session.get(TemplateLifecycleState, self.key)).data[BOOT_KEY]

    def calls(self):
        return [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]

    async def test_shorter_deadline_includes_initial_template_lookup(self):
        async def blocked(*args):
            await asyncio.Event().wait()

        for action in ("start", "restart"):
            for lifecycle, provision in ((.05, 300), (170, .05)):
                with (
                    self.subTest(action=action, lifecycle=lifecycle, provision=provision),
                    patch.object(settings, "virtman_lifecycle_timeout_seconds", lifecycle),
                    patch.object(settings, "provision_timeout_seconds", provision),
                    patch("machines.routers.templates.require_template", blocked),
                ):
                    await self.post(action, 504)
        self.assertFalse((self.dir / "argv").exists())

    async def test_pending_start_adopted_once_after_http_timeout(self):
        async def blocked(*args):
            await asyncio.Event().wait()

        with (
            patch.object(settings, "virtman_lifecycle_timeout_seconds", 1),
            patch.object(self.backend, "_ready", blocked),
        ):
            await self.post("start", 504)
        first = await self.backend._record(self.key)
        pending = await self.boot()
        self.assertTrue(pending["pending"])
        self.assertEqual(pending["generation"], first["generation"]["uuid"])
        with patch.object(app.state, "backend", await self.new_worker()):
            observation = await self.client.get("/_virtman/readiness", headers={
                "X-User-Id": "a", "X-Terminal-Template-Id": "t",
            })
            self.assertEqual(observation.json()["status"], "ready")
            self.assertEqual(await self.boot(), pending)
            await self.post("start")
        adopted = await self.boot()
        self.assertNotIn("pending", adopted)
        self.assertEqual(adopted["started_at"], pending["started_at"])
        self.assertEqual(await self.backend._record(self.key), first)
        self.assertEqual(self.calls().count("ensure"), 1)
        self.assertNotIn("stop", self.calls())
        self.assertNotIn("retire", self.calls())

    async def test_lost_stop_during_restart_does_not_replay(self):
        await self.post("start")
        (self.dir / "lose-stop").touch()
        await self.post("restart", 504)
        self.assertEqual(self.calls().count("stop"), 1)
        self.assertEqual(self.calls().count("ensure"), 1)
        self.assertNotIn("retire", self.calls())
        self.assertEqual(await self.backend.status("terminal-" + self.key), "stopped")
