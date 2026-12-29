# Zyxel XGS1250-12 backend

`DEVICE_BACKEND=zyxel` polls the web UI of an initialized Zyxel XGS1250-12 over HTTPS. It reports the twelve physical ports, link state, negotiated speed and duplex, packet and receive CRC error counts, and switch uptime. It reads tagged membership, untagged membership and PVIDs for configuration comparison. The five logical aggregation entries in the switch's arrays do not appear as physical ports.

The backend uses the normal Zyxel web login and does not send switch configuration changes. There are no traffic byte counters, learned LLDP neighbors or client MAC addresses in the captured responses. The UI can display a different port diagram because the example advertises a US-16-XG UniFi model. The backend reports twelve port rows.

## Running it

1. Enable HTTPS management on the Zyxel and allow access to its management address from the Docker host. Dragoman pins the switch's TLS certificate on first contact. Use a trusted management network for that first connection and keep the state volume across restarts.
2. Build the image from this checkout with `docker build -t dragoman-zyxel agent/`. Copy `examples/one-switch.yaml` and `examples/zyxel.env` to a deployment directory. Rename the copied env file to `switch.env`, set `ZYXEL_HOST`, and give `DEVICE_MAC` a unique value as described in the README. Optionally set `ZYXEL_UPLINK` to the physical port number.
3. Put `ZYXEL_PW` in a private `secrets/switch.env` file in the deployment directory. Set `image: dragoman-zyxel` and your controller's `INFORM_URL` in the copied Compose file.
4. Start the agent with `docker compose -f one-switch.yaml up -d`. Check its logs, then adopt the device in a lab UniFi controller and compare port status against the Zyxel UI. See [Networking](deploy.md#networking) if the controller cannot reach the adoption SSH port.
5. If the switch certificate changes, verify the replacement before setting `ZYXEL_REPIN=1` for one run.

Log out of any web UI session from the agent's source address before starting it. The agent tracks its own login and waits ten minutes before retrying an unsuccessful attempt.

## Proxmox LXC with Docker and Portainer

From a checkout on the Proxmox node, run this installer as root:

```bash
bash tools/install-proxmox-zyxel.sh
```

It creates a dedicated unprivileged Debian 13 container with Docker nesting and keyctl. It defaults to DHCP on `vmbr0`, a 24 GiB root disk, two cores and 2 GiB RAM. It prompts for the bridge, root storage, address mode, inform URL, Zyxel address and password. It uses Docker's official Debian stable repository and installs Portainer CE from its current STS channel. Portainer listens on the container IP at TCP 9443 and manages the Docker socket inside the LXC. Set its admin password in the first-run UI.

An empty binary POST to a standard UniFi inform endpoint is expected to return HTTP 400. The installer checks that from the container before attempting adoption. A console login page on HTTPS or a URL that returns 405 does not pass. From the LXC network, allow access to the actual UniFi inform port and the Zyxel HTTPS port. The controller must also be able to reach the LXC IP at TCP 22. A systemd socket forwards it to Dragoman on TCP 2222 so that the Docker service can run without low-port privileges. Certificates on HTTPS inform URLs must validate from the guest. The unauthenticated Zyxel reachability probe does not send credentials, and the backend pins the Zyxel certificate independently.

The installer sends the Docker build context into the LXC. Git credentials, Git history and the switch password are outside the build context. The switch password is mounted as a Compose secret and persisted in a restricted file inside the LXC.

Use the same script to resume an interrupted installation or rebuild Dragoman after updating the source:

```bash
bash tools/install-proxmox-zyxel.sh --resume 140
bash tools/install-proxmox-zyxel.sh --update 140 --repo git@github.com:OWNER/dragoman-zyxel.git
```

Substitute the assigned CT ID. The update preserves the Compose state volume, the device identity and the switch password. To move from DHCP to a static address later, edit the existing `net0` interface in Proxmox, keeping its MAC and bridge. Restart the CT so Dragoman detects its new address, then revisit the Portainer URL at that address.

## Uplink and UniFi topology

The configured parent is reported separately from STP. The Zyxel telemetry supplies no spanning-tree root, priority or convergence counters, so the backend omits those fields.

Set `ZYXEL_UPLINK` to the Zyxel uplink port. For an SFP+ uplink on this model, set it to `12`. To place it under a known UniFi switch, also set `ZYXEL_UPLINK_PEER_MAC` to the parent's device MAC shown in UniFi and `ZYXEL_UPLINK_PEER_PORT` to the physical port on that parent. Dragoman reports this configured neighbor only while the Zyxel link is up. Update the settings when moving the cable. With the Proxmox installer, add the variables to `/opt/dragoman-zyxel/settings.env` inside the LXC and recreate the Dragoman service.

UniFi's firmware prompt applies to the reported UniFi model. Use the Zyxel management UI and a Zyxel firmware image for any real firmware update. UniFi configuration changes, including port enable/disable, VLANs and PVIDs, stay read-only in this backend.

## Traffic statistics

Dragoman sends the Zyxel's RX and TX frame totals and receive CRC errors on each physical port. It also sends the selected uplink's connector type, counters and available byte rates in the device interface record. Port Manager and the Devices list may display these differently because UniFi builds its own uplink summary. Zyxel's documented statistics are frame counts. Accurate throughput requires byte totals and cannot be calculated from the frame counts alone.

For a direct connection to an SNMP-capable upstream switch, opt in to 64-bit byte counters for the Zyxel uplink:

- Use a read-only SNMPv2c community on a trusted management network. Permit UDP 161 from Dragoman to the parent switch.
- Set `ZYXEL_UPLINK_SNMP_HOST` to that switch's management IPv4 address and `ZYXEL_UPLINK_SNMP_IFINDEX` to the IF-MIB interface index of the physical port facing the Zyxel. Find it with an IF-MIB `ifName` or `ifDescr` walk. The index need not equal the port printed on the chassis.
- Set `ZYXEL_UPLINK_SNMP_COMMUNITY` in the protected deployment settings. Keep the community out of Git. On a Proxmox install, those settings are in `/opt/dragoman-zyxel/settings.env` inside the container. Recreate the agent after editing.

Dragoman reads the parent's `ifHCInOctets` and `ifHCOutOctets` for that interface and reverses the directions for the Zyxel. This supplies byte counters and rates for the shared uplink only. The other Zyxel ports keep their measured packet counters. Live rendering of the statistics in UniFi and compatibility with the actual parent's SNMP counters need hardware verification.

### Refresh cadence and clients

Uplink octets are sampled when Dragoman builds each UniFi report. Set `ZYXEL_INFORM_INTERVAL=5` to cap the wait after a normal controller keepalive reply once adopted. Leave it unset to follow the controller's usual cadence. This does not change Zyxel HTTPS polling or error retry delays. It increases inform and uplink SNMP traffic, and UniFi still decides how frequently the browser updates.

For a short native Devices-list test, set `ZYXEL_INFORM_INTERVAL=1`. The one-second wait starts after a successful keepalive response. SNMP and controller response times also affect the cadence. If UniFi still clears its device-level rate between reports, return to `5` or remove the setting. The port's measured rates remain available in Port Manager.

The Zyxel responses available to this backend do not include a forwarding table mapping client MAC addresses to its individual ports. A parent switch's forwarding table can show which clients are behind the Zyxel uplink, but it does not identify their Zyxel access ports. Dragoman leaves per-port client placement empty until it has a reliable source for that mapping.

## Verification

The telemetry and VLAN response shapes come from XGS1250-12 firmware `V2.00(ABWE.1)C0`. The HTTPS login-info endpoint responded on the real device without credentials. Authenticated polling, adoption and configured uplink placement were verified on firmware V2.00(ABWE.1)C0 with UniFi Network 11.1.65. On a Zyxel session error, log out any manual switch UI session from the LXC address and let the next retry run. VLAN writes, port settings and configuration persistence are outside this backend's current scope.
