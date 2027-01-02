from pathlib import Path
import re
import pytest
import update_geofiles as ugf


class FakeDeps:
    def __init__(self):
        self.box = {"/d/ip.dat": b"OLD_IP", "/d/geo.dat": b"OLD_GEO"}  # remote current bytes
        self.uploads = {}
        self.exec_log = []
        self.xray_alive = True
        self.restart_ok = True
        self.systemctl_restart_ok = None
        self.xkeen_rc = 0
        self.apply_rc = 0  # non-zero simulates sudo/mv failure without touching the box
        self.restore_rc = 0  # non-zero simulates restore mv failure
        self.xray_alive_seq = None  # optional list of bools popped per pgrep call
        self.file_meta = {}  # optional path -> "uid:gid mode" (defaults to "0:0 644")
        self.sync_rc = 0
        self.sync_writes = None  # optional dict path -> bytes written by sync_cmd
        self._xray_pid = 1234
        self.restarts_done = 0
        self.panel_restart_pid_stuck = False
        self.ssh_restart_pid_stuck = False
        self.router_restart_pid_stuck = False

    def ssh_connect(self, spec): return "CLIENT"

    def ssh_upload(self, client, local, remote):
        with open(local, "rb") as f: self.uploads[remote] = f.read()

    def remote_sha256(self, client, path):
        # an uploaded file also "exists on the remote box"
        b = self.box.get(path) or self.uploads.get(path)
        return ugf.sha256_bytes(b) if b else None

    def ssh_exec(self, client, cmd, stdin_data=None):
        self.exec_log.append((cmd, stdin_data))
        # simulate apply: tmp path written via upload; mv moves it into box path
        rc, out = 0, ""
        if cmd.startswith("stat -c"):
            m = re.search(r"stat -c '[^']+' (\S+)", cmd)
            path = m.group(1).strip("'\"") if m else ""
            out = self.file_meta.get(path, "0:0 644") + "\n"
        elif "chown root:root" in cmd and "chmod 0644" in cmd and "mv -f" not in cmd:
            m = re.search(r"chmod 0644 ([^;\s'\"]+)", cmd)
            if m:
                self.file_meta[m.group(1)] = "0:0 644"
        elif "xray-geo-sync" in cmd:
            rc = self.sync_rc
            if rc == 0 and self.sync_writes:
                self.box.update(self.sync_writes)
        elif "systemctl restart x-ui" in cmd:
            rc = 0 if (self.systemctl_restart_ok if self.systemctl_restart_ok is not None else self.restart_ok) else 1
            if rc == 0:
                self.restarts_done += 1
                if not self.ssh_restart_pid_stuck:
                    self._xray_pid += 1
        elif cmd.startswith("sudo -S") or cmd.startswith("sudo -n sh -c") or cmd.startswith("sh -c"):
            # rollback restore: "set -e; [ -f <bak> ]; mv -f <bak> <tgt>"
            is_restore = bool(re.search(r"mv -f \S+\.bak\b", cmd))
            if is_restore:
                if self.restore_rc != 0:
                    return self.restore_rc, "", "mv: restore failed"
                m = re.search(r"mv -f ([^;\s'\"]+) ([^;\s'\"]+)", cmd)
                if m and m.group(1) in self.box:
                    self.box[m.group(2)] = self.box[m.group(1)]
                else:
                    return 1, "", "missing .bak"
            elif self.apply_rc != 0:
                # Failed apply must not mutate the box (no bak refresh, no mv).
                return self.apply_rc, "", "sudo: apply failed"
            else:
                # parse "cp -f <tgt> <bak>" (backup creation); [^;\s] avoids trailing ';'
                mcp = re.search(r"cp -f ([^;\s]+) ([^;\s]+)", cmd)
                if mcp and mcp.group(1) in self.box:
                    self.box[mcp.group(2)] = self.box[mcp.group(1)]
                # parse "mv -f <tmp> <target>"
                m = re.search(r"mv -f ([^;\s'\"]+) ([^;\s'\"]+)", cmd)
                if m:
                    tmp, tgt = m.group(1), m.group(2)
                    self.box[tgt] = self.uploads.get(tmp, b"")
        elif "pgrep" in cmd:
            if self.xray_alive_seq and self.restarts_done > 0:
                alive = self.xray_alive_seq.pop(0)
            else:
                alive = self.xray_alive
            out = f"{self._xray_pid}\n" if alive else ""
            rc = 0 if alive else 1
        elif "xkeen -restart" in cmd or "systemctl restart xray" in cmd:
            rc = self.xkeen_rc
            if rc == 0:
                self.restarts_done += 1
                if not self.router_restart_pid_stuck:
                    self._xray_pid += 1
        return rc, out, ""

    def restart_xray(self, base, token, post=None):
        if self.restart_ok:
            self.restarts_done += 1
            if not self.panel_restart_pid_stuck:
                self._xray_pid += 1
        return self.restart_ok

    def wait_mirror(self, mirror, golden_, timeout, get=None, sleep=None): return False

    sleep = staticmethod(lambda *a, **k: None)


def test_apply_xui_skips_when_already_golden():
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"}, "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": ugf.sha256_bytes(b"OLD_IP")},  # already matches
              "geosite.dat": {"path": "/g/geosite.dat", "sha": ugf.sha256_bytes(b"OLD_GEO")}}
    d = FakeDeps()
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] and "up to date" in r["msg"]
    assert all(c.startswith("stat -c") for c, _ in d.exec_log)  # only attr check, no write/restart


