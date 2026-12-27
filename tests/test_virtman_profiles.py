"""The WebUI form and direct callers share the same Virtman image policy."""

import hashlib
import json
from unittest.mock import patch

import httpx

from machines.config import settings
from machines.main import app
from tests.test_virtman import VirtmanFixture


class ProfileTests(VirtmanFixture):
    collection = "/api/v1/machines/templates"
    api = collection + "/t"
    context = {"user_id": "alice"}
    user = {"X-User-Id": "alice", "X-Machine-Template-Id": "t"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = self.backend._key("t", "user:alice")
        self.enterContext(patch("machines.routers.templates.async_session", self.sessions))
        self.enterContext(patch.object(app.state, "backend", self.backend, create=True))
        self.enterContext(patch.object(settings, "api_key", "test-only"))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app),
            headers={"Authorization": "Bearer test-only"},
        ))

    async def test_approval_table_is_required_and_malformed_ids_never_grant_access(self):
        head = self.profile.read_text().split("[managed_images]")[0]
        for table in ("", 'managed_images = "base"', '[managed_images]\nbase = "bad"',
                      '[managed_images]\n"base*" = "' + "a" * 64 + '"'):
            self.profile.write_text(head + table)
            with self.assertRaisesRegex(ValueError, "managed_images"):
                await self.new_worker()

    async def test_only_admin_can_save_and_only_the_exact_intersection_is_eligible(self):
        body = {"id": "new", "data": {"scope": "user", "image": "base2"}}
        for headers, status in [({"Authorization": "Bearer wrong"}, 401), (self.user, 403)]:
            reply = await self.client.post(self.collection, json=body, headers=headers)
            self.assertEqual(reply.status_code, status)
        with patch.object(settings, "api_key", ""):
            reply = await self.client.post(self.collection, json=body)
            self.assertEqual(reply.status_code, 503)
        for allowed in ("base*", "base2,*", "base", ""):
            with patch.object(settings, "allowed_images", allowed):
                reply = await self.client.post(self.collection, json=body)
                self.assertEqual(reply.status_code, 422)
        with patch.object(settings, "allowed_images", "unapproved"):
            reply = await self.client.patch(self.api, json={"image": "unapproved"})
            self.assertEqual(reply.status_code, 422)
        self.assertFalse((self.dir / "profile.argv").exists())
        self.assertEqual((await self.client.post(self.collection, json=body)).status_code, 201)
        self.assertEqual((await self.client.get(self.collection + "/new")).json()["data"], body["data"])
        self.assertFalse((self.dir / "argv").exists())
        self.assertEqual(list((self.dir / "homes").iterdir()), [])

    async def test_direct_edits_cannot_inject_provisioning_or_bypass_effective_limits(self):
        for data in ({"playbook": "private"}, {"provision": {"inventory": "private"}},
                     {"image_id": "f" * 64}, {"profile": "private"}, {"env": {"OPEN_TERMINAL_API_KEY": "private"}},
                     {"cpu_limit": "2"}, {"memory_limit": "3Gi"}, {"storage": "13Gi"}, {"storage": "5Gi"}):
            with self.subTest(field=list(data)):
                for reply in (await self.client.post(self.collection, json={"id": "new", "data": data}),
                              await self.client.patch(self.api, json=data)):
                    self.assertEqual(reply.status_code, 422)
                    self.assertNotIn("private", reply.text)
        reply = await self.client.post(self.collection, json={"id": "new", "playbook": "private"})
        self.assertEqual(reply.status_code, 422)
        self.assertEqual((await self.client.get(self.api)).json()["data"], {"scope": "user"})
        self.assertEqual((await self.client.get(self.collection + "/new")).status_code, 404)
        self.assertFalse((self.dir / "argv").exists())

    async def test_caps_are_required_even_for_small_explicit_requests(self):
        data = {"cpu_limit": "1", "memory_limit": "512Mi", "storage": "6Gi"}
        for field, fractional in [("max_cpu", "1500m"), ("max_memory", "1.1Gi"), ("max_storage", "6500Mi")]:
            for value in ("", "0", "inf", fractional):
                with self.subTest(field=field, value=value), patch.object(settings, field, value):
                    reply = await self.client.patch(self.api, json=data)
                    self.assertEqual(reply.status_code, 422)
        self.assertFalse((self.dir / "profile.argv").exists())

    async def test_later_approval_does_not_activate_a_rejected_edit_or_replace_a_guest(self):
        (await self.client.post(self.api + "/start", json=self.context)).raise_for_status()
        before = await self.backend._record(self.key)
        checks = (self.dir / "profile.argv").read_text()
        await self.backend.ensure_terminal("t", "user:alice", record_activity=True)
        self.assertEqual((self.dir / "profile.argv").read_text(), checks)
        (await self.client.post(self.api + "/stop", json=self.context)).raise_for_status()
        with patch.object(settings, "allowed_images", "base,late"):
            reply = await self.client.patch(self.api, json={"image": "late"})
            self.assertEqual(reply.status_code, 422)
            pin = hashlib.sha256(b"late").hexdigest()
            self.profile.write_text(self.profile.read_text() + f'late = "{pin}"\n')
            worker = await self.new_worker()
            with patch.object(app.state, "backend", worker):
                (await self.client.post(self.api + "/start", json=self.context)).raise_for_status()
            self.assertEqual(await worker._record(self.key), before)
            last = json.loads((self.dir / "profile.argv").read_text().splitlines()[-1])
            self.assertEqual(last[4], "base")

    async def test_replaced_build_cannot_disrupt_an_incumbent_or_start_through_proxy(self):
        (await self.client.post(self.api + "/start", json=self.context)).raise_for_status()
        before = await self.backend._record(self.key)
        marker = self.dir / "homes" / self.key / "marker"
        marker.write_text("preserve")
        (await self.client.patch(self.api, json={"image": "base2", "storage": "10Gi"})).raise_for_status()
        check = json.loads((self.dir / "profile.argv").read_text().splitlines()[-1])
        self.assertEqual(check[2:], ["profile", "image-id", "base2", "--disk-size", "10G", "--approved", "--json"])
        for flag, status in [("wrong-image-id", 502), ("replaced-image", 422)]:
            path = self.dir / flag
            path.touch()
            reply = await self.client.patch(self.api, json={"name": "changed"})
            self.assertEqual(reply.status_code, status)
            self.assertNotIn("name", (await self.client.get(self.api)).json()["data"])
            for action in ("start", "restart"):
                reply = await self.client.post(self.api + "/" + action, json=self.context)
                self.assertEqual(reply.status_code, status)
                self.assertNotIn("private", reply.text)
            self.assertEqual(await self.backend._record(self.key), before)
            self.assertEqual(await self.backend.status("terminal-" + self.key), "running")
            path.unlink()
        (await self.client.post(self.api + "/stop", json=self.context)).raise_for_status()
        (self.dir / "replaced-image").touch()
        reply = await self.client.get("/files/cwd", headers=self.user)
        self.assertEqual(reply.status_code, 422)
        self.assertEqual(await self.backend._record(self.key), before)
        calls = [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]
        self.assertEqual(calls.count("ensure"), 1)
        self.assertEqual(calls.count("stop"), 1)
        self.assertNotIn("retire", calls)
        self.assertEqual(marker.read_text(), "preserve")

    async def test_revocation_and_lower_caps_block_launch_but_retain_maintenance(self):
        (await self.client.patch(self.api, json={"memory_limit": "2048Mi"})).raise_for_status()
        (await self.client.post(self.api + "/start", json=self.context)).raise_for_status()
        with patch.object(settings, "max_memory", "1Gi"):
            reply = await self.client.post(self.api + "/restart", json=self.context)
            self.assertEqual(reply.status_code, 422)
        self.assertEqual(await self.backend.status("terminal-" + self.key), "running")
        self.profile.write_text(self.profile.read_text().replace(self.approvals, "[managed_images]\n"))
        worker = await self.new_worker()
        with patch.object(app.state, "backend", worker):
            self.assertEqual((await self.client.get("/files/cwd", headers=self.user)).status_code, 422)
            (await self.client.post(self.api + "/stop", json=self.context)).raise_for_status()
            self.assertEqual((await self.client.post(self.api + "/start", json=self.context)).status_code, 422)
            (await self.client.request("DELETE", self.api + "/instance", json=self.context)).raise_for_status()
        self.assertFalse((self.dir / "homes" / self.key).exists())
