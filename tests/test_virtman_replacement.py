"""Replacement safety across HTTP, SQLite, worker exits and managed CLI calls."""

import json
from unittest.mock import patch

import httpx

from machines.backends.errors import ManagedError
from machines.backends.virtman import REQUEST_LIMIT, _payload, configuration
from machines.config import settings
from machines.main import app
from machines.utils.template_lifecycle import upsert_lifecycle_data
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
                                       ("mismatch", 502, "invalid_response"), ("legacy", 502, "invalid_response"),
                                       ("invalid-pin", 502, "invalid_response")]:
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
        self.assertEqual((self.dir/"retire.bytes").read_bytes(), (self.dir/"ensure.bytes").read_bytes())
        self.assertEqual(self.marker.read_text(), "original")
        self.assertEqual(self.calls().count("ensure"), 2)

    async def test_protected_retirement_binds_exact_request_and_plain_delete_stays_independent(self):
        await self.edit()
        with patch.object(settings, "virtman_force", True):
            await self.change("restart")
        body = (self.dir / "validate.bytes").read_bytes()
        self.assertEqual(body, (self.dir / "retire.bytes").read_bytes())
        self.assertEqual(body, (self.dir / "ensure.bytes").read_bytes())
        (await self.client.request("DELETE", self.api + "/instance", json={"user_id": "a"})).raise_for_status()
        log = (self.dir / "argv").read_text()
        guarded, plain = [args for args in map(json.loads, log.splitlines()) if args[3] == "retire"]
        self.assertIn("--replacement-stdin", guarded)
        self.assertIn("--validation-id", guarded)
        self.assertNotIn("--force", guarded)
        self.assertIn(self.first["generation"]["uuid"], guarded)
        self.assertNotIn("--replacement-stdin", plain)
        self.assertNotIn("--validation-id", plain)
        self.assertNotIn("private", log)
        self.assertNotIn(json.loads(body)["guest_config"]["env"]["OPEN_TERMINAL_API_KEY"], log)

    async def test_image_swap_during_stop_cannot_get_new_pin_on_retry(self):
        await self.edit()
        stop = self.backend.stop

        async def swap(key):
            await stop(key)
            (self.dir / "swapped").touch()

        with patch.object(self.backend, "stop", swap):
            await self.change("restart", 409, "ownership_conflict")
        pending = await self.backend._record(self.key)
        self.assertEqual(pending["generation"]["uuid"], self.first["generation"]["uuid"])
        self.assertEqual(await self.backend.status("terminal-" + self.key), "stopped")
        await self.change("start", 409, "ownership_conflict")
        self.assertEqual(pending, await self.backend._record(self.key))
        self.assertEqual(self.calls().count("retire"), 1)
        (self.dir / "swapped").unlink()
        await self.recover("retiring")

    async def test_legacy_pending_intent_cannot_authorize_unprotected_retirement(self):
        await self.edit()
        (self.dir / "lose-stop").touch()
        await self.change("restart", 504, "deadline_exceeded")
        state = await self.backend._record(self.key)
        state["replacement"].pop("validation_id")
        await self.backend._save(self.key, state)
        await self.change("start", 409, "invalid_state")
        self.assertNotIn("retire", self.calls())
        self.assertEqual(state, await self.backend._record(self.key))

    async def test_original_template_can_resume_verified_stopped_incumbent(self):
        for flag, phase, status, code in [
            ("lose-stop", "validated", 504, "deadline_exceeded"),
            ("busy", "retiring", 409, "storage_in_use"),
        ]:
            with self.subTest(phase=phase):
                await self.edit()
                (self.dir / flag).touch()
                await self.change("restart", status, code)
                (self.dir / flag).unlink(missing_ok=True)
                pending = await self.backend._record(self.key)
                self.assertEqual(pending["replacement"]["phase"], phase)
                (await self.client.patch(self.api, json={"image": "base", "env": {}})).raise_for_status()
                before = len(self.calls())
                (self.dir / "invalid").touch()
                await self.change("start", 422, "invalid_request")
                self.assertEqual(await self.backend._record(self.key), pending)
                (self.dir / "invalid").unlink()
                await self.change("start")
                self.assertEqual(await self.backend._record(self.key), self.first)
                self.assertNotIn("retire", self.calls()[before:])
                self.assertEqual(self.marker.read_text(), "original")
                self.assertEqual((self.dir / "validate.bytes").read_bytes(), (self.dir / "ensure.bytes").read_bytes())

    async def test_original_template_cannot_undo_provider_retirement(self):
        await self.edit()
        (self.dir / "lose-retire").touch()
        await self.change("restart", 504, "deadline_exceeded")
        pending = await self.backend._record(self.key)
        (await self.client.patch(self.api, json={"image": "base", "env": {}})).raise_for_status()
        path = self.dir / (self.first["generation"]["uuid"] + ".json")
        for state, phase in [("absent", "retired"), ("shutoff", "retiring"), ("running", "defined"),
                             ("absent", None), ("shutoff", "creating")]:
            path.write_text(json.dumps({**json.loads(path.read_text()), "state": state, "generation_state": phase}))
            before = len(self.calls())
            await self.change("start", 409, "invalid_state")
            self.assertEqual(self.calls()[before:], ["inspect"])
            self.assertEqual(await self.backend._record(self.key), pending)

    async def test_mismatched_retirement_echo_prevents_ensure_until_verified(self):
        await self.edit()
        (self.dir / "bad-echo").touch()
        await self.change("restart", 502, "invalid_response")
        self.assertEqual(self.calls().count("ensure"), 1)
        (self.dir / "bad-echo").unlink()
        await self.recover("retiring")

    async def test_unrecorded_initial_generation_still_guards_replacement(self):
        await self.edit()
        (self.dir / (self.first["generation"]["uuid"] + ".json")).unlink()
        (self.dir / "lose-retire").touch()
        await self.change("start", 504, "deadline_exceeded")
        validate, = [args for args in map(json.loads, (self.dir / "argv").read_text().splitlines())
                     if args[3] == "validate"]
        self.assertNotIn("--incumbent-uuid", validate)
        await self.recover("retiring")

    async def test_due_reset_allocates_fresh_generation_after_replacing_home(self):
        await self.edit()
        await upsert_lifecycle_data("t", {"reset": {"schedule": "2000-01-01T00:00:00Z"}})
        await self.change("restart")
        discarded = json.loads((self.dir / "validate.bytes").read_bytes())
        started = json.loads((self.dir / "ensure.bytes").read_bytes())
        self.assertNotEqual(started["uuid"], discarded["uuid"])
        self.assertNotEqual(started["uuid"], self.first["generation"]["uuid"])
        self.assertEqual(started["image"], "base2")
        self.assertEqual((self.dir / "validate.bytes").read_bytes(), (self.dir / "retire.bytes").read_bytes())
        state = await self.backend._record(self.key, check_home=True)
        self.assertEqual(state["generation"]["uuid"], started["uuid"])
        self.assertNotIn("replacement", state)
        self.assertFalse(self.marker.exists())

    async def test_partial_guarded_retirement_keeps_the_pin_across_reset_or_delete(self):
        await self.edit()
        (self.dir / "busy").touch()
        await self.change("restart", 409, "storage_in_use")
        (self.dir / "busy").unlink()
        path = self.dir / (self.first["generation"]["uuid"] + ".json")
        path.write_text(json.dumps({**json.loads(path.read_text()), "generation_state": "retiring"}))
        pending = await self.backend._record(self.key)
        await self.change("reset", 409, "invalid_state")
        result = await self.client.request("DELETE", self.api + "/instance", json={"user_id": "a"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(await self.backend._record(self.key), pending)
        await self.recover("retiring")

    async def test_start_rechecks_dhcp_before_sending_credentials(self):
        await self.backend.client.aclose()
        observed = self.dir / (self.first["generation"]["uuid"] + ".json")
        authenticated = []

        def probe(request):
            if request.headers.get("authorization"):
                authenticated.append(request.url.host)
                return httpx.Response(200, json={"home": "/home/user"})
            if request.url.host == "192.0.2.10":
                observed.write_text(json.dumps({**json.loads(observed.read_text()), "ipv4": "192.0.2.11"}))
            return httpx.Response(401)

        self.backend.client = httpx.AsyncClient(transport=httpx.MockTransport(probe))
        info = await self.backend.ensure_terminal("t", "user:a")
        self.assertEqual(info["host"], "192.0.2.11")
        self.assertEqual(authenticated, ["192.0.2.11"])

    async def test_template_drift_keeps_validation_before_and_after_stop(self):
        await self.edit()
        with patch.object(self.backend, "stop", side_effect=ManagedError("connection_failed")):
            await self.change("restart", 503, "connection_failed")
        saved = await self.backend._record(self.key)
        self.assertEqual(saved["replacement"]["phase"], "validated")
        (await self.client.patch(self.api, json={"image": "base3"})).raise_for_status()
        for stop in (False, True):
            if stop:
                await self.change("stop")
            before = len(self.calls())
            await self.change("start", 409, "invalid_state")
            self.assertEqual(self.calls()[before:], ["inspect"])
            self.assertEqual(await self.backend._record(self.key), saved)
        await self.edit()
        await self.recover("validated")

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
