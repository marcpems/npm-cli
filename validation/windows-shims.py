"""Public, synthetic Windows npm workload. No private fixtures or trace inputs."""
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "validation-output"
BASE = "b317f16c80df02ea3628cfa77170d5ae9b59720c"
HEAD = "d59029f67ec3dbb40a1e86e6bd218064a1c98e33"
ROWS = []
SEQUENCE = 0


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


paths = git("diff", "--name-only", BASE, HEAD, "--", "bin", "lib",
            "workspaces/config/lib").decode().splitlines()
sources = {}
for name, revision in (("baseline", BASE), ("candidate", HEAD)):
    sources[name] = {}
    for path in paths:
        result = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=ROOT,
                                capture_output=True)
        sources[name][path] = result.stdout if result.returncode == 0 else None


def select(name):
    for relative, content in sources[name].items():
        path = ROOT / relative
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)
    for stem in ("npm", "npx"):
        for extension in ("", ".cmd", ".ps1"):
            shutil.copyfile(ROOT / "bin" / (stem + extension), layout / (stem + extension))


layout = OUT / "layout"
(layout / "node_modules").mkdir(parents=True, exist_ok=True)
subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J",
                str(layout / "node_modules" / "npm"), str(ROOT)], check=True)
(OUT / "user.npmrc").write_text("")
(OUT / "global.npmrc").write_text("")
(OUT / "record-start.cjs").write_text(
    "require('node:fs').appendFileSync(process.env.PUBLIC_NODE_START_LOG,"
    " JSON.stringify({pid:process.pid,argv:process.argv})+'\\n')\n")
payload = {"package/package.json": json.dumps({
    "name": "public-arithmetic-fixture", "version": "1.0.0", "main": "index.js",
    "scripts": {"postinstall": "node postinstall.js"}}),
    "package/index.js": "module.exports = (a, b) => a + b\n",
    "package/postinstall.js": "require('node:fs').writeFileSync('installed.txt', 'ok')\n"}
with tarfile.open(OUT / "fixture.tgz", "w:gz") as archive:
    for path, content in payload.items():
        data = content.encode()
        info = tarfile.TarInfo(path)
        info.size = len(data)
        info.mtime = 0
        archive.addfile(info, io.BytesIO(data))


def environment(variant, mode):
    env = {k: v for k, v in os.environ.items()
           if not k.lower().startswith("npm_") and k.upper() != "NODE_OPTIONS"}
    env.update(npm_config_userconfig=str(OUT / "user.npmrc"),
               npm_config_globalconfig=str(OUT / "global.npmrc"),
               npm_config_prefix=str(OUT / "no-global-install"),
               npm_config_cache=str(OUT / f"cache-{variant}-{mode}"),
               NODE_COMPILE_CACHE=str(OUT / f"compile-{variant}-{mode}"),
               npm_config_update_notifier="false")
    return env


def command(mode, stem, args):
    if mode == "ps1":
        return ["pwsh", "-NoLogo", "-NoProfile", "-File", str(layout / (stem + ".ps1")), *args]
    return ["cmd.exe", "/d", "/s", "/c",
            subprocess.list2cmdline([str(layout / (stem + ".cmd")), *args])]


def execute(variant, mode, label, args, expected=0, measured=False):
    global SEQUENCE
    SEQUENCE += 1
    cwd = OUT / f"project-{variant}-{mode}"
    cmd = command(mode, "npm", args)
    start = time.perf_counter()
    result = subprocess.run(cmd, cwd=cwd, env=environment(variant, mode),
                            capture_output=True, text=True, timeout=120)
    row = dict(sequence=SEQUENCE, variant=variant, mode=mode, label=label,
               measured=measured, command=cmd, cwd=str(cwd), status=result.returncode,
               elapsed_ms=(time.perf_counter()-start)*1000)
    (OUT / f"{SEQUENCE:03}-{label}.stdout.txt").write_text(result.stdout)
    (OUT / f"{SEQUENCE:03}-{label}.stderr.txt").write_text(result.stderr)
    ROWS.append(row)
    with (OUT / "raw.jsonl").open("a") as stream:
        stream.write(json.dumps(row) + "\n")
    assert result.returncode == expected, (row, result.stderr)
    return result


test_source = """const test = require('node:test')
const assert = require('node:assert/strict')
const sum = require('public-arithmetic-fixture')
for (let i = 0; i < 12; i++) test('sum ' + i, () => assert.equal(sum(i, 2), i + 2))
"""


def verify(variant, mode):
    package = OUT / f"project-{variant}-{mode}" / "node_modules" / "public-arithmetic-fixture"
    assert (package / "index.js").read_text() == payload["package/index.js"]
    assert (package / "installed.txt").read_text() == "ok"