def test_apply_xui_writes_and_restarts(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"}, "geo_dir": "/d", "sudo_password": "PW", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    d = FakeDeps()
    # seed local golden paths
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"], r["msg"]
    assert d.box["/d/ip.dat"] == b"NEW_IP"
    assert any("pgrep" in c for c, _ in d.exec_log)
    assert any(cmd.startswith("sudo -S") for cmd, _ in d.exec_log)  # seedmon used sudo
    assert any(sd == t["sudo_password"] for cmd, sd in d.exec_log if sd)  # password reached stdin


def test_apply_xui_rollback_when_xray_down(tmp_path):
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"}, "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.xray_alive = False
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    # rollback restored originals
    assert d.box["/d/ip.dat"] == b"OLD_IP"


def test_apply_xui_no_restart_skips_restart(tmp_path):
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"}, "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    r = ugf.apply_xui(t, golden, force=False, deps=d, no_restart=True)
    assert r["ok"], r["msg"]
    assert "--no-restart" in r["msg"]
    assert d.box["/d/ip.dat"] == b"NEW_IP"
    assert not any("pgrep" in c for c, _ in d.exec_log)
    assert not any(cmd.startswith("restart") for cmd, _ in d.exec_log)


def test_apply_router_writes_and_xkeen_restart(tmp_path):
    t = {"name": "ROUTER", "kind": "router", "ssh": {"host": "r", "port": 22, "user": "root", "password": "p"}, "geo_dir": "/opt/etc/xray/dat"}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.box = {"/opt/etc/xray/dat/ip.dat": b"OLD"}
    r = ugf.apply_router(t, golden, force=False, deps=d)
    assert r["ok"], r["msg"]
    assert d.box["/opt/etc/xray/dat/ip.dat"] == b"NEW_IP"
    assert any("xkeen -restart" in c for c, _ in d.exec_log)


def test_apply_xui_restart_fails_returns_false(tmp_path):
    # #1: restartXrayService API fails -> ok=False, but written files stay in place
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"}, "geo_dir": "/d", "sudo_password": "PW", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.restart_ok = False
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "restart API failed" in r["msg"]
    assert d.box["/d/ip.dat"] == b"NEW_IP"  # files written, not rolled back


def test_apply_xui_panel_restart_fails_ssh_fallback_succeeds(tmp_path):
    # When panel restart API fails (e.g. DPI port block), SSH systemctl fallback succeeds
    t = {"name": "EST", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"}, "geo_dir": "/d", "sudo_password": "PW", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.restart_ok = False
    d.systemctl_restart_ok = True
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is True
    assert "xray restarted" in r["msg"]
    assert any("systemctl restart x-ui" in c for c, _ in d.exec_log)


def test_apply_router_restart_fails_returns_false(tmp_path):
    # #1: xkeen -restart returns non-zero -> ok=False, but written files stay in place
    t = {"name": "ROUTER", "kind": "router", "ssh": {"host": "r", "port": 22, "user": "root", "password": "p"}, "geo_dir": "/opt/etc/xray/dat"}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.box = {"/opt/etc/xray/dat/ip.dat": b"OLD"}; d.xkeen_rc = 2
    r = ugf.apply_router(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "xkeen -restart failed" in r["msg"] and "rc=2" in r["msg"]
    assert d.box["/opt/etc/xray/dat/ip.dat"] == b"NEW_IP"  # files written, not rolled back


def test_apply_router_rollback_when_xray_down(tmp_path):
    # #2: restart succeeds but xray stays down -> rollback, ok=False
    t = {"name": "ROUTER", "kind": "router", "ssh": {"host": "r", "port": 22, "user": "root", "password": "p"}, "geo_dir": "/opt/etc/xray/dat"}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.box = {"/opt/etc/xray/dat/ip.dat": b"OLD", "/opt/etc/xray/dat/geo.dat": b"OLD_G"}; d.xray_alive_seq = [False, True]
    r = ugf.apply_router(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "rolled back (verified)" in r["msg"] and r.get("rollback_verified") is True
    assert d.box["/opt/etc/xray/dat/ip.dat"] == b"OLD"  # restored


def test_apply_xui_rollback_preserves_skipped_file(tmp_path):
    # Regression: rollback must only restore files written this run. A file
    # that is already golden (skipped) with a stale .bak on disk must NOT be
    # clobbered by rollback when the *other* file's update triggers a rollback.
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"}, "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"GOLD_IP")},  # already on box -> skipped
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"GOLD_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.box = {"/d/ip.dat": b"GOLD_IP", "/d/ip.dat.bak": b"ANCIENT_IP", "/d/geo.dat": b"OLD_GEO"}
    d.xray_alive_seq = [False, True]  # force rollback, then verify xray recovers
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False and "rolled back (verified)" in r["msg"]
    assert d.box["/d/ip.dat"] == b"GOLD_IP"  # skipped file untouched, NOT restored from stale .bak


def test_apply_xui_nonroot_rollback_uses_sudo(tmp_path):
    # Regression: apply chowns files to root:root, so non-root rollback must
    # use sudo -S (with the sudo password on stdin) or mv fails silently.
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "sudo_password": "PW", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps(); d.xray_alive_seq = [False, True]
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False and "rolled back (verified)" in r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"
    assert d.box["/d/geo.dat"] == b"OLD_GEO"
    restore_cmds = [(c, sd) for c, sd in d.exec_log if re.search(r"mv -f \S+\.bak\b", c)]
    assert restore_cmds, "expected restore commands"
    assert all(c.startswith("sudo -S") for c, _ in restore_cmds)
    assert all(sd == "PW" for _, sd in restore_cmds)


def test_apply_xui_exception_rolls_back_partial(tmp_path):
    # Regression: if the 2nd file fails after the 1st was written, roll back
    # the partial apply instead of leaving mismatched geoip/geosite on disk.
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    real_sha = d.remote_sha256
    calls = {"n": 0}

    def flaky_sha(client, path):
        # Let apply of ip.dat succeed (upload check + post-write check), then
        # fail only the post-write check for geo.dat (call 1 = pre_sha/skip).
        sha = real_sha(client, path)
        if path == "/d/geo.dat":
            calls["n"] += 1
            if calls["n"] == 2:
                return "0" * 64  # mismatch vs golden after mv (call 3 is rollback verify)
        return sha

    d.remote_sha256 = flaky_sha
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "ERROR" in r["msg"] and "rolled back" in r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"  # first file restored
    assert d.box["/d/geo.dat"] == b"OLD_GEO"  # second never committed (or restored)


def test_apply_xui_failed_apply_does_not_restore_stale_bak(tmp_path):
    # Regression: apply ssh_exec rc!=0 (e.g. sudo auth fail) leaves the target
    # untouched. Must NOT mark it applied and restore from a stale .bak — that
    # would clobber the still-good live file while reporting "rolled back".
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "sudo_password": "WRONG", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.box = {"/d/ip.dat": b"GOOD_IP", "/d/ip.dat.bak": b"ANCIENT_IP",
             "/d/geo.dat": b"GOOD_GEO", "/d/geo.dat.bak": b"ANCIENT_GEO"}
    d.apply_rc = 1
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "apply" in r["msg"] and "failed" in r["msg"]
    assert "rolled back" not in r["msg"]  # nothing was applied
    assert d.box["/d/ip.dat"] == b"GOOD_IP"  # NOT clobbered by ANCIENT_IP
    assert d.box["/d/geo.dat"] == b"GOOD_GEO"
    assert not any(re.search(r"mv -f \S+\.bak\b", c) for c, _ in d.exec_log)  # no restore commands


def test_apply_xui_rc0_unchanged_target_does_not_restore_stale_bak(tmp_path):
    # Regression: without set -e, mv can fail while chmod/chown still yield
    # rc==0 and the live file is unchanged. Must NOT treat that as "applied"
    # and revive a stale .bak (e.g. disk-full: cp/mv fail, chmod on old ok).
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.box = {"/d/ip.dat": b"GOOD_IP", "/d/ip.dat.bak": b"ANCIENT_IP",
             "/d/geo.dat": b"GOOD_GEO", "/d/geo.dat.bak": b"ANCIENT_GEO"}

    def no_op_apply(client, cmd, stdin_data=None):
        d.exec_log.append((cmd, stdin_data))
        if cmd.startswith("sudo -S") or cmd.startswith("sh -c"):
            if re.search(r"mv -f \S+\.bak\b", cmd):
                # restore — should not be reached for this scenario
                m = re.search(r"mv -f ([^;\s'\"]+) ([^;\s'\"]+)", cmd)
                if m and m.group(1) in d.box:
                    d.box[m.group(2)] = d.box[m.group(1)]
                return 0, "", ""
            # Pretend apply "succeeded" (rc=0) but did not mutate the box —
            # mirrors chmod/chown succeeding after a failed mv.
            return 0, "", ""
        if "pgrep" in cmd:
            return 0, "1234\n", ""
        return 0, "", ""

    d.ssh_exec = no_op_apply
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "SHA mismatch" in r["msg"]
    assert "rolled back" not in r["msg"]
    assert d.box["/d/ip.dat"] == b"GOOD_IP"  # NOT clobbered by ANCIENT_IP
    assert d.box["/d/geo.dat"] == b"GOOD_GEO"
    assert not any(re.search(r"mv -f \S+\.bak\b", c) for c, _ in d.exec_log)


def test_apply_xui_partial_then_failed_apply_rolls_back_only_written(tmp_path):
    # First file applies; second apply fails (rc!=0). Roll back only the first;
    # leave the second's live bytes alone (do not revive its stale .bak).
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.box = {"/d/ip.dat": b"OLD_IP", "/d/geo.dat": b"GOOD_GEO", "/d/geo.dat.bak": b"ANCIENT_GEO"}
    apply_calls = {"n": 0}
    real_exec = d.ssh_exec

    def flaky_exec(client, cmd, stdin_data=None):
        if (cmd.startswith("sudo -S") or cmd.startswith("sh -c")) and not re.search(r"mv -f \S+\.bak\b", cmd):
            apply_calls["n"] += 1
            if apply_calls["n"] >= 2:
                d.apply_rc = 1
            else:
                d.apply_rc = 0
        return real_exec(client, cmd, stdin_data=stdin_data)

    d.ssh_exec = flaky_exec
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "rolled back" in r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"  # first file restored from bak created this run
    assert d.box["/d/geo.dat"] == b"GOOD_GEO"  # second untouched — not ANCIENT_GEO


def test_apply_xui_connect_failure_returns_error_not_raise():
    # Regression: ssh_connect used to sit outside try/except, so one down
    # host aborted the whole multi-target run. Must return ok=False instead.
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": "a"},
              "geosite.dat": {"path": "/g/geosite.dat", "sha": "b"}}

    class Boom(FakeDeps):
        def ssh_connect(self, spec):
            raise ConnectionError("host unreachable")

    r = ugf.apply_xui(t, golden, force=False, deps=Boom())
    assert r["ok"] is False
    assert "host unreachable" in r["msg"]
    assert "rolled back" not in r["msg"]


def test_apply_mirror_connect_failure_returns_error_not_raise():
    t = {"name": "LAN-MIRROR", "kind": "docker-updater", "ssh": {"host": "m", "port": 20202, "user": "u"},
         "container": "geo-updater", "mirror": "http://m:33133"}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": "a"},
              "geosite.dat": {"path": "/g/geosite.dat", "sha": "b"}}

    class Boom(FakeDeps):
        def ssh_connect(self, spec):
            raise ConnectionError("handshake EOF")

    r = ugf.apply_mirror(t, golden, Boom())
    assert r["ok"] is False
    assert "handshake EOF" in r["msg"]


