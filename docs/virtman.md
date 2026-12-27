# Local Virtman backend

Run Terminals as a dedicated Linux service account on the KVM host. Each template/context gets a persistent host home and a libvirt VM. Terminals proxies HTTP and WebSocket traffic to Open Terminal inside the guest. A normal stop preserves the guest disk, key and home. On the next start, a change to the image, resource settings or guest environment creates a new VM and credential for the same home. Reset clears the home. Delete retires the VM and removes that environment’s home and lifecycle row.

## Host and guest

- Install a Virtman build with `vmn managed`, local libvirt/QEMU, virtiofsd, qemu-img and genisoimage, mkisofs or xorrisofs. Use the service account’s libvirt access and Virtman configuration for every worker. Local QEMU system or session connections require an active network named `default` with a dynamic IPv4 DHCP address range.
- Use Virtman 0.4.2 or a compatible build. Check `vmn profile image-id --help` for `--approved`, `vmn managed validate --help` for `--incumbent-uuid` and `vmn managed retire --help` for both `--replacement-stdin` and `--validation-id`. From the paired Virtman checkout run `cargo build --locked --release --bin vmn --bin vmn-terminal` and select the binaries under `target/release/`. The server rejects a missing or malformed validation ID before stopping a running guest.
- Allow the Terminals service to use Linux `memfd_create`. The adapter supplies the same private request bytes to validate, guarded retire and ensure on stdin from anonymous memory files. Inspect, stop and ordinary retire read from `/dev/null`. This lets a fast command return its result even if it exits before the event loop resumes.
- Give the service a writable, protected Virtman storage root and a separate workspace parent. The proxy must be able to reach guest TCP port 8000 on the VM network. Run this on a private network where host-to-guest HTTP traffic is trusted. Template-specific network profiles, container security options, storage modes and container-entrypoint egress filtering are rejected.
- Install prepared, cloud-init enabled qcow2 images under exact registry names. Inside each image, use the Rust `vmn-terminal` launcher, its two systemd units, and Open Terminal. Match the numeric UID/GID of the guest’s unprivileged `user` account to the Terminals service account. A guest writes to its own mode-0700 workspace through virtiofs. The Virtman README documents the guest build.
- Grant libvirt/QEMU search access on the storage parents and access to private VM media. The service must be able to read the inventory and backing chains of other retained VMs, including running guests. On a dedicated test host, using the same dedicated UID/GID for the QEMU file-access account and Terminals satisfies DAC. Configure permissions and mandatory-access-control rules for the production host. Keep seed media private.
- Keep the Terminals database and install key private. All workers of this installation must share the same database, key, owner ID, storage mounts and libvirt connection. The database retains the generation UUID and configuration digest. The adapter derives each guest credential from its identity and a dedicated 32-byte installation key. Back up that key with the Terminals state. Retire existing generations before replacing it.

Install a service-readable config at `/etc/terminals/virtman.toml`. The verified deployment uses the system connection.

Set `root_data_dir` explicitly to pin the service store. A local session config that omits it uses `$XDG_DATA_HOME/virtman`, normally `~/.local/share/virtman` under the service account. The managed guest still requires the libvirt DHCP network described above.

```toml
connection = "system"
root_data_dir = "/srv/virtman"
metadata_path = "/srv/terminals/metadata.sqlite3"
managed_workspace_root = "/srv/terminals/homes"

[provisioning]
profile = []

[managed_images]
"open-terminal-v1" = "<reviewed image ID on this host>"
"open-terminal-v2" = "<reviewed image ID on this host>"
```

First create the config with an empty `[managed_images]` table. As the service account, use this command for each tested, versioned registry image. Check the returned `virtual_size_bytes`. Put the corresponding 64-character `image_id` in the table, replacing the placeholders above. Run the command again with `--approved` to verify each entry.

```sh
vmn --config /etc/terminals/virtman.toml profile image-id open-terminal-v1 --disk-size 12G --json
```

The ID covers file identity and contents. A copy, a restored file or a move to a different filesystem can require fresh approval even for identical bytes. Never update a pin automatically in response to a failed check. Keep the config administrator-controlled and published bases immutable. Preserve existing backing files for as long as any VM uses them.

Create the two directories as the service administrator and initialize the key once under the service account in a private directory. For example, `(umask 077; set -C; openssl rand 32 > /srv/terminals/install.key)` creates a key and refuses to overwrite an existing file.

Example Terminals settings

