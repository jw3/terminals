import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from machines.backends import create_backend
from machines.backends.base import ProvisioningError
from machines.backends.virtman import configuration
from machines.config import settings
from machines.models.base import Base
from machines.models.template import Template
from machines.utils.instances import change_instance

# External CLI double for wire-format, restart and ambiguous-response coverage.
CLI = """#!/usr/bin/env python3
import hashlib, json, os, pathlib, sys
root = pathlib.Path(__file__).parent
args = sys.argv[1:]
assert args[:1] == ['--config']
if hashlib.sha256(pathlib.Path(args[1]).read_bytes()).hexdigest() != os.environ['VMN_MANAGED_CONFIG_SHA256']:
    print(json.dumps(dict(version=1,error=dict(code='invalid_request'))))
    sys.exit(1)
if args[2:4] == ['profile', 'image-id']:
    assert args[5] == '--disk-size' and args[6].endswith('G') and args[7:] == ['--approved', '--json']
    assert not sys.stdin.buffer.read()
    image = args[4]
    with (root/'profile.argv').open('a') as log:
        log.write(json.dumps(args)+'\\n')
    if int(args[6][:-1]) < 6 or (root/'replaced-image').exists():
        print('private', file=sys.stderr)
        sys.exit(1)
    pin = '0' * 64 if (root/'wrong-image-id').exists() else hashlib.sha256(image.encode()).hexdigest()
    print(json.dumps(dict(version=1, image=image, image_id=pin, approved=True)))
    sys.exit(0)
assert args[2] == 'managed'
verb = args[3]
if verb in ('ensure', 'validate'):
    payload = sys.stdin.buffer.read()
    req = json.loads(payload)
    uid, key, owner = (req[k] for k in ('uuid','instance','owner'))
else:
    uid, key, owner = [args[args.index('--'+k)+1] for k in ('uuid','instance','owner')]
file = root/(uid+'.json')
obs = json.loads(file.read_text()) if file.exists() else dict(version=1, owner=owner, instance=key,
    uuid=uid, name='terminal-'+key, state='absent', started_at=None, ipv4=None)
with (root/'argv').open('a') as log:
    log.write(json.dumps(args)+'\\n')
def validation_id(data):
    return hashlib.sha256(data + (b'swapped' if (root/'swapped').exists() else b'')).hexdigest()
if verb == 'validate':
    (root/'validate.bytes').write_bytes(payload)
    if (root/'invalid').exists():
        print(json.dumps(dict(version=1,error=dict(code='invalid_request', message='private'))))
        sys.exit(1)
    incumbent = args[args.index('--incumbent-uuid')+1] if '--incumbent-uuid' in args else None
    if (root/'incompatible').exists():
        sys.exit(2)
    if (root/'mismatch').exists():
        incumbent = uid
    obs.update(state='validated', incumbent_uuid=incumbent)
    if not (root/'legacy').exists():
        obs['validation_id'] = 'bad' if (root/'invalid-pin').exists() else validation_id(payload)
    print(json.dumps(obs))
    sys.exit(0)
if verb == 'ensure':
    (root/'ensure.bytes').write_bytes(payload)
    (root/(uid+'.request')).write_text(json.dumps(req))
    obs.update(state='running',ipv4='192.0.2.10',generation_state='defined')
if verb == 'stop':
    obs['state']='shutoff'
if verb == 'retire':
    if '--replacement-stdin' in args:
        assert '--force' not in args and obs['state'] in {'absent', 'shutoff'}
        payload = sys.stdin.buffer.read()
        (root/'retire.bytes').write_bytes(payload)
        pin = args[args.index('--validation-id')+1]
        if pin != validation_id(payload):
            print(json.dumps(dict(version=1,error=dict(code='ownership_conflict'))))
            sys.exit(1)
        obs['validation_id'] = pin
    else:
        assert '--validation-id' not in args and not sys.stdin.buffer.read()
    if (root/'busy').exists():
        print(json.dumps(dict(version=1,error=dict(code='storage_in_use'))))
        sys.exit(1)
    obs.update(state='absent',generation_state='retired')
file.write_text(json.dumps(obs))
if verb == 'retire' and (root/'bad-echo').exists():
    obs['validation_id'] = '0'*64
loss = root/('lose' if verb == 'ensure' else 'lose-'+verb)
if loss.exists():
    loss.unlink()
    print(json.dumps(dict(version=1,error=dict(code='deadline_exceeded'))))
    sys.exit(1)
print(json.dumps(obs))
"""


class VirtmanFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        ws = self.dir/"homes"
        ws.mkdir(mode=0o700)
        key = self.dir/"secret"
        key.write_bytes(os.urandom(32))
        key.chmod(0o600)
        binary = self.dir/"vmn"
        binary.write_text(CLI)
        binary.chmod(0o700)
        self.profile = self.dir / "service.toml"
        images = ("base", "base2", "base3")
        self.approvals = "[managed_images]\n" + "".join(
            f'{image} = "{hashlib.sha256(image.encode()).hexdigest()}"\n' for image in images
        )
        self.profile.write_text(f'connection = "system"\nroot_data_dir = "{self.dir}"\nmanaged_workspace_root = "{ws}"\n'
                                + self.approvals)
        config = {"virtman_config": str(self.profile), "backend": "virtman", "virtman_workspace_root": str(ws), "virtman_key_file": str(key),
                  "virtman_owner": "fixture", "virtman_binary": str(binary), "image": "base",
                  "allowed_images": ",".join(images), "max_cpu": "1", "max_memory": "2048Mi", "max_storage": "12Gi"}
        for name, value in config.items():
            self.enterContext(patch.object(settings, name, value))
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.dir}/state.sqlite3")
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.sessions = sessions
        self.enterContext(patch("machines.utils.instances.engine", engine))
        for module in ["machines.backends.virtman", "machines.db.session", "machines.utils.template_lifecycle",
                       "machines.utils.template_specs"]:
            self.enterContext(patch(module+".async_session", sessions))
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        async with sessions() as s:
            s.add(Template(id="t", data={"scope": "user"}))
            await s.commit()
        self.backend = await self.new_worker()

    async def new_worker(self):
        backend = create_backend()
        await backend.client.aclose()
        def upstream(request):
            if not request.headers.get("authorization"):
                return httpx.Response(401)
            return httpx.Response(200, json={"home": "/home/user"})
        backend.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        self.addAsyncCleanup(backend.close)
        return backend


