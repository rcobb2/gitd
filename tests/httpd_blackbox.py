"""Run with `python3 -I tests/httpd_blackbox.py` (Blood 0.0.25, curl and Linux /proc)."""

import concurrent.futures
import contextlib
import gzip
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib


ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path(os.environ.get("GITD_WIRE_SCRATCH", "/tmp/opencode/gitd-work/scratch/wire"))
BINARY = None
GZIP_LIMIT = 1024 * 1024

APP = r"""
namespace gitd.httpd_fixture

priv layer App: gitd.httpd.Handler needs { gitd.httpd.Transport } {
    fn handle(req: gitd.httpd.Request, exchange: gitd.httpd.Exchange) fails { gitd.Error, std.sys.IoError } {
        provide { gitd.httpd.Input(exchange), gitd.httpd.Output(exchange), gitd.httpd.ResponseControl(exchange) } {
            respond(req)?
        }
    }
}

priv fn respond(req: gitd.httpd.Request) needs { gitd.In, gitd.Out, gitd.httpd.Response } fails { gitd.Error, std.sys.IoError } {
    let buf = std.bytes.Bytes.with_capacity(65536)
    match req.path {
        "/cut" => {
            gitd.Out.write("partial")?
            fail gitd.Error.Protocol { msg: "fixture abort" }
        },
        "/reject" => {
            let _ = gitd.In.read(mut buf, 0)?
            gitd.httpd.Response.status(403)?
            gitd.Out.write("rejected")?
        },
        "/count" | "/echo" => {
            let total: u64 = 0
            loop {
                buf.clear()
                let n = gitd.In.read(mut buf, 65536)?
                if n == 0 { break () }
                total += n
                if req.path == "/echo" { gitd.Out.write(buf.view_of())? }
            }
            if req.path == "/count" { gitd.Out.write("${total}\n")? }
        },
        _ => {
            gitd.httpd.Response.status(201)?
            gitd.httpd.Response.header("Content-Type", "text/plain")?
            gitd.Out.write("${req.path}?${req.query}\n")?
        },
    }
}

pub fn main() fails { std.sys.IoError } {
    provide { std.sys.Host } {
        let watched = std.sys.Signals.open([std.sys.Signal.Int, std.sys.Signal.Term])?
        defer { let _ = try std.sys.Signals.close(move watched) }
        let listener = std.sys.Net.listen(std.sys.SocketAddr.localhost(0), std.sys.ListenOptions { backlog: 256 })?
        defer std.sys.Net.close_quiet(move listener)
        let port = std.sys.Net.local_port(listener)?
        std.sys.Stdio.write_out("${port}\n")?
        provide { std.tasks.PoolTasks, App } {
            gitd.httpd.serve_signals(listener, gitd.httpd.Options { gzip_max_out: 1048576 }, watched)?
        }
    }
}
"""


def build(directory):
    for name in ("core.blood", "httpd.blood"):
        shutil.copyfile(ROOT / name, directory / name)
    (directory / "main.blood").write_text(APP)
    (directory / "package.blood").write_text(
        'Package { name: "gitd", version: "0.1.0", toolchain: "0.0.25", entry: "gitd.httpd_fixture.main" }\n'
    )
    env = os.environ.copy()
    env["PATH"] = f"{Path.home()}/.blood/toolchains/v0.0.25:{env['PATH']}"
    env["BLOOD_TOOLCHAIN_AUTO"] = "1"
    binary = directory / "gitd-wire-test"
    subprocess.run(["blood", "build", "-o", binary], cwd=directory, env=env, check=True)
    return binary


@contextlib.contextmanager
def server():
    with subprocess.Popen([BINARY], stdout=subprocess.PIPE) as proc:
        try:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError(f"fixture exited before listening: {proc.poll()}")
            yield proc, int(line)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def connect(port, timeout=15):
    return socket.create_connection(("127.0.0.1", port), timeout)


def request_head(path, headers=b"", version=b"1.1"):
    return b"POST " + path + b" HTTP/" + version + b"\r\nHost: localhost\r\n" + headers + b"\r\n"


def chunk(data):
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def recv_all(sock):
    data = bytearray()
    while True:
        try:
            part = sock.recv(65536)
        except ConnectionResetError:
            break
        if not part:
            break
        data.extend(part)
    return bytes(data)


def read_head(stream):
    lines = []
    while True:
        line = stream.readline()
        if not line:
            raise AssertionError(f"truncated response head: {lines}")
        if line == b"\r\n":
            return b"".join(lines)
        lines.append(line)


def read_chunk(stream):
    size = int(stream.readline().strip(), 16)
    data = stream.read(size)
    if len(data) != size or stream.read(2) != b"\r\n":
        raise AssertionError("truncated response chunk")
    return data


