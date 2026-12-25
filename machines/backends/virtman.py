"""Terminals adapter for the version 1 local vmn managed protocol."""
import asyncio
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import stat
import tomllib
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx

from machines.backends.base import Backend, ProvisioningError, parse_started_at
from machines.config import settings
from machines.db.session import async_session
from machines.models.template import TemplateLifecycleState
from machines.utils.context import DEFAULT_CONTEXT_ID
from machines.utils.env import build_terminal_env
from machines.utils.instances import instance_lock
from machines.utils.parsing import parse_cpu_nanos, parse_size


def configuration(spec):
    allowed = {"name", "scope", "image", "env", "cpu_limit", "memory_limit", "storage",
               "idle_timeout_minutes", "retention_period_minutes", "max_lifetime_minutes"}
    if set(spec) - allowed or "OPEN_TERMINAL_ALLOWED_DOMAINS" in (spec.get("env") or {}):
        raise ProvisioningError("Template requests options unsupported by the local Virtman backend")
    image = spec.get("image", settings.image)
    patterns = [p.strip() for p in settings.allowed_images.split(",") if p.strip()]
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", image) or not any(
        fnmatch.fnmatchcase(image, pattern) for pattern in patterns
    ):
        raise ProvisioningError("Select an approved Virtman registry image")

    def units(field, default, parse, divisor, cap):
        try:
            size = parse(spec.get(field, default))
            count, remainder = divmod(size, divisor)
            if count < 1 or remainder or (cap and size > parse(cap)):
                raise ValueError()
            return count
        except (ValueError, TypeError, OverflowError):
            raise ProvisioningError(f"Invalid whole-unit Virtman resource: {field}") from None

    return {
        "image": image,
        "vcpus": units("cpu_limit", "1", parse_cpu_nanos, 10**9, settings.max_cpu),
        "memory_mib": units("memory_limit", "2048Mi", parse_size, 2**20, settings.max_memory),
        "root_disk_gib": units("storage", "12Gi", parse_size, 2**30, settings.max_storage),
        "env": build_terminal_env(spec.get("env"), cpu_limit=spec.get("cpu_limit"),
                                  memory_limit=spec.get("memory_limit")),
    }


@contextmanager
def _managed_stdin(request):
    # A fast inspect or rejected ensure can exit before uvloop writes to a pipe.
    # Supply stdin at launch so the response survives even an immediate exit.
    if request is None:
        yield asyncio.subprocess.DEVNULL
        return
    with os.fdopen(os.memfd_create("vmn-request"), "w+b") as stream:
        stream.write(json.dumps(request).encode())
        stream.seek(0)
        yield stream


