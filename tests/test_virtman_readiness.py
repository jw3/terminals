"""User-scoped, read-only guest observation through the actual ASGI router."""
import asyncio
import json
import uuid
from unittest.mock import patch

import httpx

from machines.config import settings
from machines.main import app
from machines.models.template import Template, TemplateLifecycleState
from machines.routers import proxy
from machines.utils.instances import instance_lock
from tests.test_virtman import VirtmanFixture


class ReadinessTests(VirtmanFixture):
    path = "/_virtman/readiness"
    headers = {"Authorization": "Bearer test", "X-User-Id": "alice", "X-Terminal-Template-Id": "t"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.object(app.state, "backend", self.backend, create=True))
        self.enterContext(patch.object(settings, "api_key", "test"))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app),
        ))
        self.key = self.backend._key("t", "user:alice")

    async def start(self):
        await self.backend.ensure_terminal("t", "user:alice")
        self.generation = (await self.backend._record(self.key))["generation"]
        self.observation = self.dir / (self.generation["uuid"] + ".json")
        self.observe(boot_id="host-private:1")

    def observe(self, **changes):
        self.observation.write_text(json.dumps({**json.loads(self.observation.read_text()), **changes}))

    async def read(self, expected, **headers):
        response = await self.client.get(self.path, headers={**self.headers, **headers})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        result = response.json()
        self.assertEqual(result, {"version": 1, "status": expected, "boot": result["boot"]})
        if result["boot"] is not None:
            self.assertRegex(result["boot"], r"^[0-9a-f]{64}$")
        return result["boot"]

    async def row(self):
        async with self.sessions() as session:
            row = await session.get(TemplateLifecycleState, self.key)
            return row.data if row else None

    async def guest(self, handler):
        await self.backend.client.aclose()
        self.backend.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_rejects_invalid_auth_context_or_method_without_allocating(self):
        self.assertIsNone(await self.read("absent"))
        for headers, status in [
            ({"Authorization": "Bearer bad"}, 401),
            ({"X-Terminal-Context-Id": "user:other"}, 400),
            ({"X-Machine-Template-Id": "different"}, 400),
            ({"X-Terminal-Template-Id": "missing"}, 404),
        ]:
            response = await self.client.get(self.path, headers={**self.headers, **headers})
            self.assertEqual(response.status_code, status)
        with patch.object(settings, "backend", "docker"):
            self.assertEqual((await self.client.get(self.path, headers=self.headers)).status_code, 404)
        self.assertEqual((await self.client.post(self.path, headers=self.headers)).status_code, 405)
        self.assertIsNone(await self.row())
        self.assertFalse((self.dir / "argv").exists())
        self.assertEqual(list((self.dir / "homes").iterdir()), [])

    async def test_scope_follows_template_and_verified_user(self):
        await self.start()
        self.assertIsNone(await self.read("absent", **{"X-User-Id": "bob"}))
        await self.read("ready", **{"X-Terminal-Chat-Id": "unrelated"})
        for scope in ("chat", "model"):
            async with self.sessions() as session:
                session.add(Template(id=scope, data={"scope": scope}))
                await session.commit()
            await self.backend.ensure_terminal(scope, scope + ":one")
            template = {"X-Terminal-Template-Id": scope}
            self.assertEqual((await self.client.get(self.path, headers={**self.headers, **template})).status_code, 409)
            name = "X-Terminal-" + scope.title() + "-Id"
            await self.read("ready", **template, **{name: "one"})
            await self.read("absent", **template, **{name: "two"})

    async def test_opaque_boot_is_stable_across_workers_without_lock_or_clock_changes(self):
        await self.start()
        prior = await self.row()
        async with instance_lock(self.key):
            first = await asyncio.wait_for(self.read("ready"), 2)
        self.assertIsNotNone(first)
        self.assertNotEqual(first, self.backend._guest_key(self.key, self.generation))
        with patch.object(app.state, "backend", await self.new_worker()):
            self.assertEqual(await self.read("ready"), first)
        self.observe(boot_id="host-private:2")
        self.assertNotEqual(await self.read("ready"), first)
        self.observe(boot_id=None, started_at="2026-01-01T00:00:00Z")
        self.assertIsNotNone(await self.read("ready"))
        self.observe(started_at=None)
        self.assertIsNone(await self.read("ready"))
        self.assertEqual(await self.row(), prior)
        verbs = [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]
        self.assertEqual(verbs[0], "ensure")
        self.assertEqual(set(verbs[1:]), {"inspect"})

    async def test_no_probe_for_stopped_or_transitional_guests(self):
        await self.start()
        async def unexpected(_):
            self.fail("Unexpected guest connection")
        await self.guest(unexpected)
        for update, expected in [
            ({"state": "shutoff"}, "stopped"), ({"state": "shutdown"}, "stopping"),
            ({"state": "paused"}, "unknown"), ({"state": "absent", "generation_state": "creating"}, "starting"),
            ({"state": "running", "generation_state": "retiring"}, "stopping"),
            ({"state": "running", "generation_state": "defined", "ipv4": None}, "network"),
        ]:
            self.observe(**update)
            await self.read(expected)
        state = await self.backend._record(self.key)
        for phase in ("validated", "retiring"):
            state["replacement"] = {
                "incumbent": self.generation["uuid"], "phase": phase,
                "candidate": {"uuid": str(uuid.uuid4()), "config": "0"*64},
            }
            await self.backend._save(self.key, state)
            await self.read("replacing")

    async def test_requires_anonymous_rejection_and_authenticated_home(self):
        await self.start()
        for reply in ({"home": "/private"}, [], {"home": "/home/user"}):
            def handler(request):
                if "authorization" not in request.headers:
                    return httpx.Response(403)
                self.assertEqual(request.headers["authorization"], "Bearer " + self.backend._guest_key(self.key, self.generation))
                return httpx.Response(200, json=reply)
            await self.guest(handler)
            await self.read("ready" if reply == {"home": "/home/user"} else "authenticating")
        await self.guest(lambda req: httpx.Response(200, json={"home": "/home/user"}))
        result = await self.client.get(self.path, headers=self.headers)
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()["code"], "bootstrap_failed")
        self.assertEqual(result.headers["cache-control"], "no-store")

    async def test_changed_address_prevents_disclosure_and_boot_change_invalidates_success(self):
        await self.start()
        def moved(request):
            self.assertNotIn("authorization", request.headers)
            self.observe(ipv4="192.0.2.11")
            return httpx.Response(401)
        await self.guest(moved)
        self.assertIsNone(await self.read("unknown"))

        def restarted(request):
            if not request.headers.get("authorization"):
                return httpx.Response(401)
            self.observe(boot_id="host-private:3")
            return httpx.Response(200, json={"home": "/home/user"})
        await self.guest(restarted)
        self.assertIsNone(await self.read("unknown"))

    async def test_probe_cannot_certify_retiring_or_replaced_generation(self):
        await self.start()
        for replacing in (False, True):
            state = await self.backend._record(self.key)
            async def retire(request):
                if "authorization" not in request.headers:
                    return httpx.Response(403)
                modified = {**state["generation"]}
                if replacing:
                    modified["uuid"] = str(uuid.uuid4())
                else:
                    modified["retiring"] = True
                await self.backend._save(self.key, {**state, "generation": modified})
                return httpx.Response(200, json={"home": "/home/user"})
            await self.guest(retire)
            self.assertIsNone(await self.read("unknown"))
            await self.backend._save(self.key, state)

    async def test_candidate_can_be_ready_after_ensure_timeout_without_finishing_transition(self):
        await self.start()
        state = await self.backend._record(self.key)
        state["replacement"] = {
            "phase": "ensuring", "candidate": self.generation, "incumbent": str(uuid.uuid4()),
        }
        await self.backend._save(self.key, state)
        prior = await self.row()
        await self.read("ready")
        self.assertEqual(await self.row(), prior)

    async def test_one_deadline_covers_template_lookup_and_provider(self):
        self.assertEqual(proxy._READINESS_TIMEOUT, 4)
        async def slow(*args):
            await asyncio.sleep(10)
        for obj, name in [(proxy, "_request_target"), (self.backend, "readiness")]:
            with patch.object(proxy, "_READINESS_TIMEOUT", 0.2), patch.object(obj, name, slow):
                response = await asyncio.wait_for(self.client.get(self.path, headers=self.headers), 1)
                self.assertEqual(response.status_code, 504)
                self.assertEqual(response.json()["code"], "deadline_exceeded")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-request-id"], response.json()["request_id"])

    async def test_provider_failures_carry_only_sanitized_details(self):
        await self.start()
        self.observe(owner="private")
        result = await self.client.get(self.path, headers=self.headers)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["code"], "invalid_response")
        for sensitive in ("private", self.generation["uuid"], self.key, "192.0.2.10", str(self.dir)):
            self.assertNotIn(sensitive, result.text)
