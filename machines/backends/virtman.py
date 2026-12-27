"""Terminals adapter for the version 1 local vmn managed protocol."""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import stat
import time
import tomllib
import uuid
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

import httpx

from machines.backends.base import Backend, parse_started_at
from machines.backends.errors import ManagedError
from machines.backends.virtman_quota import admission, record_resources
from machines.backends.workspace_quota import ensure_workspace_quota
from machines.config import settings
from machines.db.session import async_session
from machines.models.template import TemplateLifecycleState
from machines.utils.context import DEFAULT_CONTEXT_ID
from machines.utils.env import build_terminal_env
from machines.utils.instances import instance_lock, stop_instance
from machines.utils.parsing import parse_cpu_nanos, parse_size
from machines.utils.template_lifecycle import observe_terminal_boot


REQUEST_LIMIT = 65_536
_HOME_COMMIT_GRACE_SECONDS = 1.0
_IMAGE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")


def _payload(cfg, key, uid, root, credential):
    """Serialize once for validation, guarded retirement and ensure. Never persist these bytes."""
    request = {k: v for k, v in cfg.items() if k != "env"}
    request.update(version=1, owner=settings.virtman_owner, instance=key, uuid=uid,
                   name=f"terminal-{key}", workspace={"source": str(root / key), "target": "/home/user"},
                   guest_config={"env": {**cfg["env"], "OPEN_TERMINAL_API_KEY": credential}})
    try:
        raw = json.dumps(request, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()
    except (UnicodeError, TypeError, ValueError):
        raise ManagedError("invalid_request", "Invalid guest configuration encoding") from None
    if len(raw) > REQUEST_LIMIT:
        raise ManagedError("invalid_request", "The managed guest request exceeds 65,536 bytes")
    return raw


def configuration(spec):
    allowed = {"name", "scope", "image", "env", "cpu_limit", "memory_limit", "storage",
               "idle_timeout_minutes", "retention_period_minutes", "max_lifetime_minutes"}
    env = spec.get("env", {})
    if not isinstance(env, dict) or any(
        not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", k)
        or not isinstance(v, str) or "\0" in v for k, v in env.items()
    ):
        raise ManagedError("invalid_request", "Use valid environment names and string values without NUL")
    if set(spec) - allowed or {"OPEN_TERMINAL_ALLOWED_DOMAINS", "OPEN_TERMINAL_API_KEY"}.intersection(env):
        raise ManagedError("invalid_request", "Template requests options unsupported by the local Virtman backend")
    image = spec.get("image", settings.image)
    names = [name.strip() for name in settings.allowed_images.split(",")]
    if not all(_IMAGE_NAME.fullmatch(name) for name in names) or image not in names:
        raise ManagedError("invalid_request", "Select an approved Virtman registry image")

    def units(field, default, parse, divisor, cap):
        # Avoid rounding a fractional resource up or down to a whole unit,
        # including quantities below a nanocore or byte.
        def exact(value):
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)", str(value).strip())
            if not match or match[2] not in (("", "m") if field == "cpu_limit" else ("", "Ki", "Mi", "Gi", "Ti")):
                raise ValueError
            return Fraction(match[1]) * parse("1" + match[2])

        try:
            size = exact(spec.get(field, default))
            count, remainder = divmod(size, divisor)
            ceiling, fraction = divmod(exact(cap), divisor)
            maximum = 2**32 - 1 if field == "cpu_limit" else (2**64 - 1) // divisor
            if not 1 <= count <= ceiling <= maximum or remainder or fraction:
                raise ValueError()
            return count
        except (ValueError, TypeError, OverflowError):
            raise ManagedError("invalid_request", f"Invalid whole-unit Virtman resource: {field}") from None

    cfg = {
        "image": image,
        "vcpus": units("cpu_limit", "1", parse_cpu_nanos, 10**9, settings.max_cpu),
        "memory_mib": units("memory_limit", "2048Mi", parse_size, 2**20, settings.max_memory),
        "root_disk_gib": units("storage", "12Gi", parse_size, 2**30, settings.max_storage),
        "env": build_terminal_env(spec.get("env"), cpu_limit=spec.get("cpu_limit"),
                                  memory_limit=spec.get("memory_limit")),
    }
    # Instance ID, UUID and key have fixed-width ASCII encodings for every scope.
    _payload(cfg, "0" * 32, str(uuid.UUID(int=1)), Path(settings.virtman_workspace_root), "0" * 64)
    return cfg


