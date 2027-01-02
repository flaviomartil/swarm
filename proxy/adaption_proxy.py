#!/usr/bin/env python3
"""swarm local proxy: HTTP em loopback -> upstream HTTPS com TLS 1.2 fixo.

A API da Adaption Labs aceita apenas TLS 1.2; o cliente HTTP do Blood (pkg/tls) fala
apenas TLS 1.3. Este proxy encadeia os dois: escuta em 127.0.0.1 (HTTP puro) e repassa
as requisicoes para o upstream em HTTPS com TLS 1.2. Funciona como proxy generico de
TLS 1.2: o upstream padrao continua sendo a Adaption Labs, mas cada requisicao pode
apontar outro host HTTPS pelo header `X-Swarm-Upstream` (o CLI do swarm envia esse
header com base na configuração de providers).

Zero dependencias externas (apenas Python 3 stdlib).

Nunca loga o header Authorization nem chaves de API: o log registra apenas metodo,
caminho (sem query string), status e latencia.
"""

import argparse
import http.client
import http.server
import json
import logging
import os
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit

DEFAULT_UPSTREAM = "https://api.prod.adaptionlabs.ai"
DEFAULT_PORT = 8787
CONNECT_TIMEOUT_S = 15
READ_TIMEOUT_S = 300
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy.log")
# Blocos pequenos + flush por bloco: respostas SSE (text/event-stream) não ficam
# retidas no buffer do cliente.
STREAM_CHUNK_BYTES = 16 * 1024

# Headers hop-by-hop (RFC 2616 secao 13.5.1): nao devem ser repassados entre conexoes.
# `x-swarm-upstream` é de consumo exclusivo deste proxy: nunca segue para o upstream.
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
    "x-swarm-upstream",
}


def parse_port(raw, default=DEFAULT_PORT):
    """Interpreta SWARM_PROXY_PORT: inteiro valido em 1..65535, senao `default`."""
    if raw is None:
        return default
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if 1 <= port <= 65535:
        return port
    return default


