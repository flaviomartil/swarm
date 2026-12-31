#!/usr/bin/env python3
"""swarm local proxy: HTTP em loopback -> https://api.prod.adaptionlabs.ai sobre TLS 1.2.

A API da Adaption Labs aceita apenas TLS 1.2; o cliente HTTP do Blood (pkg/tls) fala
apenas TLS 1.3. Este proxy encadeia os dois: escuta em 127.0.0.1 (HTTP puro) e repassa
as requisicoes para o upstream em HTTPS com TLS 1.2.

Zero dependencias externas (apenas Python 3 stdlib).

Nunca loga o header Authorization nem chaves de API: o log registra apenas metodo,
caminho, status e latencia.
"""

import argparse
import http.client
import http.server
import logging
import os
import ssl
import sys
import threading
import time

UPSTREAM_HOST = "api.prod.adaptionlabs.ai"
UPSTREAM_URL = "https://" + UPSTREAM_HOST
DEFAULT_PORT = 8787
CONNECT_TIMEOUT_S = 15
READ_TIMEOUT_S = 300
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy.log")

# Headers hop-by-hop (RFC 2616 secao 13.5.1): nao devem ser repassados entre conexoes.
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
}


def _upstream_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # O upstream so aceita TLS 1.2; fixa a versao para negociacao deterministica.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class SwarmProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "swarm-proxy/1.0"

    # --- logging controlado (sem Authorization, sem corpos) ---
    def log_message(self, fmt, *args):  # noqa: N802 - assinatura da stdlib
        # Silencia o access log padrao (contem o path completo); o log estruturado
        # ja e escrito em _log_request.
        pass

    def _log_request(self, status, started):
        latency_ms = (time.monotonic() - started) * 1000.0
        logging.info("%s %s -> %s (%.1f ms)", self.command, self.path, status, latency_ms)

    def _send_json(self, status, obj):
        body = obj.encode("utf-8") if isinstance(obj, str) else obj
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _handle_health(self):
        self._send_json(200, '{"status":"ok","upstream":"https://api.prod.adaptionlabs.ai"}')

    def _read_request_body(self):
        length = self.headers.get("Content-Length")
        if length is not None:
            try:
                n = int(length)
            except ValueError:
                n = 0
            if n > 0:
                return self.rfile.read(n)
            return b""
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            return self._read_chunked()
        return b""

    def _read_chunked(self):
        out = bytearray()
        while True:
            line = self.rfile.readline(65536).strip()
            if not line:
                break
            try:
                size = int(line.split(b";", 1)[0], 16)
            except ValueError:
                break
            if size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            out.extend(self.rfile.read(size))
            self.rfile.readline(65536)  # CRLF apos o bloco
        return bytes(out)

    def _forward_headers(self):
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_HEADERS:
                continue
            headers[key] = value
        headers["Host"] = UPSTREAM_HOST
        return headers

    def _proxy(self):
        started = time.monotonic()
        if self.path == "/__health":
            self._handle_health()
            self._log_request(200, started)
            return

        conn = None
        try:
            body = self._read_request_body()
            conn = http.client.HTTPSConnection(
                UPSTREAM_HOST,
                443,
                timeout=CONNECT_TIMEOUT_S,
                context=_upstream_context(),
            )
            conn.connect()  # conecta ja em TLS para aplicar o timeout de connect
            conn.sock.settimeout(READ_TIMEOUT_S)
            conn.request(self.command, self.path, body=body or None,
                         headers=self._forward_headers())
            resp = conn.getresponse()

            self.send_response(resp.status, resp.reason)
            skip = HOP_HEADERS | {"content-length", "transfer-encoding"}
            for key, value in resp.getheaders():
                if key.lower() in skip:
                    continue
                self.send_header(key, value)

            upstream_te = (resp.getheader("Transfer-Encoding") or "").lower()
            upstream_cl = resp.getheader("Content-Length")
            client_is_http11 = self.request_version >= "HTTP/1.1"

            if upstream_te == "chunked" and client_is_http11:
                # Repassa como chunked, reemoldurando os blocos decodificados.
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    self.wfile.write(b"%x\r\n" % len(block))
                    self.wfile.write(block)
                    self.wfile.write(b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            elif upstream_cl is not None:
                self.send_header("Content-Length", upstream_cl)
                self.end_headers()
                remaining = int(upstream_cl)
                while remaining > 0:
                    block = resp.read(min(65536, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
            elif client_is_http11:
                # Sem length e sem chunked declarado: transmite em blocos chunked.
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    self.wfile.write(b"%x\r\n" % len(block))
                    self.wfile.write(block)
                    self.wfile.write(b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            else:
                # Cliente HTTP/1.0 sem length: precisa bufferizar para fechar com length.
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            self.wfile.flush()
            self._log_request(resp.status, started)
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            logging.warning("falha ao atender %s %s: %s", self.command, self.path,
                            type(exc).__name__)
            if not self.wfile.closed:
                try:
                    self._send_json(502, '{"error":"bad_gateway","detail":"upstream unreachable"}')
                except OSError:
                    pass
            self._log_request(502, started)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_HEAD = _proxy
    do_OPTIONS = _proxy


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Proxy local swarm: HTTP loopback -> Adaption Labs (TLS 1.2)")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("SWARM_PROXY_PORT", DEFAULT_PORT)),
                        help="porta loopback (padrao: env SWARM_PROXY_PORT ou 8787)")
    parser.add_argument("--log", default=LOG_PATH, help="caminho do log de acesso")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(os.path.abspath(args.log)), exist_ok=True)
    logging.basicConfig(
        filename=args.log,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
    )
    logging.info("iniciando proxy em 127.0.0.1:%d -> %s (TLS 1.2)", args.port, UPSTREAM_URL)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), SwarmProxyHandler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        logging.info("proxy encerrado")
    return 0


if __name__ == "__main__":
    sys.exit(main())
