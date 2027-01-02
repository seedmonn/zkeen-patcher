#!/usr/bin/env python3
"""Update geoip/geosite .dat on all targets and reload xray/xkeen/geo-updater."""
from __future__ import annotations
import json, os, shlex, hashlib, argparse, re
from urllib.parse import urlsplit

RELEASE_API_URL = "https://api.github.com/repos/seedmonn/zkeen-patcher/releases/latest"
RELEASE_URLS = {
    "geoip.dat": "https://github.com/seedmonn/zkeen-patcher/releases/latest/download/geoip.dat",
    "geosite.dat": "https://github.com/seedmonn/zkeen-patcher/releases/latest/download/geosite.dat",
}
FILE_MAP = [("ip.dat", "geoip.dat"), ("geo.dat", "geosite.dat")]  # (remote_name, release_name)
DEFAULT_MIN_SIZE = 10240
DEFAULT_MIRROR_TIMEOUT = 30
DEFAULT_STATE_FILE = os.path.expanduser("~/.local/state/geo-pusher/pending-reload.json")

class UpdateError(Exception):
    pass

def redact(s: str, n: int = 8) -> str:
    if not s:
        return ""
    return s if len(s) <= n else s[:n] + "…"

def load_config(path: str) -> dict:
    with open(path, "r") as f:
        return json.load(f)

def resolve_config(config_path: str, env=None) -> dict:
    """Load config from the TARGETS_JSON env var if set, else from config_path.

    Keep target credentials strictly in a local 0600 file or dedicated secret
    manager — never store targets.json in a GitHub Actions Variable.
    """
    if env is None:
        env = os.environ
    raw = env.get("TARGETS_JSON")
    if raw:
        return json.loads(raw)
    return load_config(config_path)

def _need(t, *keys):
    for k in keys:
        if k not in t:
            raise UpdateError(f"target {t.get('name','?')} missing {k}")

def validate_panel_verify(verify, target_name="?"):
    """Require panel.verify to be boolean True or a non-empty CA bundle path string.

    Rejects False, numeric 0/1, None, empty/whitespace strings, or any other type
    that requests/urllib3 could coerce into CERT_NONE.
    """
    if verify is True:
        return True
    if isinstance(verify, str) and verify.strip():
        return verify.strip()
    raise UpdateError(f"target {target_name} panel.verify must be boolean true or CA bundle path (verify=false/invalid is forbidden)")


def validate_target(t: dict) -> None:
    _need(t, "name", "kind", "ssh")
    ssh = t["ssh"]
    for k in ("host", "port", "user"):
        if k not in ssh:
            raise UpdateError(f"target {t['name']} ssh missing {k}")
    if "jump" in ssh and ssh["jump"] is not None:
        if not isinstance(ssh["jump"], dict):
            raise UpdateError(f"target {t['name']} ssh.jump must be an object")
        for k in ("host", "port", "user"):
            if k not in ssh["jump"]:
                raise UpdateError(f"target {t['name']} ssh.jump missing {k}")
    if t["kind"] == "xui":
        _need(t, "geo_dir", "panel")
        for k in ("base", "token"):
            if k not in t["panel"]:
                raise UpdateError(f"target {t['name']} panel missing {k}")
        raw_base = t["panel"]["base"]
        if not isinstance(raw_base, str):
            raise UpdateError(f"target {t['name']} panel.base must be a string")
        base_url = raw_base.strip()
        if not base_url or any(ch.isspace() for ch in base_url):
            raise UpdateError(f"target {t['name']} panel.base must not be blank or contain whitespace")
        parsed = urlsplit(base_url)
        hostport = parsed.netloc.rsplit("@", 1)[-1]
        if hostport.startswith("["):
            if "]:" in hostport and hostport.split("]:", 1)[1] == "":
                raise UpdateError(f"target {t['name']} panel.base has empty port")
        elif ":" in hostport and hostport.rsplit(":", 1)[1] == "":
            raise UpdateError(f"target {t['name']} panel.base has empty port")
        try:
            port = parsed.port
        except ValueError as exc:
            raise UpdateError(f"target {t['name']} panel.base has invalid port: {exc}") from exc
        if port is not None and not (1 <= port <= 65535):
            raise UpdateError(f"target {t['name']} panel.base port must be in 1..65535 (got {port})")
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.strip()
            or any(ch.isspace() for ch in parsed.hostname)
        ):
            raise UpdateError(f"target {t['name']} panel.base must use https:// with a valid host")
        validate_panel_verify(t["panel"].get("verify", True), t["name"])
    elif t["kind"] == "router":
        _need(t, "geo_dir")
    elif t["kind"] == "docker-updater":
        _need(t, "container", "mirror")
    else:
        raise UpdateError(f"target {t['name']} unknown kind {t['kind']}")

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def should_skip_file(remote_sha, golden_sha, force) -> bool:
    return (not force) and remote_sha is not None and remote_sha == golden_sha

def needs_sudo(user: str) -> bool:
    return user != "root"

def restart_urls(base: str) -> list:
    b = base.rstrip("/")
    return [f"{b}/panel/api/server/restartXrayService",
            f"{b}/xui/API/server/restartXrayService"]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

def is_valid_sha256(val) -> bool:
    return isinstance(val, str) and bool(_SHA256_RE.fullmatch(val))

def parse_restart_response(text: str) -> bool:
    try:
        data = json.loads(text)
        return isinstance(data, dict) and data.get("success") is True
    except Exception:
        return False

