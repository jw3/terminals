# Local Virtman backend

Run Terminals as a dedicated Linux service account on the KVM host. Each template/context gets a persistent host home and a libvirt VM. Terminals proxies HTTP and WebSocket traffic to Open Terminal inside the guest. A normal stop preserves the guest disk, key and home. On the next start, a change to the image, resource settings or guest environment creates a new VM and credential for the same home. Reset clears the home. Delete retires the VM and removes that environment’s home and lifecycle row.

## Host and guest

- Install a Virtman build with `vmn managed`, local libvirt/QEMU, virtiofsd, qemu-img and genisoimage, mkisofs or xorrisofs. Use the service account’s libvirt access and Virtman configuration for every worker. The initial backend supports local QEMU system or session URIs with an active network named `default` providing IPv4 DHCP.
- Allow the Terminals service to use Linux `memfd_create`. The adapter supplies the private ensure request on stdin from an anonymous memory file. Inspect, stop and retire read from `/dev/null`. This lets a fast command return its result even if it exits before the event loop resumes.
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
```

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
MACHINES_PROVISION_TIMEOUT_SECONDS=300
```

Terminals passes this absolute config path to every managed command. Each worker pins the file contents at startup. Restart workers after editing the file. Existing generations stay bound to their recorded libvirt connection and workspace. To upgrade an existing installation, configure its original connection, storage root, workspace, owner, database and install key before restarting. Replace `MACHINES_VIRTMAN_CONNECT` with `MACHINES_VIRTMAN_CONFIG`. Use the same profile for manual operations, for example `vmn --config /etc/terminals/virtman.toml images`.

Set the usual `MACHINES_API_KEY` for clients. Give each separate Terminals installation its own `MACHINES_VIRTMAN_OWNER` and install key. The allowlist applies again at provisioning time, including older templates. The defaults are one vCPU, 2048 MiB of RAM, and a 12 GiB virtual root disk. The existing resource caps apply. Template resource values must resolve to whole CPUs, MiB and GiB respectively. Disk size controls the VM root. The host filesystem controls workspace capacity.

`MACHINES_VIRTMAN_COMMAND_TIMEOUT_SECONDS` defaults to 120. The provisioning deadline includes DHCP, Open Terminal startup, and an authenticated HTTP probe from the proxy. The probe requires an anonymous rejection and an authenticated response identifying the correct home. `MACHINES_VIRTMAN_FORCE=true` explicitly selects immediate power-off for stop and retire. Graceful shutdown is the default.

## Recovery and verification

A timeout can follow a successful VM creation or shutdown. Retry the same Terminals environment. To diagnose it manually, use the installation owner, the template/context instance ID and its saved UUID with `vmn managed inspect`. For a storage dependency or incomplete inventory, keep the row and ledger, restore access or resolve the dependency, then repeat the action. If a workspace exists before its ownership is recorded, inspect it on the host before moving it aside or restoring its matching database record.

Run the regular tests from the Terminals checkout with `python -m unittest discover -s tests -v` and the Virtman tests with `cargo test --all-targets`. The fast suites use a subprocess protocol fixture, SQLite, the libvirt test driver, real qcow2 files and seed ISOs.

For release acceptance, run a dedicated Terminals server against a disposable KVM host, a test SQLite database, and two approved bootable registry entries. Run the opt-in test on that same server host as the service account. Export its `MACHINES_API_KEY`, `MACHINES_VIRTMAN_OWNER`, `MACHINES_VIRTMAN_KEY_FILE`, `MACHINES_VIRTMAN_WORKSPACE_ROOT`, and any `MACHINES_VIRTMAN_BINARY` or `MACHINES_VIRTMAN_CONFIG` override. Set the following test inputs.

```sh
export VMN_LIVE_URL=http://127.0.0.1:3000
export VMN_LIVE_DB=/srv/terminals/test.sqlite3
export VMN_LIVE_IMAGE=open-terminal-v1
export VMN_LIVE_REPLACEMENT=open-terminal-v2
python -m unittest discover -s tests -p test_virtman_live.py -v
```

The test creates a uniquely named template and two user contexts. It writes files through the HTTP proxy, checks them on the host, exchanges authenticated WebSocket messages, verifies graceful stop and resume, replaces one generation, checks rejection of the previous and other guest’s credentials, and deletes one environment while checking that the other is still running. It deletes its test template on exit.

### Test from Open WebUI

1. In Open WebUI 0.14.0, open **Admin Settings → Integrations → Machines**. Add the Terminals server URL as reachable from the WebUI backend and select **Bearer** authentication with the server's `MACHINES_API_KEY`. Verify and save the connection. The orchestrator reports its backend as `virtman`. [Open WebUI connection guide](https://docs.openwebui.com/features/open-terminal/setup/connecting/)
2. In the chat composer, choose **Machine → New machine**. Give it a name, enable **Separate instances**, choose **User**, and create it. The server's default registry image and resource limits are sufficient for this test.
3. With the machine selected, open the workspace's **New tab → New Terminal**. Run `whoami` and `findmnt -n -o FSTYPE -T /home/user`. Expect `user` and `virtiofs`. Write a distinctive value to `~/webui-proof.txt` and compare it with the same file under the instance's host workspace. This exercises WebUI's terminal WebSocket and the writable share without a model provider.
4. Stop the test instance from the machine menu. Confirm its domain is shut off using `virsh domstate UUID` on the configured connection. Start the instance again, confirm the same UUID is running, and read the original file from WebUI.
