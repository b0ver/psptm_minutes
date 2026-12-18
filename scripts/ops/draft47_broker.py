"""One pending staging request, one guarded job, one atomic reply. Run on the lab host."""

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path.cwd()
SOURCE = HERE.parent
LAB = SOURCE.parent
OLD = SOURCE / "stg47a"
PAIR = LAB / "moe47-fresh-20261216-v2/pair.py"
PROFILE = HERE / "app/draft47"
SPOOL = """
import os,sys,json,hashlib
from pathlib import Path
mode=sys.argv[1] if len(sys.argv)>1 else 'staging'
assert mode in ('staging','production') and os.environ['MINUTES_ENV']==mode and os.environ['DRAFT47_FULL']=='1'
if mode=='staging':assert os.environ['DB_HOST']=='127.0.0.1' and os.environ['TELEGRAM_ENABLED']=='0'
p=Path('/tmp/draft47-stage')
files=list(p.glob('*.request'))
"""
FETCH = (
    SPOOL
    + """
if files:
 (f,)=files
 assert f.stat().st_size <= 2000000
 sys.stdout.buffer.write(f.stem.encode()+b' '+f.read_bytes())
"""
)
PUT = (
    SPOOL
    + """
(f,)=files
raw=sys.stdin.buffer.read(2000001)
r=json.loads(raw)
assert len(raw)<=2000000 and r['tag']==f.stem and hashlib.sha256(f.read_bytes()).hexdigest()==r['request_sha256']
tmp=f.with_suffix('.pending')
with tmp.open('xb') as stream:stream.write(raw)
os.link(tmp,f.with_suffix('.reply'))
tmp.unlink()
"""
)


def need(ok):
    if not ok:
        raise ValueError("refused")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False))


def run(*args, data=None, timeout=15):
    return subprocess.run(
        args, input=data, timeout=timeout, capture_output=True, check=True
    ).stdout


def prepare(root, key, payload, scope=None):
    launch = SOURCE / "launch-stg47a.py"
    need(
        sha(launch)
        == "b219da7c3deec90f96884e6b4ff6048de1131ffc46b93f0ecf0676b0802b8a83"
    )
    need(
        sha(PAIR) == "139c14336572028e66de3b20cd43bfd66339f9883da421a111bfbfe9adf23210"
    )
    need(
        sha(SOURCE / "guard.py")
        == "15447103023ab45e0142756ce024bb5ea69c2482b7c46b75a5c49995c690d22b"
    )
    need(
        sha(OLD / "expected.json")
        == "a4bf5ae0ea03dbeedf656e2188454d8daea69d6396a0c706da5fe9cc3360bb37"
    )
    b = read(OLD / "expected.json")
    model = read(PROFILE / "model.json")
    need(
        b["image"] == model["lab_image_id"]
        and sorted(b["weights"]) == sorted(model["sha256"])
    )
    for k, v in b["files"].items():
        need(sha(OLD / k if (OLD / k).exists() else LAB / "compare-20261213" / k) == v)
    (guide,) = [
        ast.literal_eval(a.value)
        for a in ast.parse((PROFILE / "outline.py").read_text()).body
        if isinstance(a, ast.Assign) and a.targets[0].id == "GUIDE"
    ]
    need(
        payload["guide"] == guide
        and sha(PROFILE / "prompt.txt") == model["prompt_sha256"]
    )
    h = root / key
    h.mkdir()
    for name in ["guard_rc1.py", "runfresh.py", "sequence20.py"]:
        shutil.copyfile(OLD / name, h / name)
    shutil.copyfile(SOURCE / "guard.py", root / "guard.py")
    if scope:
        from draft47_service import scoped_guard

        # Keep the frozen controller untouched. Only the disposable copy changes.
        controller = h / "runfresh.py"
        original = controller.read_text()
        replacement = Path(__file__).with_name("draft47_cancel.py").read_text()
        start = original.index("def cancel(")
        end = original.index("def stamp(", start)
        controller.write_text(original[:start] + replacement + "\n" + original[end:])
        b["files"]["runfresh.py"] = sha(controller)
        conf, tag, request_sha = scope
        prod = conf["mode"] == "production"
        template = (SOURCE / "guard.py").read_text()
        if prod:
            b["binding"] = conf["binding"]
            # Separate deployed service lifetime. A single generation remains bounded.
            template = (
                template[: template.index("def window(now):")]
                + "def window(now): return 1200\n"
                + template[template.index("prefix=") :]
            )
        guard = scoped_guard(
            template, conf["worker"], tag, request_sha, payload["claim"], prod
        )
        for dest in (root / "guard.py", h / "guard_rc1.py"):
            dest.write_text(guard)
        b["files"]["guard_rc1.py"] = sha(root / "guard.py")
    save(root / "expected.json", b)
    save(h / "eval-only.json", [payload["segments"]])
    digest = sha(h / "eval-only.json")
    save(root / "protocol.json", {"train": False, "inputs": digest})
    template = (OLD / "freshreport.py").read_text()
    before, rest = template.split("  data=request(t)\n")
    before = before.replace(before.splitlines()[4], "fixed=" + repr(digest), 1)
    call = rest.split("  item=dict(ms=")[0]
    # Only trusted local code and the fixed guide go into the program, never transcript data.
    code = (
        before
        + """  primary=request(t)
  need(hashlib.sha256(json.dumps(primary,sort_keys=True).encode()).hexdigest()==PRIMARY,'request')
  replies={}
  duration=0
  for name in ['main','outline']:
   data=copy.deepcopy(primary)
   if name=='outline':
    data['messages'][0]['content']=GUIDE+primary['messages'][0]['content'][PREFIX:]
"""
        + "".join(" " + line + "\n" for line in call.splitlines())
        + """
   need(choice['finish_reason']=='stop' and usage['total_tokens']<49152,'incomplete')
   d=json.loads(choice['message']['content'])
   if name=='main':
    m,idx=audit(t,d)
    write(run/'private-0.json',[d,idx])
   replies[name]=reply
   duration+=elapsed
  write(run/'result.json',replies)
  write(run/'metrics.json',[dict(ms=duration,stage='ok')])
 return dict(samples=1,digest=fixed,failed=0)
"""
    )
    code += (
        "\nGUIDE="
        + repr(guide)
        + "\nPREFIX="
        + str(len((PROFILE / "prompt.txt").read_text()))
        + "\nPRIMARY="
        + repr(
            hashlib.sha256(
                json.dumps(payload["main"], sort_keys=True).encode()
            ).hexdigest()
        )
        + "\n"
    )
    ast.parse(code)
    (h / "freshreport.py").write_text(code)
    for name in ["eval-only.json", "freshreport.py"]:
        b["files"][name] = sha(h / name)
    save(h / "expected.json", b)
    save(
        h / "pin.json",
        {
            "prompt": model["prompt_sha256"],
            "binding": sha(h / "expected.json"),
            "count": 1,
        },
    )
    driver = root / f"launch-{key}.py"
    driver.write_text(launch.read_text().replace("stg47a", key))
    pin = root / f"pin-{key}.json"
    save(
        pin,
        {
            str(p): sha(p)
            for p in [
                driver,
                root / "guard.py",
                root / "expected.json",
                root / "protocol.json",
                PAIR,
                *h.iterdir(),
            ]
        },
    )
    return driver, sha(pin)


