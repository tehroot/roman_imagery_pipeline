# Direct link C240 <-> big-dumb (applied 2026-12-09)

Measured: link 10 Gb/s, MTU 9000; one ssh stream 939 MB/s with aes128-gcm (495 MB/s with
the default chacha20), 4 streams 1142 MB/s; the old LAB path gave 109 MB/s.

Purpose: move the mosaic and skybox data off the 1 GbE switch path.
Cable: Cat6a from C240 `eno1` (Intel X550, 10GBASE-T, unused) to big-dumb
`eth0` (Aquantia AQC113C, 10GBASE-T, unused). Later: ConnectX-5 Ex
(MCX556A-EDAT) with a QSFP28 DAC; same addresses, other interface names.

The addresses come from `deploy/local.env` (git-ignored; template
`deploy/local.env.example`). Copy `deploy/` with `local.env` to each host.

| Host | Interface | Address | MTU |
|---|---|---|---|
| C240 | eno1 | `RP_LINK_API` (a /30) | 9000 |
| big-dumb | eth0 | `RP_LINK_GPU` (same /30) | 9000 |

Point to point: no route through the network firewall, no gateway, no DNS,
not part of any VLAN. Choose a /30 outside every range of the site address
plan: the first choice overlapped an existing network of the site and was
renumbered.

## Firewall

- No network firewall change: the link does not pass it.
- Check the host firewalls on both hosts before you apply: the C240 opens the
  connections (ssh to big-dumb); big-dumb must accept TCP 22 from
  `RP_LINK_API`.
- big-dumb `~/.ssh/authorized_keys`: the `from=` list of the `roman-pipeline`
  key gets the C240 link address (`bigdumb_apply.sh` does this).

## Apply (after the cable is in)

1. `sudo sh c240_apply.sh` on the C240 (`ifdown eno1` first; replaces the old `allow-hotplug eno1 /
   inet dhcp` stanza with the static address; `ifup eno1` only; eno2 is
   managed by NetworkManager and is not touched).
2. `sudo sh bigdumb_apply.sh` on big-dumb (new file
   `/etc/network/interfaces.d/direct-c240`, `ifup eth0`; adds the C240 link
   address to the key restriction).
3. Test from the C240: `ping -M do -s 8972 -c 3 <RP_LINK_GPU address>` (jumbo
   frames), `ssh -o HostName=<RP_LINK_GPU address> big-dumb hostname`, and a
   10 GB transfer. The X550 resets when its MTU changes: allow about 10 s for
   the link to train again.
4. Switch: `~/.ssh/config` on the C240, `Host big-dumb`: `HostName <RP_LINK_GPU
   address>`, `HostKeyAlias <the old big-dumb address in known_hosts>` (without
   it, batch-mode ssh fails the host key check and the tunnel does not start),
   and `Ciphers aes128-gcm@openssh.com`. Restart `roman-gpu-tunnel` when no
   render runs (a running render fails).
5. Record the change in the network changelog.

## Rollback

C240: `ifdown eno1`, restore `/etc/network/interfaces.bak-direct-*`,
`HostName $RP_GPU_HOST` in `~/.ssh/config`, restart `roman-gpu-tunnel`.
big-dumb: `ifdown eth0`, delete `/etc/network/interfaces.d/direct-c240` and
`/etc/NetworkManager/conf.d/99-direct-c240-unmanaged.conf`,
restore `~/.ssh/authorized_keys.bak-direct-*`.
