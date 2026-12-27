"""Opt-in two-guest test. Run on the test Terminals host as documented in docs/virtman.md."""
import asyncio
import json
import hmac
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import unittest
import uuid

import httpx
import websockets

from machines.utils.context import get_terminal_id


@unittest.skipUnless(os.environ.get("VMN_LIVE_URL"), "requires isolated Terminals and KVM host")
class VirtmanLiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_guests_through_proxy(self):
        url = os.environ["VMN_LIVE_URL"].rstrip("/")
        token = os.environ["MACHINES_API_KEY"]
        home = Path(os.environ["MACHINES_VIRTMAN_WORKSPACE_ROOT"])
        db = os.environ["VMN_LIVE_DB"]
        template = f"vmn-accept-{uuid.uuid4().hex}"
        images = [os.environ["VMN_LIVE_IMAGE"], os.environ["VMN_LIVE_REPLACEMENT"]]
        admin = {"Authorization": f"Bearer {token}"}
        def headers(user):
            return {**admin, "X-User-Id": user, "X-Machine-Template-Id": template}
        def instance(user):
            return get_terminal_id(template, "user:" + user)
        def generation(user):
            with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
                data, = con.execute("SELECT data FROM template_lifecycle_states WHERE id=?", (instance(user),)).fetchone()
                gen = json.loads(data)["virtman"]["generation"]
                self.assertNotIn("api_key", gen)
                keydata = Path(os.environ["MACHINES_VIRTMAN_KEY_FILE"]).read_bytes()
                context = f"{os.environ['MACHINES_VIRTMAN_OWNER']}/{instance(user)}/{gen['uuid']}"
                return {**gen, "api_key": hmac.digest(keydata, context.encode(), "sha256").hex()}
        def inspect(user, gen):
            result = subprocess.run([os.environ.get("MACHINES_VIRTMAN_BINARY", "vmn"), "--config",
                                     os.environ.get("MACHINES_VIRTMAN_CONFIG", "/etc/terminals/virtman.toml"),
                                     "managed", "inspect", "--owner", os.environ["MACHINES_VIRTMAN_OWNER"],
                                     "--instance", instance(user), "--uuid", gen["uuid"]],
                                    capture_output=True, check=True)
            return json.loads(result.stdout)
        async with httpx.AsyncClient(base_url=url, timeout=360, trust_env=False) as client:
            collection = "/api/v1/machines/templates"
            api = collection + "/" + template
            (await client.post(collection, headers=admin, json={"id": template, "data": {
                "scope": "user", "image": images[0], "memory_limit": "1024Mi",
                "storage": os.environ.get("VMN_LIVE_ROOT_GIB", "9") + "Gi",
            }})).raise_for_status()
            try:
                async def write(user):
                    result = await client.post("/files/write", headers=headers(user),
                                               json={"path": "/home/user/marker", "content": user})
                    result.raise_for_status()
                    self.assertEqual((home/instance(user)/"marker").read_text(), user)
                await asyncio.gather(write("alice"), write("bob"))
                a, b = generation("alice"), generation("bob")
                self.assertTrue(a["api_key"] != b["api_key"])
                self.assertNotEqual(a["uuid"], b["uuid"])
                initial_boot = inspect("alice", a)["boot_id"]
                self.assertTrue(initial_boot)
                spec = (await client.get("/openapi.json", headers=headers("alice"))).raise_for_status().json()
                self.assertIn("get", spec["paths"].get("/files/list", {}))
                self.assertNotIn("securitySchemes", spec.get("components", {}))
                socket_url = url.replace("http", "ws", 1) + "/events"
                async with websockets.connect(socket_url, additional_headers=headers("alice"), proxy=None) as ws:
                    await ws.send(json.dumps({"type": "auth", "token": token}))
                    await ws.send(json.dumps({"type": "subscribe", "ports": True}))
                    self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 30))["type"], "ports:change")
                async def reject_replacement(action, expected):
                    missing = os.environ.get("VMN_LIVE_INVALID_IMAGE")
                    if not missing:
                        return
                    (await client.patch(api, headers=admin, json={"image": missing})).raise_for_status()
                    try:
                        result = await client.post(api + "/" + action, headers=admin, json={"user_id": "alice"})
                        self.assertEqual(result.status_code, 422)
                        self.assertEqual(result.json()["code"], "invalid_request")
                        self.assertEqual(generation("alice")["uuid"], a["uuid"])
                        self.assertEqual(inspect("alice", a)["state"], expected)
                        self.assertEqual((home / instance("alice") / "marker").read_text(), "alice")
                    finally:
                        (await client.patch(api, headers=admin, json={"image": images[0]})).raise_for_status()

                invalid = await client.patch(api, headers=admin, json={"env": {"BAD-NAME": "x"}})
                self.assertEqual(invalid.status_code, 422)
                await reject_replacement("restart", "running")
                (await client.post(api+"/stop", headers=admin, json={"user_id": "alice"})).raise_for_status()
                await reject_replacement("start", "shutoff")
                stopped = inspect("alice", a)
                self.assertEqual(stopped["state"], "shutoff")
                self.assertIsNone(stopped["ipv4"])
                self.assertIsNone(stopped["boot_id"])
                capture = subprocess.run(
                    [os.environ.get("MACHINES_VIRTMAN_BINARY", "vmn"), "--config",
                     os.environ.get("MACHINES_VIRTMAN_CONFIG", "/etc/terminals/virtman.toml"), "baseline", a["uuid"],
                     template + "-capture", "--allow-credentials"], capture_output=True,
                )
                self.assertNotEqual(capture.returncode, 0)
                self.assertIn(b"managed", capture.stderr)
                (await client.post(api+"/start", headers=admin, json={"user_id": "alice"})).raise_for_status()
                self.assertEqual(generation("alice")["uuid"], a["uuid"])
                self.assertNotEqual(inspect("alice", a)["boot_id"], initial_boot)
                (await client.patch(api, headers=admin, json={"image": images[1]})).raise_for_status()
                (await client.post(api+"/restart", headers=admin, json={"user_id": "alice"})).raise_for_status()
                new = generation("alice")
                self.assertNotEqual(new["uuid"], a["uuid"])
                self.assertTrue(new["api_key"] != a["api_key"])
                guest = inspect("alice", new)
                for wrong in [a["api_key"], b["api_key"]]:
                    res = await client.get(f"http://{guest['ipv4']}:8000/files/cwd",
                                           headers={"Authorization": f"Bearer {wrong}"})
                    self.assertIn(res.status_code, (401, 403))
                for user in ["alice", "bob"]:
                    res = await client.get("/files/view", headers=headers(user), params={"path": "/home/user/marker"})
                    self.assertEqual(res.raise_for_status().text, user)
                (await client.request("DELETE", api+"/instance", headers=admin, json={"user_id":"alice"})).raise_for_status()
                self.assertFalse((home/instance("alice")).exists())
                self.assertEqual(inspect("bob", b)["state"], "running")
                self.assertEqual((home/instance("bob")/"marker").read_text(), "bob")
            finally:
                (await client.delete(api, headers=admin)).raise_for_status()
            self.assertFalse((home/instance("bob")).exists())
