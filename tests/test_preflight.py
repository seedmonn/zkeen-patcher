import os, tempfile, pytest
import update_geofiles as ugf

def _fake_fetch(table):
    def f(url):
        return table[url]
    return f

def test_download_release_ok():
    d = tempfile.mkdtemp()
    urls = {"geoip.dat": "U1", "geosite.dat": "U2"}
    table = {"U1": (b"x" * 20000, 200), "U2": (b"y" * 15000, 200)}
    g = ugf.download_release(urls, d, 10240, _fake_fetch(table))
    assert g["geoip.dat"]["sha"] == ugf.sha256_bytes(b"x" * 20000)
    assert g["geoip.dat"]["size"] == 20000
    assert os.path.exists(os.path.join(d, "geosite.dat"))

def test_download_release_rejects_small():
    with pytest.raises(ugf.UpdateError):
        ugf.download_release({"geoip.dat": "U"}, tempfile.mkdtemp(), 10240,
                             _fake_fetch({"U": (b"tiny", 200)}))

def test_download_release_rejects_non200():
    with pytest.raises(ugf.UpdateError):
        ugf.download_release({"geoip.dat": "U"}, tempfile.mkdtemp(), 1,
                             _fake_fetch({"U": (b"x" * 50000, 404)}))


def test_download_release_verifies_expected_sha():
    data = b"x" * 20000
    good_sha = ugf.sha256_bytes(data)
    g = ugf.download_release({"geoip.dat": "U"}, tempfile.mkdtemp(), 10240,
                             _fake_fetch({"U": (data, 200)}),
                             expected_shas={"geoip.dat": good_sha})
    assert g["geoip.dat"]["sha"] == good_sha
    with pytest.raises(ugf.UpdateError, match="SHA256 mismatch"):
        ugf.download_release({"geoip.dat": "U"}, tempfile.mkdtemp(), 10240,
                             _fake_fetch({"U": (data, 200)}),
                             expected_shas={"geoip.dat": "0" * 64})


def test_resolve_release_assets_pins_tag_and_shas():
    import json
    ip_sha = "a" * 64
    geo_sha = "b" * 64
    meta = {
        "tag_name": "20261209-120000",
        "assets": [
            {"name": "geoip.dat", "browser_download_url": "https://ex/20261209-120000/geoip.dat", "digest": f"sha256:{ip_sha}"},
            {"name": "geosite.dat", "browser_download_url": "https://ex/20261209-120000/geosite.dat", "digest": f"sha256:{geo_sha}"},
        ],
    }
    tag, urls, shas = ugf.resolve_release_assets(
        "https://api/latest",
        _fake_fetch({"https://api/latest": (json.dumps(meta).encode(), 200)}),
    )
    assert tag == "20261209-120000"
    assert urls["geoip.dat"].endswith("/20261209-120000/geoip.dat")
    assert urls["geosite.dat"].endswith("/20261209-120000/geosite.dat")
    assert shas == {"geoip.dat": ip_sha, "geosite.dat": geo_sha}


def test_resolve_release_assets_falls_back_to_sha256sums():
    import json
    ip_sha = "c" * 64
    geo_sha = "d" * 64
    meta = {
        "tag_name": "20261209-120000",
        "assets": [
            {"name": "geoip.dat", "browser_download_url": "https://ex/geoip.dat"},
            {"name": "geosite.dat", "browser_download_url": "https://ex/geosite.dat"},
            {"name": "SHA256SUMS", "browser_download_url": "https://ex/SHA256SUMS"},
        ],
    }
    sums = f"{geo_sha}  geosite.dat\n{ip_sha}  geoip.dat\n".encode()
    tag, urls, shas = ugf.resolve_release_assets(
        "https://api/latest",
        _fake_fetch({
            "https://api/latest": (json.dumps(meta).encode(), 200),
            "https://ex/SHA256SUMS": (sums, 200),
        }),
    )
    assert shas == {"geoip.dat": ip_sha, "geosite.dat": geo_sha}
