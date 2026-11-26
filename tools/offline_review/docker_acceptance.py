"""Build on build-host and verify the candidate in two confined containers."""

import base64
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile


BASE = "tpctf2026-oi-review:2026-11-20"
BASE_ID = "sha256:f27fb825e11a244e9427b7cc6a125e8d7e6676be4dad33463ce7ef6bc48296da"
CANDIDATE = "tpctf2026-oi-review:prompt-v1"
CONTEXT_LABEL = "io.oi-review.context-sha256"
WORKDIR = "/archive/oi-review/analysis"
SOURCES = {
    "archive_evidence.py", "review_inputs.py", "review.py", "check_review.py",
    "prompts/review.md", "prompts/practice.md", "prompts/competition.md",
}
CHECK_COMMAND = ["-E", "-s", "-B", f"{WORKDIR}/check_review.py"]
CHECK_KEYS = {"1", "2", "3", "4", "5", "6", "7", "12", "13"}
RUNTIME = [
    "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
    "--security-opt=no-new-privileges", "--ipc=none", "--cpus=4", "--cpuset-cpus=0-3",
    "--memory=8g", "--memory-swap=10g", "--user=65532:65532",
]


def source_context(root):
    tarball = io.BytesIO()
    digests = {}
    with tarfile.open(fileobj=tarball, mode="w", format=tarfile.USTAR_FORMAT) as context:
        for name in sorted(SOURCES | {"Dockerfile"}):
            path = root / name
            info = path.lstat()
            assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path
            attributes = getattr(info, "st_file_attributes", 0)
            assert not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            data = path.read_bytes()
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o644
            context.addfile(member, io.BytesIO(data))
            digests[name] = hashlib.sha256(data).hexdigest()
    return tarball.getvalue(), digests


def build_on_njupt(expected):
    assert expected == "absent" or re.fullmatch(r"sha256:[a-f0-9]{64}", expected)
    context, source_digests = source_context(Path(__file__).absolute().parent)
    digest = hashlib.sha256(context).hexdigest()
    remote = f"""set -eu
test "$(docker image inspect --format '{{{{.Id}}}}' {BASE})" = {BASE_ID}
existing=$(docker image inspect --format '{{{{.Id}}}}' {CANDIDATE} 2>/dev/null || true)
test "${{existing:-absent}}" = {expected}
docker build --pull=false --network=none --progress=plain --label {CONTEXT_LABEL}={digest} --tag {CANDIDATE} -
docker image inspect --format '{{{{.Id}}}}' {CANDIDATE}"""
    proc = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "build-host", remote],
        input=context, capture_output=True, timeout=100,
    )
    return {
        "context_sha256": digest, "sources": source_digests, "build_exit": proc.returncode,
        "stdout": proc.stdout.decode("utf-8", "replace"), "stderr": proc.stderr.decode("utf-8", "replace"),
    }


def docker(*arguments, timeout=15, check=True):
    return subprocess.run(["docker", *arguments], capture_output=True, timeout=timeout, check=check)


def image_field(image, expression):
    return json.loads(docker("image", "inspect", "--format", "{{json " + expression + "}}", image).stdout)


def environment_names(image):
    template = '{{range .Config.Env}}{{println (index (split . "=") 0)}}{{end}}'
    return sorted(docker("image", "inspect", "--format", template, image).stdout.decode().split())


def credential_path(path):
    parts = [part.lower().removeprefix(".wh.") for part in path.parts]
    name = parts[-1] if parts else ""
    return (
        name in {".env", ".netrc", ".pypirc", ".git-credentials", "credentials.json",
                 "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa", "service-account.json"}
        or name.startswith(".env.") or name.endswith(".env")
        or any(part in {".ssh", ".aws", "secrets"} for part in parts)
        or parts[-2:] in [[".docker", "config.json"], [".kube", "config"]]
    )