def build_apply_command(geo_dir, remote_name, tmp_path, user, has_sudo_pw=True):
    target = f"{geo_dir}/{remote_name}"
    bak = f"{target}.bak"
    # set -e so mv/chmod/chown failures surface as rc!=0. If the live file
    # exists, cp MUST refresh .bak before mv — the old "cp || true" allowed
    # mv to fail while chmod/chown still returned 0, and exception-path
    # rollback then revived a stale .bak over the untouched live file.
    inner = (f"set -e; "
             f"if [ -f {shlex.quote(target)} ]; then cp -f {shlex.quote(target)} {shlex.quote(bak)}; fi; "
             f"mv -f {shlex.quote(tmp_path)} {shlex.quote(target)}; "
             f"chmod 644 {shlex.quote(target)}; "
             f"chown root:root {shlex.quote(target)}")
    if not needs_sudo(user):
        return (f"sh -c {shlex.quote(inner)}", None)
    if not has_sudo_pw:
        return (f"sudo -n sh -c {shlex.quote(inner)}", None)
    # sudo -S reads password from stdin (no-op if NOPASSWD); password never hits argv
    return (f"sudo -S -p '' sh -c {shlex.quote(inner)}", "PW")

def build_restore_command(geo_dir, remote_name, user, has_sudo_pw=True):
    """Restore geo_dir/remote_name from its .bak. Must use sudo for non-root and
    fail with rc!=0 if .bak is missing or mv fails (never suppress with || true)."""
    bak = f"{geo_dir}/{remote_name}.bak"
    tgt = f"{geo_dir}/{remote_name}"
    inner = f"set -e; [ -f {shlex.quote(bak)} ]; mv -f {shlex.quote(bak)} {shlex.quote(tgt)}"
    if not needs_sudo(user):
        return (f"sh -c {shlex.quote(inner)}", None)
    if not has_sudo_pw:
        return (f"sudo -n sh -c {shlex.quote(inner)}", None)
    return (f"sudo -S -p '' sh -c {shlex.quote(inner)}", "PW")

def filter_targets(targets, only):
    if not only:
        return list(targets)
    want = {x.strip().upper() for x in only.split(",") if x.strip()}
    return [t for t in targets if t["name"].upper() in want]

def resolve_release_assets(api_url, fetch, want_names=None):
    """Resolve latest release ONCE so both .dat files come from one pinned tag.

    Returns (tag, urls_dict, expected_shas_dict). Expected SHA256 digests are
    populated from GitHub asset 'digest' fields or a companion SHA256SUMS asset.
    """
    if want_names is None:
        want_names = [rel for _, rel in FILE_MAP]
    data, status = fetch(api_url)
    if status != 200:
        raise UpdateError(f"release metadata HTTP {status} from {api_url}")
    try:
        meta = json.loads(data.decode("utf-8"))
    except Exception as e:
        raise UpdateError(f"invalid release metadata JSON: {e}")
    tag = meta.get("tag_name") or "unknown"
    assets = {a.get("name"): a for a in meta.get("assets", []) if isinstance(a, dict)}
    urls = {}
    expected_shas = {}
    for name in want_names:
        a = assets.get(name)
        if not a or not a.get("browser_download_url"):
            raise UpdateError(f"release {tag} missing asset {name}")
        urls[name] = a["browser_download_url"]
        dig = a.get("digest") or ""
        if isinstance(dig, str) and dig.startswith("sha256:") and len(dig) == 71:
            expected_shas[name] = dig[7:].lower()
    # Fallback to SHA256SUMS asset if API digest missing for any required file
    if len(expected_shas) < len(want_names) and "SHA256SUMS" in assets:
        sums_url = assets["SHA256SUMS"].get("browser_download_url")
        if sums_url:
            sdata, sstatus = fetch(sums_url)
            if sstatus == 200:
                for line in sdata.decode("utf-8", errors="replace").splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and len(parts[0]) == 64:
                        fname = os.path.basename(parts[1].lstrip("*"))
                        if fname in want_names and fname not in expected_shas:
                            expected_shas[fname] = parts[0].lower()
    missing_shas = [name for name in want_names if name not in expected_shas]
    if missing_shas:
        raise UpdateError(f"release {tag} missing SHA256 digest for: {', '.join(missing_shas)}")
    return tag, urls, expected_shas


def download_release(urls, dest_dir, min_size, fetch, expected_shas=None):
    if not isinstance(expected_shas, dict):
        raise UpdateError("expected_shas is required to verify release integrity")
    golden = {}
    for name, url in urls.items():
        want_sha = expected_shas.get(name)
        if not isinstance(want_sha, str) or len(want_sha) != 64 or not all(c in "0123456789abcdef" for c in want_sha.lower()):
            raise UpdateError(f"{name}: missing valid expected SHA256 digest")
        data, status = fetch(url)
        if status != 200:
            raise UpdateError(f"{name}: HTTP {status} fetching {url}")
        if len(data) < min_size:
            raise UpdateError(f"{name}: too small ({len(data)} < {min_size})")
        sha = sha256_bytes(data)
        if sha != want_sha.lower():
            raise UpdateError(f"{name}: SHA256 mismatch (got {sha[:12]} != expected {want_sha[:12]})")
        path = os.path.join(dest_dir, name)
        with open(path, "wb") as f:
            f.write(data)
        golden[name] = {"path": path, "sha": sha, "size": len(data)}
    return golden

def _http_fetch(url):
    import requests
    headers = {"User-Agent": "zkeen-patcher-geo-pusher"}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github+json"
    r = requests.get(url, headers=headers, timeout=60)
    return (r.content, r.status_code)

def restart_xray(base, token, post, timeout=5, verify=True):
    verify = validate_panel_verify(verify, target_name=base)
    headers = {"Authorization": f"Bearer {token}"}
    for url in restart_urls(base):
        try:
            text, status = post(url, headers=headers, data=b"", verify=verify, timeout=timeout)
        except Exception:
            continue
        if status == 404:
            continue
        if 200 <= status < 300 and parse_restart_response(text):
            return True
    return False

def mirror_sha(mirror, remote_name, get):
    try:
        data, status = get(f"{mirror.rstrip('/')}/{remote_name}")
    except Exception:
        return None
    if status != 200:
        return None
    return sha256_bytes(data)