```dotenv
MACHINES_BACKEND=virtman
MACHINES_VIRTMAN_BINARY=/usr/local/bin/vmn
MACHINES_VIRTMAN_CONFIG=/etc/terminals/virtman.toml
MACHINES_VIRTMAN_OWNER=terminals-production
MACHINES_VIRTMAN_WORKSPACE_ROOT=/srv/terminals/homes
MACHINES_VIRTMAN_KEY_FILE=/srv/terminals/install.key
MACHINES_IMAGE=open-terminal-v1
MACHINES_ALLOWED_IMAGES=open-terminal-v1,open-terminal-v2
MACHINES_MAX_CPU=4
MACHINES_MAX_MEMORY=8192Mi
MACHINES_MAX_STORAGE=24Gi
MACHINES_PROVISION_TIMEOUT_SECONDS=300
MACHINES_VIRTMAN_LIFECYCLE_TIMEOUT_SECONDS=170
MACHINES_VIRTMAN_PROXY_TIMEOUT_SECONDS=285
```

Terminals passes this absolute config path to every managed command. Each worker pins the file contents at startup. Restart workers after editing the file. Existing generations stay bound to their recorded libvirt connection and workspace. To upgrade an existing installation, configure its original connection, storage root, workspace, owner, database and install key before restarting. Replace `MACHINES_VIRTMAN_CONNECT` with `MACHINES_VIRTMAN_CONFIG`. Use the same profile for manual operations, for example `vmn --config /etc/terminals/virtman.toml images`.

Set a private `MACHINES_API_KEY` shared only with the trusted WebUI server. Virtman requires this key for administration. Give each installation its own `MACHINES_VIRTMAN_OWNER` and install key. Configure all three positive per-VM limits above. They also supply defaults for omitted template fields. Use whole vCPUs, MiB of RAM and GiB of virtual root disk. Home quotas are separate.

## Publish and share profiles

The standalone `open-webui` role publishes selected Virtman profiles as ordinary WebUI machines. Configure `approved_images` with the host IDs, define `profiles`, select `published_profiles` and grant readers through `profile_read_access`. A profile is published as a copy of its resolved settings. Editing a TOML profile alone leaves existing templates unchanged. Run the role again to reconcile selected templates. Build images and run provisioning playbooks separately. The machine API rejects playbooks, inventory and controller settings.

For manual setup choose **Separate instances → User** and share the template with readers who can access the connection. Each user's home belongs to that template and user. Keep template editing and connection write permissions with trusted administrators. For example, a Terminals template can carry these settings.

```json
{"name":"Development","scope":"user","image":"open-terminal-v1","cpu_limit":"2","memory_limit":"4096Mi","storage":"12Gi"}
```

Only exact names in both `MACHINES_ALLOWED_IMAGES` and `[managed_images]` are eligible. Globs are rejected. WebUI and direct API writes check the actual image, requested capacity and resource limits before saving. Explicit Start, Restart and cold launches check again. Normal proxy traffic to a running VM skips repeated full-file hashing. A change to the effective image, resources or guest environment replaces that user's **root disk** at the next cold start or explicit Restart. Keep durable work in `/home/user`. Saving an edit leaves the running guest alone.

**Upgrading existing installations.** Finish any pending replacements first. Audit old templates for omitted resources and set explicit values before introducing new ceilings. Different defaults can cause replacement at the next boot. Preserve the original installation identity and storage. Install compatible workers and CLI together, add the reviewed IDs, exact names, API key and ceilings, then restart all workers. An empty `[managed_images]` table denies new launches. Stop and ordinary removal remain available after revocation. Revoking approval does not power off a running guest.

`MACHINES_VIRTMAN_COMMAND_TIMEOUT_SECONDS` defaults to 120. The provisioning deadline includes waiting for the template and instance locks, DHCP, Open Terminal startup, and an authenticated HTTP probe. Resolving the guest again during the same proxy request uses the remaining budget. The probe requires an anonymous rejection and an authenticated response identifying the correct home. Terminals rechecks the current observation before sending the credential and after successful authentication. Virtman OpenAPI discovery makes one attempt per request. After a rejection, a fresh request resolves the guest again.

`MACHINES_VIRTMAN_FORCE=true` explicitly selects immediate power-off for stop and ordinary retirement. Guarded retirement always requires an inactive incumbent. Graceful shutdown is the default.

## Startup deadlines and recovery

