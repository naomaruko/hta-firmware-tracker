#!/usr/bin/env python3
"""Uploads the built site (public/, plus siteground/robots.txt) to the SiteGround
copy of the tracker over FTPS (FTP with TLS). Vercel is not involved: it keeps
deploying public/ from git as before.

    python3 scripts/upload_site.py --check   # log in and look; uploads nothing
    python3 scripts/upload_site.py           # upload

Settings come from the environment (in CI: repository secrets). This repo is
public, so there are no defaults for the host, user name or password:
    SITE_FTPS_HOST      the name on the FTP server's certificate
    SITE_FTPS_USER      an FTP account that can only see this site's folder
    SITE_FTPS_PASSWORD  prompted for if unset (typed here, not shown or saved)
    SITE_FTPS_PORT, SITE_FTPS_REMOTE_DIR, SITE_URL   optional, see DEFAULT_*

Safety, enforced here and covered by tests/:
  * TLS before the password, with certificate and host-name checks; encrypted
    data transfers; no unencrypted fallback.
  * Only the site's own files are sent: known file types from public/, and
    robots.txt. Never .htaccess or any other dot file. Nothing is deleted.
  * The web folder itself is never created, so a wrong path stops the run.
  * If the folder already holds a different index.html, nothing is uploaded
    (the wrong FTP account would otherwise overwrite another site).
  * Afterwards the public address must serve the new files.
"""
import argparse
import ftplib
import getpass
import io
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "public"
ROBOTS = ROOT / "siteground" / "robots.txt"

DEFAULT_PORT = 21
DEFAULT_REMOTE_DIR = "public_html"  # relative to the FTP account's own folder
DEFAULT_SITE_URL = "https://fw-tracker.hi-techaudiocontrol.com/"
ALLOWED_TYPES = {".html", ".js", ".css", ".json", ".png", ".ico", ".webp"}
SITE_MARKER = b"<title>HTA Firmware Tracker</title>"
TIMEOUT = 30


class UploadError(Exception):
    """Stops the run. Never contains the password."""


class SessionReuseFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS that resumes the control connection's TLS session on data
    connections, which many FTPS servers insist on and ftplib doesn't do."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def site_files(public_dir=PUBLIC_DIR, robots=ROBOTS):
    """[(remote relative path, local path)] in upload order: assets first and
    index.html last, so the page never points at files that aren't there yet."""
    public_dir = Path(public_dir)
    files = {}
    for path in sorted(public_dir.rglob("*")):
        rel = path.relative_to(public_dir)
        if path.is_dir() or any(part.startswith(".") for part in rel.parts):
            continue
        if path.is_symlink() or path.suffix.lower() not in ALLOWED_TYPES:
            raise UploadError(f"Unexpected file in the site folder, not uploading anything: {rel.as_posix()}")
        files[rel.as_posix()] = path
    for needed in ("index.html", "sw.js"):
        if needed not in files:
            raise UploadError(f"{needed} is missing from {public_dir} - build the site first.")
    files["robots.txt"] = Path(robots)
    order = sorted(files, key=lambda n: (n == "index.html", n == "sw.js", "/" not in n, n))
    return [(name, files[name]) for name in order]


def connect(host, port, user, password, context=None):
    ftp = SessionReuseFTP_TLS(context=context or ssl.create_default_context(), timeout=TIMEOUT)
    try:
        ftp.connect(host, port)
        ftp.auth()          # TLS first, with certificate and host-name checks...
        ftp.login(user, password, secure=False)  # (already secured above)
        ftp.prot_p()        # ...and encrypted data transfers
    except ssl.SSLCertVerificationError as e:
        ftp.close()
        raise UploadError(f"The server's certificate did NOT verify - stopped before sending the password. {e.verify_message}") from None
    except ftplib.all_errors as e:
        ftp.close()
        raise UploadError(f"Couldn't log in over FTPS: {type(e).__name__}: {str(e).replace(password, '***')}") from None
    return ftp


def _names(ftp):
    return sorted(n for n, _ in ftp.mlsd() if n not in (".", ".."))


def _check_folder_is_ours(ftp):
    if "index.html" not in _names(ftp):
        return
    existing = io.BytesIO()
    ftp.retrbinary("RETR index.html", existing.write)
    if SITE_MARKER not in existing.getvalue():
        raise UploadError("NOT uploading: the web folder already holds a different index.html. "
                          "Check that these FTP details belong to the tracker's own account.")