def test_apply_xui_ssh_drop_after_write_still_rolls_back(tmp_path):
    # Regression: apply mv succeeds (rc==0) but post-write remote_sha256 raises
    # (Keenetic dropbear). Must already be in applied[] so exception-path
    # restore runs — otherwise new ip.dat + old geo.dat stay mismatched.
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    real_sha = d.remote_sha256

    def flaky_sha(client, path):
        sha = real_sha(client, path)
        # After apply moved NEW_IP into place, fail the post-write check.
        if path == "/d/ip.dat" and d.box.get(path) == b"NEW_IP":
            raise ConnectionError("SSH drop during post-write sha")
        return sha

    d.remote_sha256 = flaky_sha
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "ERROR" in r["msg"] and "rolled back" in r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"
    assert d.box["/d/geo.dat"] == b"OLD_GEO"


def test_apply_mirror_restart_and_verify():
    sha = ugf.sha256_bytes(b"FRESH")
    t = {"name": "LAN-MIRROR", "kind": "docker-updater", "ssh": {"host": "m", "port": 20202, "user": "testuser"},
         "container": "geo-updater", "mirror": "http://m:33133"}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": sha}, "geosite.dat": {"path": "/g/geosite.dat", "sha": sha}}
    class MD(FakeDeps):
        def wait_mirror(self, mirror, golden_, timeout, get=None, sleep=None):
            return timeout != 5
    d = MD()
    r = ugf.apply_mirror(t, golden, d)
    assert r["ok"], r["msg"]
    assert any("docker restart geo-updater" in c for c, _ in d.exec_log)