Set the Virtman limits in positive, finite seconds. Leave time for cleanup and for the caller to receive the error. Open WebUI 0.14.0 allows 180 seconds for lifecycle calls and 300 seconds for HTTP machine requests. Raising only the provisioning timeout cannot extend either limit.

| Request | Virtman limit | Coverage |
| --- | ---: | --- |
| Start and restart | 170 s | Template lookup, locks, validation, shutdown during restart, replacement, boot and authenticated readiness |
| HTTP proxy | 285 s | Lookup, startup, connection attempts, retry delays, upload and waiting for response headers |
| OpenAPI and WebSocket setup | 285 s | Discovery or connection through sending guest authentication |

The shorter of the applicable limit and `MACHINES_PROVISION_TIMEOUT_SECONDS` applies to startup. The latter defaults to 120 seconds unless configured. A ready guest can use the remaining HTTP proxy budget to handle a command. Established WebSockets and response streams retain their own timeouts. A new resolution never restarts the request clock. The [readiness endpoint](#readiness-for-interactive-clients) retains its independent four-second limit.

On expiry, check the **same machine and user context**. A domain can be running before it accepts authenticated requests.

1. For HTTP 504 `deadline_exceeded`, read `GET /_virtman/readiness` through the authenticated machine proxy. In WebUI use `/api/v1/machines/<encoded-machine-id>/_virtman/readiness`. Poll with backoff and a finite time limit. WebUI may show only the error detail. A timed-out WebSocket setup closes with code 4008.
2. If Start timed out, a subsequent Start on the unchanged template can adopt a ready VM and finish recording its boot. Readiness alone never completes that transition. For an interrupted Restart, check for a changed boot token before reporting success. Do not automatically repeat Restart, Reset or Delete.
3. A timed-out submission may return `execution_outcome_unknown`. Check the effects in the guest before acting. Do not resend commands, terminal creation or uploads to discover whether they ran.

When cancellation follows creation of a home, the worker allows up to one extra second for its first identity commit while holding the locks. If ownership could not be recorded, the next request refuses the directory. Inspect it before operator recovery. The service never adopts an unrecorded home automatically.

## Capacity and workspace quotas

Set the following integer limits on **every worker**. Each defaults to zero, which disables that check. Negative limits fail configuration validation.

| Setting | What counts |
| --- | --- |
| `MACHINES_VIRTMAN_MAX_ENVIRONMENTS` | All retained Virtman environments in this Terminals database |
| `MACHINES_VIRTMAN_MAX_ENVIRONMENTS_PER_USER` | Environments across all templates for the same `user:` context. Shared, chat and model contexts have no user attribution. |
| `MACHINES_VIRTMAN_MAX_VCPUS` | Total reserved virtual CPUs |
| `MACHINES_VIRTMAN_MAX_MEMORY_MIB` | Total reserved guest RAM in MiB |
| `MACHINES_VIRTMAN_MAX_ROOT_DISK_GIB` | Total virtual root disk capacity in GiB, including unallocated space in sparse disks |
| `MACHINES_VIRTMAN_WORKSPACE_LIMIT_MIB` | Filesystem project quota in MiB on each persistent home directory |

The first five limits use the Terminals lifecycle records. On a single SQLite host, workers must share the same database and the adjacent `.terminal-locks` directory. Budget separately for other guests, base images, workspace storage and host overhead.

Terminals reserves capacity before the first provisioning attempt. Stopped guests and incomplete attempts retain their reservations. A replacement occupies one slot and reserves the larger of the old and new sizes for each resource until retirement succeeds. A rejected allocation returns HTTP 409 `quota_exceeded`. A rejected resize leaves the running guest intact. Reducing limits preserves access, same-size restarts, previously approved retries and size reductions. To release capacity, complete a delete or reset through Terminals. Both can erase the workspace. A fresh allocation after reset is subject to the current limits.

**Upgrading an existing installation.** Stop old workers before bringing up the new version. Initially leave aggregate resource limits at zero. Finish any interrupted replacements, then access or start each retained environment with its original effective configuration. Start will boot a stopped guest. Terminals records resource sizes only when the configuration digest matches the saved generation. If a template changed, restore the matching settings for adoption or plan a controlled retirement after safeguarding the home. Restart all workers with the desired limits. Missing or invalid sizes return HTTP 409 `quota_unverified` on growth in an affected resource. Count limits alone need no historical sizes.

Workspace enforcement requires a quota-enabled filesystem and the deployment's restricted `/usr/local/sbin/virtman-workspace-quota` helper via noninteractive sudo. Terminals checks the recorded directory identity and applies the policy at creation, resume and restart. Warm requests skip this step. On enrollment failure the start fails with `storage_failed`. Repair the filesystem or helper and retry the same environment. Setting the application limit to zero skips enrollment and leaves existing filesystem quotas in place.

## Replacement and recovery

Template creation, edits and provisioning enforce approved builds, integer resource units, explicit server caps and a 65,536-byte limit on the final UTF-8 request. Environment keys must match `[A-Za-z_][A-Za-z_0-9]*`. Use string values without NUL. The server supplies the guest API key. Virtman also checks ownership and network readiness at launch.

A template edit takes effect on the next start or explicit restart. An unchanged restart validates the current generation before stopping it. For a replacement, Terminals saves Virtman's opaque `validation_id` alongside the candidate UUID and configuration digest before shutdown. Virtman checks the candidate again under the storage lock before removing the old root. If the image or workspace changed, the replacement stops with an error. Restore the validated resource and retry the same operation. A successful guarded retirement must echo the saved ID before Terminals can advance to ensure. Loss of a dependency after retirement can still prevent startup.

Complete any pending replacements with the previous pairing before upgrading all workers together. An older pending replacement without a validation ID requires operator review. Inspect the lifecycle row's `virtman.replacement` object before changing the template again. Ordinary reset and delete discard user data, so never use them to bypass a rejected replacement.

| Recorded phase | Recovery |
| --- | --- |
| No replacement record after a rejected preflight | The previous guest is intact. Correct the template or restore its previous values to resume a stopped guest. |
| `validated` | The incumbent may still be running. Retry the same start with the same template. Terminals checks identities and dependencies again. |
| `retiring` | Keep the saved candidate configuration. Resolve storage references or inventory failures, then retry. The old root disk may already be gone. |
| `ensuring` | The candidate is now the recorded generation. Retry start to finish provisioning or authenticate and adopt it. Successful readiness clears the record. |

To abandon an interrupted replacement in `validated` or `retiring`, inspect the incumbent by its recorded UUID. If it is still `defined` and `shutoff`, restore the exact original template settings and start the environment. Terminals verifies the home, original configuration digest and provider validation before clearing the pending replacement and resuming the original disk and credential. If Virtman reports `retiring`, `retired` or an absent domain, keep the candidate configuration and recover the original operation. This procedure cannot restore a discarded root disk.

Reset and delete refuse to interrupt a guarded retirement already in progress. Retry the pending replacement first. When a scheduled reset falls due during replacement, Terminals completes the guarded retirement, applies the reset and allocates a fresh UUID for the new home.

These records contain identifiers and configuration digests. Keep the corresponding template, installation key and Virtman data together. Do not remove the row, change the owner or reset the workspace as a way to retry.

Managed errors carry `code`, `detail` and `request_id`. Check the template and image for HTTP 422, ownership or storage dependencies for 409, the CLI protocol for 502, provider availability for 503 and the recorded guest state for 504. A failed inspection marks that inventory entry `unknown`. Resolve it before attempting destructive actions.

**Command execution requires a different recovery decision.** If a proxy response reports `execution_outcome_unknown` or a response stream breaks, check the effects of the original operation before resubmitting. A guest may already have executed the command. Terminals permits a retry after possible submission only for selected read-only endpoints. Virtman guest connections bypass proxy environment variables for HTTP, OpenAPI and WebSockets.

Idle expiry runs from authenticated readiness or the last user activity, whichever was later. Maximum lifetime runs from the current boot or the first observed start if the provider lacks a timestamp. Both timers stop the guest. Workspace retention independently deletes the environment after inactivity, measured from the last activity or initial creation. A zero value disables the corresponding timer. Administrative inspection and worker adoption do not renew activity.

## Readiness for interactive clients

Use `GET /_virtman/readiness` with the same server key, user, template and
chat or model context as the intended guest request. A browser using the
Open WebUI role reaches it through WebUI's authenticated machine proxy.
The server resolves the instance from those trusted headers. Never send
the Terminals server key to a browser.

The response has `Cache-Control: no-store`, `version: 1`, a `status` string and
a nullable, opaque `boot` value. A single check has a four-second deadline.
It never creates an environment, starts a stopped guest, waits on a startup
lock or renews activity. It can run during a lifecycle request. A running
domain must reject anonymous access and return the expected home to an
authenticated probe before it can report `ready`. A changed observation
invalidates that result.

| Status | Meaning |
| --- | --- |
| `absent`, `stopped` | No active guest. An authorized start or first use is required. |
| `starting`, `network`, `authenticating` | Waiting for the VM, IPv4 address or terminal authentication. |
| `replacing`, `stopping` | Replacement or shutdown is in progress. |
| `unknown` | The state is ambiguous. Observe again before acting. |
| `ready` | The authenticated check succeeded for the current guest. |

After a lost restart acknowledgement, require a different non-null boot
identifier from the previously running guest before reporting success.
An observation alone cannot prove a shell command ran. Never repeat a
command or terminal creation to recover a missing response.

## Verification

To diagnose a timeout manually, use the installation owner, the template/context instance ID and its saved UUID with `vmn managed inspect`. For a storage dependency or incomplete inventory, keep the row and ledger, restore access or resolve the dependency, then reconcile the saved generation. If a workspace exists before its ownership is recorded, inspect it on the host before moving it aside or restoring its matching database record.

Run the regular tests from the Terminals checkout with `python -m unittest discover -s tests -v` and the Virtman tests with `cargo test --all-targets`. The fast suites use a subprocess protocol fixture, SQLite, the libvirt test driver, real qcow2 files and seed ISOs.

For release acceptance, run a dedicated Terminals server against a disposable KVM host, a test SQLite database, and two approved bootable registry entries. Run the opt-in test on that same server host as the service account. Export its `MACHINES_API_KEY`, `MACHINES_VIRTMAN_OWNER`, `MACHINES_VIRTMAN_KEY_FILE`, `MACHINES_VIRTMAN_WORKSPACE_ROOT`, and any `MACHINES_VIRTMAN_BINARY` or `MACHINES_VIRTMAN_CONFIG` override. Set the following test inputs.

```sh
export VMN_LIVE_URL=http://127.0.0.1:3000
export VMN_LIVE_DB=/srv/terminals/test.sqlite3
export VMN_LIVE_IMAGE=open-terminal-v1
export VMN_LIVE_REPLACEMENT=open-terminal-v2
# Optional. Choose a size that fits both images. Defaults to 9 GiB.
export VMN_LIVE_ROOT_GIB=12
# Optional. Select an unapproved name. By default a random name is used.
export VMN_LIVE_INVALID_IMAGE=open-terminal-missing
python -m unittest discover -s tests -p test_virtman_live.py -v
```

The test creates a uniquely named template and two user contexts. It writes files through the HTTP proxy, checks them on the host, fetches OpenAPI, exchanges authenticated WebSocket messages and verifies graceful stop and resume. It checks that unapproved image and playbook edits fail with a running and a stopped incumbent. It replaces one generation, checks rejection of the previous and other guest’s credentials, and deletes one environment while checking that the other is still running. It deletes its test template on exit.

To exercise deadline recovery on a slow test host, give the isolated server a lifecycle timeout long enough for shutdown and replacement validation but shorter than a full boot. Leave the proxy and provisioning budgets long enough for the initial concurrent boots. On a start or restart deadline, the test observes readiness for up to 240 additional seconds. It requires a different, authenticated boot before issuing Start to finish adoption, and verifies that adoption keeps that boot. It never submits a second Restart.

### Test from Open WebUI

1. In Open WebUI 0.14.0, open **Admin Settings → Integrations → Machines**. Add the Terminals server URL as reachable from the WebUI backend and select **Bearer** authentication with the server's `MACHINES_API_KEY`. Verify and save the connection. The orchestrator reports its backend as `virtman`. [Open WebUI connection guide](https://docs.openwebui.com/features/open-terminal/setup/connecting/)
2. In the chat composer, choose **Machine → New machine**. Give it a name, enable **Separate instances**, choose **User**, and create it. The server's default registry image and resource limits are sufficient for this test.
3. With the machine selected, open the workspace's **New tab → New Terminal**. Run `whoami` and `findmnt -n -o FSTYPE -T /home/user`. Expect `user` and `virtiofs`. Write a distinctive value to `~/webui-proof.txt` and compare it with the same file under the instance's host workspace. This exercises WebUI's terminal WebSocket and the writable share without a model provider.
4. Stop the test instance from the machine menu. Confirm its domain is shut off using `virsh domstate UUID` on the configured connection. Start the instance again, confirm the same UUID is running, and read the original file from WebUI.
