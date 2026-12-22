# Recording through Ethernet without an external network

Neon streams directly from Companion to this laptop over the local network.
The recorder, LSL, flash calibration, XDF export and combined-video export do not
need internet once the software is installed. Keep Companion installed, signed in
and set up before going offline; Cloud uploads and account setup need internet.
See [Pupil Labs' local API documentation](https://github.com/pupil-labs/realtime-network-api)
and [offline recording guidance](https://chat-archive.pupil-labs.com/logs/neon/2023/08/).

## Why unplugging the external cable can break the connection

An ordinary Ethernet switch forwards traffic but does not assign IP addresses.
This laptop's `Ethernet 2` (Realtek PCIe GbE) was using university DHCP when checked
on September 21, 2026. Removing that network also removes its DHCP service.
An existing address can work temporarily until the lease expires; that is not a
reliable offline setup. The phone also needs a usable local address.

## Use the existing switch with static addresses

Configure this before starting a recording. Disconnect the switch's external
uplink and keep the laptop and phone connected to the powered switch.
Use a private subnet that does not overlap other active adapters; for example:

| Device | IPv4 address | Subnet mask / prefix |
| --- | --- | --- |
| Laptop Ethernet connected to switch | `192.168.50.10` | `255.255.255.0` / 24 |
| Samsung phone Ethernet | `192.168.50.20` | `255.255.255.0` / 24 |

1. On Windows, open **View network connections**, find the Ethernet adapter
   connected to the switch (currently `Ethernet 2`, Realtek), open **Properties >
   Internet Protocol Version 4 (TCP/IPv4) > Properties**, and enter the laptop
   address and mask above. Leave gateway and DNS blank for this isolated link.
   Keep the GoPro USB network adapters on their existing settings.
2. With the phone's Ethernet adapter connected, find its **Ethernet** settings
   in Samsung Settings (the location varies by model/Android version). Select
   static/manual addressing and enter the phone address and prefix above.
   Leave gateway/DNS blank if allowed. If those fields are mandatory, the laptop
   address `192.168.50.10` can fill them for this isolated setup; it does **not**
   provide internet routing or DNS. If the phone cannot save static Ethernet
   settings, use the local-router option below.
3. Open `neon_connection.json` in this folder and save:

   ```json
   {
     "neon_address": "192.168.50.20",
     "neon_port": 8080
   }
   ```

   This sets the address to connect to; it does not assign addresses to either
   device. If Companion shows a different API port, use that port instead.
4. Open Companion with Neon connected. Double-click **Check Neon Connection.bat**.
   It must receive both scene frames and gaze samples. It does not start/stop a
   Companion recording or save data. Close it before recording.
5. Double-click the normal **Start Recording.bat**. It reads the saved settings
   automatically. Use **SYNC FLASH** with every camera watching the screen.

The scripts do not change Windows/phone network settings. Windows may require
administrator access to edit the adapter. Returning this adapter to the campus
network requires restoring automatic IP/DNS (DHCP) and using the phone's current
address or `null` in the settings file for discovery.

## Alternative: a local router supplies DHCP

Connect the switch to a local router's **LAN** port and connect both devices to
that LAN. Leave its WAN/internet disconnected. Keep both devices on DHCP; reserve
the phone's address on that router and put the reserved address in
`neon_connection.json`, or use `null` for automatic discovery. Internet access is
not required for local DHCP. Keep this DHCP-serving LAN separate from the campus
LAN. This option avoids manually setting addresses on the Samsung phone.

## Verify before relying on it

- Test with the external uplink removed **before** restarting the phone and
  laptop, so success cannot rely on old DHCP leases. For an offline test, also
  disconnect alternate internet paths such as laptop Wi-Fi and phone mobile data.
- Run **Check Neon Connection.bat** and then record a short session with a flash.
  Confirm Neon scene/gaze, all connected GoPros, and Cyton are present. Stop and
  check that video calibration and exports finish.
- If direct connection fails, check both Ethernet addresses and cables first.
  If the control connection works but streams fail, check Companion streaming
  settings and Windows Firewall access for Python and any LSL-producing app on
  the actual network profile. An isolated Ethernet link may be classified Public.
- A fixed Neon IP bypasses discovery only for the Neon API. Additional Companion
  LSL outlets still rely on LSL discovery/firewall access. The recorder's own
  `Neon_Gaze` and scene streams come directly from the API.
- Recalibrate with SYNC FLASH each session, including after changing the network
  transport. Offline use does not change the measured flash-validation limits.

## Command-line overrides

```powershell
python scripts/record_session.py --view --record-gaze-overlay --neon-address 192.168.50.20
python scripts/check_neon_connection.py --neon-address 192.168.50.20
python scripts/record_session.py --view --neon-address auto
```

`--neon-address` and `--neon-port` override the saved values. `auto` forces local
discovery even when an IP is saved. `--network-config PATH` selects another JSON
settings file. The default file is always in the package root (above scripts/), regardless
of the shell's working directory. No public DNS or internet reachability check is
used for connection or recording.
