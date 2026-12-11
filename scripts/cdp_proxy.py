"""
Lightweight TCP proxy + Chromium launcher for the dedicated `chromium` sidecar container.
Modern Chromium builds often ignore `--remote-debugging-address=0.0.0.0` and bind only
to 127.0.0.1. This script runs Chromium on 127.0.0.1:9223 and proxies 0.0.0.0:9222 -> 127.0.0.1:9223.
"""
import os
import signal
import socket
import subprocess
import sys
import threading

LISTEN_HOST = '0.0.0.0'
LISTEN_PORT = int(os.environ.get('CDP_PROXY_PORT', 9222))
TARGET_HOST = '127.0.0.1'
TARGET_PORT = int(os.environ.get('CDP_INTERNAL_PORT', 9223))


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        for s in (src, dst):
            try:
                s.close()
            except Exception:
                pass


def _handle_client(client_sock: socket.socket) -> None:
    try:
        upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=5)
        upstream.settimeout(None)
        client_sock.settimeout(None)
    except Exception:
        try:
            client_sock.close()
        except Exception:
            pass
        return

    t1 = threading.Thread(target=_pipe, args=(client_sock, upstream), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(upstream, client_sock), daemon=True)
    t1.start()
    t2.start()


def main() -> int:
    os.makedirs('/tmp/chromium-daemon-data', exist_ok=True)
    cmd = [
        'chromium',
        '--headless=new',
        f'--remote-debugging-port={TARGET_PORT}',
        '--remote-allow-origins=*',
        '--no-sandbox',
        '--disable-gpu',
        '--disable-dev-shm-usage',
        '--disable-software-rasterizer',
        '--disable-background-networking',
        '--disable-default-apps',
        '--disable-extensions',
        '--disable-sync',
        '--disable-translate',
        '--mute-audio',
        '--hide-scrollbars',
        '--no-first-run',
        '--no-default-browser-check',
        '--user-data-dir=/tmp/chromium-daemon-data',
    ]
    proc = subprocess.Popen(cmd)

    def _shutdown(*_args):
        proc.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(64)
    print(f"CDP proxy listening on {LISTEN_HOST}:{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}", flush=True)

    while proc.poll() is None:
        srv.settimeout(1.0)
        try:
            client_sock, _ = srv.accept()
            threading.Thread(target=_handle_client, args=(client_sock,), daemon=True).start()
        except socket.timeout:
            continue

    return proc.returncode or 1


if __name__ == '__main__':
    raise SystemExit(main())
