"""Cross-worker timer checks using SQLite and the external managed CLI double."""

import asyncio
import json
import time
from datetime import datetime, timezone
from unittest.mock import patch

from machines.backends.base import ProvisioningError
from machines.config import settings
from machines.models.template import TemplateLifecycleState
from machines.utils.instances import change_instance
from machines.utils.template_lifecycle import (
    BOOT_KEY,
    observe_terminal_boot,
    upsert_lifecycle_data,
)
from tests.test_virtman import VirtmanFixture


class VirtmanTimerTests(VirtmanFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = self.backend._key("t", "user:a")
        self.clock = int(time.time())
        self.enterContext(patch("time.time", lambda: self.clock))
        self.enterContext(patch("machines.utils.template_lifecycle._utc_now",
                                lambda: datetime.fromtimestamp(self.clock, timezone.utc).replace(tzinfo=None)))
        self.other = await self.new_worker()
        for field in ("idle_timeout_minutes", "max_lifetime_minutes", "retention_period_minutes"):
            self.enterContext(patch.object(settings, field, 0))

    async def row(self):
        async with self.sessions() as session:
            return await session.get(TemplateLifecycleState, self.key)

    async def observe(self, **fields):
        generation = (await self.backend._record(self.key))["generation"]
        path = self.dir / (generation["uuid"] + ".json")
        path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))

    async def assert_status(self, expected):
        self.assertEqual(await self.backend.status("terminal-" + self.key), expected)

    async def test_admin_only_start_idles_despite_adoption_and_status_checks(self):
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a")
        original = (await self.row()).data
        self.assertNotIn("activity", original)
        self.clock += 59
        await self.other.ensure_terminal("t", "user:a")
        await self.other.get_terminal_info("t", "user:a")
        await self.other._reap_idle()
        await self.assert_status("running")
        self.assertEqual((await self.row()).data, original)
        self.clock += 1
        await self.other._reap_idle()
        await self.assert_status("stopped")
        self.assertIsNone(await self.backend.get_terminal_info("t", "user:a"))

    async def test_restart_resets_idle_baseline_but_only_user_activity_renews_it(self):
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a", record_activity=True)
        heartbeat = (await self.row()).data["activity"]
        self.clock += 120
        await change_instance(self.other, "t", "user:a", "restart")
        await self.backend._reap_idle()
        await self.assert_status("running")
        self.assertEqual((await self.row()).data["activity"], heartbeat)
        self.clock += 45
        await self.other.touch_activity("t", "user:a")
        self.clock += 20
        await self.backend._reap_idle()
        await self.assert_status("running")
        self.clock += 40
        await self.backend._reap_idle()
        await self.assert_status("stopped")

    async def test_lifetime_survives_worker_restart_and_expires_despite_activity(self):
        settings.max_lifetime_minutes = 1
        await self.backend.ensure_terminal("t", "user:a")
        self.clock += 59
        info = await self.other.ensure_terminal("t", "user:a", record_activity=True)
        self.assertEqual(info["started_at"], self.clock - 59)
        self.clock += 1
        third = await self.new_worker()
        await third._reap_idle()
        await self.assert_status("stopped")

    async def test_readiness_timeout_and_readoption_cannot_extend_lifetime(self):
        settings.max_lifetime_minutes = 1
        first = self.clock
        with patch.object(self.backend, "_ready", side_effect=TimeoutError):
            with self.assertRaises(ProvisioningError):
                await self.backend.ensure_terminal("t", "user:a")
            self.clock += 20
            await self.other._reap_idle()
            pending = (await self.row()).data[BOOT_KEY]
            self.assertTrue(pending["pending"])
            self.assertEqual(pending["started_at"], first)
            # A duplicate ensure for the same pending ID must preserve first_seen.
            await self.observe(state="shutoff")
            with self.assertRaises(ProvisioningError):
                await self.backend.ensure_terminal("t", "user:a")
        self.clock += 25
        info = await self.other.ensure_terminal("t", "user:a")
        self.assertEqual(info["started_at"], first)
        boot = (await self.row()).data[BOOT_KEY]
        self.assertEqual(boot["idle_since"], self.clock)
        self.assertNotIn("pending", boot)
        self.clock += 15
        await self.backend._reap_idle()
        await self.assert_status("stopped")

    async def test_authoritative_boot_and_late_authenticated_adoption(self):
        settings.idle_timeout_minutes = 1
        first = self.clock
        call = self.backend._call

        async def real_boot(verb, *args, **kwargs):
            obs = await call(verb, *args, **kwargs)
            if verb == "ensure":
                obs.update(boot_id="host:1", started_at=datetime.fromtimestamp(first, timezone.utc).isoformat())
                await self.observe(**obs)
            return obs

        with patch.object(self.backend, "_call", real_boot), patch.object(self.backend, "_ready", side_effect=TimeoutError):
            with self.assertRaises(ProvisioningError):
                await self.backend.ensure_terminal("t", "user:a")
        self.clock += 100
        info = await self.other.ensure_terminal("t", "user:a")
        self.assertEqual(info["started_at"], first)
        self.assertEqual((await self.row()).data[BOOT_KEY]["idle_since"], self.clock)
        await self.backend._reap_idle()
        await self.assert_status("running")

    async def test_sweep_skips_a_concurrent_resume_and_stops_idle_neighbor(self):
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a", record_activity=True)
        await self.backend.ensure_terminal("t", "user:b", record_activity=True)
        await change_instance(self.backend, "t", "user:a", "stop")
        self.clock += 120
        pending, release = asyncio.Event(), asyncio.Event()
        ready = self.backend._ready

        async def paused(*args, **kwargs):
            pending.set()
            await release.wait()
            return await ready(*args, **kwargs)

        with patch.object(self.backend, "_ready", paused):
            starting = asyncio.create_task(self.backend.ensure_terminal("t", "user:a"))
            try:
                await asyncio.wait_for(pending.wait(), timeout=5)
                with self.assertNoLogs("machines.backends.base", level="ERROR"):
                    await asyncio.wait_for(self.other._reap_idle(), timeout=2)
                name = "terminal-" + self.other._key("t", "user:b")
                self.assertEqual(await self.other.status(name), "stopped")
            finally:
                release.set()
                await starting
        await self.other._reap_idle()
        await self.assert_status("running")

    async def test_external_reboot_resets_fallback_once_and_trusts_recovered_timestamp(self):
        settings.max_lifetime_minutes = 1
        await self.backend.ensure_terminal("t", "user:a")
        await self.observe(boot_id="host:1")
        await self.other._reap_idle()
        self.clock += 55
        await self.observe(boot_id="host:2")
        await self.other._reap_idle()
        self.assertEqual((await self.row()).data[BOOT_KEY]["started_at"], self.clock)
        self.clock += 50
        await self.backend._reap_idle()
        await self.assert_status("running")
        # The true boot was ten seconds earlier than the first observation.
        stamp = datetime.fromtimestamp(self.clock - 60, timezone.utc).isoformat()
        await self.observe(started_at=stamp)
        await self.other._reap_idle()
        await self.assert_status("stopped")

    async def test_migrate_legacy_row_without_losing_schedule_or_other_data(self):
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a")
        async with self.sessions() as session:
            row = await session.get(TemplateLifecycleState, self.key)
            data = dict(row.data)
            data.pop(BOOT_KEY, None)
            row.data = {**data, "unrelated": {"keep": True}}
            await session.commit()
        await upsert_lifecycle_data("t", {"reset": {"schedule": "@weekly"}})
        await self.other._reap_idle()
        data = (await self.row()).data
        self.assertEqual(data[BOOT_KEY]["started_at"], self.clock)
        self.assertEqual(data["reset"]["schedule"], "@weekly")
        self.assertTrue(data["unrelated"]["keep"])
        self.assertIn("virtman", data)
        # Each zero policy disables its own timer.
        settings.idle_timeout_minutes = 0
        self.clock += 3600
        await upsert_lifecycle_data("t", {})
        with patch.object(self.backend, "_reaper_info") as inspect:
            await self.backend._reap_idle()
            inspect.assert_not_awaited()
        await self.assert_status("running")

    async def test_admin_restart_does_not_extend_retention_or_mask_scheduled_reset(self):
        settings.retention_period_minutes = 2
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a", record_activity=True)
        self.clock += 110
        await change_instance(self.other, "t", "user:a", "restart")
        await upsert_lifecycle_data("t", {"reset": {"schedule": "2000-01-01T00:00:00Z"}})
        self.clock += 10
        with patch.object(self.backend, "_apply_due_reset") as scheduled:
            await self.backend._reap_idle()
            scheduled.assert_not_awaited()
        self.assertIsNone(await self.row())
        self.assertFalse((self.dir / "homes" / self.key).exists())

    async def test_scheduled_reset_precedes_idle_and_retention_cleans_up_stopped_guests(self):
        settings.retention_period_minutes = 2
        settings.idle_timeout_minutes = 1
        await self.backend.ensure_terminal("t", "user:a", record_activity=True)
        self.clock += 60
        await upsert_lifecycle_data("t", {"reset": {"schedule": "2000-01-01T00:00:00Z"}})
        await self.other._reap_idle()
        self.assertFalse((self.dir / "homes" / self.key).exists())
        self.assertIsNotNone((await self.row()).data["reset"]["last_applied_at"])
        await self.backend.ensure_terminal("t", "user:a")
        await change_instance(self.other, "t", "user:a", "stop")
        self.clock += 60
        await self.other._reap_idle()
        self.assertIsNone(await self.row())

    async def test_cancellation_during_retirement_preserves_work_for_another_worker(self):
        settings.retention_period_minutes = 1
        await self.backend.ensure_terminal("t", "user:a", record_activity=True)
        self.clock += 60
        retire_started = asyncio.Event()
        call = self.backend._call

        async def wait_for_retire(verb, *args, **kwargs):
            if verb == "retire":
                retire_started.set()
                await asyncio.Event().wait()
            return await call(verb, *args, **kwargs)

        with patch.object(self.backend, "_call", wait_for_retire):
            sweep = asyncio.create_task(self.backend._reap_idle())
            await asyncio.wait_for(retire_started.wait(), timeout=5)
            sweep.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await sweep
        self.assertTrue((await self.other._record(self.key))["resetting"])
        self.assertTrue((self.dir / "homes" / self.key).exists())
        await self.other._reap_idle()
        self.assertIsNone(await self.row())

    async def test_generation_and_first_observation_are_independent_of_ready_time(self):
        await self.backend.ensure_terminal("t", "user:a")
        self.clock += 120
        # Simulate a newly authenticated replacement without a boot timestamp.
        started_at, idle = await observe_terminal_boot(
            self.key, "new-generation", {}, first_seen=self.clock - 35, started=True,
        )
        self.assertEqual(started_at, self.clock - 35)
        self.assertEqual(idle, self.clock)
        self.clock += 30
        self.assertEqual(await observe_terminal_boot(self.key, "new-generation", {}), (started_at, idle))