def validate_upstream(url):
    """Valida uma URL de upstream e devolve (host, port).

    Aceita apenas `https` com host valido, sem espacos/quebras de linha e sem
    credenciais embutidas (`user@host`). Levanta ValueError com o motivo.
    """
    if not url or not url.strip():
        raise ValueError("upstream vazio")
    if url != url.strip() or any(ch.isspace() for ch in url):
        raise ValueError("upstream nao pode conter espacos ou quebras de linha")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ValueError("scheme deve ser https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("upstream com credenciais (@) nao é permitido")
    host = parts.hostname
    if not host:
        raise ValueError("upstream sem host")
    try:
        port = parts.port if parts.port is not None else 443
    except ValueError:
        raise ValueError("porta invalida no upstream")
    if not 1 <= port <= 65535:
        raise ValueError("porta fora da faixa 1..65535")
    return host, port


def parse_upstream(raw, default=DEFAULT_UPSTREAM):
    """Interpreta SWARM_PROXY_UPSTREAM/--upstream: valida; valor invalido cai no default."""
    if not raw:
        return default
    candidate = str(raw).strip()
    try:
        validate_upstream(candidate)
    except ValueError:
        return default
    return candidate


def logged_path(path):
    """Caminho usado no log: sem query string (pode conter tokens)."""
    return path.split("?", 1)[0]


def _upstream_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # O upstream so aceita TLS 1.2; fixa a versao para negociacao deterministica.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class SwarmProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "swarm-proxy/2.0"

    # --- logging controlado (sem Authorization, sem corpos, sem query string) ---
    def log_message(self, fmt, *args):  # noqa: N802 - assinatura da stdlib
        # Silencia o access log padrao (contem o path completo); o log estruturado
        # ja e escrito em _log_request.
        pass

    def _log_request(self, status, started):
        latency_ms = (time.monotonic() - started) * 1000.0
        logging.info("%s %s -> %s (%.1f ms)", self.command, logged_path(self.path),
                     status, latency_ms)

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
        upstream = getattr(self.server, "default_upstream", DEFAULT_UPSTREAM)
        payload = json.dumps({"status": "ok", "upstream": upstream})
        self._send_json(200, payload)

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

    def _default_upstream(self):
        return getattr(self.server, "default_upstream", DEFAULT_UPSTREAM)

    def _resolve_upstream(self):
        """Escolhe o upstream da requisicao: header X-Swarm-Upstream ou o default.
        Devolve (host, port). Levanta ValueError quando o header é invalido."""
        header = self.headers.get("X-Swarm-Upstream")
        if header is None or not header.strip():
            return validate_upstream(self._default_upstream())
        return validate_upstream(header)

    def _forward_headers(self, upstream_host):
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_HEADERS:
                continue
            headers[key] = value
        headers["Host"] = upstream_host
        return headers

    def _stream_chunks(self, resp, chunk_size):
        """Escreve blocos menores com flush apos cada um (SSE nao fica no buffer)."""
        while True:
            block = resp.read(chunk_size)
            if not block:
                break
            self.wfile.write(b"%x\r\n" % len(block))
            self.wfile.write(block)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _proxy(self):
        started = time.monotonic()
        path_only = logged_path(self.path)
        if path_only == "/__health":
            self._handle_health()
            self._log_request(200, started)
            return

        conn = None
        try:
            body = self._read_request_body()
            try:
                upstream_host, upstream_port = self._resolve_upstream()
            except ValueError as exc:
                self._send_json(400, json.dumps({
                    "error": "bad_upstream",
                    "detail": str(exc),
                }))
                self._log_request(400, started)
                return

            conn = http.client.HTTPSConnection(
                upstream_host,
                upstream_port,
                timeout=CONNECT_TIMEOUT_S,
                context=_upstream_context(),
            )
            conn.connect()  # conecta ja em TLS para aplicar o timeout de connect
            conn.sock.settimeout(READ_TIMEOUT_S)
            conn.request(self.command, self.path, body=body or None,
                         headers=self._forward_headers(upstream_host))
            resp = conn.getresponse()

            self.send_response(resp.status, resp.reason)
            skip = HOP_HEADERS | {"content-length", "transfer-encoding"}
            for key, value in resp.getheaders():
                if key.lower() in skip:
                    continue
                self.send_header(key, value)

            upstream_te = (resp.getheader("Transfer-Encoding") or "").lower()
            upstream_ct = (resp.getheader("Content-Type") or "").lower()
            upstream_cl = resp.getheader("Content-Length")
            client_is_http11 = self.request_version >= "HTTP/1.1"
            is_sse = upstream_ct.startswith("text/event-stream")
            # SSE: blocos menores para nao segurar eventos no buffer.
            chunk_size = STREAM_CHUNK_BYTES if is_sse else 65536

            if upstream_te == "chunked" and client_is_http11:
                # Repassa como chunked, reemoldurando os blocos decodificados.
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._stream_chunks(resp, chunk_size)
            elif upstream_cl is not None:
                self.send_header("Content-Length", upstream_cl)
                self.end_headers()
                remaining = int(upstream_cl)
                while remaining > 0:
                    block = resp.read(min(chunk_size, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
                    if is_sse:
                        self.wfile.flush()
            elif client_is_http11:
                # Sem length e sem chunked declarado: transmite em blocos chunked.
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._stream_chunks(resp, chunk_size)
            else:
                # Cliente HTTP/1.0 sem length: precisa bufferizar para fechar com length.
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            self.wfile.flush()
            self._log_request(resp.status, started)
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            logging.warning("falha ao atender %s %s: %s", self.command, path_only,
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
        description="Proxy local swarm: HTTP loopback -> upstream HTTPS (TLS 1.2)")
    parser.add_argument("--port", type=int,
                        default=parse_port(os.environ.get("SWARM_PROXY_PORT"), DEFAULT_PORT),
                        help="porta loopback (padrao: env SWARM_PROXY_PORT ou 8787)")
    parser.add_argument("--upstream", default=parse_upstream(os.environ.get("SWARM_PROXY_UPSTREAM")),
                        help="upstream HTTPS padrao (padrao: env SWARM_PROXY_UPSTREAM ou %s); "
                             "o header X-Swarm-Upstream sobrescreve por requisicao" % DEFAULT_UPSTREAM)
    parser.add_argument("--log", default=LOG_PATH, help="caminho do log de acesso")
    args = parser.parse_args()

    try:
        validate_upstream(args.upstream)
    except ValueError as exc:
        parser.error("--upstream/SWARM_PROXY_UPSTREAM invalido: %s" % exc)

    os.makedirs(os.path.dirname(os.path.abspath(args.log)), exist_ok=True)
    logging.basicConfig(
        filename=args.log,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
    )
    logging.info("iniciando proxy em 127.0.0.1:%d -> %s (TLS 1.2)", args.port, args.upstream)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), SwarmProxyHandler)
    server.daemon_threads = True
    server.default_upstream = args.upstream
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