def test_apply_mirror_honors_mirror_timeout():
    # Regression: mirror_timeout from config must reach wait_mirror.
    t = {"name": "LAN-MIRROR", "kind": "docker-updater", "ssh": {"host": "m", "port": 20202, "user": "testuser"},
         "container": "geo-updater", "mirror": "http://m:33133"}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": "a"}, "geosite.dat": {"path": "/g/geosite.dat", "sha": "b"}}
    seen = {}
    class MD(FakeDeps):
        def wait_mirror(self, mirror, golden_, timeout, get=None, sleep=None):
            seen["timeout"] = timeout
            return timeout != 5
    d = MD()
    ugf.apply_mirror(t, golden, d, mirror_timeout=120)
    assert seen["timeout"] == 120


def test_apply_mirror_skips_when_already_golden():
    sha = ugf.sha256_bytes(b"FRESH")
    t = {"name": "LAN-MIRROR", "kind": "docker-updater", "ssh": {"host": "m", "port": 20202, "user": "testuser"},
         "container": "geo-updater", "mirror": "http://m:33133"}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": sha}, "geosite.dat": {"path": "/g/geosite.dat", "sha": sha}}
    class MD(FakeDeps):
        def wait_mirror(self, mirror, golden_, timeout, get=None, sleep=None):
            return True
    d = MD()
    r = ugf.apply_mirror(t, golden, d)
    assert r["ok"], r["msg"]
    assert "mirror sha match" in r["msg"]
    assert d.exec_log == []


def test_format_summary_counts():
    res = [{"name": "MSK", "ok": True}, {"name": "SPB", "ok": False}]
    s = ugf.format_summary(res)
    assert "FAIL 1/2" in s and "SPB" in s


def test_format_summary_full_success():
    res = [{"name": "MSK", "ok": True}, {"name": "SPB", "ok": True}]
    s = ugf.format_summary(res)
    assert "OK 2/2" in s
    assert ": " not in s


def test_render_plan_lists_targets():
    targets = [
        {"name": "MSK", "kind": "xui"},
        {"name": "ROUTER", "kind": "router"},
        {"name": "VM-ROUTER", "kind": "router", "restart_cmd": "sudo -n systemctl restart xray"},
    ]
    golden = {"geoip.dat": {"sha": "a" * 16}, "geosite.dat": {"sha": "b" * 16}}
    plan = ugf.render_plan(targets, golden)
    assert "MSK" in plan and "ROUTER" in plan and "geoip.dat" in plan
    assert "xkeen -restart" in plan and "sudo -n systemctl restart xray" in plan


