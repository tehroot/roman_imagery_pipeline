# Service users and sandbox for the C240 units

The local API, the cloud worker, the GPU tunnel and the inventory job do not run as the main
login user. That user is root-equivalent (groups `sudo` and `libvirt`), and its home holds SSH
keys. Decision of 2026-12-10 (security review, item 2): two service users.

| Unit | User | Sees on tank | Secrets |
|---|---|---|---|
| `roman-skybox-api` | `roman-api` | `/tank/roman` (read-write) | `/etc/roman/api.env` (`RP_API_TOKEN`) |
| `roman-cloud-worker` | `roman-worker` | `/tank/roman` (read-write) | `/etc/roman/cloud-worker.env` (AWS key) |
| `roman-gpu-tunnel` | `roman-worker` | nothing | big-dumb SSH key (only this user has it) |
| `roman-inventory` (timer unchanged) | `roman-worker` | `/tank/roman` (read-write) | none |

- Both users: primary group `roman`, no other groups, shell `nologin`, home `/var/lib/<user>`.
  The API is in a different user from the AWS key: an API compromise cannot read the worker's
  environment.
- `/etc/roman/*.env`: root, mode 0600. systemd reads them before it drops privileges; the
  services cannot read the files.
- Only `roman-worker` has a copy of the `roman_pipeline` SSH key (for the GPU tunnel); the API
  needs no SSH (`rp mosaic`, the only other SSH user, is a CLI command of the main user).
  big-dumb accepts the key only from the C240's addresses (`from=` in its `authorized_keys`). Note: on big-dumb that key logs in as
  the main user there (groups `sudo`, `docker`): not changed here.
- Data: ACL `group:roman:rwX` on `/tank/roman`, with default ACLs on every directory, so files
  that either side writes (the services, or the main user's `rp` CLI) stay group-writable.
- Code: `/opt/roman-pipeline` (owner: the main user; the services only read it), with its own
  venv and a copy of the uv-managed CPython. `ProtectHome=yes` hides `~/roman_imagery_pipeline`.
- Sandbox (every unit): `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`,
  `NoNewPrivileges`, no capabilities, `@system-service` system calls, address families inet,
  inet6, unix and netlink, `/srv` inaccessible, `/tank` replaced by an empty read-only tmpfs with
  only `/tank/roman` bound in.

## Procedure

Run on the C240. `$MAIN` is the main login user (`RP_USER` in `deploy/local.env`).

1. Preparation, no downtime: `sudo sh prepare.sh $MAIN`, then as `$MAIN`: `sh build-venv.sh`.
   Log out and in again (or `newgrp roman`) for the main user's new group.
2. Back up the old units: `sudo cp -a /etc/systemd/system/roman-{skybox-api,cloud-worker,gpu-tunnel,inventory}.service /etc/roman/units-pre-svc/`.
3. Install the units from this folder into `/etc/systemd/system/`, then
   `sudo systemd-analyze verify roman-*.service` and `sudo systemctl daemon-reload`.
4. Switch (API down for about a minute; tell the front-end user first):
   `sudo systemctl restart roman-gpu-tunnel roman-skybox-api roman-cloud-worker`.
5. Check: `sudo sh verify.sh`; a cached and a new render (with the token); a new-field partial
   read; a tile burst; a batch through the GPU path; a cloud job end to end;
   `sudo systemctl start roman-inventory` (then its journal).
6. After the checks pass: deploy to `/opt/roman-pipeline`. Rename the old checkout
   (`~/roman_imagery_pipeline.pre-svc`), make `~/roman_imagery_pipeline` a symlink to
   `/opt/roman-pipeline` (existing rsync commands keep working), and remove
   `~/.config/roman-cloud-worker.env` (the key is in `/etc/roman`). Record the change in the
   network changelog.

## Rollback (before step 6)

```
sudo cp -a /etc/roman/units-pre-svc/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart roman-gpu-tunnel roman-skybox-api roman-cloud-worker
```

The ACLs and the users can stay; they give the main user nothing new. To remove them:
`sudo setfacl -R -x g:roman /tank/roman`, the default entries with
`find /tank/roman -type d -exec setfacl -k {} +`, then `userdel roman-api roman-worker`,
`groupdel roman`.

## Deploy after the change

`rsync` the code to `/opt/roman-pipeline` (through the symlink above, the old target path works).
The services cannot write `__pycache__` there: after a deploy, run
`/opt/roman-pipeline/.venv/bin/python -m compileall -q /opt/roman-pipeline/src`, then restart.