def rss_kib(pid):
    for row in Path(f"/proc/{pid}/status").read_text().splitlines():
        if row.startswith("VmRSS:"):
            return int(row.split()[1])
    raise RuntimeError("VmRSS unavailable")


class HttpBlackbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = server()
        cls.proc, cls.port = cls.fixture.__enter__()
        cls.addClassCleanup(cls.fixture.__exit__, None, None, None)

    def raw(self, data):
        with connect(self.port) as sock:
            sock.sendall(data)
            return recv_all(sock)

    def status(self, response, code):
        self.assertIn(b" " + str(code).encode() + b" ", response.split(b"\r\n", 1)[0])

    def test_curl_and_http10(self):
        url = f"http://127.0.0.1:{self.port}/a%62?x=%2F"
        for args in ([], ["--http1.0"]):
            response = subprocess.check_output(["curl", "-fsS", "-i", *args, url], timeout=10)
            self.status(response, 201)
            head, body = response.split(b"\r\n\r\n", 1)
            self.assertIn(b"Content-Type: text/plain", head)
            self.assertIn(b"Connection: close", head)
            if args:
                self.assertTrue(head.startswith(b"HTTP/1.0"))
                self.assertNotIn(b"Transfer-Encoding", head)
            else:
                self.assertIn(b"Transfer-Encoding: chunked", head)
            self.assertEqual(body, b"/ab?x=%2F\n")

    def test_smuggling_and_bad_chunks(self):
        for fields in (
            b"Content-Length: 4\r\nTransfer-Encoding: chunked\r\n",
            b"Transfer-Encoding: chunked\r\nContent-Length: 4\r\n",
            b"Content-Length: 4\r\ncontent-length: 4\r\n",
            b"Content-Length : 4\r\n",
            b"Transfer-Encoding: chunked, chunked\r\n",
            b"X-Header: folded\r\n Content-Length: 4\r\n",
            b"X-Header: bare\rCarriage\r\n",
            b"X-Header: bare\nLine\r\n",
        ):
            with self.subTest(fields=fields):
                self.status(self.raw(request_head(b"/count", fields) + b"GET /ignored HTTP/1.1\r\n\r\n"), 400)
        for body in (
            b"3\r\nabcXX0\r\n\r\n",
            b"10000000000000000\r\n",
            b"0\r\nContent-Length: 1\r\n\r\n",
        ):
            with self.subTest(body=body):
                self.status(self.raw(request_head(b"/count", b"Transfer-Encoding: chunked\r\n") + body), 400)
        self.status(self.raw(request_head(b"/count", b"X: " + b"x" * 16384 + b"\r\n")), 431)
        legacy = self.raw(request_head(b"/count", b"Transfer-Encoding: chunked\r\n", version=b"1.0"))
        self.assertTrue(legacy.startswith(b"HTTP/1.0 400 "))
        self.assertNotIn(b"Transfer-Encoding", legacy)

    def test_continue_is_lazy(self):
        fields = b"Expect: 100-Continue\r\nContent-Length: 5\r\n"
        with connect(self.port) as sock, sock.makefile("rb") as stream:
            sock.sendall(request_head(b"/count", fields))
            self.assertEqual(read_head(stream), b"HTTP/1.1 100 Continue\r\n")
            sock.sendall(b"12345")
            self.status(read_head(stream), 200)
            self.assertEqual(read_chunk(stream), b"5\n")
            self.assertEqual(read_chunk(stream), b"")
        rejected = self.raw(request_head(b"/reject", fields))
        self.status(rejected, 403)
        self.assertNotIn(b"100 Continue", rejected)

    def test_incremental_gzip_over_chunked(self):
        fields = b"Content-Encoding: gzip\r\nTransfer-Encoding: chunked\r\n"
        encoder = zlib.compressobj(wbits=31)
        first, rest = b"q" * 100_000, b"z" * 120_000
        with connect(self.port) as sock, sock.makefile("rb") as stream:
            sock.sendall(request_head(b"/echo", fields))
            sock.sendall(chunk(encoder.compress(first) + encoder.flush(zlib.Z_SYNC_FLUSH)))
            self.status(read_head(stream), 200)
            echoed = bytearray(read_chunk(stream))
            self.assertTrue(echoed and all(byte == ord("q") for byte in echoed))
            sock.sendall(chunk(encoder.compress(rest) + encoder.flush()) + b"0\r\nX-Trailer: yes\r\n\r\n")
            while part := read_chunk(stream):
                echoed.extend(part)
            self.assertEqual(echoed, first + rest)

    def test_gzip_fixed_cap_and_integrity(self):
        compressed = gzip.compress(b"x" * GZIP_LIMIT)
        fields = f"Content-Encoding: gzip\r\nContent-Length: {len(compressed)}\r\n".encode()
        response = self.raw(request_head(b"/count", fields) + compressed)
        self.status(response, 200)
        self.assertTrue(response.endswith(f"8\r\n{GZIP_LIMIT}\n\r\n0\r\n\r\n".encode()))
        damaged = compressed[:-8] + b"\x00" * 8
        self.status(self.raw(request_head(b"/count", fields) + damaged), 400)
        bomb = gzip.compress(b"x" * (4 * GZIP_LIMIT))
        self.status(self.raw(request_head(b"/count", b"Content-Encoding: gzip\r\nTransfer-Encoding: chunked\r\n")
                             + chunk(bomb) + b"0\r\n\r\n"), 413)

    def test_head_has_absolute_deadline(self):
        start = time.monotonic()
        with connect(self.port) as sock:
            sock.sendall(b"POST /count HTTP/1.1\r\nHost: localhost\r\nX-Drip:")
            for _ in range(4):
                time.sleep(2)
                sock.sendall(b"x")
            self.status(recv_all(sock), 408)
        self.assertLess(time.monotonic() - start, 13)
        self.status(self.raw(request_head(b"/count")), 200)

    def test_parallel_200_clients(self):
        gate = threading.Barrier(200, timeout=15)

        def one(index):
            gate.wait()
            with connect(self.port) as sock:
                sock.sendall(request_head(b"/count", b"Content-Length: 1024\r\n") + bytes([index]) * 1024)
                return recv_all(sock)

        with concurrent.futures.ThreadPoolExecutor(max_workers=200) as workers:
            for response in workers.map(one, range(200)):
                self.status(response, 200)
                self.assertTrue(response.endswith(b"5\r\n1024\n\r\n0\r\n\r\n"))

    def test_streams_2gib_with_bounded_rss(self):
        total = 2 * 1024**3
        before = peak = rss_kib(self.proc.pid)
        block = b"x" * (1024**2)
        with connect(self.port, timeout=60) as sock:
            sock.sendall(request_head(b"/count", f"Content-Length: {total}\r\n".encode()))
            for offset in range(0, total, len(block)):
                sock.sendall(block)
                if offset % (32 * len(block)) == 0:
                    peak = max(peak, rss_kib(self.proc.pid))
            response = recv_all(sock)
        self.status(response, 200)
        self.assertTrue(response.endswith(f"b\r\n{total}\n\r\n0\r\n\r\n".encode()))
        self.assertLess(peak - before, 32 * 1024, f"RSS before {before} KiB, peak {peak} KiB")
        print(f"2 GiB upload: RSS before {before} KiB, sampled peak {peak} KiB", flush=True)

    def test_mid_body_disconnect_does_not_stop_pool(self):
        with connect(self.port) as sock:
            sock.sendall(request_head(b"/count", b"Content-Length: 1000000\r\n") + b"partial")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.status(self.raw(request_head(b"/count")), 200)

    def test_handler_failure_truncates_chunked_response(self):
        response = self.raw(request_head(b"/cut"))
        self.status(response, 200)
        self.assertTrue(response.endswith(b"\r\n\r\n7\r\npartial\r\n"), response)
        proc = subprocess.run(["curl", "-sS", f"http://127.0.0.1:{self.port}/cut"],
                              capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 18, proc.stderr)
        self.assertEqual(proc.stdout, b"partial")

    def test_bounded_unread_body_drain(self):
        unread = b"x" * (48 * 1024)
        response = self.raw(request_head(b"/reject", f"Content-Length: {len(unread)}\r\n".encode()) + unread)
        self.status(response, 403)
        self.assertTrue(response.endswith(b"8\r\nrejected\r\n0\r\n\r\n"))

    def test_signals_stop_with_short_drain(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig), server() as (proc, port), connect(port) as sock:
                sock.sendall(request_head(b"/count", b"Expect: 100-continue\r\nContent-Length: 5\r\n"))
                with sock.makefile("rb") as stream:
                    self.status(read_head(stream), 100)
                    proc.send_signal(sig)
                    sock.sendall(b"12345")
                    self.status(read_head(stream), 200)
                    self.assertEqual(read_chunk(stream), b"5\n")
                    self.assertEqual(read_chunk(stream), b"")
                    self.assertEqual(proc.wait(4), 0)


if __name__ == "__main__":
    SCRATCH.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="httpd-blackbox-", dir=SCRATCH) as tmp:
        BINARY = build(Path(tmp))
        result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(not result.result.wasSuccessful())
