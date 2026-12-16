"""provisioner_generator.py builds the single-file firmware from the
sources and stamps the commit."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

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


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_the_committed_outputs_are_built_from_the_committed_sources():
    """Each output is stamped with the commit it was built from. When that
    is the last commit to change a source, the outputs must be exactly what
    the generator builds from those sources. When a later commit changed a
    source, it must be HEAD: the commit regenerating the outputs comes
    next, and no other commit goes between."""
    outputs = ["provisioner.py", *gen.OUTPUTS.values()]
    if _git("status", "--porcelain", "--", *gen.FIRMWARE_SOURCES, *outputs):
        pytest.skip("firmware sources or outputs have uncommitted edits")
    match = re.search(
        r'^FIRMWARE_COMMIT = "([0-9a-f]{40})"$',
        (REPO / "btu_meter/async_btu_main_no_net.py").read_text(),
        flags=re.M,
    )
    assert match, "the outputs carry no FIRMWARE_COMMIT stamp"
    stamp = match.group(1)
    last_source_change = _git("log", "-1", "--format=%H", "--", *gen.FIRMWARE_SOURCES)
    if stamp != last_source_change:
        assert last_source_change == _git("rev-parse", "HEAD"), (
            f"the outputs are stamped {stamp[:7]} but the sources last changed at "
            f"{last_source_change[:7]}: run `python provisioner_generator.py` and "
            "commit its outputs"
        )
        return
    sources = {path: (REPO / path).read_text() for path in gen.FIRMWARE_SOURCES}
    built = gen.build(stamp, sources)
    for path in outputs:
        assert (REPO / path).read_text() == built[path], (
            f"{path} differs from what the generator builds from {stamp[:7]}"
        )