def layer_report(image, base_layers, candidate_layers, source_digests):
    assert image_field(image, ".Size") <= image_field(BASE, ".Size") + 1024 * 1024
    exported = docker("image", "save", image, timeout=60).stdout
    assert len(exported) < 300 * 1024 ** 2
    allowed = {WORKDIR.lstrip("/") + "/" + name: source_digests[name] for name in SOURCES}
    directories = {parent for path in allowed for parent in PurePosixPath(path).parents}
    added = {}
    credential_locations = []
    with tarfile.open(fileobj=io.BytesIO(exported), mode="r:*") as image_tar:
        manifest = json.load(image_tar.extractfile("manifest.json"))
        assert len(manifest) == 1
        layers = manifest[0]["Layers"]
        assert len(layers) == len(candidate_layers)
        for index, archive_name in enumerate(layers):
            with tarfile.open(fileobj=image_tar.extractfile(archive_name), mode="r|*") as layer:
                for member in layer:
                    member_path = PurePosixPath(member.name)
                    path = member_path.as_posix()
                    if credential_path(member_path):
                        credential_locations.append({"layer": index + 1, "path": path})
                        continue
                    if index < len(base_layers):
                        continue
                    if member.isdir():
                        assert member_path in directories, path
                        continue
                    assert member.isfile() and path in allowed and path not in added, path
                    with layer.extractfile(member) as source:
                        added[path] = hashlib.sha256(source.read()).hexdigest()
    return {
        "layers_checked": len(candidate_layers), "inherited_layer_count": len(base_layers),
        "credential_locations": credential_locations, "added_files_match_context": added == allowed,
        "added_file_count": len(added),
    }


def audit_image(image, receipt):
    assert receipt["build_exit"] == 0 and receipt["stdout"].strip() == image
    source_digests = receipt["sources"]
    digest = receipt["context_sha256"]
    assert set(source_digests) == SOURCES | {"Dockerfile"}
    assert all(re.fullmatch(r"[a-f0-9]{64}", value) for value in source_digests.values())
    assert re.fullmatch(r"[a-f0-9]{64}", digest)
    assert image_field(image, f'(index .Config.Labels "{CONTEXT_LABEL}")') == digest
    assert image_field(BASE, ".Id") == BASE_ID
    base_layers = image_field(BASE, ".RootFS.Layers")
    layers = image_field(image, ".RootFS.Layers")
    assert len(layers) > len(base_layers) and layers[:len(base_layers)] == base_layers
    env = environment_names(image)
    assert env == environment_names(BASE) == sorted(["PATH", "HOME", "LC_ALL", "PYTHONDONTWRITEBYTECODE"])
    assert image_field(image, ".Config.User") == "65532:65532"
    assert image_field(image, ".Config.WorkingDir") == WORKDIR
    assert image_field(image, ".Config.Entrypoint") == ["python3", "-E", "-s", "-B", f"{WORKDIR}/review.py"]
    assert image_field(image, ".Config.Cmd") == ["--help"]
    for field in ("Volumes", "OnBuild", "Healthcheck"):
        assert not image_field(image, f".Config.{field}")
    report = layer_report(image, base_layers, layers, source_digests)
    return {
        **report, "env_names": env, "source_sha256": source_digests, "context_sha256": digest,
        "immutable_base_image": BASE_ID,
    }


def inspect_container(container_id):
    template = "{{json .Image}}\n{{json .Config.User}}\n{{json .Config.Cmd}}\n{{json .Config.Entrypoint}}\n"
    for field in ("NetworkMode", "ReadonlyRootfs", "Privileged", "CapDrop", "SecurityOpt", "IpcMode",
                  "NanoCpus", "CpusetCpus", "Memory", "MemorySwap", "Binds", "Devices", "CapAdd"):
        template += "{{json .HostConfig." + field + "}}\n"
    template += "{{json .Mounts}}\n{{json .State.Running}}\n{{json .State.ExitCode}}"
    result = docker("container", "inspect", "--format", template, container_id)
    return [json.loads(line) for line in result.stdout.splitlines()]


def check_container(container_id, image):
    values = inspect_container(container_id)
    assert values[:4] == [image, "65532:65532", CHECK_COMMAND, ["python3"]]
    network, readonly, privileged, cap_drop, security_opt, ipc = values[4:10]
    assert (network, readonly, privileged, ipc) == ("none", True, False, "none")
    assert cap_drop == ["ALL"] and any(option.startswith("no-new-privileges") for option in security_opt)
    assert values[10:14] == [4_000_000_000, "0-3", 8 * 1024 ** 3, 10 * 1024 ** 3]
    assert not any(values[14:-1])
    return values[-1]