def wait_mirror(mirror, golden, timeout, get, sleep):
    # golden keyed by release name; mirror serves remote names -> map via FILE_MAP
    missing = [rel for _, rel in FILE_MAP if rel not in golden]
    if missing:
        raise UpdateError(f"wait_mirror: golden missing releases: {missing}")
    want = {remote: golden[rel]["sha"] for remote, rel in FILE_MAP}
    deadline = timeout
    while deadline >= 0:
        ok = all(mirror_sha(mirror, remote, get) == sha for remote, sha in want.items())
        if ok:
            return True
        sleep(2)
        deadline -= 2
    return False

def _http_post(url, headers, data, verify, timeout):
    import requests
    r = requests.post(url, headers=headers, data=data, verify=verify, timeout=timeout)
    return (r.text, r.status_code)

def _http_get(url):
    import requests
    r = requests.get(url, timeout=15)
    return (r.content, r.status_code)

import time

def _proxy_socket(spec):
    """Open a SOCKS socket per spec['proxy'] (socks5(h)://host:port) for paramiko."""
    proxy = spec.get("proxy")
    if not proxy:
        return None
    import socks
    from urllib.parse import urlparse
    u = urlparse(proxy if "//" in proxy else "//" + proxy, scheme="socks5")
    stype = socks.SOCKS5 if u.scheme in ("socks5", "socks5h") else socks.SOCKS4
    s = socks.socksocket()
    s.set_proxy(stype, u.hostname, u.port or 1080)
    s.settimeout(15)
    s.connect((spec["host"], int(spec["port"])))
    return s

def ssh_connect(spec, attempts=4):
    import paramiko
    connect_kwargs = {"hostname": spec["host"], "port": int(spec["port"]),
                      "username": spec["user"], "timeout": 15}
    if spec.get("password"):
        connect_kwargs["password"] = spec["password"]
    else:
        # key from agent (or default key files)
        connect_kwargs["allow_agent"] = True
        connect_kwargs["look_for_keys"] = True
    # Retry transient handshake failures: Keenetic dropbear drops rapid
    # connections ("EOF during negotiation"). Auth errors are never retried.
    last = None
    for i in range(attempts):
        c = paramiko.SSHClient()
        c.load_system_host_keys()
        if spec.get("known_hosts"):
            c.load_host_keys(os.path.expanduser(spec["known_hosts"]))
        c.set_missing_host_key_policy(paramiko.RejectPolicy())
        jump_client = None
        try:
            sock = None
            if spec.get("jump"):
                jump_client = ssh_connect(spec["jump"], attempts=2)
                tr = jump_client.get_transport()
                if tr is None or not tr.is_active():
                    raise paramiko.SSHException("jump transport inactive")
                sock = tr.open_channel(
                    "direct-tcpip",
                    (spec["host"], int(spec["port"])),
                    ("127.0.0.1", 0),
                    timeout=15,
                )
            else:
                sock = _proxy_socket(spec)
            c.connect(**connect_kwargs, sock=sock) if sock else c.connect(**connect_kwargs)
            if jump_client is not None:
                c._jump_client = jump_client
                orig_close = c.close
                def _close_with_jump(_orig=orig_close, _jc=jump_client):
                    try:
                        _orig()
                    finally:
                        try:
                            _jc.close()
                        except Exception:
                            pass
                c.close = _close_with_jump
            return c
        except (paramiko.AuthenticationException, paramiko.BadHostKeyException):
            if jump_client is not None:
                try: jump_client.close()
                except Exception: pass
            raise  # config or host-key verification error — never retry
        except (paramiko.SSHException, EOFError, OSError) as e:
            if jump_client is not None:
                try: jump_client.close()
                except Exception: pass
            if isinstance(e, paramiko.SSHException) and "not found in known_hosts" in str(e):
                raise  # unknown host key — never retry
            last = e
            if i < attempts - 1:
                print(f"  [ssh] {spec['user']}@{spec['host']}:{spec['port']} handshake failed ({type(e).__name__}), retry {i+2}/{attempts}…")
                time.sleep(2 * (i + 1))
    raise last

def ssh_exec(client, cmd, stdin_data=None, timeout=60):
    stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    if stdin_data is not None:
        stdin.write(stdin_data); stdin.flush()
    try: stdin.channel.shutdown_write()
    except Exception: pass
    t0 = time.time()
    while not stdout.channel.exit_status_ready():
        if time.time() - t0 > timeout:
            raise UpdateError(f"ssh_exec timed out after {timeout}s: {cmd}")
        time.sleep(0.2)
    rc = stdout.channel.recv_exit_status()
    return rc, stdout.read().decode(errors="replace"), stderr.read().decode(errors="replace")

def ssh_upload(client, local, remote):
    # Upload via exec (`cat > remote`) rather than SFTP: Keenetic's dropbear
    # drops the transport when the SFTP subsystem (a 2nd channel) is opened
    # ("EOF during negotiation"). cat-over-exec uses the exec channel, which
    # works on every target. Fine for these small binary .dat files (<1 MB).
    with open(local, "rb") as f:
        data = f.read()
    stdin, stdout, stderr = client.exec_command(f"cat > {shlex.quote(remote)}", timeout=60)
    try:
        stdin.write(data); stdin.flush()
        try: stdin.channel.shutdown_write()
        except Exception: pass
        rc = stdout.channel.recv_exit_status()
    except Exception as e:
        raise UpdateError(f"upload to {remote} failed: {e}")
    if rc != 0:
        raise UpdateError(f"upload to {remote} failed (cat rc={rc}): {stderr.read().decode(errors='replace')[:200]}")

