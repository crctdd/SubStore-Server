"""Local fixtures only. No Docker, production data or external endpoints."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

with patch.dict(os.environ, {"PUBLIC_IP": "203.0.113.10", "PORT_FIRST": "24443", "PORT_LAST": "24542"}):
    import relay


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.row = {"type": "sub", "name": "demo", "token": "fixture", "exp": 4102444800000}
        self.key = relay.ident("sub", "demo", "fixture")
        for key, value in {
            "DATABASE": self.root / "bindings.json", "PAUSE_STATE": self.root / "paused.json",
            "RUN": self.root, "active": {}, "pending_edits": {}, "paused": set(),
            "shares": {self.key: self.row}, "bindings": {}, "ready": True
        }.items():
            p = patch.object(relay, key, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.handler = relay.Handler.__new__(relay.Handler)
        self.handler.path = "/share/sub/demo?token=fixture"
        self.handler.headers = {}
        self.handler.reply = lambda status, body=b"", *args: setattr(self, "response", (status, body))

    def test_source_selection(self):
        content = "demo = trojan, upstream.example.invalid, 443, password=fixture-only"
        subs = {"demo": {"source": "local", "content": content}}
        nodes = relay.legacy_sources("col", "group", subs, {"group": {"subscriptions": ["demo", "demo"]}})
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0][2]["type"], "trojan")
        with self.assertRaises(relay.ClientError):
            relay.legacy_sources("sub", "demo", {"demo": {"source": "remote"}})

    def test_new_shares_use_processed_nodes_and_keep_the_initial_selection(self):
        nodes = [
            {"type": "trojan", "server": "upstream.example.invalid", "server_port": 443,
             "password": "fixture", "tls": {"enabled": True}},
            {"type": "snell", "server": "upstream.example.invalid", "server_port": 443,
             "psk": "fixture", "version": 6},
        ]
        with patch.object(relay, "sources") as sources:
            sources.return_value = [("one", "Trojan", nodes[0])]
            relay.reserve(self.key, relay.selected_sources(self.key, self.row))
            sources.return_value = [("two", "Snell", nodes[1]), ("one", "Trojan", nodes[0])]
            self.assertEqual([n[0] for n in relay.selected_sources(self.key, self.row)], ["one"])
            sources.return_value = [("two", "Snell", nodes[1])]
            with self.assertRaises(relay.ClientError):
                relay.selected_sources(self.key, self.row)

    def test_legacy_binding_does_not_expand(self):
        relay.bindings[self.key] = {"channels": {"old": {"port": 24443}}}
        with patch.object(relay, "legacy_sources", return_value=[]) as old, patch.object(relay, "sources") as new:
            relay.selected_sources(self.key, self.row)
            old.assert_called_once_with("sub", "demo")
            new.assert_not_called()

    def test_protocol_validation_and_certificate_pinning(self):
        node = {"type": "hysteria2", "server": "upstream.example.invalid", "server_port": 443,
                "tls": {"enabled": True, "insecure": True, "certificate_sha256": ["test"]}}
        self.assertFalse(relay.checked_outbound(node)["tls"]["insecure"])
        for fields in [{"type": "direct"}, {"detour": "other"}, {"tls": {"certificate_path": "file"}}]:
            with self.assertRaises(relay.ClientError):
                relay.checked_outbound(dict(node, **fields))

    def test_capacity_is_checked_before_reserving_any_ports(self):
        with patch.object(relay, "PORTS", range(24443, 24444)):
            with self.assertRaises(relay.ClientError):
                relay.reserve(self.key, [("one", "a", {}), ("two", "b", {})])
        self.assertEqual(relay.bindings, {})

    def test_denials(self):
        with patch.object(relay, "data", return_value=[self.row]), patch.object(relay, "ensure") as ensure:
            for suffix in ("", "?token=wrong", "?token=fixture&token=other"):
                self.handler.path = "/share/sub/demo" + suffix
                self.handler.download()
                self.assertEqual(self.response[0], 404)
            self.handler.path = "/share/sub/demo?token=fixture"
            for change in ({"exp": 1}, {"mode": "count"}):
                with patch.dict(self.row, change):
                    self.handler.download()
                    self.assertEqual(self.response[0], 404)
            relay.paused.add(self.key)
            self.handler.download()
            self.assertEqual(self.response[0], 404)
            ensure.assert_not_called()

    def test_origin_failure_rejects_cached_share(self):
        with patch.object(relay, "data", side_effect=RuntimeError), patch.object(relay, "ensure") as ensure:
            self.handler.download()
            self.assertEqual(self.response[0], 503)
            ensure.assert_not_called()

    def test_only_relay_nodes_are_formatted(self):
        def origin(path, payload=None):
            if path == "/api/tokens":
                return [self.row]
            self.assertEqual(path, "/api/proxy/parse")
            self.assertEqual(payload, {"data": "synthetic-relay-node", "client": "JSON"})
            return {"par_res": "synthetic-output"}
        self.handler.path += "&target=JSON"
        with patch.object(relay, "data", side_effect=origin), patch.object(relay, "ensure", return_value={"nodes": "synthetic-relay-node"}):
            self.handler.download()
            self.assertEqual(self.response, (200, b"synthetic-output"))

    def test_permanent_deletion_and_port_reuse(self):
        nodes = [("source", "demo", {})]
        old = relay.reserve(self.key, nodes)["source"][1]
        relay.active[self.key] = {"container": "fixture"}
        self.handler.path = "/api/token/fixture?type=sub&name=demo&mode=permanent"
        with patch.object(relay, "api", return_value=(200, {"status": "success"})), \
             patch.object(relay, "data", return_value=[]), patch.object(relay, "stop_container") as stop:
            self.handler.do_DELETE()
            stop.assert_called_once_with("fixture")
        self.assertEqual(self.response[0], 200)
        self.assertNotIn(self.key, relay.bindings)
        new = relay.reserve("new", nodes)["source"][1]
        self.assertEqual(old["port"], new["port"])
        self.assertNotEqual(old["password"], new["password"])

    def test_shared_tcp_udp_port_and_subscription_flag(self):
        from types import SimpleNamespace

        def docker(*args, **kwargs):
            return SimpleNamespace(returncode=0, stdout="true")

        with patch.object(relay, "docker", side_effect=docker) as calls, patch.object(relay.time, "sleep"):
            relay.start(self.key, [("source", "demo", {"type": "trojan"})])
        args = calls.call_args_list[0].args
        spec = relay.json.loads((self.root / (self.key + ".json")).read_text())
        inbound = spec["inbounds"][0]
        port = inbound["listen_port"]
        self.assertNotIn("network", inbound)
        for protocol in ("tcp", "udp"):
            self.assertIn(f"{relay.PUBLIC}:{port}:{port}/{protocol}", args)
        self.assertIn(f":{port}?udp=1#", relay.active[self.key]["nodes"])

    def test_pause_and_resume(self):
        relay.active[self.key] = {"container": "fixture"}
        with patch.object(relay, "data", return_value=[self.row]), patch.object(relay, "stop_container") as stop, \
             patch.object(relay, "ensure", return_value={"nodes": "fixture"}) as ensure:
            self.handler.set_pause(dict(self.row, paused=True))
            self.assertIn(self.key, relay.paused)
            stop.assert_called_once_with("fixture")
            self.handler.set_pause(dict(self.row, paused=False))
            ensure.assert_called_once()
            self.assertNotIn(self.key, relay.paused)


if __name__ == "__main__":
    unittest.main()
