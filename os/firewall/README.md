# NOIC Beacon outbound firewall / allowlist

Local-Only / Cloud-Disconnected outbound allowlist for a rooted Echo Spot 1st gen.
Descriptively drops Alexa / Fire OS telemetry hostnames that stock firmware used,
while leaving xAI/Grok, NTP, and local LAN / Home Assistant reachable.

**Default is dry-run.** The helper never flushes iptables/nftables globally. It
only creates or deletes the isolated table `inet grok_spot`.

```sh
sh os/firewall/grok-spot-firewall.sh            # print planned nft rules
sh os/firewall/status.sh                        # is the table present?
sudo sh os/firewall/grok-spot-firewall.sh --apply
sudo sh os/firewall/grok-spot-firewall.sh --flush
```

Python status (no root, no apply):

```sh
python -m grok_spot.firewall --status
python -m grok_spot.firewall --plan
```

Lists:

| File | Purpose |
| --- | --- |
| `allowlist.yaml` | api.grok.com, x.ai, NTP, RFC1918, homeassistant.local |
| `blocklist.yaml` | Alexa AVS, device-metrics, amazon-adsystem, amazonaws |

The live 480×480 badge reads this policy: **LOCAL ONLY** (Cloud-Disconnected Mode)
when the firewall is enabled, **OFFLINE MESH** (Local-Only Mode) when mesh
failover is active.

Inbound TCP **8742** / **8743** from RFC1918 is allowed so a phone or Mac on the
same Wi-Fi can open `http://grok-spot.local:8742/` (also `http://noic-beacon.local:8742/`).

## LAN-only IoT discovery (UDP)

SmartLife bulbs, Samsung TVs, and Matter thermostats find each other with
local UDP broadcasts. `allow-lan-iot-discovery.sh` (also wrapped as
`scripts/allow-lan-iot-discovery.sh`) inserts **iptables INPUT** ACCEPT rules
for UDP **1900** (SSDP), **5353** (mDNS/Matter), and **6666 / 6667 / 7000**
(Tuya/SmartLife) **only from RFC-1918** (`10.0.0.0/8`, `172.16.0.0/12`,
`192.168.0.0/16`).

That is safe on a default-DROP host because:

- A packet from the public internet is not an RFC-1918 source, so it never matches.
- No TCP ports are opened (SSH stays off; companion TCP 8742/8743 is a separate allow).
- The INPUT policy is never changed. Rules are inserted **before** any final DROP.
- Kernels without `xt_multiport` get one rule per port instead.

```sh
sh os/firewall/allow-lan-iot-discovery.sh --dry-run
sudo sh os/firewall/allow-lan-iot-discovery.sh --apply
sudo sh os/firewall/allow-lan-iot-discovery.sh --status
```

The nftables plan from `grok-spot-firewall.sh` lists the same UDP ports so a
Spot using `inet grok_spot` stays consistent. SSH is never enabled.
