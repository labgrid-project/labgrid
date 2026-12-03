import json

import attr
import pytest

from labgrid import target_factory
from labgrid.driver import AlifSEToolsDriver, ExecutionError
from labgrid.resource.common import ManagedResource

PART = "AE822FA0E5597LS0"


@target_factory.reg_resource
@attr.s(eq=False)
class MockSEUART(ManagedResource):
    devnode = attr.ib(default="/dev/ttyACM4")

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.avail = True


def _tool(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def setools(tmp_path):
    root = tmp_path / "setools"
    log = tmp_path / "log"
    (root / "utils").mkdir(parents=True)
    (root / "build" / "config").mkdir(parents=True)
    (root / "build" / "images").mkdir(parents=True)
    (root / "build" / "images" / "m55_stub_hp.bin").write_text("stub")
    (root / "utils" / "global-cfg.db").write_text(json.dumps({"DEVICE": {"Part#": f"E8 ({PART}) - 5.5 MRAM"}}))
    (root / "alif").mkdir()
    (root / "isp_config_data.cfg").write_text("comport /dev/ttyUSB0\n")
    _tool(
        root / "tools-config",
        f'cat isp_config_data.cfg >> {log}\nread choice\necho "menu $choice" >> {log}\n'
        f"echo '[INFO] Device connected'\necho '[INFO] Target part# {PART}'\n",
    )
    _tool(
        root / "app-gen-toc",
        f'echo "gen-toc $*" >> {log}\nls build/config build/images >> {log}\ntouch build/AppTocPackage.bin\n',
    )
    _tool(
        root / "app-write-mram",
        f'echo "write-mram $*" >> {log}\nfor f in *; do [ -L "$f" ] && echo "linked $f" >> {log}; done\ntrue\n',
    )
    return root, log


@pytest.fixture
def images(tmp_path):
    d = tmp_path / "images"
    d.mkdir()
    atoc = {
        "DEVICE": {"binary": "se-device-config.json"},
        "BL32": {"binary": "bl32.bin", "mramAddress": "0x80002000"},
        "HP_APP": {"binary": "m55_stub_hp.bin"},
    }
    (d / "atoc.json").write_text(json.dumps(atoc))
    (d / "se-device-config.json").write_text(json.dumps({"metadata": {"device": PART}}))
    (d / "bl32.bin").write_bytes(b"\0" * 32)
    return d


@pytest.fixture
def driver(target, mocker, setools, tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    mocker.patch.dict(AlifSEToolsDriver.bindings, {"port": {"MockSEUART"}})
    r = MockSEUART(target, name=None)
    target.activate(r)
    d = AlifSEToolsDriver(target, name=None, setools=str(setools[0]))
    target.activate(d)
    return d


@pytest.mark.parametrize("arg", ["", "atoc.json"])
def test_load(driver, setools, images, tmp_path, caplog, arg):
    root, log = setools
    (images / "extra.bin").write_bytes(b"\0" * 16)

    driver.load(str(images / arg))

    out = log.read_text()
    assert "comport /dev/ttyACM4" in out
    assert "menu 5" in out
    assert "gen-toc -f build/config/atoc.json" in out
    assert "write-mram -c /dev/ttyACM4 -p" in out
    for name in ("se-device-config.json", "bl32.bin", "m55_stub_hp.bin", "extra.bin"):
        assert name in out
    assert list((tmp_path / "tmp").iterdir()) == []

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["m55_stub_hp.bin is not in the image directory, using the one from SETOOLS"]


def test_load_leaves_setools_alone(driver, setools, images):
    root, log = setools
    before = sorted(p.relative_to(root) for p in root.rglob("*"))

    driver.load(str(images))

    linked = {line.split()[1] for line in log.read_text().splitlines() if line.startswith("linked ")}
    assert linked == {"alif", "app-gen-toc", "app-write-mram", "tools-config"}
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    assert (root / "isp_config_data.cfg").read_text() == "comport /dev/ttyUSB0\n"


def test_load_missing_reference(driver, setools, images):
    _, log = setools
    (images / "bl32.bin").unlink()

    with pytest.raises(ExecutionError, match="bl32.bin"):
        driver.load(str(images))
    assert "gen-toc" not in log.read_text()


def test_load_part_mismatch(driver, setools, images):
    _, log = setools
    (images / "se-device-config.json").write_text(json.dumps({"metadata": {"device": "AE722F80F55D5XX"}}))

    with pytest.raises(ExecutionError, match="images are for AE722F80F55D5XX"):
        driver.load(str(images))
    assert "gen-toc" not in log.read_text()


@pytest.mark.parametrize("status", [0, 1])
def test_load_no_answer(driver, setools, images, tmp_path, status):
    root, log = setools
    _tool(root / "tools-config", f"echo 'Enter port name:'\nexit {status}\n")

    with pytest.raises(ExecutionError, match="no answer"):
        driver.load(str(images))
    assert not log.exists()
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("binary", ["../bl32.bin", "sub/bl32.bin"])
def test_image_set_rejects_paths(images, binary):
    (images / "atoc.json").write_text(json.dumps({"BL32": {"binary": binary}}))

    with pytest.raises(ValueError):
        AlifSEToolsDriver._image_set(str(images))


def test_load_keeps_names_of_symlinks(driver, setools, images, tmp_path):
    _, log = setools
    real = tmp_path / "real"
    real.mkdir()
    (images / "bl32.bin").rename(real / "bl32-v1.2.bin")
    (images / "bl32.bin").symlink_to(real / "bl32-v1.2.bin")
    (images / "atoc.json").rename(real / "atoc-release.json")
    (images / "atoc.json").symlink_to(real / "atoc-release.json")

    driver.load(str(images))

    out = log.read_text()
    assert "gen-toc -f build/config/atoc.json" in out
    assert "bl32.bin" in out.split()
    assert "bl32-v1.2.bin" not in out
    assert "atoc-release.json" not in out


def test_wait_sets_port_timeout(target, mocker, setools):
    mocker.patch.dict(AlifSEToolsDriver.bindings, {"port": {"MockSEUART"}})
    r = MockSEUART(target, name=None)
    AlifSEToolsDriver(target, name=None, setools=str(setools[0]), wait=15)

    assert r.timeout == 15.0


def test_load_passes_extra_args(driver, setools, images):
    _, log = setools
    driver.gen_toc_args = ["-m", "ospi1:32"]
    driver.write_args = ["-s"]

    driver.load(str(images))

    out = log.read_text()
    assert "gen-toc -f build/config/atoc.json -m ospi1:32" in out
    assert "write-mram -c /dev/ttyACM4 -p -s" in out