@contextmanager
def _managed_stdin(request):
    # A fast inspect or rejected ensure can exit before uvloop writes to a pipe.
    # Supply stdin at launch so the response survives even an immediate exit.
    if request is None:
        yield asyncio.subprocess.DEVNULL
        return
    with os.fdopen(os.memfd_create("vmn-request"), "w+b") as stream:
        stream.write(request if isinstance(request, bytes) else json.dumps(request).encode())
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
        self.managed_images = profile.get("managed_images")
        # An explicit empty table revokes every image without blocking stop or removal.
        if not isinstance(self.managed_images, dict) or any(
            not _IMAGE_NAME.fullmatch(image) or not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{64}", pin)
            for image, pin in self.managed_images.items()
        ):
            raise ValueError("Configure [managed_images] with exact Virtman names and image IDs")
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

    async def _record(self, key, *, check_home=False):
        async with async_session() as session:
            row = await session.get(TemplateLifecycleState, key)
            if row and not isinstance(row.data, (dict, type(None))):
                raise ManagedError("invalid_state", "Invalid Virtman lifecycle record")
            state = (row.data or {}).get("virtman") if row else None
        if state is not None:
            if not isinstance(state, dict) or state.get("scope") != self._scope() or (
                state.get("storage", self.storage_identity) != self.storage_identity
            ):
                raise ManagedError("ownership_conflict", "Virtman installation, storage or workspace root changed")
            try:
                gen = state["generation"]
                if gen is not None:
                    if (str(uuid.UUID(gen["uuid"])) != gen["uuid"]
                            or not re.fullmatch("[a-f0-9]{64}", gen["config"])):
                        raise ValueError
                if "replacement" in state:
                    pending = state["replacement"]
                    candidate = pending["candidate"]
                    if (pending["phase"] not in {"validated", "retiring", "ensuring"}
                            or str(uuid.UUID(pending["incumbent"])) != pending["incumbent"]
                            or not re.fullmatch("[a-f0-9]{64}", candidate["config"])
                            or str(uuid.UUID(candidate["uuid"])) != candidate["uuid"]
                            or candidate["uuid"] == pending["incumbent"]):
                        raise ValueError
                    expected = candidate["uuid"] if pending["phase"] == "ensuring" else pending["incumbent"]
                    if (not gen or gen["uuid"] != expected
                            or (pending["phase"] == "ensuring" and gen["config"] != candidate["config"])):
                        raise ManagedError("ownership_conflict")
                if check_home and (not state.get("resetting") or gen is not None):
                    self._check_home(key, state)
            except (KeyError, ValueError, TypeError, AttributeError):
                raise ManagedError("invalid_state", "Invalid Virtman lifecycle record") from None
        return state

    def _guest_key(self, key, gen):
        return hmac.digest(self.secret, f"{settings.virtman_owner}/{key}/{gen['uuid']}".encode(), "sha256").hex()

    def _storage_id(self):
        st = self.storage.stat()
        return [str(self.storage), st.st_dev, st.st_ino]

    def _scope(self):
        try:
            if self._storage_id() != self.storage_identity:
                raise ManagedError("ownership_conflict", "Virtman storage root changed")
            st = os.fstat(self.root_fd)
            if not os.path.samestat(st, self.root.lstat()) or st.st_mode & 0o022:
                raise ManagedError("ownership_conflict", "Virtman workspace parent changed")
        except OSError:
            raise ManagedError("storage_failed") from None
        return [settings.virtman_owner, self.uri, str(self.root), st.st_dev, st.st_ino,
                hashlib.sha256(self.secret).hexdigest()]

    async def _save(self, key, state):
        if state is not None:
            state.setdefault("storage", self.storage_identity)
        # The caller owns Terminals' cross-worker instance lock.
        async with async_session() as session:
            row = await session.get(TemplateLifecycleState, key)
            if row is None:
                raise ManagedError("invalid_state", "Missing Terminals lifecycle row")
            row.data = {**(row.data or {}), "virtman": state}
            await session.commit()

    async def _invoke(self, args, request=None):
        try:
            with _managed_stdin(request) as stdin:
                proc = await asyncio.create_subprocess_exec(
                    settings.virtman_binary, "--config", str(self.config_path), *args,
                    stdin=stdin, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={**os.environ, "VMN_MANAGED_CONFIG_SHA256": self.config_digest},
                )
        except OSError:
            raise ManagedError("connection_failed", "Could not launch vmn") from None
        try:
            async with asyncio.timeout(settings.virtman_command_timeout_seconds + 2):
                raw, _ = await proc.communicate()
        except TimeoutError:
            raise ManagedError("deadline_exceeded", "Virtman command timed out") from None
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        return proc.returncode, raw

    async def verify_image(self, cfg):
        """Check the approved file and requested root capacity without using a workspace."""
        image = cfg["image"]
        pin = self.managed_images.get(image)
        if not pin:
            raise ManagedError("invalid_request", "Select an approved Virtman registry image")
        status, raw = await self._invoke(["profile", "image-id", image, "--disk-size",
                                          f"{cfg['root_disk_gib']}G", "--approved", "--json"])
        if status:
            raise ManagedError("invalid_request", "Check the approved Virtman image and root disk capacity")
        try:
            result = json.loads(raw)
            if (type(result["version"]) is not int or result["version"] != 1 or "error" in result
                    or result["image"] != image or result["approved"] is not True or result["image_id"] != pin):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ManagedError("invalid_response") from None

    async def _call(self, verb, key, gen, request=None, *, incumbent=None, validation_id=None):
        timeout = settings.virtman_command_timeout_seconds
        args = ["managed", verb]
        if verb in {"ensure", "validate"}:
            args += ["--stdin", "--timeout", str(timeout)]
            if verb == "validate" and incumbent is not None:
                args += ["--incumbent-uuid", incumbent]
        else:
            args += ["--owner", settings.virtman_owner, "--instance", key, "--uuid", gen["uuid"]]
            if verb != "inspect":
                args += ["--timeout", str(timeout)]
                if verb == "retire" and (request is not None or validation_id is not None):
                    if not request or not validation_id:
                        raise ManagedError("invalid_state")
                    args += ["--replacement-stdin", "--validation-id", validation_id]
                elif settings.virtman_force:
                    args += ["--force"]
        status, raw = await self._invoke(args, request)
        try:
            obs = json.loads(raw)
            if not isinstance(obs, dict) or type(obs.get("version")) is not int or obs["version"] != 1:
                raise ValueError()
            if status:
                raise ManagedError(obs["error"]["code"])
            if "error" in obs:
                raise ValueError
            if (obs["uuid"] != gen["uuid"] or obs["owner"] != settings.virtman_owner or
                    obs["instance"] != key or (obs["state"] != "absent" and obs["name"] != f"terminal-{key}")):
                raise ValueError()
            if verb == "validate":
                if (obs["state"] != "validated" or obs["incumbent_uuid"] != incumbent
                        or not re.fullmatch("[0-9a-f]{64}", obs["validation_id"])):
                    raise ValueError
            elif obs["state"] not in {"absent", "running", "shutoff", "shutdown", "paused", "blocked",
                                     "crashed", "pmsuspended"}:
                raise ValueError
            if validation_id is not None and obs["validation_id"] != validation_id:
                raise ValueError
            if obs["state"] == "running":
                if obs["ipv4"] is not None:
                    ipaddress.IPv4Address(obs["ipv4"])
                if any(obs.get(k) is not None and not isinstance(obs[k], str) for k in ("boot_id", "started_at")):
                    raise ValueError
            return obs
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ManagedError("invalid_response") from None

    async def _save_new_home(self, key, state):
        # mkdir already succeeded. Keep the instance and admission locks while
        # recording its identity, even if the startup deadline just expired.
        commit = asyncio.create_task(self._save(key, state))
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(commit, timeout=_HOME_COMMIT_GRACE_SECONDS)
            except TimeoutError:
                # The stalled task was cancelled and joined. An unrecorded
                # directory still requires operator review on the next start.
                pass
            raise

    async def _home(self, key, state, *, generation=None):
        if generation:
            async with admission(async_session, key, generation):
                if state is None:
                    scope = self._scope()
                    # A lost DB commit cannot grant adoption of an unrecorded directory.
                    try:
                        os.mkdir(key, mode=0o700, dir_fd=self.root_fd)
                    except FileExistsError:
                        raise ManagedError("ownership_conflict", "Unrecorded workspace requires operator review") from None
                    st = os.stat(key, dir_fd=self.root_fd, follow_symlinks=False)
                    os.fsync(self.root_fd)
                    state = {"scope": scope, "home": [st.st_dev, st.st_ino], "generation": generation}
                    await self._save_new_home(key, state)
                else:
                    state["generation"] = generation
                    await self._save(key, state)
        self._check_home(key, state)
        await ensure_workspace_quota(key, state["home"])
        return state

    def _check_home(self, key, state):
        try:
            st = os.stat(key, dir_fd=self.root_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise ManagedError("ownership_conflict", "Recorded Virtman workspace is missing") from None
        except OSError:
            raise ManagedError("storage_failed") from None
        if not stat.S_ISDIR(st.st_mode) or [st.st_dev, st.st_ino] != state["home"]:
            raise ManagedError("ownership_conflict", "Virtman workspace identity changed")

    async def _retire(self, key, state, *, payload=None):
        gen = state.get("generation")
        if gen:
            pending = state.get("replacement")
            if bool(pending) != bool(payload):
                raise ManagedError("invalid_state")
            gen["retiring"] = True
            await self._save(key, state)
            obs = await self._call("retire", key, gen, payload,
                                   validation_id=pending["validation_id"] if pending else None)
            if obs["state"] != "absent" or obs.get("generation_state") != "retired":
                raise ManagedError("invalid_state", "Virtman retirement is incomplete")
            state["generation"] = pending["candidate"] if pending else None
            if pending:
                pending["phase"] = "ensuring"
            await self._save(key, state)

    async def _probe_guest(self, ip, credential, *, current):
        """A successful rejection and an authenticated home identify Open Terminal."""
        url = f"http://{ip}:8000/files/cwd"
        try:
            denied = await self.client.get(url)
            if denied.status_code == 200:
                raise ManagedError("bootstrap_failed", "Guest endpoint permits unauthenticated requests")
            if denied.status_code not in (401, 403):
                return False
            # DHCP can change even while the provisioning lock is held.
            if not await current():
                return False
            res = await self.client.get(url, headers={"Authorization": f"Bearer {credential}"})
            return res.status_code == 200 and res.json().get("home") == "/home/user"
        except (httpx.TransportError, ValueError, AttributeError):
            return False

    async def _ready(self, key, gen, obs):
        credential = self._guest_key(key, gen)

        async def current():
            return await self._call("inspect", key, gen) == obs

        while obs["state"] == "running":
            if obs["ipv4"]:
                ip = str(ipaddress.IPv4Address(obs["ipv4"]))
                if await self._probe_guest(ip, credential, current=current) and await current():
                    return dict(workload_name=f"terminal-{key}", host=ip, port=8000,
                                api_key=credential, started_at=parse_started_at(obs.get("started_at")))
            await asyncio.sleep(.5)
            # Keep the final authenticated boot observation for the caller.
            obs.update(await self._call("inspect", key, gen))
        raise ManagedError("bootstrap_failed", "Guest stopped before Open Terminal became ready")

    async def readiness(self, template_id, context_id):
        """Observe one snapshot without waiting for a startup lock or changing clocks."""
        key = self._key(template_id, context_id)
        state = await self._record(key, check_home=True)
        if not state:
            return "absent", None
        if state.get("resetting"):
            return "stopping", None
        if state.get("replacement", {}).get("phase") in {"validated", "retiring"}:
            return "replacing", None
        # During "ensuring", generation already identifies the new candidate.
        # Authentication can succeed even if its initiating caller timed out.
        gen = state["generation"]
        if not gen:
            return "absent", None
        if gen.get("retiring"):
            return "stopping", None
        obs = await self._call("inspect", key, gen)
        phase = obs.get("generation_state")
        if phase in {"retiring", "retired"} or obs["state"] == "shutdown":
            return "stopping", None
        if phase == "creating":
            return "starting", None
        if obs["state"] != "running":
            return {"absent": "absent", "shutoff": "stopped", "crashed": "stopped"}.get(obs["state"], "unknown"), None
        if phase != "defined":
            return "unknown", None
        stamp = obs.get("boot_id") or obs.get("started_at")
        boot = None
        if stamp:
            identity = json.dumps(["readiness", settings.virtman_owner, key, gen["uuid"], stamp]).encode()
            boot = hmac.digest(self.secret, identity, "sha256").hex()
        if not obs["ipv4"]:
            return "network", boot

        async def current():
            # Two snapshots fence a probe racing a restart, DHCP move, or
            # retirement. Checking the row also covers a pending replacement
            # while the original VM is still running.
            return (await self._call("inspect", key, gen) == obs
                    and await self._record(key, check_home=True) == state)

        ip = str(ipaddress.IPv4Address(obs["ipv4"]))
        authenticated = await self._probe_guest(ip, self._guest_key(key, gen), current=current)
        if not await current():
            return "unknown", None
        return ("ready" if authenticated else "authenticating"), boot

    def _request(self, cfg, key, gen):
        return _payload(cfg, key, gen["uuid"], self.root, self._guest_key(key, gen))

    async def _prepare_replacement(self, key, state, cfg, digest, obs):
        """Validate before any disruption. A retry reuses the exact recorded identity."""
        incumbent = state["generation"]
        pending = state.get("replacement")
        if pending:
            if pending["incumbent"] != incumbent["uuid"]:
                raise ManagedError("ownership_conflict")
            candidate = pending["candidate"]
        else:
            candidate = {"uuid": str(uuid.uuid4()), "config": digest}
        record_resources(candidate, cfg)
        payload = self._request(cfg, key, candidate)
        # Once Virtman records retirement, the incumbent no longer qualifies
        # for validation. Complete only the transition previously authorized.
        if obs.get("generation_state") in {"retiring", "retired"}:
            if not pending or pending["phase"] != "retiring" or not incumbent.get("retiring"):
                raise ManagedError("invalid_state", "Retirement requires reconciliation")
            return candidate, payload
        # An initial ensure may have failed before writing any provider record.
        reserved = obs["state"] != "absent" or obs.get("generation_state") is not None
        validation = await self._call("validate", key, candidate, payload,
                                      incumbent=incumbent["uuid"] if reserved else None)
        pin = validation["validation_id"]
        if (pending and pending["candidate"]["uuid"] == candidate["uuid"]
                and pending["validation_id"] != pin):
            raise ManagedError("ownership_conflict", "The validated replacement changed")
        async with admission(async_session, key, candidate):
            state["replacement"] = {"incumbent": incumbent["uuid"], "candidate": candidate,
                                    "validation_id": pin, "phase": "validated"}
            await self._save(key, state)
        return candidate, payload

    async def _ensure_terminal(self, template_id, context_id=DEFAULT_CONTEXT_ID, spec=None, *, restart=False, proxy=False):
        key = self._key(template_id, context_id)
        cfg = configuration(spec or {})
        if cfg["image"] not in self.managed_images:
            raise ManagedError("invalid_request", "Select an approved Virtman registry image")
        try:
            async with asyncio.timeout(settings.provision_timeout_seconds):
                return await self._ensure_locked(key, template_id, context_id, spec, cfg, restart, proxy)
        except TimeoutError:
            raise ManagedError("deadline_exceeded", "Guest readiness deadline exceeded; retry this environment") from None
        except OSError:
            raise ManagedError("storage_failed") from None

    async def _ensure_locked(self, key, template_id, context_id, spec, cfg, restart, proxy):
        digest = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
        state = await self._record(key, check_home=True)
        gen = state and state["generation"]
        obs = await self._call("inspect", key, gen) if gen else None
        running = bool(obs and obs["state"] == "running")
        # A reset can remove an existing VM and home. Validate the intended
        # launch first, including when resuming a partially completed operation.
        if (not proxy or not running or restart or state.get("resetting")
                or state.get("replacement") or gen.get("retiring")):
            await self.verify_image(cfg)
        if state and state.get("resetting"):
            await self.reset(template_id, context_id, spec)
            state = gen = obs = None
            running = False
        if gen and gen["config"] == digest and "resources" not in gen:
            # Backfill pre-quota rows only from an identical effective request.
            # Other workers fail closed on missing sizes until the commit.
            record_resources(gen, cfg)
            await self._save(key, state)
        pending = state and state.get("replacement")
        if (pending and pending["phase"] in {"validated", "retiring"}
                and gen["config"] == digest and pending["candidate"]["config"] != digest):
            # The operator restored the original template. Only a positively
            # identified, intact, stopped incumbent can cancel the handoff.
            if obs.get("generation_state") != "defined" or obs["state"] != "shutoff":
                raise ManagedError("invalid_state", "The original guest must still be defined and shut off")
            await self._call("validate", key, gen, self._request(cfg, key, gen))
            gen.pop("retiring", None)
            state.pop("replacement")
            await self._save(key, state)
            pending = None
        if pending:
            pin = pending.get("validation_id")
            if not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{64}", pin):
                raise ManagedError("invalid_state", "Resolve the unverified pending replacement before starting")
            if pending["candidate"]["config"] != digest:
                raise ManagedError("invalid_state", "Restore the template used by the pending replacement")
            if pending["phase"] == "ensuring":
                # Lost ensure response. Adopt an already running candidate.
                restart = False
            elif pending["phase"] == "validated":
                restart = True
        starting = not running or restart or bool(gen and gen.get("retiring"))
        if starting:
            if gen:
                state = await self._home(key, state)
            payload = candidate = None
            if gen and gen["config"] != digest:
                candidate, payload = await self._prepare_replacement(key, state, cfg, digest, obs)
            elif running and restart:
                payload = self._request(cfg, key, gen)
                await self._call("validate", key, gen, payload)
            if running:
                await stop_instance(self, template_id, context_id)
            if candidate:
                # Finish the protected handoff before a due reset can discard
                # its validation ID. A reset starts over with a fresh UUID.
                state["replacement"]["phase"] = "retiring"
                await self._retire(key, state, payload=payload)
                gen = candidate
            if await self._apply_due_reset(template_id, context_id, spec):
                state = gen = payload = None
            if not gen:
                gen = {"uuid": str(uuid.uuid4()), "config": digest}
                record_resources(gen, cfg)
                state = await self._home(key, state, generation=gen)
            elif gen.get("retiring"):
                raise ManagedError("invalid_state", "Retirement requires reconciliation")
            obs = await self._call("ensure", key, gen, payload or self._request(cfg, key, gen))
        first_seen = time.time()
        if starting:
            # Preserve lifetime through a readiness timeout. Idle time starts
            # only after this worker or a successor authenticates the guest.
            await observe_terminal_boot(
                key, gen["uuid"], obs, started=True, first_seen=first_seen, pending=True,
            )
        info = await self._ready(key, gen, obs)
        info["started_at"], _ = await observe_terminal_boot(
            key, gen["uuid"], obs, started=starting, first_seen=first_seen,
        )
        if state.get("replacement"):
            state.pop("replacement")
            await self._save(key, state)
        return info

    async def restart_locked(self, template_id, context_id, spec):
        return await self._ensure_terminal(template_id, context_id, spec, restart=True)

    async def get_terminal_info(self, template_id, context_id=DEFAULT_CONTEXT_ID):
        key = self._key(template_id, context_id)
        async with instance_lock(key):
            state = await self._record(key, check_home=True)
            gen = state and state["generation"]
            if gen and not gen.get("retiring"):
                try:
                    async with asyncio.timeout(settings.provision_timeout_seconds):
                        obs = await self._call("inspect", key, gen)
                        if obs["state"] == "running":
                            return await self._ready(key, gen, obs)
                except TimeoutError:
                    raise ManagedError("deadline_exceeded", "Guest readiness deadline exceeded") from None
        return None

    async def status(self, name):
        key = name.removeprefix("terminal-")
        state = await self._record(key, check_home=True)
        gen = state and state["generation"]
        if not gen:
            return "absent"
        value = (await self._call("inspect", key, gen))["state"]
        return {"shutoff": "stopped"}.get(value, value)

    async def stop(self, key):
        state = await self._record(key, check_home=True)
        if state and state["generation"]:
            await self._call("inspect", key, state["generation"])
            obs = await self._call("stop", key, state["generation"])
            if obs["state"] not in {"absent", "shutoff", "crashed"}:
                raise ManagedError("invalid_state", "Guest is still active")

    async def reset(self, template_id, context_id=DEFAULT_CONTEXT_ID, spec=None):
        key = self._key(template_id, context_id)
        state = await self._record(key, check_home=True)
        if state is None:
            if os.path.lexists(self.root/key):
                raise ManagedError("ownership_conflict", "Unrecorded workspace requires operator review")
            return
        if state.get("replacement", {}).get("phase") == "retiring":
            # Ordinary retirement cannot finish a guarded retirement. Keep
            # the pending ID until the original request has been reconciled.
            obs = await self._call("inspect", key, state["generation"])
            if obs.get("generation_state") == "retiring":
                raise ManagedError("invalid_state", "Finish the guarded retirement before deleting the workspace")
        state["resetting"] = True
        state.pop("replacement", None)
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
            except OSError:
                raise ManagedError("storage_failed", "Could not remove the recorded workspace") from None
        await self._save(key, None)
        self.forget(key)

    async def _reaper_info(self, row):
        # Another worker may have restarted or replaced the guest since our last request.
        state = await self._record(row.id, check_home=True)
        gen = state and state["generation"]
        if gen:
            obs = await self._call("inspect", row.id, gen)
            if obs["state"] == "running":
                started_at, idle_since = await observe_terminal_boot(row.id, gen["uuid"], obs, row=row)
                return {"started_at": started_at, "idle_since": idle_since}
        return None

    async def close(self):
        await self.client.aclose()
        if self.root_fd is not None:
            os.close(self.root_fd)
            self.root_fd = None
