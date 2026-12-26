"""Replacement safety across HTTP, SQLite, worker exits and managed CLI calls."""

import json
from unittest.mock import patch

import httpx

from machines.backends.errors import ManagedError
from machines.backends.virtman import REQUEST_LIMIT, _payload, configuration
from machines.config import settings
from machines.main import app
from tests.test_virtman import VirtmanFixture


class ReplacementTests(VirtmanFixture):
    api = "/api/v1/machines/templates/t"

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
        await self.backend.ensure_terminal("t", "user:a")
        self.first = await self.backend._record(self.key)
        self.marker = self.dir / "homes" / self.key / "marker"
        self.marker.write_text("original")

    async def change(self, action, status=200, code=None):
        result = await self.client.post(self.api + "/" + action, json={"user_id": "a"})
        self.assertEqual(result.status_code, status, result.text)
        if code:
            self.assertEqual(result.json()["code"], code)
            self.assertTrue(result.json()["request_id"])
            self.assertNotIn("private", result.text)

    async def edit(self):
        result = await self.client.patch(self.api, json={"image": "base2", "env": {"X": "private"}})
        result.raise_for_status()

    def calls(self):
        return [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]

    async def test_unchanged_restart_rechecks_dependencies_before_stop(self):
        (self.dir / "invalid").touch()
        await self.change("restart", 422, "invalid_request")
        self.assertNotIn("stop", self.calls())
        self.assertEqual(await self.backend._record(self.key), self.first)
        (self.dir / "invalid").unlink()
        await self.change("restart")
        self.assertEqual((self.dir / "validate.bytes").read_bytes(), (self.dir / "ensure.bytes").read_bytes())

    async def test_rejected_replacement_keeps_running_or_stopped_incumbent(self):
        await self.edit()
        for action, expected in [("restart", "running"), ("start", "stopped")]:
            if expected == "stopped":
                await self.change("stop")
            for flag, status, code in [("invalid", 422, "invalid_request"), ("incompatible", 502, "invalid_response"),
                                       ("mismatch", 502, "invalid_response")]:
                before = len(self.calls())
                (self.dir / flag).touch()
                await self.change(action, status, code)
                (self.dir / flag).unlink()
                self.assertEqual(self.calls()[before:], ["inspect", "validate"])
                self.assertEqual(await self.backend._record(self.key), self.first)
                self.assertEqual(await self.backend.status("terminal-" + self.key), expected)
                self.assertEqual(self.marker.read_text(), "original")

    async def test_validation_bytes_and_approved_limits(self):
        def wire(value):
            cfg = configuration({"env": {"X": value}})
            return _payload(cfg, self.key, self.first["generation"]["uuid"], self.dir/"homes", "0"*64)
        fill = "x" * (REQUEST_LIMIT - len(wire("")))
        self.assertEqual(len(wire(fill)), REQUEST_LIMIT)
        with self.assertRaises(ManagedError):
            wire(fill + "é")
        with patch.object(settings, "max_cpu", "2"):
            for change in ({"env": {"BAD-NAME": "x"}}, {"env": {"X": "x\0"}}, {"env": {"X": 1}},
                           {"env": {"X": fill+"x"}}, {"cpu_limit": "3"}, {"cpu_limit": "500m"},
                           {"cpu_limit": "1.0000000001"}, {"storage": "9.00000000001Gi"}):
                result = await self.client.patch(self.api, json=change)
                self.assertEqual(result.status_code, 422, result.text)
                self.assertEqual(result.json()["code"], "invalid_request")
        self.assertEqual((await self.client.get(self.api)).json()["data"], {"scope": "user"})

    async def recover(self, phase):
        record = await self.backend._record(self.key)
        self.assertNotIn("private", json.dumps(record))
        self.assertEqual(record["replacement"]["phase"], phase)
        candidate = record["replacement"]["candidate"]
        worker = await self.new_worker()
        await worker.ensure_terminal("t", "user:a")
        updated = await worker._record(self.key)
        self.assertNotIn("replacement", updated)
        self.assertEqual(updated["generation"], candidate)
        self.assertEqual((self.dir/"validate.bytes").read_bytes(), (self.dir/"ensure.bytes").read_bytes())
        self.assertEqual(self.marker.read_text(), "original")
        self.assertEqual(self.calls().count("ensure"), 2)

    async def test_worker_exit_before_stop(self):
        await self.edit()
        with patch.object(self.backend, "stop", side_effect=ManagedError("connection_failed")):
            await self.change("restart", 503, "connection_failed")
        self.assertNotIn("stop", self.calls())
        await self.recover("validated")

    async def test_lost_stop(self):
        await self.edit()
        (self.dir / "lose-stop").touch()
        await self.change("restart", 504, "deadline_exceeded")
        await self.recover("validated")

    async def test_lost_retire_rejects_drift_until_template_restored(self):
        await self.edit()
        (self.dir / "lose-retire").touch()
        await self.change("restart", 504, "deadline_exceeded")
        (await self.client.patch(self.api, json={"image": "base3"})).raise_for_status()
        await self.change("start", 409, "invalid_state")
        await self.edit()
        await self.recover("retiring")

    async def test_lost_ensure_adopts_running_candidate_once(self):
        await self.edit()
        (self.dir / "lose").touch()
        await self.change("restart", 504, "deadline_exceeded")
        await self.recover("ensuring")
        self.assertEqual(self.calls().count("stop"), 1)

    async def test_storage_conflict_reuses_candidate_and_keeps_home(self):
        await self.edit()
        (self.dir / "busy").touch()
        await self.change("restart", 409, "storage_in_use")
        (self.dir / "busy").unlink()
        await self.recover("retiring")

    async def test_bad_inspection_isolated_from_inventory_blocks_deletion(self):
        await self.backend.ensure_terminal("t", "user:b")
        path = self.dir / (self.first["generation"]["uuid"] + ".json")
        path.write_text(json.dumps({**json.loads(path.read_text()), "owner": "private"}))
        rows = (await self.client.get("/api/v1/machines")).raise_for_status().json()
        items = {row["context_id"]: row for row in rows}
        self.assertEqual(items["user:b"]["status"], "running")
        self.assertEqual(items["user:a"]["status"], "unknown")
        self.assertEqual(items["user:a"]["error"]["code"], "invalid_response")
        self.assertNotIn("private", json.dumps(items))
        result = await self.client.request("DELETE", self.api + "/instance", json={"user_id": "a"})
        self.assertEqual(result.status_code, 502)
        self.assertTrue(self.marker.exists())
        self.assertNotIn("retire", self.calls())