class VirtmanBackend(Backend):
    def __init__(self):
        # WebUI requests the working directory and terminal capabilities together on first use.
        super().__init__(provision_lock_timeout=settings.provision_timeout_seconds)
        self.root = Path(settings.virtman_workspace_root)
        if (not self.root.is_absolute() or self.root.resolve(strict=True) != self.root
                or not self.root.is_dir() or self.root.stat().st_mode & 0o022):
            raise ValueError("Configure a protected, existing Virtman workspace root")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", settings.virtman_owner):
            raise ValueError("Configure a stable Virtman installation owner")
        self.config_path = Path(settings.virtman_config)
        if not self.config_path.is_absolute():
            raise ValueError("Configure an absolute Virtman config path")
        raw = self.config_path.read_bytes()
        try:
            profile = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeError, tomllib.TOMLDecodeError):
            raise ValueError("Invalid Virtman TOML configuration") from None
        connection = profile.get("connection")
        if connection not in ("system", "session", "qemu:///system", "qemu:///session"):
            raise ValueError("Select a local QEMU connection in the Virtman config")
        self.uri = connection if connection.startswith("qemu:") else f"qemu:///{connection}"
        if profile.get("managed_workspace_root") != str(self.root):
            raise ValueError("Terminals and Virtman must select the same workspace parent")
        if "root_data_dir" in profile:
            self.storage = Path(profile["root_data_dir"])
        elif self.uri == "qemu:///session":
            data = Path(os.environ.get("XDG_DATA_HOME", ""))
            self.storage = (data if data.is_absolute() else Path.home() / ".local/share") / "virtman"
        else:
            self.storage = Path("/var/lib/vman")
        if not self.storage.is_absolute() or self.storage.resolve(strict=True) != self.storage or not self.storage.is_dir():
            raise ValueError("Configure a canonical Virtman storage directory")
        self.storage_identity = self._storage_id()
        self.config_digest = hashlib.sha256(raw).hexdigest()
        # A dedicated installation secret lets workers reconstruct a per-generation key
        # without putting credentials in lifecycle JSON, SQL parameters or logs.
        fd = os.open(settings.virtman_key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as key_file:
            meta = os.fstat(key_file.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077 or meta.st_uid != os.geteuid():
                raise ValueError("Virtman key file must be private and service-owned")
            self.secret = key_file.read(65)
        if len(self.secret) != 32:
            raise ValueError("Virtman key file must contain 32 random bytes")
        self.root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=3)

    async def _record(self, key):
        async with async_session() as session:
            row = await session.get(TemplateLifecycleState, key)
            state = (row.data or {}).get("virtman") if row else None
        if state and (state["scope"] != self._scope()
                      or state.get("storage", self.storage_identity) != self.storage_identity):
            raise ProvisioningError("Virtman installation, storage or workspace root changed")
        return state

    def _guest_key(self, key, gen):
        return hmac.digest(self.secret, f"{settings.virtman_owner}/{key}/{gen['uuid']}".encode(), "sha256").hex()

    def _storage_id(self):
        st = self.storage.stat()
        return [str(self.storage), st.st_dev, st.st_ino]

    def _scope(self):
        if self._storage_id() != self.storage_identity:
            raise ProvisioningError("Virtman storage root changed")
        st = os.fstat(self.root_fd)
        if not os.path.samestat(st, self.root.lstat()) or st.st_mode & 0o022:
            raise ProvisioningError("Virtman workspace parent changed")
        return [settings.virtman_owner, self.uri, str(self.root), st.st_dev, st.st_ino,
                hashlib.sha256(self.secret).hexdigest()]

    async def _save(self, key, state):
        if state is not None:
            state.setdefault("storage", self.storage_identity)
        # The caller owns Terminals' cross-worker instance lock.
        async with async_session() as session:
            row = await session.get(TemplateLifecycleState, key)
            if row is None:
                raise ProvisioningError("Missing Terminals lifecycle row")
            row.data = {**(row.data or {}), "virtman": state}
            await session.commit()

    async def _call(self, verb, key, gen, request=None):
        timeout = settings.virtman_command_timeout_seconds
        args = [settings.virtman_binary, "--config", str(self.config_path), "managed", verb]
        if verb == "ensure":
            args += ["--stdin", "--timeout", str(timeout)]
        else:
            args += ["--owner", settings.virtman_owner, "--instance", key, "--uuid", gen["uuid"]]
            if verb != "inspect":
                args += ["--timeout", str(timeout)]
                if settings.virtman_force:
                    args += ["--force"]
        try:
            with _managed_stdin(request) as stdin:
                proc = await asyncio.create_subprocess_exec(
                    *args, stdin=stdin, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={**os.environ, "VMN_MANAGED_CONFIG_SHA256": self.config_digest},
                )
        except OSError:
            raise ProvisioningError("Could not launch vmn") from None
        try:
            async with asyncio.timeout(timeout + 2):
                raw, _ = await proc.communicate()
        except TimeoutError:
            raise ProvisioningError("Virtman command timed out") from None
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        try:
            obs = json.loads(raw)
            if not isinstance(obs, dict) or obs.get("version") != 1:
                raise ValueError()
            if proc.returncode:
                code = obs.get("error", {}).get("code")
                known = {"invalid_request", "ownership_conflict", "connection_failed", "deadline_exceeded",
                         "storage_in_use", "incomplete_inventory", "storage_failed", "bootstrap_failed", "invalid_state"}
                raise ProvisioningError("Virtman: " + (code if code in known else "command failed"))
            if (obs["uuid"] != gen["uuid"] or obs["owner"] != settings.virtman_owner or
                    obs["instance"] != key or (obs["state"] != "absent" and obs["name"] != f"terminal-{key}")):
                raise ValueError()
            return obs
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ProvisioningError("Invalid Virtman protocol response") from None

    async def _home(self, key, state):
        scope = self._scope()
        if state is None:
            # The trusted parent is shared by all workers. A lost DB commit cannot grant adoption.
            try:
                os.mkdir(key, mode=0o700, dir_fd=self.root_fd)
            except FileExistsError:
                raise ProvisioningError("Unrecorded workspace requires operator review") from None
            st = os.stat(key, dir_fd=self.root_fd, follow_symlinks=False)
            os.fsync(self.root_fd)
            state = {"scope": scope, "home": [st.st_dev, st.st_ino], "generation": None}
            await self._save(key, state)
        self._check_home(key, state)
        return state

    def _check_home(self, key, state):
        try:
            st = os.stat(key, dir_fd=self.root_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise ProvisioningError("Recorded Virtman workspace is missing") from None
        if not stat.S_ISDIR(st.st_mode) or [st.st_dev, st.st_ino] != state["home"]:
            raise ProvisioningError("Virtman workspace identity changed")

    async def _retire(self, key, state):
        gen = state.get("generation")
        if gen:
            gen["retiring"] = True
            await self._save(key, state)
            obs = await self._call("retire", key, gen)
            if obs["state"] != "absent" or obs.get("generation_state") != "retired":
                raise ProvisioningError("Virtman retirement is incomplete")
            state["generation"] = None
            await self._save(key, state)

    async def _ready(self, key, gen, obs):
        credential = self._guest_key(key, gen)
        while obs["state"] == "running":
            if obs["ipv4"]:
                ip = str(ipaddress.IPv4Address(obs["ipv4"]))
                url = f"http://{ip}:8000/files/cwd"
                try:
                    denied = await self.client.get(url)
                    if denied.status_code == 200:
                        raise ProvisioningError("Guest endpoint permits unauthenticated requests")
                    if denied.status_code in (401, 403):
                        res = await self.client.get(url, headers={"Authorization": f"Bearer {credential}"})
                        if res.status_code == 200 and res.json().get("home") == "/home/user":
                            return dict(workload_name=f"terminal-{key}", host=ip, port=8000,
                                        api_key=credential, started_at=parse_started_at(obs.get("started_at")))
                except (httpx.TransportError, ValueError):
                    pass
            await asyncio.sleep(.5)
            obs = await self._call("inspect", key, gen)
        raise ProvisioningError("Guest stopped before Open Terminal became ready")

    async def _ensure_terminal(self, template_id, context_id=DEFAULT_CONTEXT_ID, spec=None):
        key = self._key(template_id, context_id)
        cfg = configuration(spec or {})
        state = await self._record(key)
        if state and state.get("resetting"):
            await self.reset(template_id, context_id, spec)
            state = None
        gen = state and state["generation"]
        fingerprint = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
        try:
            async with asyncio.timeout(settings.provision_timeout_seconds):
                obs = await self._call("inspect", key, gen) if gen else None
                if gen and gen.get("retiring"):
                    await self._retire(key, state)
                    gen = obs = None
                if not obs or obs["state"] != "running":
                    if await self._apply_due_reset(template_id, context_id, spec):
                        state = await self._record(key)
                        gen = None
                    state = await self._home(key, state)
                    if gen and gen["config"] != fingerprint:
                        await self._retire(key, state)
                        gen = None
                    if not gen:
                        gen = {"uuid": str(uuid.uuid4()), "config": fingerprint}
                        state["generation"] = gen
                        await self._save(key, state)
                    request = {k: v for k, v in cfg.items() if k != "env"}
                    request.update(version=1, owner=settings.virtman_owner, instance=key, uuid=gen["uuid"],
                                   name=f"terminal-{key}", workspace={"source": str(self.root/key), "target": "/home/user"},
                                   guest_config={"env": {**cfg["env"], "OPEN_TERMINAL_API_KEY": self._guest_key(key, gen)}})
                    obs = await self._call("ensure", key, gen, request)
                info = await self._ready(key, gen, obs)
        except TimeoutError:
            raise ProvisioningError("Guest readiness deadline exceeded; retry this environment") from None
        return info

    async def get_terminal_info(self, template_id, context_id=DEFAULT_CONTEXT_ID):
        key = self._key(template_id, context_id)
        async with instance_lock(key):
            state = await self._record(key)
            gen = state and state["generation"]
            if gen and not gen.get("retiring"):
                try:
                    async with asyncio.timeout(settings.provision_timeout_seconds):
                        obs = await self._call("inspect", key, gen)
                        if obs["state"] == "running":
                            return await self._ready(key, gen, obs)
                except TimeoutError:
                    raise ProvisioningError("Guest readiness deadline exceeded") from None
        return None

    async def status(self, name):
        key = name.removeprefix("terminal-")
        state = await self._record(key)
        gen = state and state["generation"]
        if not gen:
            return "missing"
        value = (await self._call("inspect", key, gen))["state"]
        return {"absent": "missing", "shutoff": "stopped"}.get(value, value)

    async def stop(self, key):
        state = await self._record(key)
        if state and state["generation"]:
            obs = await self._call("stop", key, state["generation"])
            if obs["state"] not in {"absent", "shutoff", "crashed"}:
                raise ProvisioningError("Guest is still active")

    async def reset(self, template_id, context_id=DEFAULT_CONTEXT_ID, spec=None):
        key = self._key(template_id, context_id)
        state = await self._record(key)
        if state is None:
            if os.path.lexists(self.root/key):
                raise ProvisioningError("Unrecorded workspace requires operator review")
            return
        state["resetting"] = True
        await self._save(key, state)
        await self._retire(key, state)
        if os.path.lexists(self.root/key):
            def remove():
                self._check_home(key, state)
                shutil.rmtree(key, dir_fd=self.root_fd)
                os.fsync(self.root_fd)
            removal = asyncio.create_task(asyncio.to_thread(remove))
            try:
                await asyncio.shield(removal)
            except asyncio.CancelledError:
                await removal
                raise
        await self._save(key, None)
        self.forget(key)

    async def _reaper_info(self, row):
        # Another worker may have restarted or replaced the guest since our last request.
        state = await self._record(row.id)
        gen = state and state["generation"]
        if gen:
            obs = await self._call("inspect", row.id, gen)
            if obs["state"] == "running":
                return {"started_at": parse_started_at(obs["started_at"])}
        return None

    async def close(self):
        await self.client.aclose()
        if self.root_fd is not None:
            os.close(self.root_fd)
            self.root_fd = None
