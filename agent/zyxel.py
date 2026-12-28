"""Read-only Zyxel XGS1250-12 telemetry via the switch's HTTPS management UI."""

import hashlib
import http.client
import http.cookiejar
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import quote, urlencode
from urllib.request import Request

import portcfg
import webread
from polled import PolledBackend, row
from rates import Rates
from snmp import COUNTERS, Client

log = logging.getLogger("dragoman.switch")

MODEL = "XGS1250-12"
PORTS = 12
VLAN_SLOTS = 17  # physical ports followed by five logical LAG slots
READ_EVERY = 30
LOGIN_BACKOFF = 600
TIMEOUT = 8
MAX_REPLY = 64 * 1024
SPEEDS = {"10M": 10, "100M": 100, "1G": 1000, "2.5G": 2500, "5G": 5000, "10G": 10000}


def mapping(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"Zyxel {name} is not an object")
    return value


def sequence(value, lengths, name):
    if not isinstance(value, list) or len(value) not in lengths:
        raise ValueError(f"Zyxel {name} has an unexpected length")
    return value


def number(value, lower, upper, name):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"Zyxel {name} is out of range")
    return value


def bitmap(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-f]{1,5}", value, re.I):
        raise ValueError("Zyxel VLAN bitmap is invalid")
    return number(int(value, 16), 0, (1 << VLAN_SLOTS) - 1, "VLAN bitmap")


def decode(system, links, hardware, vlan):
    if system.get("model_name") != MODEL or system.get("max_port") != PORTS:
        raise ValueError(f"expected a Zyxel {MODEL} with {PORTS} physical ports")
    uptime = number(system.get("sys_uptime"), 0, 2**64 - 1, "uptime")
    states = number(hardware.get("portState"), 0, (1 << PORTS) - 1, "port state")
    flow = number(hardware.get("portFlctl"), 0, (1 << PORTS) - 1, "flow control")
    speeds_set = sequence(hardware.get("portSpeed"), {PORTS}, "configured speeds")
    statuses = sequence(links.get("portstatus"), {PORTS, VLAN_SLOTS}, "link states")
    speeds = sequence(links.get("speed"), {len(statuses)}, "link speeds")
    counters = sequence(links.get("stats"), {len(statuses)}, "counters")
    pvids = sequence(vlan.get("pvids"), {VLAN_SLOTS}, "PVIDs")
    vlans = {}
    records = vlan.get("qvlans")
    if not isinstance(records, list) or len(records) > 4094:
        raise ValueError("Zyxel VLAN table is invalid")
    for record in records:
        vid, members, tagged = sequence(record, {3}, "VLAN row")
        vid = number(vid, 1, 4094, "VLAN ID")
        members, tagged = bitmap(members), bitmap(tagged)
        if vid in vlans or tagged & ~members:
            raise ValueError("Zyxel VLAN table has duplicate IDs or inconsistent membership")
        vlans[vid] = (members, tagged)

    rows, config = [], {}
    for i in range(PORTS):
        bit = 1 << i
        enabled, flow_control = bool(states & bit), bool(flow & bit)
        status = statuses[i]
        if status not in ("Up", "Down") or not isinstance(speeds[i], str):
            raise ValueError("Zyxel link state is invalid")
        up = status == "Up"
        link_speed, _, duplex = speeds[i].partition("-")
        if up and (link_speed not in SPEEDS or duplex not in ("Full", "Half")):
            raise ValueError("Zyxel link speed is unknown")
        rx, tx, crc = (number(v, 0, 2**64 - 1, "packet count")
                       for v in sequence(counters[i], {3}, "port counters"))
        auto = number(speeds_set[i], 0, 255, "configured port speed") == 255
        data = {"autoneg": auto, "flowctrl_rx": flow_control, "flowctrl_tx": flow_control}
        if 8 <= i < 11:
            data.update(media="10GE", speed_caps=1048576 | 256 | 128 | 64 | 32 | 8)
        rows.append(row(i + 1, f"Port {i + 1}", up, SPEEDS.get(link_speed, 0), i == 11,
                        duplex != "Half", enabled, counters={"rx_packets": rx, "tx_packets": tx, "rx_errors": crc},
                        **data))
        native = number(pvids[i], 1, 4094, "PVID")
        untagged = {vid for vid, (members, tagged) in vlans.items() if (members & ~tagged) & bit}
        tagged = frozenset(vid for vid, (_, tags) in vlans.items() if tags & bit)
        odd = []
        if native not in untagged:
            odd.append(f"PVID {native} is not an untagged member")
        if untagged - {native}:
            odd.append(f"also untagged in VLAN {sorted(untagged - {native})}")
        config[i + 1] = portcfg.Port(enabled=enabled, native=native, tagged=tagged, odd="; ".join(odd))
    return rows, {"uptime": uptime}, portcfg.Config(config)