def main(cid):
    os.umask(0o077)
    need(
        LAB == Path("/mnt/models/psptm-minutes-lab")
        and re.fullmatch("[a-f0-9]{64}", cid)
    )
    fmt = '{{index .Config.Labels "com.docker.compose.project.working_dir"}} {{index .Config.Labels "com.docker.compose.service"}} {{.HostConfig.NetworkMode}}'
    path, service, network = run("docker", "inspect", "-f", fmt, cid).decode().split()
    need(path == str(HERE) and service == "worker" and network.startswith("container:"))
    need(
        run(
            "docker",
            "inspect",
            "-f",
            "{{.HostConfig.NetworkMode}}",
            network.split(":")[1],
        ).strip()
        == b"none"
    )
    for _ in range(60):
        raw = run("docker", "exec", cid, "python", "-IB", "-c", FETCH)
        if raw:
            break
        time.sleep(1)
    handle(cid, raw)


def handle(cid, raw, conf=None):
    tag, msg = raw.split(b" ", 1)
    tag = tag.decode()
    need(re.fullmatch("[0-9a-f]{32}", tag))
    root = LAB / ("live47-" + tag)
    root.mkdir()
    key = "auto" + tag[:16]
    driver, pin = prepare(
        root,
        key,
        json.loads(msg),
        (conf, tag, hashlib.sha256(msg).hexdigest()) if conf else None,
    )
    print("prepared", key, flush=True)
    need(
        run("/usr/bin/python3", "-B", str(root / "guard.py")).split()[0] == b"probe_ok"
    )
    run(
        "systemd-run",
        "--user",
        "--wait",
        "--unit=process47-" + key,
        "--working-directory=" + str(root),
        "-p",
        "RuntimeMaxSec=510",
        "-p",
        "LimitCORE=0",
        "-p",
        "UMask=0077",
        "-p",
        "StandardOutput=null",
        "-p",
        "StandardError=null",
        "/usr/bin/python3",
        "-B",
        str(driver),
        pin,
        timeout=540,
    )
    h = root / key
    need(
        read(root / (key + "-done.json")) == {"complete": True}
        and read(h / "receipt.json")["count"] == 1
    )
    (batch,) = [
        p.parent for p in h.glob("run-*/spec.json") if read(p)["phase"] == "batch"
    ]
    need(
        read(batch / "status.json")["status"] == "verified"
        and read(batch / "binding.json") == read(h / "expected.json")
    )
    model = read(PROFILE / "model.json")
    item = {
        "status": "verified",
        "profile": model["profile"],
        "tag": tag,
        "request_sha256": hashlib.sha256(msg).hexdigest(),
        "image": model["lab_image_id"],
        "weights": model["sha256"],
        "reply": read(batch / "result.json"),
    }
    run(
        "docker",
        "exec",
        "-i",
        cid,
        "python",
        "-IB",
        "-c",
        PUT,
        conf["mode"] if conf else "staging",
        data=json.dumps(item, ensure_ascii=False).encode(),
    )
    print("delivered_ms", read(h / "receipt.json")["ms"])


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:  # noqa: BLE001 - redact private input and subprocess details
        print("blocked", type(exc).__name__, sys.exc_info()[2].tb_next.tb_lineno)
        sys.exit(1)