def fetch(url):
    """(HTTP status, body) with no login. Status None if unreachable."""
    req = urllib.request.Request(url, headers={"User-Agent": "tracker-upload-check", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError):
        return None, b""


def verify_live(site_url, files, out=print, get=fetch, wait=5, attempts=3):
    """The public address must serve what was just uploaded. A wrong folder or
    a stale server cache stops the run; an answer that says nothing either way
    (unreachable, bot check, server busy) is only a warning."""
    local = dict(files)
    base = site_url.rstrip("/") + "/"
    for name, url in (("index.html", base), ("sw.js", base + "sw.js")):
        for attempt in range(attempts):
            status, body = get(url)
            if status == 200 and body == local[name].read_bytes():
                out(f"Live check: {url} serves the new {name}.")
                break
            if attempt < attempts - 1:
                time.sleep(wait)
        else:
            if status in (200, 401, 403, 404):
                what = "old or different content" if status == 200 else f"HTTP {status}"
                raise UploadError(f"Uploaded, but {url} shows {what}. Check the FTP account's folder, "
                                  "and that SiteGround caching is off for this subdomain.")
            out(f"::warning::Couldn't confirm {url} ({'unreachable' if status is None else f'HTTP {status}'}).")


def upload(files, host, port, user, password, remote_dir, context=None, check_only=False, out=print):
    ftp = connect(host, port, user, password, context)
    try:
        out(f"Logged in over FTPS ({ftp.sock.version()}, certificate verified).")
        if check_only:
            out(f"In the account's own folder: {', '.join(_names(ftp)) or '(empty)'}")
        try:
            ftp.cwd(remote_dir)
        except ftplib.error_perm:
            raise UploadError(f"There's no folder {remote_dir!r} in this FTP account (not creating it). Run --check to see what is there.") from None
        if check_only:
            out(f"In {remote_dir}/: {', '.join(_names(ftp)) or '(empty)'}")
        _check_folder_is_ours(ftp)
        if check_only:
            out("Check only: nothing was uploaded.")
            return
        folders = sorted({str(Path(name).parents[i].as_posix()) for name, _ in files
                          for i in range(len(Path(name).parents) - 1)})
        for folder in folders:  # parents sort before children
            try:
                ftp.mkd(folder)
            except ftplib.error_perm:
                pass  # already there; if it isn't, the upload below fails
        for name, path in files:
            with open(path, "rb") as f:
                ftp.storbinary(f"STOR {name}", f)
            ftp.voidcmd("TYPE I")
            if ftp.size(name) != os.path.getsize(path):
                raise UploadError(f"{name} arrived with the wrong size - upload again.")
        out(f"Uploaded {len(files)} files: {', '.join(name for name, _ in files)}")
    except ftplib.all_errors as e:
        raise UploadError(f"FTPS error: {type(e).__name__}: {str(e).replace(password, '***')}") from None
    finally:
        try:
            ftp.quit()
        except ftplib.all_errors:
            ftp.close()


def main():
    ap = argparse.ArgumentParser(description="Upload the built tracker site over FTPS.")
    ap.add_argument("--check", action="store_true", help="log in and list folders; upload nothing")
    a = ap.parse_args()
    env = os.environ.get
    missing = [n for n in ("SITE_FTPS_HOST", "SITE_FTPS_USER") if not env(n)]
    if missing:
        sys.exit(f"Stopped: {' and '.join(missing)} not set.")
    password = env("SITE_FTPS_PASSWORD")
    if not password:
        if not sys.stdin.isatty():
            sys.exit("Stopped: SITE_FTPS_PASSWORD not set.")
        password = getpass.getpass("FTP account password (typed here, not shown or saved): ")
    try:
        files = site_files()
        upload(files, env("SITE_FTPS_HOST"), int(env("SITE_FTPS_PORT") or DEFAULT_PORT), env("SITE_FTPS_USER"),
               password, env("SITE_FTPS_REMOTE_DIR") or DEFAULT_REMOTE_DIR, check_only=a.check)
        if not a.check:
            verify_live(env("SITE_URL") or DEFAULT_SITE_URL, files)
    except UploadError as e:
        sys.exit(f"Stopped: {e}")


if __name__ == "__main__":
    main()
