"""provisioner_generator.py builds the single-file firmware from the
sources and stamps the commit."""

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import provisioner_generator as gen  # noqa: E402


def test_inline_net_folds_net_py_in():
    net_py = (REPO / "net.py").read_text()
    for main_path in gen.OUTPUTS:
        out = gen.inline_net((REPO / main_path).read_text(), net_py)
        assert "\nimport net\n" not in out
        code_lines = [
            line for line in out.splitlines() if not line.lstrip().startswith("#")
        ]
        assert not re.search(r"\bnet\.", "\n".join(code_lines))
        assert "class HttpClient" in out
        assert ("class AsyncBtuMeter" in out) or ("class TankModule3" in out)
        compile(out, main_path, "exec")


def test_stamp_sets_the_commit_once():
    commit = "9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081-dirty"
    for main_path in gen.OUTPUTS:
        stamped = gen.stamp((REPO / main_path).read_text(), commit)
        assert stamped.count(f'FIRMWARE_COMMIT = "{commit}"') == 1
        assert '"unstamped"' not in stamped


def test_firmware_commit_matches_the_format():
    assert re.fullmatch(r"[0-9a-f]{40}(-dirty)?", gen.firmware_commit())


def test_every_output_compiles_and_the_provisioner_writes_the_sources_back():
    sources = {path: (REPO / path).read_text() for path in gen.FIRMWARE_SOURCES}
    commit = "9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081"
    outputs = gen.build(commit, sources)
    assert set(outputs) == {"provisioner.py", *gen.OUTPUTS.values()}
    for path, text in outputs.items():
        compile(text, path, "exec")
    namespace: dict = {}
    provisioner = outputs["provisioner.py"].split(
        "# *************************\n# 2/3 - APP_CONFIG PROVISION"
    )[0]
    body = provisioner.split(
        "# 1/3 - MAIN.PY PROVISION\n# *************************\n"
    )[1]
    exec(compile(body, "provisioner-writers", "exec"), namespace)  # noqa: S102
    written = namespace["write_net_py"].__code__.co_consts
    assert any(
        isinstance(c, str) and c.strip() == sources["net.py"].strip() for c in written
    )