def remote_sha256(client, path):
    # try sha256sum, fallback openssl
    rc, out, _ = ssh_exec(client, f"sha256sum {shlex.quote(path)} 2>/dev/null || openssl dgst -sha256 {shlex.quote(path)} 2>/dev/null")
    if rc != 0:
        return None
    out = out.strip()
    if not out:
        return None
    # sha256sum: "<hex>  <path>"; openssl: "SHA256(<path>)= <hex>"
    token = out.split()[0].lower()
    if is_valid_sha256(token):
        return token
    if "=" in out:
        tail = out.rsplit("=", 1)[-1].strip().lower()
        if is_valid_sha256(tail):
            return tail
    return None

def load_pending_reloads(path):
    if not path or not os.path.exists(path):
        return set()
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception as exc:
        raise UpdateError(f"failed to read pending-reload state {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("pending"), list) or not all(isinstance(x, str) for x in data["pending"]):
        raise UpdateError(f"corrupt pending-reload state {path}: expected object with string list 'pending'")
    return set(data["pending"])


def save_pending_reloads(path, pending):
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump({"pending": sorted(pending)}, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class Deps:
    """Real I/O backend. Tests pass a fake with the same methods."""
    ssh_connect = staticmethod(ssh_connect)
    ssh_exec = staticmethod(ssh_exec)
    ssh_upload = staticmethod(ssh_upload)
    remote_sha256 = staticmethod(remote_sha256)
    restart_xray = staticmethod(lambda base, token, post=_http_post, verify=True: restart_xray(base, token, post, verify=verify))
    restart_container = staticmethod(lambda client, name, deps=None: restart_container(client, name, deps or Deps))
    wait_mirror = staticmethod(lambda mirror, golden, timeout, get=_http_get, sleep=time.sleep: wait_mirror(mirror, golden, timeout, get, sleep))
    sleep = staticmethod(time.sleep)

def probe_target(t, deps):
    c = deps.ssh_connect(t["ssh"])
    try:
        rc, out, _ = deps.ssh_exec(c, "id; uname -a; command -v sha256sum openssl docker xkeen 2>/dev/null; echo END")
        print(f"[probe] {t['name']}: rc={rc}\n{out}")
    finally:
        c.close()

def _get_xray_pids_status(deps, client):
    # Match exact Xray process comm names only (never pgrep -f, which falsely matches
    # log readers like `xzcat xray-debug.log.xz`).
    # Distinguish pgrep rc=0 (found), rc=1 (not running), and rc>=2 / error (read failure).
    rc, out, _ = deps.ssh_exec(client, "pgrep -x xray || pgrep -x xray-linux-amd6 || pgrep -x xray-linux-arm6")
    if rc == 0:
        pids = {tok for tok in (out or "").split() if tok.isdigit()}
        return (bool(pids), pids)
    if rc == 1:
        return (True, set())
    return (False, set())


def _get_xray_pids(deps, client):
    ok, pids = _get_xray_pids_status(deps, client)
    return pids if ok else set()


def _post_check_xray(deps, client, pre_pids=None, pre_ok=True):
    if not pre_ok:
        return False
    post_ok, pids = _get_xray_pids_status(deps, client)
    if not post_ok or not pids:
        return False
    if pre_pids:
        return bool(pids - set(pre_pids))
    return True


def _ensure_owner_mode(client, deps, target_path, user="root", sudo_pw=None, expected="0:0 644"):
    """Verify owner:group and mode even when SHA already matches; repair if drifted."""
    rc, out, err = deps.ssh_exec(client, f"stat -c '%u:%g %a' {shlex.quote(target_path)} 2>/dev/null")
    meta = out.strip()
    if rc == 0 and meta == expected:
        return
    if rc != 0 or not meta:
        detail = err.strip()[:120] if err and err.strip() else (f"rc={rc}" if rc != 0 else "empty stat output")
        raise UpdateError(f"stat {target_path} failed ({detail})")
    inner = f"set -e; chown root:root {shlex.quote(target_path)}; chmod 0644 {shlex.quote(target_path)}"
    if not needs_sudo(user):
        fix_cmd, fix_stdin = f"sh -c {shlex.quote(inner)}", None
    elif sudo_pw:
        fix_cmd, fix_stdin = f"sudo -S -p '' sh -c {shlex.quote(inner)}", sudo_pw
    else:
        fix_cmd, fix_stdin = f"sudo -n sh -c {shlex.quote(inner)}", None
    frc, _, ferr = deps.ssh_exec(client, fix_cmd, stdin_data=fix_stdin)
    if frc != 0:
        detail = ferr.strip()[:120] if ferr and ferr.strip() else f"rc={frc}"
        raise UpdateError(f"repair owner/mode on {target_path} failed ({detail})")
    vrc, vout, verr = deps.ssh_exec(client, f"stat -c '%u:%g %a' {shlex.quote(target_path)} 2>/dev/null")
    vmeta = vout.strip()
    if vrc != 0 or vmeta != expected:
        detail = verr.strip()[:120] if verr and verr.strip() else (vmeta or f"rc={vrc}")
        raise UpdateError(f"verify owner/mode on {target_path} failed ({detail})")

def _restore(client, deps, geo_dir, remote_name, user="root", sudo_pw=None, expected_sha=None):
    cmd, stdin = build_restore_command(geo_dir, remote_name, user, has_sudo_pw=bool(sudo_pw))
    rc, _, err = deps.ssh_exec(client, cmd, stdin_data=(sudo_pw if stdin else None))
    if rc != 0:
        detail = err.strip()[:120] if err and err.strip() else f"rc={rc}"
        return False, f"{remote_name}: restore failed ({detail})"
    if not expected_sha:
        return False, f"{remote_name}: missing prior SHA256; cannot verify rollback"
    if not is_valid_sha256(expected_sha):
        return False, f"{remote_name}: invalid prior SHA256; cannot verify rollback"
    got_sha = deps.remote_sha256(client, f"{geo_dir}/{remote_name}")
    if not is_valid_sha256(got_sha) or got_sha != expected_sha:
        return False, f"{remote_name}: restored SHA mismatch ({(got_sha or 'none')[:12]} != {expected_sha[:12]})"
    return True, ""


def _rollback_applied(client, deps, geo_dir, applied, pre_shas, user="root", sudo_pw=None):
    if not applied:
        return False, "no files written this run to roll back"
    errors = []
    for remote in applied:
        try:
            ok, msg = _restore(
                client, deps, geo_dir, remote, user=user, sudo_pw=sudo_pw,
                expected_sha=pre_shas.get(remote),
            )
            if not ok:
                errors.append(msg)
        except Exception as exc:
            errors.append(f"{remote}: {exc}")
    expected_remotes = [remote for remote, _ in FILE_MAP]
    for remote in pre_shas:
        if remote not in expected_remotes:
            expected_remotes.append(remote)
    for remote in expected_remotes:
        if remote in applied:
            continue
        expected = pre_shas.get(remote)
        try:
            if not expected:
                errors.append(f"{remote}: missing prior SHA256; cannot verify pair rollback")
                continue
            if not is_valid_sha256(expected):
                errors.append(f"{remote}: invalid prior SHA256; cannot verify pair rollback")
                continue
            got_sha = deps.remote_sha256(client, f"{geo_dir}/{remote}")
            if not is_valid_sha256(got_sha) or got_sha != expected:
                errors.append(f"{remote}: companion SHA mismatch after rollback ({(got_sha or 'none')[:12]} != {expected[:12]})")
        except Exception as exc:
            errors.append(f"{remote}: {exc}")
    return len(errors) == 0, "; ".join(errors)


def _record_apply_result(applied, remote, gsha, pre_sha, post_sha, rc, name, err):
    """Update applied[] after an apply attempt; raise UpdateError on failure.

    Never treat rc!=0 as success even if post_sha == gsha (chmod/chown may have
    failed after mv). If bytes on disk changed (post_sha != pre_sha), keep the
    file marked in applied[] so rollback restores its prior .bak.
    """
    if post_sha != pre_sha:
        applied[remote] = gsha
    if rc != 0:
        detail = f": {err.strip()[:200]}" if err and err.strip() else ""
        raise UpdateError(f"{name}: apply {remote} failed (rc={rc}){detail}")
    if post_sha == gsha:
        applied[remote] = gsha
        return
    if post_sha != pre_sha:
        raise UpdateError(f"{name}: post-write {remote} SHA mismatch")
    # rc==0 claimed success but bytes unchanged and not golden — do not
    # restore from a possibly-stale .bak.
    applied.pop(remote, None)
    raise UpdateError(f"{name}: post-write {remote} SHA mismatch")


def apply_xui(t, golden, force, deps, no_restart=False, force_reload=False, on_before_write=None):
    name, geo_dir, user = t["name"], t["geo_dir"], t["ssh"]["user"]
    sudo_pw = t.get("sudo_password")
    panel_verify = t["panel"].get("verify", True)
    applied = {}
    pre_shas = {}
    reload_armed = False
    client = None
    try:
        # Connect inside try: a down host must not abort the multi-target run.
        client = deps.ssh_connect(t["ssh"])
        for remote, _ in FILE_MAP:
            pre_shas[remote] = deps.remote_sha256(client, f"{geo_dir}/{remote}")
        for remote, rel in FILE_MAP:
            tgt = f"{geo_dir}/{remote}"
            gsha = golden[rel]["sha"]
            pre_sha = pre_shas[remote]
            if should_skip_file(pre_sha, gsha, force):
                _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
                continue
            tmp = f"/tmp/.zkeen.{remote}.{os.getpid()}"
            deps.ssh_upload(client, golden[rel]["path"], tmp)
            if deps.remote_sha256(client, tmp) != gsha:
                raise UpdateError(f"{name}: uploaded {remote} SHA mismatch")
            if not reload_armed and on_before_write is not None:
                on_before_write()
                reload_armed = True
            cmd, stdin = build_apply_command(geo_dir, remote, tmp, user, has_sudo_pw=bool(sudo_pw))
            rc, _, err = deps.ssh_exec(client, cmd, stdin_data=(sudo_pw if stdin else None))
            # Mark on rc==0 *before* post-sha so an SSH drop during verify
            # still rolls back (bak is fresh under set -e).
            if rc == 0:
                applied[remote] = gsha
            post_sha = deps.remote_sha256(client, tgt)
            _record_apply_result(applied, remote, gsha, pre_sha, post_sha, rc, name, err)
            _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
        if not applied and not force_reload:
            return {"ok": True, "msg": f"{name}: up to date (sha match)", "sha": {}}
        if no_restart:
            return {"ok": True, "msg": f"{name}: updated {','.join(applied)} (--no-restart; core not restarted)", "sha": applied, "needs_reload": bool(applied)}
        pre_ok, pre_pids = _get_xray_pids_status(deps, client)
        try:
            ok = deps.restart_xray(t["panel"]["base"], t["panel"]["token"], verify=panel_verify)
        except TypeError:
            ok = deps.restart_xray(t["panel"]["base"], t["panel"]["token"])
        restarted_via = "xray restarted"
        if not ok:
            # Fallback to SSH restart if panel API failed (e.g. non-standard panel port blocked by DPI)
            restart_cmd = "systemctl restart x-ui"
            if needs_sudo(user):
                restart_cmd = (f"sudo -S -p '' {restart_cmd}" if sudo_pw else f"sudo -n {restart_cmd}")
            rc, _, _ = deps.ssh_exec(client, restart_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
            if rc == 0:
                ok = True
                restarted_via = "xray restarted (via ssh fallback)"
        if not ok:
            return {"ok": False, "msg": f"{name}: restart API failed; files written but xray NOT restarted", "sha": applied, "needs_reload": True}
        deps.sleep(5)
        post_ok, post_pids = _get_xray_pids_status(deps, client)
        pid_changed = pre_ok and post_ok and bool(post_pids) and (not pre_pids or bool(post_pids - pre_pids))
        if pre_ok and post_ok and post_pids and not pid_changed and restarted_via == "xray restarted":
            # Panel API returned success, but Xray kept its pre-restart PID; escalate to SSH restart.
            restart_cmd = "systemctl restart x-ui"
            if needs_sudo(user):
                restart_cmd = (f"sudo -S -p '' {restart_cmd}" if sudo_pw else f"sudo -n {restart_cmd}")
            rc, _, _ = deps.ssh_exec(client, restart_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
            if rc == 0:
                restarted_via = "xray restarted (via ssh fallback after stale PID)"
                deps.sleep(5)
                post_ok, post_pids = _get_xray_pids_status(deps, client)
                pid_changed = pre_ok and post_ok and bool(post_pids) and (not pre_pids or bool(post_pids - pre_pids))
        if pid_changed:
            what = f"updated {','.join(applied)}" if applied else "pending reload completed"
            return {"ok": True, "msg": f"{name}: {what} + {restarted_via}", "sha": applied}
        if not post_ok:
            return {
                "ok": False,
                "msg": f"{name}: post-restart xray PID read failed; reload unverified",
                "sha": applied,
                "needs_reload": True,
            }
        if post_pids:
            # Xray is alive, either PID stayed unchanged or pre-restart baseline could not be read.
            reason = (
                f"pre-restart xray PID read failed (running PIDs: {','.join(sorted(post_pids))})"
                if not pre_ok
                else f"xray PID unchanged after restart ({','.join(sorted(post_pids))})"
            )
            return {
                "ok": False,
                "msg": f"{name}: {reason}; reload unverified",
                "sha": applied,
                "needs_reload": True,
            }
        # rollback — only files written this run; verify restored SHAs + xray health
        rb_files_ok, rb_err = _rollback_applied(client, deps, geo_dir, applied, pre_shas, user=user, sudo_pw=sudo_pw)
        try:
            rb_restart_ok = deps.restart_xray(t["panel"]["base"], t["panel"]["token"], verify=panel_verify)
        except TypeError:
            rb_restart_ok = deps.restart_xray(t["panel"]["base"], t["panel"]["token"])
        if not rb_restart_ok:
            restart_cmd = "systemctl restart x-ui"
            if needs_sudo(user):
                restart_cmd = (f"sudo -S -p '' {restart_cmd}" if sudo_pw else f"sudo -n {restart_cmd}")
            rrc, _, _ = deps.ssh_exec(client, restart_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
            rb_restart_ok = (rrc == 0)
        deps.sleep(3)
        rb_alive = _post_check_xray(deps, client) if rb_restart_ok else False
        if rb_files_ok and bool(applied) and rb_restart_ok and rb_alive:
            return {"ok": False, "msg": f"{name}: xray down after update; rolled back (verified)", "sha": applied, "rollback_verified": True}
        reasons = []
        if not rb_files_ok:
            reasons.append(rb_err)
        if not rb_restart_ok:
            reasons.append("rollback restart failed")
        elif not rb_alive:
            reasons.append("xray still down after rollback")
        return {
            "ok": False,
            "msg": f"{name}: xray down after update; ROLLBACK FAILED ({'; '.join(reasons)})",
            "sha": applied,
            "needs_reload": True,
            "rollback_verified": False,
        }
    except Exception as e:
        # Mid-apply failure (SHA mismatch, SSH drop, …) must not leave a
        # partial update on disk — roll back whatever this run already wrote.
        suffix = ""
        if client is not None and applied:
            rb_ok, rb_err = _rollback_applied(client, deps, geo_dir, applied, pre_shas, user=user, sudo_pw=sudo_pw)
            suffix = "; rolled back (verified)" if rb_ok else f"; ROLLBACK FAILED ({rb_err})"
        return {"ok": False, "msg": f"{name}: ERROR {e}{suffix}", "sha": {}, "needs_reload": bool(applied)}
    finally:
        if client is not None:
            try: client.close()
            except Exception: pass


def apply_router(t, golden, force, deps, no_restart=False, force_reload=False, on_before_write=None):
    name, geo_dir = t["name"], t["geo_dir"]
    user = t["ssh"].get("user", "root")
    sudo_pw = t.get("sudo_password")
    sync_cmd = t.get("sync_cmd")
    restart_cmd = t.get("restart_cmd", "xkeen -restart")
    applied = {}
    pre_shas = {}
    reload_armed = False
    client = None
    try:
        client = deps.ssh_connect(t["ssh"])
        if sync_cmd:
            # Delegate staged xray run -test, atomic pair swap, and rollback to the single
            # local writer on the router (e.g. systemd xray-geo-sync.service).
            all_match = True
            for remote, rel in FILE_MAP:
                tgt = f"{geo_dir}/{remote}"
                gsha = golden[rel]["sha"]
                pre_sha = deps.remote_sha256(client, tgt)
                if should_skip_file(pre_sha, gsha, force):
                    _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
                else:
                    all_match = False
            if all_match and not force_reload:
                return {"ok": True, "msg": f"{name}: up to date (sha match)", "sha": {}}
            if no_restart:
                return {"ok": True, "msg": f"{name}: skipped (--no-restart; sync_cmd manages reload)", "sha": {}}
            # Arm pending-reload before sync mutates disk. sync_cmd does not
            # fill applied[], so a post-sync SSH flake must not return
            # needs_reload=False or the next run will SHA-match and skip forever.
            if not reload_armed:
                if on_before_write is not None:
                    on_before_write()
                reload_armed = True
            rc, _, err = deps.ssh_exec(client, sync_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
            if rc != 0:
                detail = f": {err.strip()[:200]}" if err and err.strip() else ""
                return {"ok": False, "msg": f"{name}: {sync_cmd} failed (rc={rc}){detail}", "sha": {}, "needs_reload": True}
            verified = {}
            for remote, rel in FILE_MAP:
                tgt = f"{geo_dir}/{remote}"
                gsha = golden[rel]["sha"]
                post_sha = deps.remote_sha256(client, tgt)
                if post_sha != gsha:
                    return {
                        "ok": False,
                        "msg": f"{name}: post-sync {remote} SHA mismatch ({(post_sha or 'none')[:12]} != {gsha[:12]})",
                        "sha": verified,
                        "needs_reload": True,
                    }
                try:
                    _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
                except Exception as e:
                    return {
                        "ok": False,
                        "msg": f"{name}: post-sync owner/mode check failed ({e}); sync completed",
                        "sha": verified,
                        "needs_reload": True,
                    }
                verified[remote] = gsha
            # Post-check is advisory after a successful sync. SSH timeout/jump
            # drop during pgrep must soft-fail with needs_reload — the mid-apply
            # except path has applied={} and would otherwise drop the retry.
            try:
                xray_up = _post_check_xray(deps, client)
            except Exception as e:
                return {
                    "ok": False,
                    "msg": f"{name}: xray post-check failed ({e}); sync completed, health unknown",
                    "sha": verified,
                    "needs_reload": True,
                }
            if not xray_up:
                return {"ok": False, "msg": f"{name}: xray down after {sync_cmd}", "sha": verified, "needs_reload": True}
            return {"ok": True, "msg": f"{name}: synced via local validator + router xray verified", "sha": verified}
        for remote, _ in FILE_MAP:
            pre_shas[remote] = deps.remote_sha256(client, f"{geo_dir}/{remote}")
        for remote, rel in FILE_MAP:
            tgt = f"{geo_dir}/{remote}"
            gsha = golden[rel]["sha"]
            pre_sha = pre_shas[remote]
            if should_skip_file(pre_sha, gsha, force):
                _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
                continue
            tmp = f"/tmp/.zkeen.{remote}.{os.getpid()}"
            deps.ssh_upload(client, golden[rel]["path"], tmp)
            if deps.remote_sha256(client, tmp) != gsha:
                raise UpdateError(f"{name}: uploaded {remote} SHA mismatch")
            if not reload_armed and on_before_write is not None:
                on_before_write()
                reload_armed = True
            cmd, stdin = build_apply_command(geo_dir, remote, tmp, user, has_sudo_pw=bool(sudo_pw))
            rc, _, err = deps.ssh_exec(client, cmd, stdin_data=(sudo_pw if (stdin and sudo_pw) else None))
            if rc == 0:
                applied[remote] = gsha
            post_sha = deps.remote_sha256(client, tgt)
            _record_apply_result(applied, remote, gsha, pre_sha, post_sha, rc, name, err)
            _ensure_owner_mode(client, deps, tgt, user=user, sudo_pw=sudo_pw)
        if not applied and not force_reload:
            return {"ok": True, "msg": f"{name}: up to date", "sha": {}}
        if no_restart:
            return {"ok": True, "msg": f"{name}: updated {','.join(applied)} (--no-restart; core not restarted)", "sha": applied, "needs_reload": bool(applied)}
        pre_ok, pre_pids = _get_xray_pids_status(deps, client)
        rc, _, _ = deps.ssh_exec(client, restart_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
        if rc != 0:
            return {"ok": False, "msg": f"{name}: {restart_cmd} failed (rc={rc}); files written but core NOT restarted", "sha": applied, "needs_reload": True}
        deps.sleep(5)
        post_ok, post_pids = _get_xray_pids_status(deps, client)
        if pre_ok and post_ok and post_pids and (not pre_pids or bool(post_pids - pre_pids)):
            what = "updated" if applied else "pending reload completed"
            return {"ok": True, "msg": f"{name}: {what} + router xray restarted", "sha": applied}
        if not post_ok:
            return {
                "ok": False,
                "msg": f"{name}: post-restart xray PID read failed after {restart_cmd}; reload unverified",
                "sha": applied,
                "needs_reload": True,
            }
        if post_pids:
            reason = (
                f"pre-restart xray PID read failed (running PIDs: {','.join(sorted(post_pids))})"
                if not pre_ok
                else f"xray PID unchanged after {restart_cmd} ({','.join(sorted(post_pids))})"
            )
            return {
                "ok": False,
                "msg": f"{name}: {reason}; reload unverified",
                "sha": applied,
                "needs_reload": True,
            }
        # rollback — only files written this run; verify restored SHAs + xray health
        rb_files_ok, rb_err = _rollback_applied(client, deps, geo_dir, applied, pre_shas, user=user, sudo_pw=sudo_pw)
        rrc, _, _ = deps.ssh_exec(client, restart_cmd, stdin_data=(sudo_pw if (needs_sudo(user) and sudo_pw) else None))
        deps.sleep(3)
        rb_alive = _post_check_xray(deps, client) if rrc == 0 else False
        if rb_files_ok and bool(applied) and rrc == 0 and rb_alive:
            return {"ok": False, "msg": f"{name}: xray down after update; rolled back (verified)", "sha": applied, "rollback_verified": True}
        reasons = []
        if not rb_files_ok:
            reasons.append(rb_err)
        if rrc != 0:
            reasons.append(f"rollback restart rc={rrc}")
        elif not rb_alive:
            reasons.append("xray still down after rollback")
        return {
            "ok": False,
            "msg": f"{name}: xray down after update; ROLLBACK FAILED ({'; '.join(reasons)})",
            "sha": applied,
            "needs_reload": True,
            "rollback_verified": False,
        }
    except Exception as e:
        suffix = ""
        if client is not None and applied:
            rb_ok, rb_err = _rollback_applied(client, deps, geo_dir, applied, pre_shas, user=user, sudo_pw=sudo_pw)
            suffix = "; rolled back (verified)" if rb_ok else f"; ROLLBACK FAILED ({rb_err})"
        # reload_armed covers sync_cmd (no applied[]) and pre-write arming.
        return {"ok": False, "msg": f"{name}: ERROR {e}{suffix}", "sha": {}, "needs_reload": bool(applied) or reload_armed}
    finally:
        if client is not None:
            try: client.close()
            except Exception: pass


def restart_container(client, name, deps):
    rc, out, err = deps.ssh_exec(client, f"docker restart {shlex.quote(name)}")
    return rc == 0

def apply_mirror(t, golden, deps, mirror_timeout=DEFAULT_MIRROR_TIMEOUT):
    name, mirror = t["name"], t["mirror"]
    client = None
    try:
        # already serving golden? skip the restart entirely
        if deps.wait_mirror(mirror, golden, 5):
            return {"ok": True, "msg": f"{name}: up to date (mirror sha match)",
                    "sha": {k: v["sha"] for k, v in golden.items()}}
        client = deps.ssh_connect(t["ssh"])
        if not restart_container(client, t["container"], deps):
            return {"ok": False, "msg": f"{name}: docker restart {t['container']} failed", "sha": {}}
        if deps.wait_mirror(mirror, golden, mirror_timeout):
            return {"ok": True, "msg": f"{name}: geo-updater restarted, mirror verified", "sha": {k:v["sha"] for k,v in golden.items()}}
        return {"ok": False, "msg": f"{name}: mirror did not converge to golden SHA", "sha": {}}
    except Exception as e:
        return {"ok": False, "msg": f"{name}: ERROR {e}", "sha": {}}
    finally:
        if client is not None:
            try: client.close()
            except Exception: pass


def render_plan(targets, golden):
    lines = [f"golden: geoip.dat={golden['geoip.dat']['sha'][:12]}… geosite.dat={golden['geosite.dat']['sha'][:12]}…"]
    for t in targets:
        lines.append(f"  - {t['name']} ({t['kind']}): restart=" + {
            "xui": "restartXrayService",
            "router": t.get("sync_cmd") or t.get("restart_cmd", "xkeen -restart"),
            "docker-updater": f"docker restart {t.get('container')}"}.get(t["kind"], "?"))
    return "\n".join(lines)


def format_summary(results):
    ok = sum(1 for r in results if r["ok"])
    total = len(results)
    head = f"OK {ok}/{total}" if ok == total else f"FAIL {ok}/{total}"
    failed = ",".join(r["name"] for r in results if not r["ok"])
    return head + (f": {failed}" if failed else "")


def main(argv=None):
    p = argparse.ArgumentParser(description="Update geo .dat on all targets and reload.")
    p.add_argument("--config", default=os.path.expanduser("~/.config/zkeen-patcher/targets.json"))
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="path for pending-reload marker state")
    p.add_argument("--only", help="comma-separated target names")
    p.add_argument("--force", action="store_true", help="apply even if SHA already matches")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="preflight + plan only")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    cfg = resolve_config(args.config)
    min_size = cfg.get("min_size", DEFAULT_MIN_SIZE)
    mirror_timeout = cfg.get("mirror_timeout", DEFAULT_MIRROR_TIMEOUT)
    targets = filter_targets(cfg["targets"], args.only)
    if not targets:
        print("no targets selected"); return 2
    errors = []
    for t in targets:
        try:
            validate_target(t)
        except UpdateError as e:
            errors.append(str(e))
    if errors:
        print("config errors:\n" + "\n".join(errors))
        return 1

    try:
        pending_reloads = load_pending_reloads(args.state_file)
    except UpdateError as e:
        print(f"state error: {e}")
        return 1
    import tempfile
    with tempfile.TemporaryDirectory(prefix="zkeen-geo-") as tmp:
        try:
            tag, pinned_urls, expected_shas = resolve_release_assets(RELEASE_API_URL, _http_fetch)
            golden = download_release(pinned_urls, tmp, min_size, _http_fetch, expected_shas=expected_shas)
        except UpdateError as e:
            print(f"preflight FAILED: {e}"); return 1
        print(f"release: {tag}")
        print(render_plan(targets, golden))
        if args.dry_run:
            print("(dry-run)"); return 0
        deps = Deps
        results = []
        for t in targets:
            if t["kind"] == "docker-updater" and args.no_restart:
                print(f"✓ {t['name']}: skipped (--no-restart; mirror needs restart to fetch)")
                results.append({"name": t["name"], "ok": True})
                continue
            need_reload = t["name"] in pending_reloads
            def _arm_pending(_name=t["name"]):
                pending_reloads.add(_name)
                save_pending_reloads(args.state_file, pending_reloads)
            if t["kind"] == "xui":
                r = apply_xui(
                    t, golden, args.force, deps,
                    no_restart=args.no_restart,
                    force_reload=need_reload,
                    on_before_write=_arm_pending,
                )
            elif t["kind"] == "router":
                r = apply_router(
                    t, golden, args.force, deps,
                    no_restart=args.no_restart,
                    force_reload=need_reload,
                    on_before_write=_arm_pending,
                )
            elif t["kind"] == "docker-updater":
                r = apply_mirror(t, golden, deps, mirror_timeout=mirror_timeout)
            else:
                r = {"ok": False, "msg": f"{t['name']}: unknown kind", "sha": {}}
            if r.get("needs_reload"):
                pending_reloads.add(t["name"])
            elif (r["ok"] and not args.no_restart) or r.get("rollback_verified"):
                pending_reloads.discard(t["name"])
            save_pending_reloads(args.state_file, pending_reloads)
            mark = "✓" if r["ok"] else "✗"
            print(f"{mark} {r['msg']}")
            results.append({"name": t["name"], "ok": r["ok"]})
    print(format_summary(results))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    import sys; sys.exit(main())