def measure(image):
    runs = []
    for _ in range(2):
        created = docker("create", "--label", "io.oi-review.purpose=acceptance", *RUNTIME,
                         "--entrypoint", "python3", image, *CHECK_COMMAND)
        container_id = created.stdout.decode("ascii").strip()
        assert re.fullmatch(r"[a-f0-9]{64}", container_id)
        check_container(container_id, image)
        record = {"image_id": image, "container_id": container_id}
        try:
            result = docker("start", "--attach", container_id, timeout=60, check=False)
            record.update(exit_code=result.returncode, stdout=result.stdout.decode("utf-8"),
                          stderr=result.stderr.decode("utf-8"))
        except subprocess.TimeoutExpired as exc:
            docker("stop", "--time=1", container_id)
            record.update(exit_code=124, stdout=(exc.stdout or b"").decode("utf-8", "replace"),
                          stderr="离线验收超过60秒。")
        record["container_exit_code"] = check_container(container_id, image)
        try:
            record["result"] = json.loads(record["stdout"])
        except json.JSONDecodeError:
            record["result"] = {}
        runs.append(record)
    return runs


def grade(passed, evidence):
    return {"grade": int(passed), "state": "通过" if passed else "失败", "evidence": evidence}


def recorded_checks(run):
    result = run["result"]
    if not isinstance(result, dict):
        return {}
    checks = result.get("checks")
    if not isinstance(checks, dict) or set(checks) != CHECK_KEYS:
        return {}
    if any(not isinstance(item, dict) or type(item.get("grade")) is not int
           or item["grade"] not in (0, 1) for item in checks.values()):
        return {}
    return checks


def verify(image, receipt):
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    assert image_field(CANDIDATE, ".Id") == image
    summary = {"image": CANDIDATE, "image_id": image, "scope": "离线脚本验收",
               "release_gate_assessed": False, "checks_outside_scope": ["8", "9", "10", "11", "15"],
               "runtime_args": RUNTIME}
    try:
        report = audit_image(image, receipt)
        passed = not report["credential_locations"] and report["added_files_match_context"]
        checks = {"14": grade(passed, report)}
    except (AssertionError, subprocess.SubprocessError, tarfile.TarError, ValueError, KeyError) as exc:
        checks = {"14": grade(False, {"reason": type(exc).__name__, "location": "image_audit"})}
    if checks["14"]["grade"] == 0:
        for key in CHECK_KEYS | {"16"}:
            checks[key] = {"grade": 0, "state": "未执行", "evidence": "镜像审计失败。"}
        return {**summary, "checks": checks, "runs": []}

    runs = measure(image)
    first, second = runs
    for key in CHECK_KEYS:
        opinions = [recorded_checks(run).get(key) for run in runs]
        checks[key] = opinions[0] if opinions[0] == opinions[1] and opinions[0] else grade(
            False, {"reason": "验收记录缺失或两份结果不一致。"},
        )
    complete = all(check["grade"] == 1 for check in checks.values())
    checked = all(isinstance(run["result"], dict)
                  and run["result"].get("fixture_checks", {}).get("grade") == 1 for run in runs)
    reproducible = complete and checked and all(run["exit_code"] == run["container_exit_code"] == 0 for run in runs)
    identical = first["stdout"] == second["stdout"] and not (first["stderr"] or second["stderr"])
    checks["16"] = grade(reproducible and identical, {"matching_stdout": identical, "runs": len(runs)})
    return {**summary, "checks": checks, "runs": runs}


def main():
    if not __debug__:
        raise SystemExit("镜像构建和验收必须保留 Python 断言。")
    if sys.argv[1:2] == ["build"] and len(sys.argv) in (2, 3):
        expected = sys.argv[2] if len(sys.argv) == 3 else "absent"
        receipt = build_on_njupt(expected)
        print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
        return receipt["build_exit"]
    if sys.argv[1:2] != ["verify"] or len(sys.argv) != 4:
        raise SystemExit("docker_acceptance.py build [当前候选镜像ID] | verify 新镜像ID Base64构建记录")
    image, encoded_receipt = sys.argv[2:]
    result = verify(image, json.loads(base64.b64decode(encoded_receipt, validate=True)))
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return int(any(item["grade"] != 1 for item in result["checks"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