class ZyxelBackend(PolledBackend):
    label = "zyxel"
    docs = "docs/zyxel.md"
    read_only = True
    read_every = READ_EVERY

    def __init__(self, state_dir, mac=None):
        host = os.environ["ZYXEL_HOST"].strip("[]")
        super().__init__(state_dir, mac, host, tuple(range(1, PORTS + 1)),
                         int(os.getenv("ZYXEL_UPLINK") or 0), False,
                         os.getenv("ZYXEL_REPIN") == "1", "ZYXEL_REPIN")
        self.port = int(os.getenv("ZYXEL_PORT", "443"))
        self.password = os.environ["ZYXEL_PW"]
        self.inform_interval = int(os.getenv("ZYXEL_INFORM_INTERVAL") or 0) or None
        self.uplink_peer_mac = os.getenv("ZYXEL_UPLINK_PEER_MAC", "").upper()
        self.uplink_peer_port = os.getenv("ZYXEL_UPLINK_PEER_PORT")
        self.octet_ifindex = os.getenv("ZYXEL_UPLINK_SNMP_IFINDEX")
        octet_host = os.getenv("ZYXEL_UPLINK_SNMP_HOST")
        self.octet_client = Client(octet_host, 161, os.environ["ZYXEL_UPLINK_SNMP_COMMUNITY"]) if octet_host else None
        self.octet_error = None
        self.octet_rates = Rates()
        authority = f"[{host}]" if ":" in host else host
        self.origin = f"https://{authority}" if self.port == 443 else f"https://{authority}:{self.port}"
        self.next_login = 0
        self.authenticated = False
        self.snapshot = None
        self.connection = None
        self.cookies = http.cookiejar.CookieJar()

    def _request(self, command, fields=None, token=None):
        method = "POST" if fields is not None else "GET"
        query = urlencode({"cmd": command, "dummy": time.time_ns() // 1_000_000})
        # The UI appends bj4 to the exact query string before sending it.
        checksum = hashlib.md5(query.encode("ascii"), usedforsecurity=False).hexdigest()
        path = f"/cgi/{'set' if fields is not None else 'get'}.cgi?{query}&bj4={checksum}"
        headers = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        body = None
        if fields is not None:
            headers.update({"Origin": self.origin, "Content-Type": "application/json"})
            form = urlencode({"_ds": "1", **fields, "xsrfToken": token, "_de": "1"}, quote_via=quote)
            # Backbone serializes the form string as the sole JSON key.
            body = json.dumps({form: {}}).encode("ascii")
        payload = self._exchange(method, path, command, headers, body)
        try:
            return mapping(json.loads(payload), command)
        except (ValueError, UnicodeError):
            raise ValueError(f"Zyxel {command}: expected JSON") from None

    def _exchange(self, method, path, operation, headers, body=None):
        request = Request(self.origin + path, headers=headers, method=method)
        self.cookies.add_cookie_header(request)
        cookie = request.get_header("Cookie")
        if cookie:
            headers = {**headers, "Cookie": cookie}
        if self.connection is None:
            self.connection = self.pins.https(self.host, self.port, TIMEOUT)
        conn = self.connection
        try:
            with webread.deadline(conn, TIMEOUT):
                conn.request(method, path, body=body, headers=headers)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise OSError(f"Zyxel {operation}: HTTP {response.status}")
                    self.cookies.extract_cookies(response, request)
                    payload = response.read(MAX_REPLY + 1)
        except http.client.HTTPException as exc:
            raise OSError(f"Zyxel {operation}: invalid HTTP response") from exc
        if len(payload) > MAX_REPLY:
            raise ValueError(f"Zyxel {operation}: response too large")
        return payload

    def _login(self):
        info = mapping(self._request("home_loginInfo").get("data"), "login info")
        if info.get("model_name") != MODEL or info.get("sys_first_login") != "0":
            raise ValueError(f"expected an initialized Zyxel {MODEL}")
        if info.get("logined") == "1":
            if not self.authenticated:
                raise OSError("Zyxel already has a web session for this address; log out there first")
            return
        self.authenticated = False
        self.cookies.clear()
        if info.get("logined") != "0":
            raise ValueError("Zyxel login state is unknown")
        if time.monotonic() < self.next_login:
            raise OSError("Zyxel login retry is delayed after an unsuccessful attempt")
        self.next_login = time.monotonic() + LOGIN_BACKOFF
        begun = self._request("home_loginAuth", {"password": self.password}, secrets.token_hex(8))
        auth_id = begun.get("authId")
        if begun.get("status") != "ok" or not isinstance(auth_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", auth_id):
            raise OSError("Zyxel refused to start login")
        for attempt in range(5):
            time.sleep(0.5 if attempt == 0 else 1)
            result = self._request("home_loginStatus", {"authId": auth_id}, "undefined")
            status = mapping(result.get("data"), "login status").get("status")
            if status == "ok":
                self.authenticated = True
                self._exchange("GET", "/home.html", "home page", {"Accept": "text/html"})
                return
            if status == "fail":
                raise OSError("Zyxel rejected the login")
        raise OSError("Zyxel login did not complete")

    def _read_data(self, command):
        response = self._request(command)
        if response.get("logout"):
            if response.get("reason") == "notAuth":
                raise OSError(f"Zyxel {command}: the switch did not recognize the web session")
            raise OSError(f"Zyxel {command}: the switch asked this session to log out")
        if "data" not in response:
            raise ValueError(f"Zyxel {command}: the switch returned no telemetry data")
        return mapping(response["data"], command)

    def read_state(self):
        try:
            self._login()
            main = self._read_data("home_main")
            if main.get("model_name") != MODEL or main.get("max_port") != PORTS:
                raise ValueError(f"expected a Zyxel {MODEL} with {PORTS} physical ports")
            commands = ("home_systemData", "home_linkData", "port_portInfo", "vlan_vlanList")
            rows, system, self.snapshot = decode(*(self._read_data(cmd) for cmd in commands))
            self.next_login = 0
            return rows, system, self._uplink_neighbor(rows), {}
        finally:
            if self.connection is not None:
                self.connection.close()
                self.connection = None

    def _read_uplink_octets(self, rows):
        if self.octet_client is None or not self.uplink:
            return
        local = rows[self.uplink - 1]
        if not local["up"]:
            return
        parent_rx = f"{COUNTERS['rx_bytes'][0]}.{self.octet_ifindex}"
        parent_tx = f"{COUNTERS['tx_bytes'][0]}.{self.octet_ifindex}"
        try:
            values = self.octet_client.get(parent_rx, parent_tx)
            # What the parent sends is what the Zyxel receives, and vice versa.
            local["rx_bytes"], local["tx_bytes"] = (
                number(values.get(oid), 0, 2**64 - 1, "parent octet count") for oid in (parent_tx, parent_rx))
        except (OSError, ValueError) as exc:
            if str(exc) != self.octet_error:
                log.warning("Zyxel uplink byte counters unavailable: %s", exc)
                self.octet_error = str(exc)
        else:
            self.octet_error = None

    def inform(self, body):
        """Report measured Zyxel counters and omit STP data the switch does not expose."""
        body.pop("root_switch", None)
        body.pop("stp_priority", None)
        if self.inform_interval is not None:
            body["inform_min_interval"] = self.inform_interval
        ports = body["port_table"]
        if self.octet_client is not None and self.uplink and ports:
            self._read_uplink_octets(ports)
            index = self.uplink - 1
            if "rx_bytes" in ports[index]:
                ports[index] = self.octet_rates.apply([ports[index]])[0]
        columns = ("media", "sfp_found", "rx_packets", "tx_packets", "rx_errors", "rx_bytes", "tx_bytes",
                   "rx_bytes-r", "tx_bytes-r", "bytes-r")
        management = body["if_table"][0]
        for field in ("rx_bytes", "rx_packets", "rx_errors", "rx_dropped", "rx_multicast",
                      "tx_bytes", "tx_packets", "tx_errors", "tx_dropped"):
            management.pop(field, None)
        for port in ports:
            port.pop("stp_state_change_count", None)
            if "rx_bytes" not in port:
                for key in ("rx_bytes-r", "tx_bytes-r", "bytes-r"):
                    port.pop(key, None)
            if port["is_uplink"]:
                management.update({field: port[field] for field in columns if field in port})
        return body

    def _uplink_neighbor(self, rows):
        if not (self.uplink and self.uplink_peer_mac and self.uplink_peer_port):
            return []
        local = rows[self.uplink - 1]
        if not local["up"]:
            return []
        remote = f"Port {self.uplink_peer_port}"
        return [{
            "chassis_id": self.uplink_peer_mac,
            "is_wired": True,
            "local_port_idx": self.uplink,
            "local_port_name": local["name"],
            "port_id": remote,
            "port_descr": remote,
        }]

    def read_config(self):
        if self.snapshot is None:
            self.read_state()
        return self.snapshot

    def push(self, want, live):
        return False