try:
    for mode in ("cmd", "ps1"):
        for variant in ("baseline", "candidate"):
            project = OUT / f"project-{variant}-{mode}"
            project.mkdir()
            (project / "package.json").write_text(json.dumps({
                "name": "public-offline-fixture", "version": "1.0.0", "private": True,
                "scripts": {"test": "node --test --test-reporter=tap"},
                "allowScripts": {"file:../fixture.tgz": True},
                "dependencies": {"public-arithmetic-fixture": "file:../fixture.tgz"}}))
            (project / "arithmetic.test.js").write_text(test_source)
            select(variant)
            execute(variant, mode, "warm-install", ["install", "--offline", "--no-audit", "--no-fund"])
            verify(variant, mode)
            execute(variant, mode, "warm-test", ["test"])
            for stem in ("npm", "npx"):
                trace = OUT / f"node-starts-{variant}-{mode}-{stem}.jsonl"
                env = environment(variant, mode)
                env["NODE_OPTIONS"] = "--require=" + str(OUT / "record-start.cjs")
                env["PUBLIC_NODE_START_LOG"] = str(trace)
                result = subprocess.run(command(mode, stem, ["--version"]), cwd=project,
                                        env=env, capture_output=True, text=True, timeout=30)
                observed = {"exit": result.returncode, "stdout": result.stdout,
                            "stderr": result.stderr, "node_options": env["NODE_OPTIONS"]}
                (OUT / f"node-probe-{variant}-{mode}-{stem}.json").write_text(json.dumps(observed))
                assert result.returncode == 0 and result.stdout.strip() == "12.2.0", observed
                starts = [json.loads(line) for line in trace.read_text().splitlines()]
                assert len(starts) == (2 if variant == "baseline" else 1), starts
        for pair in range(5):
            for variant in (("baseline", "candidate") if pair % 2 == 0
                            else ("candidate", "baseline")):
                select(variant)
                project = OUT / f"project-{variant}-{mode}"
                version = execute(variant, mode, f"pair-{pair}-version",
                                  ["--version"], measured=True)
                assert version.stdout.strip() == "12.2.0"
                start = time.perf_counter()
                shutil.rmtree(project / "node_modules")
                execute(variant, mode, f"pair-{pair}-install",
                        ["install", "--offline", "--no-audit", "--no-fund"], measured=True)
                verify(variant, mode)
                result = execute(variant, mode, f"pair-{pair}-test", ["test"], measured=True)
                assert "# pass 12" in result.stdout and "# fail 0" in result.stdout
                with (OUT / "loop.jsonl").open("a") as stream:
                    stream.write(json.dumps(dict(pair=pair, variant=variant, mode=mode,
                        elapsed_ms=(time.perf_counter()-start)*1000)) + "\n")
        for variant in ("baseline", "candidate"):
            select(variant)
            test = OUT / f"project-{variant}-{mode}" / "arithmetic.test.js"
            test.write_text(test_source.replace("i + 2)", "i === 0 ? 99 : i + 2)"))
            failed = execute(variant, mode, "failure-sentinel", ["test"], expected=1)
            assert "# pass 11" in failed.stdout and "# fail 1" in failed.stdout
            test.write_text(test_source)
    select("candidate")
    bash = Path(os.environ["ProgramFiles"]) / "Git" / "bin" / "bash.exe"
    for flag in ("MSYS_NO_PATHCONV", "MSYS2_ARG_CONV_EXCL"):
        for stem in ("npm", "npx"):
            env = environment("candidate", "cmd")
            env[flag] = "1" if flag == "MSYS_NO_PATHCONV" else "*"
            path = str(layout / stem).replace("\\", "/")
            result = subprocess.run([str(bash), path, "--version"], env=env,
                                    capture_output=True, text=True, timeout=30)
            (OUT / f"msys-{flag}-{stem}.json").write_text(json.dumps({
                "exit": result.returncode, "stdout": result.stdout, "stderr": result.stderr}))
            assert result.returncode == 0 and result.stdout.strip() == "12.2.0"
    summary = {}
    for mode in ("cmd", "ps1"):
        for variant in ("baseline", "candidate"):
            for stage in ("version", "install", "test"):
                samples = [r["elapsed_ms"] for r in ROWS if r["mode"] == mode
                           and r["variant"] == variant and r["measured"]
                           and r["label"].endswith("-" + stage)]
                summary[f"{mode}-{variant}-{stage}"] = {
                    "n": len(samples), "median_ms": statistics.median(samples),
                    "min_ms": min(samples), "max_ms": max(samples)}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2))
finally:
    select("candidate")
    (OUT / "provenance.json").write_text(json.dumps({
        "baseline": BASE, "candidate": HEAD, "platform": platform.platform(),
        "node": subprocess.check_output(["node", "--version"], text=True).strip(),
        "paths": {name: {p: hashlib.sha256(b).hexdigest() if b is not None else None
                         for p, b in data.items()} for name, data in sources.items()},
        "scope": "Synthetic offline package; fresh process per command; warm per-variant caches; "
                 "same restored dependencies; only upstream PR product files swapped. "
                 "No full-agent or cold-cache claim. Stage and loop measurements overlap.",
    }, indent=2))
