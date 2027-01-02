#!/usr/bin/env python3
"""Testes unitarios do proxy local swarm (stdlib apenas, sem rede externa).

Roda com: python3 -m unittest discover -s proxy -p 'test_*.py'
"""

import http.client
import http.server
import logging
import threading
import unittest
from email.message import Message

import adaption_proxy as proxy


def make_handler(headers=None, path="/api/v1/chat/completions?api_key=secreto",
                 command="POST"):
    """Monta um SwarmProxyHandler sem servidor, com headers/path controlados."""
    handler = proxy.SwarmProxyHandler.__new__(proxy.SwarmProxyHandler)
    handler.path = path
    handler.command = command
    msg = Message()
    for name, value in (headers or {}).items():
        msg[name] = value
    handler.headers = msg
    return handler


class LoggedPathTests(unittest.TestCase):
    def test_strip_query_remove_query_string(self):
        self.assertEqual(proxy.logged_path("/api/v1/x?a=1&b=2"), "/api/v1/x")
        self.assertEqual(proxy.logged_path("/api/v1/x"), "/api/v1/x")
        self.assertEqual(proxy.logged_path("/?token=abc"), "/")
        self.assertEqual(proxy.logged_path(""), "")

    def test_log_request_nao_contem_query_string(self):
        handler = make_handler(path="/api/v1/chat/completions?api_key=secreto")
        with self.assertLogs(level="INFO") as captured:
            handler._log_request(200, proxy.time.monotonic())
        self.assertEqual(len(captured.output), 1)
        self.assertIn("/api/v1/chat/completions", captured.output[0])
        self.assertNotIn("api_key", captured.output[0])


class ValidateUpstreamTests(unittest.TestCase):
    def test_upstream_https_valido(self):
        self.assertEqual(proxy.validate_upstream("https://api.prod.adaptionlabs.ai"),
                         ("api.prod.adaptionlabs.ai", 443))
        self.assertEqual(proxy.validate_upstream("https://host:8443/x"),
                         ("host", 8443))
        self.assertEqual(proxy.validate_upstream("https://host:443/qualquer/path"),
                         ("host", 443))

    def test_rejeita_nao_https(self):
        for url in ("http://api.prod.adaptionlabs.ai",
                    "ftp://host",
                    "api.prod.adaptionlabs.ai",
                    ""):
            with self.assertRaises(ValueError, msg=url):
                proxy.validate_upstream(url)

    def test_rejeita_credenciais_espacos_e_quebras(self):
        for url in ("https://user@host",
                    "https://user:senha@host:443",
                    "https://ho st",
                    " https://host",
                    "https://host\n",
                    "https://host\t"):
            with self.assertRaises(ValueError, msg=url):
                proxy.validate_upstream(url)

    def test_rejeita_porta_invalida(self):
        for url in ("https://host:0", "https://host:70000", "https://host:abc"):
            with self.assertRaises(ValueError, msg=url):
                proxy.validate_upstream(url)


class ParseEnvTests(unittest.TestCase):
    def test_parse_port(self):
        self.assertEqual(proxy.parse_port(None), 8787)
        self.assertEqual(proxy.parse_port(""), 8787)
        self.assertEqual(proxy.parse_port("abc"), 8787)
        self.assertEqual(proxy.parse_port("0"), 8787)
        self.assertEqual(proxy.parse_port("70000"), 8787)
        self.assertEqual(proxy.parse_port("9999"), 9999)
        self.assertEqual(proxy.parse_port(" 8788 "), 8788)

    def test_parse_upstream(self):
        self.assertEqual(proxy.parse_upstream(None), proxy.DEFAULT_UPSTREAM)
        self.assertEqual(proxy.parse_upstream(""), proxy.DEFAULT_UPSTREAM)
        self.assertEqual(proxy.parse_upstream("http://inseguro"), proxy.DEFAULT_UPSTREAM)
        self.assertEqual(proxy.parse_upstream("https://ok.example.com"),
                         "https://ok.example.com")
        self.assertEqual(proxy.parse_upstream(" https://ok.example.com "),
                         "https://ok.example.com")


class ResolveUpstreamTests(unittest.TestCase):
    def test_default_quando_sem_header(self):
        handler = make_handler()
        handler.server = type("Srv", (), {"default_upstream": "https://default.example.com"})()
        self.assertEqual(handler._resolve_upstream(), ("default.example.com", 443))

    def test_header_sobrescreve_default(self):
        handler = make_handler(headers={"X-Swarm-Upstream": "https://outro.example.com:8443"})
        handler.server = type("Srv", (), {"default_upstream": "https://default.example.com"})()
        self.assertEqual(handler._resolve_upstream(), ("outro.example.com", 8443))

    def test_header_invalido_levanta_valueerror(self):
        for valor in ("http://inseguro", "https://user@host", "com espaço"):
            handler = make_handler(headers={"X-Swarm-Upstream": valor})
            handler.server = type("Srv", (), {"default_upstream": proxy.DEFAULT_UPSTREAM})()
            with self.assertRaises(ValueError, msg=valor):
                handler._resolve_upstream()


class ForwardHeadersTests(unittest.TestCase):
    def test_remove_hop_headers_e_x_swarm_upstream(self):
        handler = make_handler(headers={
            "Authorization": "Bearer chave",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "X-Swarm-Upstream": "https://alvo.example.com",
        })
        forwarded = handler._forward_headers("alvo.example.com")
        self.assertEqual(forwarded["Host"], "alvo.example.com")
        self.assertEqual(forwarded["Authorization"], "Bearer chave")
        self.assertEqual(forwarded["Content-Type"], "application/json")
        self.assertNotIn("Connection", forwarded)
        self.assertNotIn("X-Swarm-Upstream", forwarded)


class HealthEndpointTests(unittest.TestCase):
    def test_health_responde_sem_tocar_upstream(self):
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), proxy.SwarmProxyHandler)
        server.daemon_threads = True
        server.default_upstream = "https://default.example.com"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                              timeout=5)
            conn.request("GET", "/__health")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertIn(b'"status": "ok"', body)
            self.assertIn(b"default.example.com", body)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


class ParseUpstreamContextTests(unittest.TestCase):
    def test_contexto_tls_12_fixo(self):
        ctx = proxy._upstream_context()
        self.assertEqual(ctx.minimum_version, proxy.ssl.TLSVersion.TLSv1_2)
        self.assertEqual(ctx.maximum_version, proxy.ssl.TLSVersion.TLSv1_2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
