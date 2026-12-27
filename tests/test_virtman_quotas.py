"""Admission, recovery and upgrade tests with SQLite and the external vmn fixture."""

import asyncio
import json
from unittest.mock import patch

import httpx
from sqlalchemy import select

from machines.backends.errors import ManagedError
from machines.config import settings
from machines.main import app
from machines.models.template import Template, TemplateLifecycleState
from machines.utils.instances import change_instance
from tests.test_virtman import VirtmanFixture


class QuotaTests(VirtmanFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = self.backend._key("t", "user:a")
        self.worker = await self.new_worker()
        settings.max_cpu = "3"
        for name in ("max_environments", "max_environments_per_user", "max_vcpus",
                     "max_memory_mib", "max_root_disk_gib", "workspace_limit_mib"):
            self.enterContext(patch.object(settings, "virtman_" + name, 0))
        async with self.sessions() as session:
            session.add(Template(id="second", data={"scope": "user", "cpu_limit": "1"}))
            session.add(Template(id="chat", data={"scope": "chat", "cpu_limit": "1"}))
            await session.commit()
        await self.edit()

    def commands(self):
        return [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]

    async def rows(self):
        async with self.sessions() as session:
            return list(await session.scalars(select(TemplateLifecycleState)))

    async def edit(self, template="t", **fields):
        async with self.sessions() as session:
            row = await session.get(Template, template)
            row.data = {"scope": "user", "cpu_limit": "1", **fields}
            await session.commit()

    async def legacy(self):
        state = await self.backend._record(self.key)
        state["generation"].pop("resources")
        await self.backend._save(self.key, state)
        return state

    async def rejected(self, call, code="quota_exceeded"):
        with self.assertRaises(ManagedError) as rejected:
            await call
        self.assertEqual(rejected.exception.status_code, 409)
        self.assertEqual(rejected.exception.code, code)

    async def test_simultaneous_requests_cannot_both_take_one_slot(self):
        settings.virtman_max_environments = 1
        results = await asyncio.gather(
            self.backend.ensure_terminal("t", "user:a"),
            self.worker.ensure_terminal("second", "user:b"), return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertEqual([r.code for r in results if isinstance(r, ManagedError)], ["quota_exceeded"])
        self.assertEqual(self.commands().count("ensure"), 1)
        self.assertEqual(set(self.commands()), {"ensure", "inspect"})
        row, = await self.rows()
        self.assertEqual([p.name for p in (self.dir / "homes").iterdir()], [row.id])

    async def test_count_is_per_user_across_templates_and_includes_stopped_guests(self):
        settings.virtman_max_environments_per_user = 1
        await self.backend.ensure_terminal("t", "user:a")
        await change_instance(self.worker, "t", "user:a", "stop")
        await self.rejected(self.worker.ensure_terminal("second", "user:a"))
        await self.worker.ensure_terminal("second", "user:b")
        await self.worker.ensure_terminal("chat", "chat:a")
        self.assertEqual(len(await self.rows()), 3)
        await change_instance(self.worker, "t", "user:a", "delete")
        await self.backend.ensure_terminal("second", "user:a")

    async def test_aggregate_limits_apply_independently_without_mutating_denied_instances(self):
        await self.backend.ensure_terminal("t", "user:a")
        await change_instance(self.worker, "t", "user:a", "stop")
        for name, needed in [("vcpus", 2), ("memory_mib", 4096), ("root_disk_gib", 24)]:
            with self.subTest(name=name):
                setattr(settings, "virtman_max_" + name, needed - 1)
                await self.rejected(self.worker.ensure_terminal("t", "user:b"))
                self.assertEqual(len(await self.rows()), 1)
                setattr(settings, "virtman_max_" + name, needed)
        await self.worker.ensure_terminal("t", "user:b")
        self.assertEqual(self.commands().count("ensure"), 2)
        self.assertEqual(len(await self.rows()), 2)

    async def test_rejected_growth_keeps_running_guest_and_reports_safe_conflict(self):
        settings.virtman_max_vcpus = 1
        original = await self.backend.ensure_terminal("t", "user:a")
        previous = await self.worker._record(self.key)
        await self.edit(cpu_limit="2")
        self.enterContext(patch("machines.routers.templates.async_session", self.sessions))
        self.enterContext(patch.object(app.state, "backend", self.worker, create=True))
        self.enterContext(patch.object(settings, "api_key", "admin"))
        async with httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client:
            res = await client.post("/api/v1/machines/templates/t/restart",
                                    headers={"Authorization": "Bearer admin"}, json={"user_id": "a"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "quota_exceeded")
        self.assertTrue(res.json()["request_id"])
        self.assertNotIn(original["api_key"], res.text)
        self.assertNotIn("stop", self.commands())
        self.assertNotIn("retire", self.commands())
        self.assertEqual(previous, await self.worker._record(self.key))
        self.assertTrue((await self.worker.ensure_terminal("t", "user:a"))["api_key"] == original["api_key"])

    async def test_capacity_reserved_before_guest_wait_and_released_only_after_retirement(self):
        settings.virtman_max_environments = 1
        entered, release = asyncio.Event(), asyncio.Event()
        ready = self.backend._ready

        async def slow(*args):
            entered.set()
            await release.wait()
            return await ready(*args)

        with patch.object(self.backend, "_ready", slow):
            boot = asyncio.create_task(self.backend.ensure_terminal("t", "user:a"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.wait_for(self.rejected(self.worker.ensure_terminal("second", "user:b")), 2)
            finally:
                release.set()
                await boot
        (self.dir / "busy").touch()
        with self.assertRaises(ManagedError):
            await change_instance(self.worker, "t", "user:a", "delete")
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        (self.dir / "busy").unlink()
        await change_instance(self.backend, "t", "user:a", "delete")
        await self.worker.ensure_terminal("second", "user:b")

    async def test_interrupted_replacement_reserves_larger_size_until_retirement(self):
        settings.virtman_max_vcpus = 3
        settings.virtman_max_environments = 2
        await self.edit(cpu_limit="3")
        await self.backend.ensure_terminal("t", "user:a")
        await self.edit(cpu_limit="1")
        (self.dir / "busy").touch()
        with self.assertRaises(ManagedError):
            await change_instance(self.backend, "t", "user:a", "restart")
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        (self.dir / "busy").unlink()
        await self.worker.ensure_terminal("t", "user:a")
        await self.worker.ensure_terminal("second", "user:b")
        self.assertEqual((await self.worker._record(self.key))["generation"]["resources"]["vcpus"], 1)

    async def test_growth_reserved_before_stop_survives_lowered_limit_and_retry(self):
        settings.virtman_max_vcpus = 3
        await self.backend.ensure_terminal("t", "user:a")
        await self.edit(cpu_limit="3")
        with patch.object(self.backend, "stop", side_effect=ManagedError("connection_failed")):
            with self.assertRaises(ManagedError):
                await change_instance(self.backend, "t", "user:a", "restart")
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        settings.virtman_max_vcpus = 2
        await self.worker.ensure_terminal("t", "user:a")
        self.assertEqual((await self.worker._record(self.key))["generation"]["resources"]["vcpus"], 3)
        await change_instance(self.backend, "t", "user:a", "stop")
        await self.worker.ensure_terminal("t", "user:a")
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        await self.edit(cpu_limit="1")
        await change_instance(self.backend, "t", "user:a", "restart")
        await self.worker.ensure_terminal("second", "user:b")

    async def test_lost_ensure_blocks_other_admissions_but_adopts_original(self):
        settings.virtman_max_root_disk_gib = 12
        (self.dir / "lose").touch()
        with self.assertRaises(ManagedError):
            await self.backend.ensure_terminal("t", "user:a")
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        await self.worker.ensure_terminal("t", "user:a")
        self.assertEqual(self.commands().count("ensure"), 1)

    async def test_legacy_reservation_requires_exact_config_before_adoption(self):
        await self.backend.ensure_terminal("t", "user:a")
        old = await self.legacy()
        settings.virtman_max_memory_mib = 4096
        await self.edit(memory_limit="512Mi")
        await self.worker.ensure_terminal("t", "user:a")
        self.assertEqual(await self.worker._record(self.key), old)
        await self.rejected(self.worker.ensure_terminal("second", "user:b"), "quota_unverified")
        await self.rejected(change_instance(self.worker, "t", "user:a", "restart"), "quota_unverified")
        self.assertNotIn("stop", self.commands())
        await self.edit()
        await self.worker.ensure_terminal("t", "user:a")
        adopted = await self.worker._record(self.key)
        self.assertEqual(adopted["generation"]["uuid"], old["generation"]["uuid"])
        self.assertEqual(adopted["generation"]["resources"]["memory_mib"], 2048)
        await self.worker.ensure_terminal("second", "user:b")

    async def test_count_only_does_not_require_historical_guest_sizes(self):
        settings.virtman_max_environments = 2
        await self.backend.ensure_terminal("t", "user:a")
        await self.legacy()
        await self.backend.ensure_terminal("second", "user:a")
        await self.rejected(self.worker.ensure_terminal("t", "user:b"))

    async def test_invalid_sizes_block_growth_but_allow_owner_cleanup(self):
        await self.backend.ensure_terminal("t", "user:a")
        state = await self.backend._record(self.key)
        settings.virtman_max_vcpus = 2
        # A boolean directly replacing 1 compares equal to the ORM.
        for invalid in ("1", True, 0, -1, None):
            with self.subTest(invalid=invalid):
                state["generation"]["resources"]["vcpus"] = invalid
                await self.backend._save(self.key, state)
                saved = await self.worker._record(self.key)
                self.assertIs(type(saved["generation"]["resources"]["vcpus"]), type(invalid))
                await self.rejected(self.worker.ensure_terminal("second", "user:b"), "quota_unverified")
        await change_instance(self.backend, "t", "user:a", "delete")
        await self.worker.ensure_terminal("second", "user:b")

    async def test_workspace_enrollment_follows_reservation_and_skips_warm_requests(self):
        settings.virtman_max_environments = 1
        with patch("machines.backends.virtman.ensure_workspace_quota",
                   side_effect=ManagedError("storage_failed")) as enroll:
            with self.assertRaises(ManagedError):
                await self.backend.ensure_terminal("t", "user:a")
            state = await self.worker._record(self.key)
            enroll.assert_awaited_once_with(self.key, state["home"])
        self.assertFalse((self.dir / "argv").exists())
        await self.rejected(self.worker.ensure_terminal("second", "user:b"))
        with patch("machines.backends.virtman.ensure_workspace_quota") as enroll:
            await self.worker.ensure_terminal("t", "user:a")
            await self.worker.ensure_terminal("t", "user:a")
            enroll.assert_awaited_once_with(self.key, state["home"])
            await change_instance(self.worker, "t", "user:a", "stop")
            await self.worker.ensure_terminal("t", "user:a")
            self.assertEqual(enroll.await_count, 2)
        self.assertEqual(state["generation"], (await self.backend._record(self.key))["generation"])
