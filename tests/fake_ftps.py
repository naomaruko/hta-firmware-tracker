"""A tiny local FTPS server for testing scripts/upload_site.py (stdlib only). It is
strict where the real one is: no login before TLS, data transfers must be
encrypted and must resume the control connection's TLS session."""
import os
import socket
import ssl
import subprocess
import threading


def make_cert(directory, name="localhost"):
    cert, key, cfg = (os.path.join(directory, f) for f in ("cert.pem", "key.pem", "openssl.cnf"))
    with open(cfg, "w") as f:
        f.write("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\n"
                f"CN={name}\n[v3]\nsubjectAltName=DNS:{name}\nbasicConstraints=critical,CA:TRUE\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-keyout", key, "-out", cert, "-config", cfg], check=True, capture_output=True)
    return cert, key


class FakeFTPS:
    def __init__(self, root, cert, key, user, password):
        self.root, self.user, self.password = root, user, password
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2  # like the real server
        self.log = []  # (command, argument, was_encrypted)
        self.data_sessions_reused = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        opened = [conn]
        try:
            self._session(conn, opened)
        except (OSError, ssl.SSLError):
            pass
        finally:
            for s in opened:
                s.close()

    def _session(self, conn, opened):
        tls = False
        authed = False
        prot = False
        cwd = self.root
        pasv = None
        rfile = conn.makefile("rb")

        def say(line):
            conn.sendall((line + "\r\n").encode())

        def path(name):
            p = os.path.normpath(os.path.join(cwd, name))
            assert p == self.root or p.startswith(self.root + os.sep)
            return p

        def data_conn():
            d, _ = pasv.accept()
            d = self.ctx.wrap_socket(d, server_side=True)
            opened.append(d)
            self.data_sessions_reused.append(d.session_reused)
            return d

        say("220 fake ftps")
        while True:
            line = rfile.readline().decode().rstrip("\r\n")
            if not line:
                return
            cmd, _, arg = line.partition(" ")
            cmd = cmd.upper()
            self.log.append((cmd, "***" if cmd == "PASS" else arg, tls))
            if cmd == "AUTH":
                say("234 go")
                conn = self.ctx.wrap_socket(conn, server_side=True)
                opened.append(conn)
                rfile = conn.makefile("rb")
                tls = True
            elif cmd in ("USER", "PASS") and not tls:
                say("530 TLS required")
            elif cmd == "USER":
                say("331 password")
            elif cmd == "PASS":
                authed = arg == self.password
                say("230 ok" if authed else "530 Login authentication failed")
            elif cmd == "QUIT":
                say("221 bye")
                return
            elif not authed:
                say("530 log in first")
            elif cmd in ("PBSZ", "TYPE"):
                say("200 ok")
            elif cmd == "PROT":
                prot = arg == "P"
                say("200 ok")
            elif cmd == "CWD":
                if os.path.isdir(path(arg)):
                    cwd = path(arg)
                    say("250 ok")
                else:
                    say("550 no such directory")
            elif cmd == "PASV":
                pasv = socket.socket()
                opened.append(pasv)
                pasv.bind(("127.0.0.1", 0))
                pasv.listen(1)
                p = pasv.getsockname()[1]
                say(f"227 Entering Passive Mode (127,0,0,1,{p >> 8},{p & 255})")
            elif cmd in ("STOR", "MLSD", "RETR") and not prot:
                say("521 data channel must be protected")
            elif cmd == "STOR":
                say("150 send")
                d = data_conn()
                with open(path(arg), "wb") as f:
                    while True:
                        chunk = d.recv(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                try:
                    d.unwrap().close()
                except (OSError, ssl.SSLError):
                    d.close()
                say("226 done")
            elif cmd == "RETR":
                say("150 here")
                d = data_conn()
                with open(path(arg), "rb") as f:
                    d.sendall(f.read())
                try:
                    d.unwrap().close()
                except (OSError, ssl.SSLError):
                    d.close()
                say("226 done")
            elif cmd == "MKD":
                if os.path.exists(path(arg)):
                    say("550 exists")
                else:
                    os.mkdir(path(arg))
                    say(f'257 "{arg}" created')
            elif cmd == "MLSD":
                say("150 list")
                d = data_conn()
                d.sendall("".join(
                    f"type={'dir' if os.path.isdir(path(n)) else 'file'}; {n}\r\n" for n in sorted(os.listdir(cwd))
                ).encode())
                try:
                    d.unwrap().close()
                except (OSError, ssl.SSLError):
                    d.close()
                say("226 done")
            elif cmd == "SIZE":
                say(f"213 {os.path.getsize(path(arg))}" if os.path.isfile(path(arg)) else "550 no")
            elif cmd == "DELE":
                os.remove(path(arg))
                say("250 deleted")
            else:
                say("502 not implemented")