class VirtmanTests(VirtmanFixture):
    async def test_session_profile_uses_the_service_accounts_data_directory(self):
        data = self.dir / "data"
        storage = data / "virtman"
        storage.mkdir(parents=True)
        self.profile.write_text(f'connection = "session"\nmanaged_workspace_root = "{self.dir / "homes"}"\n'
                                + self.approvals)
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}):
            backend = await self.new_worker()
            self.assertEqual(backend.uri, "qemu:///session")
            self.assertEqual(backend.storage, storage)

    async def test_concurrent_requests_wait_for_the_same_cold_boot(self):
        second_worker = await self.new_worker()
        booting = asyncio.Event()
        ready = self.backend._ready

        async def slow_boot(key, generation, observation):
            booting.set()
            await asyncio.sleep(5.5)  # Exceeds the regular five-second lifecycle lock wait.
            return await ready(key, generation, observation)

        with patch.object(self.backend, "_ready", slow_boot):
            async with asyncio.TaskGroup() as clients:
                first = clients.create_task(self.backend.ensure_terminal("t", "user:a"))
                await asyncio.wait_for(booting.wait(), 10)
                second = clients.create_task(second_worker.ensure_terminal("t", "user:a"))
        self.assertEqual(first.result()["api_key"], second.result()["api_key"])
        calls = [json.loads(line)[3] for line in (self.dir / "argv").read_text().splitlines()]
        self.assertEqual(calls.count("ensure"), 1)

    async def test_cancel_during_initial_home_commit_preserves_identity_for_retry(self):
        key = self.backend._key("t", "user:a")
        entered, release = asyncio.Event(), asyncio.Event()
        save = self.backend._save

        async def delayed_save(key, state):
            entered.set()
            await release.wait()
            await save(key, state)

        with (
            patch.object(settings, "virtman_max_environments", 1),
            patch.object(self.backend, "_save", delayed_save),
        ):
            start = asyncio.create_task(self.backend.ensure_terminal("t", "user:a"))
            await asyncio.wait_for(entered.wait(), 5)
            start.cancel()
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await start
            self.assertFalse((self.dir / "argv").exists())
            other = await self.new_worker()
            recorded = await other._record(key, check_home=True)
            self.assertIsNotNone(recorded)
            await other.ensure_terminal("t", "user:a")
            self.assertEqual(await other._record(key, check_home=True), recorded)
            self.assertTrue((self.dir / (recorded["generation"]["uuid"] + ".request")).exists())

    async def test_cancel_during_stalled_home_commit_leaves_unrecorded_directory_alone(self):
        key = self.backend._key("t", "user:a")
        entered, finished = asyncio.Event(), asyncio.Event()

        async def stalled_save(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()

        with (
            patch("machines.backends.virtman._HOME_COMMIT_GRACE_SECONDS", .05),
            patch.object(self.backend, "_save", stalled_save),
        ):
            start = asyncio.create_task(self.backend.ensure_terminal("t", "user:a"))
            await asyncio.wait_for(entered.wait(), 5)
            start.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(start, 2)
            self.assertTrue(finished.is_set())
        other = await self.new_worker()
        self.assertIsNone(await other._record(key))
        with self.assertRaisesRegex(ProvisioningError, "Unrecorded workspace"):
            await other.ensure_terminal("t", "user:a")
        self.assertTrue((self.dir / "homes" / key).is_dir())
        self.assertFalse((self.dir / "argv").exists())

    async def test_fast_exit_preserves_observations_and_early_rejection(self):
        # Force vmn to exit before the event loop can feed a subprocess pipe.
        spawn = asyncio.create_subprocess_exec
        calls = []

        async def exited(*args, **kwargs):
            calls.append((args[4], kwargs["stdin"]))
            proc = await spawn(*args, **kwargs)
            await asyncio.wait_for(proc.wait(), 5)
            return proc

        key = self.backend._key("t", "user:a")
        gen = {"uuid": "72cde0cb-e165-466d-a15c-d2ce37db75c6"}
        with patch.object(asyncio, "create_subprocess_exec", exited):
            for verb, state in (("inspect", "absent"), ("stop", "shutoff"), ("retire", "absent")):
                obs = await self.backend._call(verb, key, gen)
                self.assertEqual(obs["state"], state)
            # A changed profile is rejected before vmn reads the ensure request.
            self.profile.write_text(self.profile.read_text() + "\n")
            with self.assertRaisesRegex(ProvisioningError, "invalid_request"):
                await self.backend._call("ensure", key, gen, {"version": 1})
        self.assertEqual([verb for verb, _ in calls], ["inspect", "stop", "retire", "ensure"])
        self.assertTrue(all(stdin == asyncio.subprocess.DEVNULL for _, stdin in calls[:3]))

    async def test_lost_success_restart_replacement_and_cleanup_failure(self):
        key = self.backend._key("t", "user:a")
        (self.dir/"lose").touch()
        with self.assertRaisesRegex(ProvisioningError, "deadline_exceeded"):
            await self.backend.ensure_terminal("t", "user:a")
        other = await self.new_worker()
        info = await other.ensure_terminal("t", "user:a")
        before = await other._record(key)
        uid = before["generation"]["uuid"]
        self.assertNotIn(info["api_key"], json.dumps(before))
        self.assertNotIn(info["api_key"], (self.dir/"argv").read_text())
        req = json.loads((self.dir/(uid+".request")).read_text())
        self.assertEqual(req["guest_config"]["env"]["OPEN_TERMINAL_API_KEY"], info["api_key"])
        marker = self.dir/"homes"/key/"mine"
        marker.write_text("keep")
        await change_instance(other, "t", "user:a", "restart")
        self.assertEqual((await other._record(key))["generation"]["uuid"], uid)
        (self.dir/"busy").touch()
        with self.assertRaisesRegex(ProvisioningError, "storage_in_use"):
            await other._retire(key, await other._record(key))
        self.assertTrue(marker.exists())
        (self.dir/"busy").unlink()
        changed = await other._ensure_terminal("t", "user:a", {"image":"base2"})
        self.assertTrue(changed["api_key"] != info["api_key"])
        self.assertEqual(marker.read_text(), "keep")
        await change_instance(other, "t", "user:a", "delete")
        self.assertFalse(marker.parent.exists())

    async def test_service_config_change_cannot_redirect_a_generation(self):
        key = self.backend._key("t", "user:a")
        await self.backend.ensure_terminal("t", "user:a")
        argv = [json.loads(line) for line in (self.dir/"argv").read_text().splitlines()]
        self.assertTrue(all(args[:3] == ["--config", str(self.profile), "managed"] for args in argv))
        self.profile.write_text(self.profile.read_text().replace('"system"', '"session"'))
        with self.assertRaisesRegex(ProvisioningError, "invalid_request"):
            await self.backend.stop(key)
        replacement = await self.new_worker()
        with self.assertRaisesRegex(ProvisioningError, "changed"):
            await replacement.stop(key)
        alternate_store = self.dir / "second-store"
        alternate_store.mkdir()
        self.profile.write_text(self.profile.read_text().replace('"session"', '"qemu:///system"')
                                .replace(f'root_data_dir = "{self.dir}"', f'root_data_dir = "{alternate_store}"'))
        moved = await self.new_worker()
        with self.assertRaisesRegex(ProvisioningError, "changed"):
            await moved.stop(key)
        self.assertEqual(len(argv), len((self.dir/"argv").read_text().splitlines()))

    async def test_readiness_requires_authentication_and_correct_home(self):
        await self.backend.client.aclose()
        self.backend.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        with self.assertRaisesRegex(ProvisioningError, "unauthenticated"):
            await self.backend.ensure_terminal("t", "user:b")
        await self.backend.client.aclose()
        self.backend.client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"home":"/wrong"}) if "authorization" in r.headers else httpx.Response(401)))
        with patch.object(settings, "provision_timeout_seconds", .4), self.assertRaisesRegex(ProvisioningError, "deadline"):
            await self.backend.ensure_terminal("t", "user:b")

    async def test_rejects_invalid_template_and_unowned_home(self):
        for spec in [{"network_profile":"custom"}, {"storage_mode":"shared"}, {"restricted":True},
                     {"cpu_limit":"500m"}, {"memory_limit":"1"}, {"storage":"1Mi"}, {"image":"other"},
                     {"env":{"OPEN_TERMINAL_ALLOWED_DOMAINS":"example.org"}}]:
            with self.subTest(spec=spec), self.assertRaises(ProvisioningError):
                configuration(spec)
        existing = self.dir/"homes"/self.backend._key("t", "user:c")
        existing.mkdir()
        (existing/"untouched").touch()
        with self.assertRaises((FileExistsError, ProvisioningError)):
            await self.backend.ensure_terminal("t", "user:c")
        with self.assertRaises(ProvisioningError):
            await change_instance(self.backend, "t", "user:c", "delete")
        self.assertTrue((existing/"untouched").exists())


    async def test_failed_reset_is_recovered_before_next_boot(self):
        await self.backend.ensure_terminal("t", "user:a")
        key = self.backend._key("t", "user:a")
        directory = self.dir/"homes"/key
        marker = directory/"clear-on-reset"
        marker.touch()
        (self.dir/"busy").touch()
        with self.assertRaisesRegex(ProvisioningError, "storage_in_use"):
            await change_instance(self.backend, "t", "user:a", "reset")
        self.assertTrue(marker.is_file())
        (self.dir/"busy").unlink()
        worker = await self.new_worker()
        await worker.ensure_terminal("t", "user:a")
        self.assertTrue(directory.is_dir())
        self.assertFalse(marker.exists())

    async def test_replaced_workspace_blocks_delete(self):
        await self.backend.ensure_terminal("t", "user:a")
        key = self.backend._key("t", "user:a")
        directory = self.dir/"homes"/key
        directory.rename(directory.with_name("original"))
        replacement = self.dir/"unrelated"
        replacement.mkdir()
        (replacement/"marker").touch()
        directory.symlink_to(replacement, target_is_directory=True)
        with self.assertRaisesRegex(ProvisioningError, "identity changed"):
            await change_instance(self.backend, "t", "user:a", "delete")
        self.assertTrue((replacement/"marker").exists())
        self.assertIsNotNone(await self.backend._record(key))
