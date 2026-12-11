# big-dumb: GPU render daemon as a service user, tunnel-only key

Decision of 2026-12-10 (security review, residual of the service-user change): the skybox GPU
render daemon on big-dumb does not run as the main login user (groups `sudo`, `docker`, `kvm`),
and the C240's tunnel key gives no shell.

| Part | State |
|---|---|
| Daemon user | `roman-gpu`: system user, own group only, shell `nologin`, home `/var/lib/roman-gpu` (CuPy and CUDA kernel caches) |
| GPU access | `/dev/nvidia*` are mode 0666 on big-dumb: no group needed. The unit allows only these devices (`DevicePolicy=closed`, `DeviceAllow`); `PrivateDevices` would hide the GPU |
| Code | `/srv_big/roman-gpu` stays owned by the main user, who deploys it. The daemon sees it read only (all other `/srv_big` content hidden, `/srv` hidden) |
| Listen | `127.0.0.1:8771` only (unchanged) |
| Tunnel key | `roman-worker` on the C240 has its own key `roman_tunnel`. big-dumb accepts it only for `roman-gpu`, from the C240's addresses, only for a forward to `127.0.0.1:8771`, with no shell |
| Sandbox score | `systemd-analyze security`: 1.7 OK |

The `authorized_keys` line for `roman-gpu` (file and directory owned by root, so the service user
cannot add keys). `<from>` is the `from="…"` value of the C240's existing key line; addresses are
not written here:

```
restrict,port-forwarding,permitopen="127.0.0.1:8771",command="/bin/false",from="<C240 addresses>" ssh-ed25519 <roman_tunnel.pub> roman-tunnel@c240
```

`restrict` alone still allows a remote command; the forced `command` (and the `nologin` shell)
removes the shell. Verified on 2026-12-10: a forward to 8771 works; forwards to 22 and 8000 fail
("open failed"); `ssh big-dumb id` gives "This account is currently not available".

## Install (as done on 2026-12-10)

On big-dumb, as root:

```sh
useradd --system --user-group --home-dir /var/lib/roman-gpu --create-home --shell /usr/sbin/nologin roman-gpu
chmod 700 /var/lib/roman-gpu
install -d -m 755 -o root -g root /var/lib/roman-gpu/.ssh
# write the authorized_keys line above to /var/lib/roman-gpu/.ssh/authorized_keys (root:root 0644)
install -d -m 700 /var/backups/roman-gpu-pre-svc
cp -p /etc/systemd/system/roman-render-daemon.service /var/backups/roman-gpu-pre-svc/
install -m 644 roman-render-daemon.service /etc/systemd/system/
systemctl daemon-reload && systemctl restart roman-render-daemon
```

On the C240: `deploy/service-users/prepare.sh` makes the `roman_tunnel` key and the
`roman-worker` SSH config (`User roman-gpu`), then restart `roman-gpu-tunnel`.

The first renders after a new daemon user compile the CuPy kernels again (one-time: 22 s for the
first render, 4 s for the second, then 0.12 s as before).

## Rollback

On big-dumb: `cp -p /var/backups/roman-gpu-pre-svc/roman-render-daemon.service /etc/systemd/system/`,
`systemctl daemon-reload && systemctl restart roman-render-daemon`.
On the C240 (root): copy `/etc/roman/units-pre-svc/roman-worker-ssh/{config,roman_pipeline}` back
to `/var/lib/roman-worker/.ssh/` (owner `roman-worker`), restart `roman-gpu-tunnel`.

## GPU selection and tile workers (2026-12-11)

The unit reads `/etc/roman/gpu-daemon.env` (root, 0644, host-local, not in the repo):

```
CUDA_DEVICE_ORDER=PCI_BUS_ID
CUDA_VISIBLE_DEVICES=GPU-<uuid of the card>
```

Then `--device 0` is that card. CUDA and `nvidia-smi` number the cards differently, and a new
card shifts the numbers; the UUID does not change (`nvidia-smi -L`). For a new card: add its
`/dev/nvidia<N>` to the `DeviceAllow` lines, put its UUID in the file, restart.

Since 2026-12-11 (owner: the A4500 carries tiles and renders, the A100s stay free for other work) the
file lists two cards: `CUDA_VISIBLE_DEVICES=GPU-<A4500>,GPU-<A100>`, so device 0 is the A4500 and device 1 an
A100. `--fallback-device 1`: a render that runs out of memory on the A4500 runs again on the A100
(`/health` counts `renders_moved`). Measured on the A4500: tiles 70.7 tiles/s, byte-identical to the A100
output (150 recorded tiles); a 7′ render at 0.0551″/px (about 7,600 px a side) in 15.3 s without fallback.
The first run after a new card compiles the CuPy kernels (4.5 tiles/s once); the cache is in the service home.

`--tile-workers 4`: tiles on the GPU at the same time, each on its own CUDA stream; the WebP
encode runs after the GPU slot is free. Measured 2026-12-11 with 150 recorded tiles: 41 -> 69
tiles/s, answers byte-identical to the one-at-a-time daemon. `/health` shows `tiles`,
`tile_gpu_s` (includes the wait for a slot) and `tile_encode_s`.

## Deploy the daemon code

Unchanged: the main user copies `gpu_render_daemon.py` and `profile_core.py` to
`/srv_big/roman-gpu/`, then `sudo systemctl restart roman-render-daemon`. The service user never
writes its own code.
