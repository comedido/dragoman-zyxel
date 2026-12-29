import hashlib
from email.message import Message
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import tests.util
import settings
import zyxel


def telemetry():
    system = {"model_name": "XGS1250-12", "max_port": 12, "sys_uptime": 123}
    link = {"portstatus": ["Up"] + ["Down"] * 16, "speed": ["1G-Full"] + ["auto"] * 16,
            "stats": [[20, 30, 2]] + [[0, 0, 0]] * 16}
    ports = {"portState": 4094, "portFlctl": 1, "portSpeed": [255] * 12}
    vlan = {"pvids": [10] + [1] * 16, "qvlans": [[1, "0x1fffe", "0x0"], [10, "0x1", "0x0"],
                                                 [20, "0x10001", "0x10001"]]}
    return system, link, ports, vlan


class Zyxel(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"ZYXEL_HOST": "192.0.2.10", "ZYXEL_PW": "fake +& password",
                                                  "ZYXEL_UPLINK": "1"}, clear=True))
        self.backend = zyxel.ZyxelBackend(state)

    def test_decodes_physical_ports_and_vlan_membership(self):
        ports, system, config = zyxel.decode(*telemetry())
        self.assertEqual(list(config.ports), list(range(1, 13)))
        self.assertEqual([r["port_idx"] for r in ports], list(range(1, 13)))
        self.assertEqual((ports[0]["speed"], ports[0]["rx_packets"], ports[0]["tx_packets"], ports[0]["rx_errors"]),
                         (1000, 20, 30, 2))
        self.assertFalse(ports[0]["enable"])
        self.assertEqual((ports[8]["media"], ports[11]["media"]), ("10GE", "SFP+"))
        self.assertEqual(system["uptime"], 123)
        self.assertEqual(config.ports[1].native, 10)
        self.assertEqual(config.ports[1].tagged, {20})
        self.assertEqual(config.ports[2].tagged, set())

    def test_rejects_bad_model_and_inconsistent_vlan(self):
        system, link, ports, vlan = telemetry()
        with self.assertRaisesRegex(ValueError, "expected a Zyxel"):
            zyxel.decode(dict(system, max_port=8), link, ports, vlan)
        with self.assertRaisesRegex(ValueError, "inconsistent membership"):
            zyxel.decode(system, link, ports, dict(vlan, qvlans=[[1, "0x0", "0x1"]]))

    def test_login_then_poll_reuses_own_session(self):
        info = {"data": {"model_name": "XGS1250-12", "sys_first_login": "0", "logined": "0"}}
        auth_id = "a" * 32
        main = {"data": {"model_name": "XGS1250-12", "max_port": 12}}
        snapshot = [main, *({"data": data} for data in telemetry())]
        with patch.object(self.backend, "_request", side_effect=[
            info, {"status": "ok", "authId": auth_id}, {"data": {"status": "pending"}}, {"data": {"status": "ok"}},
            *snapshot, {"data": dict(info["data"], logined="1")}, *snapshot,
        ]) as request, patch("zyxel.time.sleep"), patch.object(self.backend, "_exchange") as exchange:
            self.backend.tick()
            self.assertTrue(self.backend.table()[0]["is_uplink"])
            self.assertEqual(self.backend.read_config().ports[1].native, 10)
            self.backend.read_state()
        commands = [call.args[0] for call in request.call_args_list]
        exchange.assert_called_once_with("GET", "/home.html", "home page", {"Accept": "text/html"})
        self.assertEqual(commands.count("home_loginAuth"), 1)
        self.assertEqual(commands.count("home_loginStatus"), 2)
        self.assertEqual(commands[4:6], ["home_main", "home_systemData"])
        self.assertEqual(commands.count("vlan_vlanList"), 2)
        self.assertFalse(self.backend.push(None, None))

    def test_failed_login_is_throttled(self):
        info = {"data": {"model_name": "XGS1250-12", "sys_first_login": "0", "logined": "0"}}
        with patch.object(self.backend, "_request", side_effect=[info, {"status": "fail"}, info]) as request:
            with self.assertRaisesRegex(OSError, "refused"):
                self.backend._login()
            with self.assertRaisesRegex(OSError, "delayed"):
                self.backend._login()
        self.assertEqual([call.args[0] for call in request.call_args_list].count("home_loginAuth"), 1)

    def test_logout_reply_is_reported_as_session_failure(self):
        with patch.object(self.backend, "_request", return_value={"logout": "1", "reason": "test"}):
            with self.assertRaisesRegex(OSError, "home_main.*log out"):
                self.backend._read_data("home_main")

    def test_https_request_serializes_vendor_form(self):
        with patch.object(self.backend.pins, "https") as connection, patch("zyxel.webread.deadline"):
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.info.return_value = Message()
            response.read.return_value = b'{"status":"ok"}'
            self.backend._request("home_loginAuth", {"password": self.backend.password}, "example")
        connection.assert_called_once_with("192.0.2.10", 443, zyxel.TIMEOUT)
        args, kwargs = connection.return_value.request.call_args
        self.assertEqual(args[0], "POST")
        path, query = args[1].split("?")
        self.assertEqual(path, "/cgi/set.cgi")
        raw, checksum = query.rsplit("&bj4=", 1)
        self.assertEqual(checksum, hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest())
        key, value = next(iter(json.loads(kwargs["body"]).items()))
        self.assertEqual(value, {})
        self.assertEqual(parse_qs(key), {"_ds": ["1"], "password": [self.backend.password],
                                         "xsrfToken": ["example"], "_de": ["1"]})
        self.assertEqual(kwargs["headers"]["Origin"], "https://192.0.2.10")

    def test_configured_uplink_reports_parent_only_while_link_is_up(self):
        backend = self.backend
        backend.uplink = 12
        backend.uplink_peer_mac = "02:00:00:00:00:AB"
        backend.uplink_peer_port = "25"
        ports, _, _ = zyxel.decode(*telemetry())
        self.assertEqual(backend._uplink_neighbor(ports), [])
        ports[11]["up"] = True
        self.assertEqual(backend._uplink_neighbor(ports), [{
            "chassis_id": "02:00:00:00:00:AB", "is_wired": True, "local_port_idx": 12,
            "local_port_name": "Port 12", "port_id": "Port 25", "port_descr": "Port 25",
        }])

    def test_inform_preserves_uplink_without_claiming_an_stp_root(self):
        ports, _, _ = zyxel.decode(*telemetry())
        ports[0]["is_uplink"] = True
        peer = [{"chassis_id": "02:00:00:00:00:AB", "local_port_idx": 1, "port_id": "Port 26"}]
        report = self.backend.inform({
            "root_switch": "02:00:00:00:00:01", "stp_priority": 32768,
            "port_table": ports, "if_table": [{}], "lldp_table": peer,
        })
        self.assertNotIn("root_switch", report)
        self.assertNotIn("stp_priority", report)
        self.assertTrue(all("stp_state_change_count" not in port for port in report["port_table"]))
        self.assertTrue(report["port_table"][0]["is_uplink"])
        self.assertEqual(report["lldp_table"], peer)

    def test_faster_informs_only_cap_normal_replies_after_adoption(self):
        import dragoman

        backend = self.backend
        reply = {"_type": "noop", "interval": 27}
        self.assertEqual(dragoman.handle(reply, {"adopted": True}, backend), 27)
        backend.inform_interval = 5
        self.assertEqual(dragoman.handle(reply, {"adopted": True}, backend), 5)
        self.assertEqual(dragoman.handle(reply, {"adopted": False}, backend), 27)
        self.assertEqual(dragoman.handle({"_type": "noop", "interval": 3}, {"adopted": True}, backend), 3)
        self.assertEqual(dragoman.handle({"_type": "upgrade"}, {"adopted": False}, backend), 10)
        with patch.dict(os.environ, {"ZYXEL_INFORM_INTERVAL": "1"}):
            settings.BY_NAME["ZYXEL_INFORM_INTERVAL"].check("1")
            fast = zyxel.ZyxelBackend(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertEqual(dragoman.handle(reply, {"adopted": True}, fast), 1)
        self.assertEqual(dragoman.handle(reply, {"adopted": False}, fast), 27)
        body = {"port_table": [], "if_table": [{}], "inform_min_interval": 15}
        self.assertEqual(fast.inform(body)["inform_min_interval"], 1)

    def test_inform_copies_sfp_plus_media_and_rates_to_the_uplink_interface(self):
        ports, _, _ = zyxel.decode(*telemetry())
        ports[11].update({"is_uplink": True, "up": True, "speed": 10000, "sfp_found": True,
                          "rx_bytes": 1000, "tx_bytes": 600,
                          "rx_bytes-r": 30.0, "tx_bytes-r": 20.0, "bytes-r": 50.0})
        report = self.backend.inform({"port_table": ports, "if_table": [{"name": "eth0", "speed": 10000}]})
        interface = report["if_table"][0]
        self.assertEqual(interface["name"], "eth0")
        for key in ("media", "sfp_found", "rx_bytes", "tx_bytes", "rx_bytes-r", "tx_bytes-r", "bytes-r"):
            self.assertEqual(interface[key], ports[11][key])
        self.assertEqual(interface["media"], "SFP+")

    def test_parent_octets_reverse_directions_and_keep_zyxel_packet_counts(self):
        backend = self.backend
        backend.uplink = 1
        backend.octet_ifindex = "41"
        parent_rx = "1.3.6.1.2.1.31.1.1.1.6.41"
        parent_tx = "1.3.6.1.2.1.31.1.1.1.10.41"
        backend.octet_client = Mock()
        backend.octet_client.get.return_value = {parent_rx: 9200, parent_tx: 4100}
        ports, _, _ = zyxel.decode(*telemetry())
        backend._read_uplink_octets(ports)
        backend.octet_client.get.assert_called_once_with(parent_rx, parent_tx)
        self.assertEqual((ports[0]["rx_bytes"], ports[0]["tx_bytes"]), (4100, 9200))
        self.assertEqual((ports[0]["rx_packets"], ports[0]["tx_packets"]), (20, 30))
        ports[0]["is_uplink"] = True
        ports[1]["bytes-r"] = 0
        body = {"port_table": ports, "if_table": [{"rx_bytes": 100, "tx_errors": 1}]}
        self.assertEqual(backend.inform(body)["if_table"],
                         [{"media": "GE", "rx_bytes": 4100, "tx_bytes": 9200, "rx_packets": 20, "tx_packets": 30,
                           "rx_errors": 2, "rx_bytes-r": 0.0, "tx_bytes-r": 0.0, "bytes-r": 0.0}])
        self.assertNotIn("bytes-r", ports[1])

    def test_missing_parent_octets_does_not_replace_packet_telemetry(self):
        self.backend.octet_ifindex = "41"
        self.backend.octet_client = Mock()
        self.backend.octet_client.get.side_effect = TimeoutError()
        ports, _, _ = zyxel.decode(*telemetry())
        self.backend._read_uplink_octets(ports)
        self.assertNotIn("rx_bytes", ports[0])
        self.assertEqual(ports[0]["rx_packets"], 20)

    def test_https_transport_retains_session_cookie_and_connection(self):
        with patch.object(self.backend.pins, "https") as connection, patch("zyxel.webread.deadline"):
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            headers = Message()
            headers["Set-Cookie"] = "session=example; Path=/; Secure"
            response.info.return_value = headers
            response.read.return_value = b"{}"
            self.backend._request("home_loginInfo")
            response.info.return_value = Message()
            self.backend._request("home_main")
        connection.assert_called_once()
        last = connection.return_value.request.call_args
        self.assertEqual(last.kwargs["headers"]["Cookie"], "session=example")