def test_apply_router_nonroot_custom_restart_and_rollback(tmp_path):
    t = {
        "name": "VM-ROUTER",
        "kind": "router",
        "ssh": {"host": "192.0.2.1", "port": 22, "user": "router"},
        "geo_dir": "/usr/local/share/xray",
        "sudo_password": "PW",
        "restart_cmd": "sudo -n systemctl restart xray",
    }
    golden = {
        "geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
        "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")},
    }
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)

    # Happy path: non-root apply uses sudo -S and custom restart_cmd
    d = FakeDeps()
    d.box = {"/usr/local/share/xray/ip.dat": b"OLD_IP", "/usr/local/share/xray/geo.dat": b"OLD_GEO"}
    r = ugf.apply_router(t, golden, force=False, deps=d)
    assert r["ok"], r["msg"]
    assert d.box["/usr/local/share/xray/ip.dat"] == b"NEW_IP"
    assert any(cmd.startswith("sudo -S") and sd == "PW" for cmd, sd in d.exec_log)
    assert any(cmd == "sudo -n systemctl restart xray" for cmd, _ in d.exec_log)

    # Rollback path: xray down after restart restores via sudo -S and re-runs custom restart_cmd
    d2 = FakeDeps()
    d2.box = {"/usr/local/share/xray/ip.dat": b"OLD_IP", "/usr/local/share/xray/geo.dat": b"OLD_GEO"}
    d2.xray_alive_seq = [False, True]
    r2 = ugf.apply_router(t, golden, force=False, deps=d2)
    assert r2["ok"] is False and "rolled back (verified)" in r2["msg"]
    assert d2.box["/usr/local/share/xray/ip.dat"] == b"OLD_IP"
    restore_cmds = [(c, sd) for c, sd in d2.exec_log if re.search(r"mv -f \S+\.bak\b", c)]
    assert restore_cmds and all(c.startswith("sudo -S") and sd == "PW" for c, sd in restore_cmds)
    assert sum(1 for cmd, _ in d2.exec_log if cmd == "sudo -n systemctl restart xray") == 2


def test_apply_xui_retry_does_not_skip_pending_reload(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "sudo_password": "PW", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.restart_ok = False
    r1 = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r1["ok"] is False and r1.get("needs_reload") is True
    # Next run: files on disk match golden SHA, but force_reload=True forces restart!
    d.restart_ok = True
    d.exec_log.clear()
    r2 = ugf.apply_xui(t, golden, force=False, deps=d, force_reload=True)
    assert r2["ok"] is True and "pending reload completed" in r2["msg"]
    assert any("pgrep" in c for c, _ in d.exec_log)


def test_pending_reload_state_roundtrip(tmp_path):
    sf = str(tmp_path / "pending.json")
    assert ugf.load_pending_reloads(sf) == set()
    ugf.save_pending_reloads(sf, {"BEGET", "ROUTER"})
    assert ugf.load_pending_reloads(sf) == {"BEGET", "ROUTER"}
    ugf.save_pending_reloads(sf, set())
    assert ugf.load_pending_reloads(sf) == set()


def test_apply_xui_nonroot_nopasswd_uses_sudo_n(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "b", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"], r["msg"]
    assert d.box["/d/ip.dat"] == b"NEW_IP"
    assert any(cmd.startswith("sudo -n sh -c") and sd is None for cmd, sd in d.exec_log)


def test_apply_xui_nonzero_rc_fails_even_when_post_sha_matches(tmp_path):
    # Regression: chmod/chown failure after mv leaves post_sha == gsha with rc!=0; must FAIL and roll back.
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    real_exec = d.ssh_exec

    def chown_fails(client, cmd, stdin_data=None):
        rc, out, err = real_exec(client, cmd, stdin_data=stdin_data)
        if cmd.startswith("sudo -n sh -c") and not re.search(r"mv -f \S+\.bak\b", cmd):
            return 1, out, "chown: Operation not permitted"
        return rc, out, err

    d.ssh_exec = chown_fails
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "chown: Operation not permitted" in r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"


def test_apply_xui_persists_pending_reload_before_first_write(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    events = []
    real_exec = d.ssh_exec

    def trace_exec(client, cmd, stdin_data=None):
        if "mv -f" in cmd:
            events.append("write")
        return real_exec(client, cmd, stdin_data=stdin_data)

    d.ssh_exec = trace_exec
    r = ugf.apply_xui(t, golden, force=False, deps=d, on_before_write=lambda: events.append("armed"))
    assert r["ok"] is True
    assert events[0] == "armed" and "write" in events[1:]


def test_apply_xui_reports_rollback_failed_when_restore_or_xray_fails(tmp_path):
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.xray_alive = False
    d.restore_rc = 1
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "ROLLBACK FAILED" in r["msg"]
    assert r.get("rollback_verified") is False
    assert r.get("needs_reload") is True


def test_empty_applied_retry_never_claims_rollback_verified():
    # Regression: force_reload=True when SHA already matches (applied == {}) and xray fails
    # must NOT report rollback_verified=True or drop pending reload.
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": ugf.sha256_bytes(b"OLD_IP")},
              "geosite.dat": {"path": "/g/geosite.dat", "sha": ugf.sha256_bytes(b"OLD_GEO")}}
    d = FakeDeps()
    d.xray_alive_seq = [False, True]
    r = ugf.apply_xui(t, golden, force=False, deps=d, force_reload=True)
    assert r["ok"] is False
    assert r.get("rollback_verified") is False
    assert r.get("needs_reload") is True
    assert "no files written this run to roll back" in r["msg"]


def test_post_check_xray_uses_exact_comm_not_pgrep_f():
    d = FakeDeps()
    assert ugf._post_check_xray(d, "CLIENT") is True
    cmd = d.exec_log[-1][0]
    assert "pgrep -x" in cmd and "pgrep -f" not in cmd


def test_load_pending_reloads_raises_on_corrupt_file(tmp_path):
    import pytest
    bad = tmp_path / "pending.json"
    bad.write_text("")  # empty/corrupt file must not silently become set()
    with pytest.raises(ugf.UpdateError):
        ugf.load_pending_reloads(str(bad))
    assert bad.read_text() == ""  # original file preserved untouched


def test_equal_sha_repairs_drifted_owner_mode():
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": "/g/geoip.dat", "sha": ugf.sha256_bytes(b"OLD_IP")},
              "geosite.dat": {"path": "/g/geosite.dat", "sha": ugf.sha256_bytes(b"OLD_GEO")}}
    d = FakeDeps()
    d.file_meta["/d/ip.dat"] = "1000:1000 600"
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is True
    assert d.file_meta["/d/ip.dat"] == "0:0 644"
    assert any("chown root:root" in c and "chmod 0644" in c for c, _ in d.exec_log)


def test_apply_router_sync_cmd_delegates_and_verifies():
    t = {
        "name": "ROUTER",
        "kind": "router",
        "ssh": {"host": "192.0.2.1", "port": 22, "user": "testuser"},
        "geo_dir": "/usr/local/share/xray",
        "sync_cmd": "sudo -n systemctl start xray-geo-sync.service",
    }
    golden = {
        "geoip.dat": {"path": "/g/geoip.dat", "sha": ugf.sha256_bytes(b"NEW_IP")},
        "geosite.dat": {"path": "/g/geosite.dat", "sha": ugf.sha256_bytes(b"NEW_GEO")},
    }
    d = FakeDeps()
    d.box = {"/usr/local/share/xray/ip.dat": b"OLD_IP", "/usr/local/share/xray/geo.dat": b"OLD_GEO"}
    d.sync_writes = {"/usr/local/share/xray/ip.dat": b"NEW_IP", "/usr/local/share/xray/geo.dat": b"NEW_GEO"}
    armed = []
    r = ugf.apply_router(t, golden, force=False, deps=d, on_before_write=lambda: armed.append("armed"))
    assert r["ok"] is True, r["msg"]
    assert armed == ["armed"]  # pending-reload armed before sync mutates
    assert any(c == "sudo -n systemctl start xray-geo-sync.service" for c, _ in d.exec_log)
    assert not any("mv -f" in c for c, _ in d.exec_log)  # no direct remote mv from pusher
    # Failure case: sync_cmd fails -> ok=False, needs_reload=True
    d2 = FakeDeps()
    d2.box = {"/usr/local/share/xray/ip.dat": b"OLD_IP", "/usr/local/share/xray/geo.dat": b"OLD_GEO"}
    d2.sync_rc = 1
    r2 = ugf.apply_router(t, golden, force=False, deps=d2)
    assert r2["ok"] is False and r2.get("needs_reload") is True


def test_apply_router_sync_cmd_post_check_exception_keeps_pending_reload():
    # Regression: sync_cmd writes golden pair then pgrep SSH timeout must soft-fail
    # with needs_reload=True. Without that, the next run SHA-matches and skips forever
    # while xray can remain down (applied[] stays empty on the sync path).
    t = {
        "name": "ROUTER",
        "kind": "router",
        "ssh": {"host": "192.168.1.1", "port": 22, "user": "ginseng"},
        "geo_dir": "/usr/local/share/xray",
        "sync_cmd": "sudo -n systemctl start xray-geo-sync.service",
    }
    golden = {
        "geoip.dat": {"path": "/g/geoip.dat", "sha": ugf.sha256_bytes(b"NEW_IP")},
        "geosite.dat": {"path": "/g/geosite.dat", "sha": ugf.sha256_bytes(b"NEW_GEO")},
    }
    d = FakeDeps()
    d.box = {"/usr/local/share/xray/ip.dat": b"OLD_IP", "/usr/local/share/xray/geo.dat": b"OLD_GEO"}
    d.sync_writes = {"/usr/local/share/xray/ip.dat": b"NEW_IP", "/usr/local/share/xray/geo.dat": b"NEW_GEO"}
    armed = []
    real_exec = d.ssh_exec

    def flaky_exec(client, cmd, stdin_data=None):
        if "pgrep" in cmd:
            raise ugf.UpdateError("ssh_exec timed out after 60s: pgrep")
        return real_exec(client, cmd, stdin_data=stdin_data)

    d.ssh_exec = flaky_exec
    r = ugf.apply_router(t, golden, force=False, deps=d, on_before_write=lambda: armed.append("armed"))
    assert r["ok"] is False
    assert "post-check failed" in r["msg"]
    assert "health unknown" in r["msg"]
    assert r.get("needs_reload") is True
    assert armed == ["armed"]
    assert d.box["/usr/local/share/xray/ip.dat"] == b"NEW_IP"
    assert d.box["/usr/local/share/xray/geo.dat"] == b"NEW_GEO"

    # force_reload (as main does when pending) must re-run sync even though SHA matches
    d3 = FakeDeps()
    d3.box = {"/usr/local/share/xray/ip.dat": b"NEW_IP", "/usr/local/share/xray/geo.dat": b"NEW_GEO"}
    d3.xray_alive = False
    r3 = ugf.apply_router(t, golden, force=False, deps=d3, force_reload=True)
    assert r3["ok"] is False
    assert r3.get("needs_reload") is True
    assert any("xray-geo-sync" in c for c, _ in d3.exec_log)
    assert "xray down after" in r3["msg"]


def test_ensure_owner_mode_rejects_empty_stat_and_rechecks_after_repair():
    d = FakeDeps()
    d.file_meta["/d/ip.dat"] = ""
    with pytest.raises(ugf.UpdateError, match="empty stat output"):
        ugf._ensure_owner_mode("CLIENT", d, "/d/ip.dat", user="seedmon")

    # Drift repair succeeds and re-verifies stat
    d2 = FakeDeps()
    d2.file_meta["/d/ip.dat"] = "1000:1000 600"
    ugf._ensure_owner_mode("CLIENT", d2, "/d/ip.dat", user="seedmon")
    assert d2.file_meta["/d/ip.dat"] == "0:0 644"
    stat_calls = [c for c, _ in d2.exec_log if c.startswith("stat -c")]
    assert len(stat_calls) == 2


def test_rollback_rejects_missing_prior_digest(tmp_path):
    t = {"name": "MSK", "kind": "xui", "ssh": {"host": "h", "port": 22, "user": "root"},
         "geo_dir": "/d", "panel": {"base": "https://h:8443/p", "token": "t"}}
    golden = {}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        p = tmp_path / rel
        p.write_bytes(b)
        golden[rel] = {"path": str(p), "sha": ugf.sha256_bytes(b)}
    d = FakeDeps()
    # Missing pre-existing files (pre_sha=None) must never yield rollback_verified=True
    d.box = {"/d/ip.dat.bak": b"STALE", "/d/geo.dat.bak": b"STALE"}
    d.xray_alive_seq = [False, True]
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert r.get("rollback_verified") is False
    assert r.get("needs_reload") is True
    assert "missing prior SHA256" in r["msg"]


def test_post_install_checks_owner_mode_and_fails_on_bad_stat(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "root"}, "geo_dir": "/d", "panel": {"base": "https://p.example", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is True
    stat_cmds = [c for c, _ in d.exec_log if c.startswith("stat -c")]
    assert len(stat_cmds) == 2, stat_cmds


def test_partial_rollback_rechecks_skipped_companion(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "root"}, "geo_dir": "/d", "panel": {"base": "https://p.example", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"OLD_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"OLD_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.xray_alive_seq = [False, True]
    reads = {"/d/ip.dat": 0}
    orig_rsha = d.remote_sha256
    def counting_rsha(client, path):
        if path == "/d/ip.dat":
            reads[path] += 1
        return orig_rsha(client, path)
    d.remote_sha256 = counting_rsha
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False and r.get("rollback_verified") is True
    assert reads["/d/ip.dat"] >= 2, reads


def test_no_restart_arms_pending_for_next_run(tmp_path):
    t = {"name": "SPB", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "root"}, "geo_dir": "/d", "panel": {"base": "https://p.example", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    armed = []
    r = ugf.apply_xui(t, golden, force=False, deps=d, no_restart=True, on_before_write=lambda: armed.append(True))
    assert r["ok"] is True and armed == [True] and r.get("needs_reload") is True


def test_remote_sha256_rejects_nonzero_rc_and_garbage():
    from unittest.mock import patch
    with patch.object(ugf, "ssh_exec", return_value=(1, "unavailable", "")):
        assert ugf.remote_sha256(object(), "/d/ip.dat") is None
    with patch.object(ugf, "ssh_exec", return_value=(0, "not-a-sha", "")):
        assert ugf.remote_sha256(object(), "/d/ip.dat") is None
    good = "a" * 64
    with patch.object(ugf, "ssh_exec", return_value=(0, f"{good}  /d/ip.dat\n", "")):
        assert ugf.remote_sha256(object(), "/d/ip.dat") == good


def test_save_pending_reloads_fsyncs_file_and_dir(tmp_path):
    from unittest.mock import patch
    sf = tmp_path / "pending.json"
    fsync_calls = []
    orig_fsync = ugf.os.fsync
    def spy_fsync(fd):
        fsync_calls.append(fd)
        return orig_fsync(fd)
    with patch.object(ugf.os, "fsync", side_effect=spy_fsync):
        ugf.save_pending_reloads(str(sf), {"FIN", "EST"})
    assert len(fsync_calls) >= 2, fsync_calls
    assert ugf.load_pending_reloads(str(sf)) == {"EST", "FIN"}


def test_post_check_xray_detects_pid_change():
    d = FakeDeps()
    assert ugf._post_check_xray(d, "CLIENT", pre_pids={"1234"}) is False
    d._xray_pid = 1235
    assert ugf._post_check_xray(d, "CLIENT", pre_pids={"1234"}) is True


def test_apply_xui_stale_pid_triggers_ssh_fallback_and_succeeds(tmp_path):
    t = {"name": "LV-1", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "https://relay1.invalid:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.panel_restart_pid_stuck = True
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is True, r["msg"]
    assert "ssh fallback after stale PID" in r["msg"]
    assert not r.get("needs_reload")
    assert any("systemctl restart x-ui" in c for c, _ in d.exec_log)


def test_apply_xui_stale_pid_after_both_restarts_keeps_pending_reload(tmp_path):
    t = {"name": "LV-1", "kind": "xui", "ssh": {"host": "h", "port": 53908, "user": "seedmon"},
         "geo_dir": "/d", "panel": {"base": "https://relay1.invalid:8443/p", "token": "t"}}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.panel_restart_pid_stuck = True
    d.ssh_restart_pid_stuck = True
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert r.get("needs_reload") is True
    assert "PID unchanged" in r["msg"]
    assert d.box["/d/ip.dat"] == b"NEW_IP"  # healthy files preserved, not rolled back
    assert any("systemctl restart x-ui" in c for c, _ in d.exec_log)


def test_apply_router_stale_pid_keeps_pending_reload(tmp_path):
    t = {"name": "ROUTER", "kind": "router", "ssh": {"host": "r", "port": 22, "user": "root"},
         "geo_dir": "/opt/etc/xray/dat"}
    golden = {"geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
              "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")}}
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    d = FakeDeps()
    d.box = {"/opt/etc/xray/dat/ip.dat": b"OLD_IP", "/opt/etc/xray/dat/geo.dat": b"OLD_GEO"}
    d.router_restart_pid_stuck = True
    r = ugf.apply_router(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert r.get("needs_reload") is True
    assert "PID unchanged" in r["msg"]
    assert d.box["/opt/etc/xray/dat/ip.dat"] == b"NEW_IP"


def test_validate_target_rejects_whitespace_panel_hosts():
    for host in ["", "   ", "a b.invalid", "node\t.invalid"]:
        t = {
            "name": "TEST",
            "kind": "xui",
            "geo_dir": "/d",
            "ssh": {"host": "node.invalid", "port": 22, "user": "root"},
            "panel": {"base": f"https://{host}:8443", "token": "t"},
        }
        with pytest.raises(ugf.UpdateError):
            ugf.validate_target(t)


def test_apply_xui_precheck_pgrep_rc2_keeps_pending_reload(tmp_path):
    t = {
        "name": "TEST",
        "kind": "xui",
        "geo_dir": "/d",
        "ssh": {"host": "node.invalid", "port": 22, "user": "root"},
        "panel": {"base": "https://node.invalid:8443", "token": "t"},
    }
    golden = {
        "geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"OLD_IP")},
        "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"OLD_GEO")},
    }
    for pre_out in ("4242\n", ""):
        seen = []
        d = FakeDeps()
        orig_exec = d.ssh_exec
        def fake_exec(client, cmd, stdin_data=None, _pre_out=pre_out, _seen=seen, _orig=orig_exec):
            if "pgrep" in cmd:
                _seen.append(1)
                return (2, _pre_out, "read failure") if len(_seen) == 1 else (0, "4242\n", "")
            return _orig(client, cmd, stdin_data=stdin_data)
        d.ssh_exec = fake_exec
        r = ugf.apply_xui(t, golden, force=False, deps=d, force_reload=True)
        assert r["ok"] is False, r
        assert r.get("needs_reload") is True, r
        assert "pre-restart xray PID read failed" in r["msg"], r


def test_apply_xui_rollback_not_verified_when_second_pre_sha_missing(tmp_path):
    t = {
        "name": "TEST",
        "kind": "xui",
        "geo_dir": "/d",
        "ssh": {"host": "node.invalid", "port": 22, "user": "root"},
        "panel": {"base": "https://node.invalid:8443", "token": "t"},
    }
    golden = {
        "geoip.dat": {"path": str(tmp_path / "geoip.dat"), "sha": ugf.sha256_bytes(b"NEW_IP")},
        "geosite.dat": {"path": str(tmp_path / "geosite.dat"), "sha": ugf.sha256_bytes(b"NEW_GEO")},
    }
    for rel, b in [("geoip.dat", b"NEW_IP"), ("geosite.dat", b"NEW_GEO")]:
        (tmp_path / rel).write_bytes(b)
    # Case A: second initial remote_sha256 raises -> aborts BEFORE mutating ip.dat
    d = FakeDeps()
    orig_sha = d.remote_sha256
    def flaky_sha(client, path):
        if path.endswith("/geo.dat"):
            raise OSError("second read failed")
        return orig_sha(client, path)
    d.remote_sha256 = flaky_sha
    r = ugf.apply_xui(t, golden, force=False, deps=d)
    assert r["ok"] is False
    assert "rolled back (verified)" not in r["msg"], r["msg"]
    assert d.box["/d/ip.dat"] == b"OLD_IP"

    # Case B: _rollback_applied with incomplete pre_shas (missing geo.dat key) must NOT verify
    d2 = FakeDeps()
    d2.box["/d/ip.dat.bak"] = b"OLD_IP"
    d2.box["/d/ip.dat"] = b"NEW_IP"
    ok_rb, err_rb = ugf._rollback_applied(
        "CLIENT", d2, "/d",
        applied={"ip.dat": ugf.sha256_bytes(b"NEW_IP")},
        pre_shas={"ip.dat": ugf.sha256_bytes(b"OLD_IP")},
    )
    assert ok_rb is False
    assert "geo.dat" in err_rb and "missing prior SHA256" in err_rb


def test_no_live_panel_hosts_in_repo():
    root = Path(__file__).resolve().parents[1]
    pat = re.compile(r"(?:beget|timeweb|est-panel|lv1-panel|fin-panel)\.zyulkov\.ru|zyulkov\.ru", re.I)
    hits = []
    for sub in ("tests", "scripts", ".github"):
        p = root / sub
        if not p.exists():
            continue
        for f in p.rglob("*"):
            if f.is_file() and f.suffix in (".py", ".yml", ".yaml", ".sh", ".md", ".json"):
                txt = f.read_text(errors="replace")
                if pat.search(txt):
                    hits.append(str(f.relative_to(root)))
    main_go = root / "main.go"
    if main_go.exists() and pat.search(main_go.read_text(errors="replace")):
        hits.append("main.go")
    assert hits == [], f"live domain found in public repo files: {hits}"
