"""release.sh run for real against a fake docker: the rollback point is an image tag, not a line of text."""
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).parents[1] / "release.sh"
A, B = "a" * 40, "b" * 40
SHELL, FETCH = "portal-assistant-shell", "portal-assistant-fetch"
COMPOSE = yaml.safe_load((SCRIPT.parent / "docker-compose.yml").read_text("utf-8"))

# Tags are files with an image id, images are files named by id. A release directory says
# what its build gives (file `image`) and whether the build or the start fails. What `inspect` tells about a
# container is in the file `facts-<name>`; a script inside a container fails if there is `<name>-fails`.
DOCKER = """
import os, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_DOCKER"])
args = sys.argv[1:]
with open(state / "calls", "a") as log:
    log.write(" ".join(args) + "\\n")


def resolve(ref):
    if ref.startswith("sha256:"):
        return ref if (state / "images" / ref).exists() else None
    tag = state / "tags" / ref
    return tag.read_text() if tag.exists() else None


if args[:2] == ["image", "inspect"]:
    found = resolve(args[-1])
    if found is None:
        sys.exit(1)
    print(found)
elif args[:2] == ["image", "ls"]:
    label = args[args.index("--filter") + 1].removeprefix("label=")
    print("\\n".join(image.name for image in (state / "images").iterdir() if image.read_text() == label))
elif args[:2] == ["image", "rm"]:
    (state / "images" / args[2]).unlink()
elif args[0] == "tag":
    found = resolve(args[1])
    if found is None:
        sys.exit(1)
    (state / "tags" / args[2]).write_text(found)
elif args[0] == "build":
    context = Path(args[-1])
    part = context.name if context.name in ("shell", "fetch") else ""
    release = context.parents[1] if part else context.parent
    if (release / (f"{part}-build-fails" if part else "build-fails")).exists():
        sys.exit(1)
    image = "sha256:" + (release / "image").read_text()
    if part == "shell":
        image += "-shell-" + (context / "code" / "GIT_SHA").read_text()
    if part == "fetch":
        image += "-fetch-" + (context / "server.py").read_text()
    (state / "images" / image).write_text("uz.kolberg.service=portal-assistant")
    (state / "tags" / args[2]).write_text(image)
elif args[:2] == ["inspect", "--type"]:
    facts = state / f"facts-{args[-1]}"
    if not facts.exists():
        sys.exit(1)
    print(facts.read_text())
elif args[0] == "inspect":
    if not (state / "running").exists():
        sys.exit(1)
    print("true")
elif args[0] == "exec" and "socket.if_nameindex" in args[-1]:
    print("open" if (state / "shell-network-fails").exists() else "closed")
elif args[0] == "exec" and args[-1] == "net":
    if (state / "waits").exists():
        (state / "checking").touch()
        while (state / "waits").exists():
            time.sleep(0.05)
    print("❌  net" if (state / "brain-network-fails").exists() else "✅  net")
    sys.exit((state / "brain-network-fails").exists())
elif args[:4] == ["exec", "-i", "portal_assistant_fetch", "python"]:
    (state / "fetch-check").write_bytes(sys.stdin.buffer.read())
    # Broken off: no line about it.
    sys.exit((state / "fetch-network-fails").exists())
elif args[0] == "exec":
    (state / "stdin").write_bytes(sys.stdin.buffer.read())
    print("from the container")
elif args[0] == "compose" and "up" in args:
    compose_file = Path(args[args.index("-f") + 1])
    is_shell = args[-1] == "portal_assistant_shell"
    if (compose_file.parent.parent / ("shell-start-fails" if is_shell else "start-fails")).exists():
        sys.exit(1)
"""


def facts_of(name):
    """What `docker inspect` tells about a container started by our compose file."""
    service = COMPOSE["services"][name]
    memory = int(service["mem_limit"].removesuffix("m")) * 1024 * 1024
    networks = [f"{COMPOSE['name']}_{network}" for network in service.get("networks", [])] or [service["network_mode"]]
    mounts = []
    for volume in service["volumes"]:
        source, target, *mode = volume.split(":")
        mounts.append(f"volume:/var/lib/docker/volumes/{source}/_data:{target}:{str(mode != ['ro']).lower()}")
    return {
        "running": "true",
        "ports": "0 false",
        "privileged": "false",
        "networks": " ".join(networks) + " ",
        "mounts": " ".join(mounts) + " ",
        "user": service["user"],
        "readonly": str(service["read_only"]).lower(),
        "capabilities": f"[{' '.join(service['cap_drop'])}] []",
        "security": f"[{' '.join(service['security_opt'])}]",
        "limits": f"{memory} {memory} {round(service['cpus'] * 10**9)} {service['pids_limit']}",
        "variables": " ".join(["PATH", "PYTHON_VERSION", *service.get("environment", {})]) + " ",
    }


def code_archive(version, *files):
    """The copy of the portal code as the make target sends it."""
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w") as archive:
        for name in ("GIT_SHA", "GIT_LOG", *files):
            info = tarfile.TarInfo(name)
            info.size = len(version)
            archive.addfile(info, io.BytesIO(version.encode()))
    return content.getvalue()


class Server:
    def __init__(self, root):
        self.home = root / "home"
        self.base = self.home / "portal-assistant"
        self.docker = root / "docker"
        self.bin = root / "bin"
        self.free_mb = 100_000
        for directory in (self.base / "releases", self.docker / "images", self.docker / "tags", self.bin):
            directory.mkdir(parents=True)
        (self.home / "corporate-portal").mkdir()
        (self.home / "corporate-portal" / ".env").touch()
        self._stub("docker", f"#!{sys.executable}\n{DOCKER}")
        self._stub("flock", "#!/bin/sh\nexit 0\n")
        self._stub(
            "df",
            '#!/bin/sh\necho "Filesystem 1M-blocks Used Available Capacity Mounted"\necho "disk 1 1 $FREE_MB 1% /"\n',
        )
        for name in COMPOSE["services"]:
            self.set_facts(name)

    def set_facts(self, name, **changes):
        facts = {**facts_of(name), **changes}
        (self.docker / f"facts-{name}").write_text("\n".join(f"{key}={value}" for key, value in facts.items()))

    def _stub(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def upload(self, sha, image, *flags, mtime=1000, server="server", fetch="v1"):
        release = self.base / "releases" / sha
        (release / "portal-assistant" / "shell").mkdir(parents=True, exist_ok=True)
        (release / "portal-assistant" / "shell" / "server.py").write_text(server)
        (release / "portal-assistant" / "fetch").mkdir(exist_ok=True)
        (release / "portal-assistant" / "fetch" / "server.py").write_text(fetch)
        (release / "portal-assistant" / "fetch" / "check.py").write_text(f"check of {image}")
        shutil.copy(SCRIPT, release / "portal-assistant" / "release.sh")
        (release / "image").write_text(image)
        for flag in flags:
            (release / flag).touch()
        os.utime(release, (mtime, mtime))

    def _command(self, sha, *command):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DOCKER": str(self.docker),
            "FREE_MB": str(self.free_mb),
        }
        return ["bash", str(self.base / "releases" / sha / "portal-assistant" / "release.sh"), *command], env

    def run(self, sha, *command, stdin=""):
        args, env = self._command(sha, *command)
        result = subprocess.run(
            args,
            env=env,
            input=stdin if isinstance(stdin, bytes) else stdin.encode(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        result.stdout, result.stderr = result.stdout.decode(), result.stderr.decode()
        return result

    def lose_connection(self, sha, *command):
        """The reading ends of the output are closed during the check, as when ssh breaks off."""
        (self.docker / "waits").touch()
        args, env = self._command(sha, *command)
        with (self.base / "stdin").open("w+b") as stdin:
            stdin.write(code_archive("v1"))
            stdin.seek(0)
            process = subprocess.Popen(args, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 60
        while not (self.docker / "checking").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.stdout.close()
        process.stderr.close()
        (self.docker / "waits").unlink()
        return process.wait(60)

    def deploy(self, sha, code="v1"):
        return self.run(sha, "deploy", sha, stdin=code_archive(code))

    def refresh(self, sha, code):
        return self.run(sha, "refresh-code", stdin=code_archive(code))

    def tag(self, name, image="portal-assistant"):
        path = self.docker / "tags" / f"{image}:{name}"
        return path.read_text() if path.exists() else None

    def state(self, name):
        path = self.base / name
        return path.read_text().split() if path.exists() else None

    def images(self):
        return {path.name for path in (self.docker / "images").iterdir()}

    def releases(self):
        return {path.name for path in (self.base / "releases").iterdir()}


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def succeeded(result):
    assert result.returncode == 0, result.stdout + result.stderr


def two_releases(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "two")
    succeeded(server.deploy(B))


def test_first_release_has_no_rollback_point(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]
    assert server.tag("previous") is None

    result = server.run(A, "rollback")
    assert result.returncode != 0
    assert "Откатываться некуда" in result.stderr


def test_previous_image_is_tagged(server):
    two_releases(server)
    assert server.tag("latest") == "sha256:two"
    assert server.tag("previous") == "sha256:one"
    assert server.tag("previous", SHELL) == "sha256:one-shell-v1"
    assert server.state("previous") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]


def test_rollback_returns_the_previous_release_once(server):
    two_releases(server)
    succeeded(server.run(B, "rollback"))
    assert server.tag("latest") == "sha256:one"
    assert server.tag("latest", SHELL) == "sha256:one-shell-v1"
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]

    result = server.run(B, "rollback")
    assert result.returncode != 0
    assert "уже на предыдущем" in result.stderr


def test_release_that_did_not_start_is_not_kept_as_good(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "broken", "start-fails")
    assert server.deploy(B).returncode != 0
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]
    assert server.tag("previous") == "sha256:one"

    succeeded(server.run(B, "rollback"))
    assert server.tag("latest") == "sha256:one"


def test_rollback_that_did_not_start_can_be_repeated(server):
    two_releases(server)
    flag = server.base / "releases" / A / "start-fails"
    flag.touch()
    assert server.run(B, "rollback").returncode != 0
    assert server.state("current") == [B, "sha256:two", "sha256:two-shell-v1", "sha256:two-fetch-v1"]

    flag.unlink()
    succeeded(server.run(B, "rollback"))
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]
    assert "уже на предыдущем" in server.run(B, "rollback").stderr


def test_rollback_of_a_broken_release_can_be_repeated(server):
    """The broken release never became current, so current is the previous one all the time."""
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "broken", "start-fails")
    assert server.deploy(B).returncode != 0
    flag = server.base / "releases" / A / "start-fails"
    flag.touch()
    assert server.run(B, "rollback").returncode != 0
    flag.unlink()
    succeeded(server.run(B, "rollback"))
    assert server.tag("latest") == "sha256:one"


def test_old_images_are_removed_but_only_own(server):
    (server.docker / "images" / "sha256:portal").write_text("")
    two_releases(server)
    newest = "c" * 40
    server.upload(newest, "three")
    succeeded(server.deploy(newest))
    assert server.images() == {
        "sha256:portal",
        "sha256:two",
        "sha256:two-shell-v1",
        "sha256:two-fetch-v1",
        "sha256:three",
        "sha256:three-shell-v1",
        "sha256:three-fetch-v1",
    }
    succeeded(server.run(newest, "rollback"))
    assert server.tag("latest") == "sha256:two"


@pytest.mark.parametrize("failure", ["build-fails", "shell-build-fails", "fetch-build-fails"])
def test_failed_build_leaves_the_running_images(server, failure):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "two", failure)
    assert server.deploy(B).returncode != 0
    assert server.tag("latest") == "sha256:one"
    assert server.tag("latest", SHELL) == "sha256:one-shell-v1"
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]


@pytest.mark.parametrize("code", ["v1", "v2"])
def test_same_release_keeps_the_rollback_point(server, code):
    """Also with a newer copy of the portal code: it is not a release of the assistant."""
    two_releases(server)
    succeeded(server.deploy(B, code))
    assert server.tag("latest", SHELL) == f"sha256:two-shell-{code}"
    assert server.state("previous") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]
    assert server.tag("previous") == "sha256:one"


def test_release_of_the_shell_alone_can_be_rolled_back(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "one", server="new server")
    succeeded(server.deploy(B, "v2"))
    succeeded(server.run(B, "rollback"))
    assert server.tag("latest", SHELL) == "sha256:one-shell-v1"
    assert server.state("current")[0] == A


def test_release_of_the_loader_alone_can_be_rolled_back(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "one", fetch="v2")
    succeeded(server.deploy(B))
    assert server.tag("latest", FETCH) == "sha256:one-fetch-v2"
    assert server.tag("previous", FETCH) == "sha256:one-fetch-v1"
    succeeded(server.run(B, "rollback"))
    assert server.tag("latest", FETCH) == "sha256:one-fetch-v1"


@pytest.mark.parametrize("archive", [b"", b"not an archive", code_archive("")])
def test_release_without_the_code_is_refused(server, archive):
    two_releases(server)
    result = server.run(B, "deploy", B, stdin=archive)
    assert result.returncode != 0
    assert "Копия кода портала" in result.stderr
    code = server.base / "releases" / B / "portal-assistant" / "shell" / "code"
    assert (code / "GIT_SHA").read_text() == "v1"


def test_refresh_changes_only_the_shell(server):
    two_releases(server)
    calls = server.docker / "calls"
    calls.write_text("")
    succeeded(server.refresh(B, "v2"))
    assert server.tag("latest") == "sha256:two"
    assert server.tag("latest", SHELL) == "sha256:two-shell-v2"
    assert server.state("current") == [B, "sha256:two", "sha256:two-shell-v2", "sha256:two-fetch-v1"]
    assert server.state("previous") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]
    starts = [line for line in calls.read_text().splitlines() if " up " in line]
    assert len(starts) == 1
    assert " --no-deps " in starts[0]
    assert starts[0].endswith(" portal_assistant_shell")
    # The copy it has replaced is not kept.
    assert "sha256:two-shell-v1" not in server.images()

    succeeded(server.run(B, "rollback"))
    assert (server.tag("latest"), server.tag("latest", SHELL)) == ("sha256:one", "sha256:one-shell-v1")


def test_refreshed_copy_belongs_to_the_rollback_point_of_the_next_release(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    succeeded(server.refresh(A, "v2"))
    server.upload(B, "two")
    succeeded(server.deploy(B, "v2"))
    assert server.state("previous") == [A, "sha256:one", "sha256:one-shell-v2", "sha256:one-fetch-v1"]


def test_failed_refresh_returns_the_previous_copy(server):
    two_releases(server)
    release = server.base / "releases" / B
    (release / "shell-build-fails").touch()
    assert server.refresh(B, "v2").returncode != 0
    assert server.tag("latest", SHELL) == "sha256:two-shell-v1"

    (release / "shell-build-fails").unlink()
    (release / "shell-start-fails").touch()
    result = server.refresh(B, "v2")
    assert result.returncode != 0
    assert "возвращена прежняя" in result.stderr
    assert server.tag("latest", SHELL) == "sha256:two-shell-v1"
    assert server.state("current") == [B, "sha256:two", "sha256:two-shell-v1", "sha256:two-fetch-v1"]


def test_refresh_needs_a_finished_release(server):
    server.upload(A, "one")
    assert "ещё нет" in server.refresh(A, "v2").stderr
    succeeded(server.deploy(A))
    server.upload(B, "broken", "start-fails")
    assert server.deploy(B).returncode != 0
    assert "не завершён" in server.refresh(B, "v2").stderr
    assert server.state("current") == [A, "sha256:one", "sha256:one-shell-v1", "sha256:one-fetch-v1"]


def test_status_shows_all_containers_and_the_version_of_the_code(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    result = server.run(A, "status")
    succeeded(result)
    assert "Копия кода портала: from the container" in result.stdout
    calls = (server.docker / "calls").read_text().splitlines()
    assert "exec portal_assistant_shell cat /code/GIT_SHA" in calls
    assert [line.split()[-1] for line in calls if line.startswith("stats ")] == [
        "portal_assistant",
        "portal_assistant_shell",
        "portal_assistant_fetch",
    ]


def test_nothing_is_built_without_free_space(server):
    server.upload(A, "one")
    server.free_mb = 100
    result = server.deploy(A)
    assert result.returncode != 0
    assert "Мало места" in result.stderr
    assert server.tag("next") is None


def test_old_code_is_removed_but_not_the_rollback_one(server):
    two_releases(server)
    os.utime(server.base / "releases" / A, (1000, 1000))
    older, newer, newest = "c" * 40, "d" * 40, "e" * 40
    for mtime, sha in enumerate((older, newer, newest), start=3000):
        server.upload(sha, "unused", mtime=mtime)
    succeeded(server.deploy(B))
    # Three latest by time, plus the previous release although it is the oldest.
    assert server.releases() == {A, B, newer, newest}


@pytest.mark.parametrize("command", ["import", "export"])
def test_memory_goes_through_the_running_container(server, command):
    server.upload(A, "one")
    result = server.run(A, f"memory-{command}", stdin="archive")
    assert result.returncode != 0
    assert "не запущен" in result.stderr

    (server.docker / "running").touch()
    result = server.run(A, f"memory-{command}", stdin="archive")
    succeeded(result)
    # Nothing but the output of the command: at an export it is the archive.
    assert result.stdout == "from the container\n"
    assert (server.docker / "stdin").read_text() == "archive"
    last = (server.docker / "calls").read_text().splitlines()[-1]
    assert last == f"exec -i portal_assistant python -m portal_assistant.memory.transfer {command}"


# -- Check of the isolation --

EVERY = tuple(COMPOSE["services"])
BRAIN, SHELL_CONTAINER, FETCH_CONTAINER = EVERY


@pytest.fixture
def released(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    return server


def is_stopped(server):
    calls = [line for line in (server.docker / "calls").read_text().splitlines() if line.startswith("compose ")]
    return calls[-1].endswith(" stop")


def test_check_passes_for_our_compose_file(released):
    result = released.run(A, "check")
    succeeded(result)
    lines = result.stdout.splitlines()
    assert all(line.startswith("✅  ") for line in lines)
    assert "все проверки пройдены" in lines[-1]
    for name in EVERY:
        assert sum(line.startswith(f"✅  {name}: ") for line in lines) >= 12
    # The script of the release that runs.
    assert (released.docker / "fetch-check").read_text() == "check of one"
    assert not is_stopped(released)


@pytest.mark.parametrize("name", EVERY)
@pytest.mark.parametrize(
    ("fact", "value"),
    [
        ("running", "false"),
        ("ports", "1 false"),
        ("ports", "0 true"),
        ("privileged", "true"),
        ("networks", "host "),
        ("networks", "portal-assistant_brain portal-assistant_fetch "),
        ("mounts", "bind:/home/portal:/portal:false "),
        ("mounts", "volume:/x:/var/run/docker.sock:false "),
        ("user", ""),
        ("user", "0:0"),
        ("readonly", "false"),
        ("capabilities", "[] []"),
        ("capabilities", "[ALL] [NET_ADMIN]"),
        ("security", "[]"),
        ("limits", "0 0 0 <nil>"),
    ],
)
def test_every_violation_fails_the_check(released, name, fact, value):
    if fact == "mounts":
        value += facts_of(name)["mounts"]
    released.set_facts(name, **{fact: value})
    result = released.run(A, "check")
    assert result.returncode != 0
    failed = [line for line in result.stdout.splitlines() if line.startswith("❌")]
    assert len(failed) == 1
    assert failed[0].startswith(f"❌  {name}: ")
    assert "не пройдено проверок: 1" in result.stderr


@pytest.mark.parametrize("name", [SHELL_CONTAINER, FETCH_CONTAINER])
@pytest.mark.parametrize("variables", ["PATH OTHER_TOKEN ", ""])
def test_variables_of_the_isolated_containers_are_known(released, name, variables):
    released.set_facts(name, variables=variables)
    result = released.run(A, "check")
    assert result.returncode != 0
    assert ("OTHER_TOKEN" in result.stdout) == bool(variables)


def test_only_names_of_variables_are_asked(released):
    """The values are cut off by docker itself, before anything reaches the script."""
    text = SCRIPT.read_text("utf-8")
    assert re.findall(r"[^\n]*\.Config\.Env[^\n]*", text) == [
        """variables={{range .Config.Env}}{{index (split . "=") 0}} {{end}}'"""
    ]


def test_sockets_of_the_brain_are_read_only(released):
    released.set_facts(BRAIN, mounts=facts_of(BRAIN)["mounts"].replace("fetch:false", "fetch:true"))
    result = released.run(A, "check")
    assert result.returncode != 0
    assert "❌  portal_assistant: сокеты только для чтения" in result.stdout


@pytest.mark.parametrize("flag", ["shell-network-fails", "brain-network-fails", "fetch-network-fails"])
def test_open_network_fails_the_check(released, flag):
    (released.docker / flag).touch()
    assert released.run(A, "check").returncode != 0


@pytest.mark.parametrize("name", EVERY)
def test_what_cannot_be_checked_is_not_passed(released, name):
    (released.docker / f"facts-{name}").unlink()
    result = released.run(A, "check")
    assert result.returncode != 0
    assert f"✅  {name}: " not in result.stdout


def test_missing_script_of_the_loader_fails_the_check(released):
    (released.base / "releases" / A / "portal-assistant" / "fetch" / "check.py").unlink()
    assert released.run(A, "check").returncode != 0


def test_check_alone_does_not_stop_anything(released):
    (released.docker / "shell-network-fails").touch()
    assert released.run(A, "check").returncode != 0
    assert not is_stopped(released)


def test_release_that_failed_the_check_is_stopped_and_not_kept(released):
    (released.docker / "fetch-network-fails").touch()
    released.upload(B, "two")
    result = released.deploy(B)
    assert result.returncode != 0
    assert is_stopped(released)
    assert "Проверка изоляции не пройдена" in result.stderr
    assert "assistant-rollback" in result.stderr
    assert released.state("current")[0] == A

    # The firewall is repaired: the same command finishes the release.
    (released.docker / "fetch-network-fails").unlink()
    succeeded(released.deploy(B))
    assert not is_stopped(released)
    assert released.state("current")[0] == B
    assert released.state("previous")[0] == A


def test_rollback_and_refresh_are_checked_too(server):
    two_releases(server)
    (server.docker / "brain-network-fails").touch()
    assert server.refresh(B, "v2").returncode != 0
    assert is_stopped(server)
    assert server.state("current")[2] == "sha256:two-shell-v1"

    (server.docker / "calls").write_text("")
    assert server.run(B, "rollback").returncode != 0
    assert is_stopped(server)
    assert server.state("current")[0] == B

    (server.docker / "brain-network-fails").unlink()
    succeeded(server.run(B, "rollback"))
    assert server.state("current")[0] == A


def test_release_that_did_not_start_is_stopped(server):
    server.upload(A, "one", "start-fails")
    assert server.deploy(A).returncode != 0
    assert is_stopped(server)


def test_lost_connection_does_not_leave_unchecked_containers(released):
    released.upload(B, "two")
    assert released.lose_connection(B, "deploy", B) != 0
    assert is_stopped(released)
    assert released.state("current")[0] == A


# -- Copy of the portal code, with ssh replaced --


class Clone:
    """A repository of the portal. `ssh` answers with the version on the server and keeps the sent archive."""

    FILES = (
        "backend_v2/apps/requests.py",
        "backend_v2/apps/seed_test_data.py",
        "backend_v2/config/settings.py",
        "backend_v2/config/.env.local",
        "backend_v2/cron/crontab",
        "backend_v2/requirements.txt",
        "frontend_v2/src/main.tsx",
        "docs/ARCHITECTURE.md",
        "docs/superpowers/plans/plan.md",
        "Makefile",
        "docker-compose.yml",
        ".env.example",
        "portal-assistant/release.sh",
    )

    def __init__(self, root):
        self.root = root / "clone"
        self.received = root / "code.tar"
        self.calls = root / "calls"
        self.server_sha = root / "server_sha"
        self.bin = root / "bin"
        self.bin.mkdir()
        for path in self.FILES:
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("text")
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.root))
        self.git("add", ".")
        self.git("commit", "-q", "-m", "feat: первый (#1)")
        self.server_sha.write_text(self.git("rev-parse", "HEAD"))
        (self.root / "backend_v2/apps/untracked.py").write_text("text")
        ssh = self.bin / "ssh"
        ssh.write_text(
            f'#!/bin/sh\necho "$2" >> "{self.calls}"\ncase "$2" in\n'
            f'*rev-parse*) cat "{self.server_sha}" ;;\n'
            f'*refresh-code|*"release.sh deploy "*) cat > "{self.received}" ;;\n'
            "*) cat > /dev/null ;;\nesac\n"
        )
        ssh.chmod(0o755)

    def git(self, *args):
        author = ("-c", "user.name=Secret Author", "-c", "user.email=author@example.com")
        return subprocess.run(
            ["git", *author, *args], cwd=self.root, capture_output=True, text=True, timeout=60, check=True
        ).stdout

    def make(self, target):
        return subprocess.run(
            ["make", "-f", str(SCRIPT.parents[1] / "Makefile"), target],
            cwd=self.root,
            env={**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.fixture
def clone(tmp_path):
    return Clone(tmp_path)


@pytest.mark.parametrize("target", ["assistant-deploy", "assistant-refresh-code"])
def test_code_of_the_server_version_is_sent(clone, target):
    sha = clone.git("rev-parse", "HEAD")
    (clone.root / "backend_v2/apps/later.py").write_text("text")
    clone.git("add", "backend_v2/apps/later.py")
    clone.git("commit", "-q", "-m", "feat: позже")
    succeeded(clone.make(target))
    with tarfile.open(clone.received) as archive:
        files = {member.name for member in archive if member.isfile()}
        version = archive.extractfile("GIT_SHA").read().decode()
        log = archive.extractfile("GIT_LOG").read().decode()
    assert files == {
        "backend_v2/apps/requests.py",
        "backend_v2/config/settings.py",
        "backend_v2/cron/crontab",
        "frontend_v2/src/main.tsx",
        "docs/ARCHITECTURE.md",
        "Makefile",
        "docker-compose.yml",
        "GIT_SHA",
        "GIT_LOG",
    }
    assert version == sha
    assert re.fullmatch(r"[0-9a-f]+ \d{4}-\d\d-\d\d feat: первый \(#1\)\n", log)


@pytest.mark.parametrize("target", ["assistant-deploy", "assistant-refresh-code"])
def test_unknown_version_is_refused_before_sending(clone, target):
    clone.server_sha.write_text("f" * 40)
    result = clone.make(target)
    assert result.returncode != 0
    assert "Ничего не отправлено" in result.stderr
    assert len(clone.calls.read_text().splitlines()) == 1
    assert not clone.received.exists()


# -- Make targets of the memory, with ssh replaced --

JOURNAL_DIR = "docs/superpowers/assistant"
CAUSES = "docs/superpowers/specs/2026-12-14-reconciliation-agent-findings.md"


class Mac:
    """The main folder of the project. `ssh` keeps its stdin or gives the prepared output."""

    def __init__(self, root):
        self.root = root / "project"
        self.received = root / "received.tar"
        self.output = root / "output.tar"
        self.bin = root / "bin"
        self.bin.mkdir()
        for path in ("CLAUDE.md", CAUSES, f"{JOURNAL_DIR}/journal.md", f"{JOURNAL_DIR}/digests/2026-03-12.md"):
            self.write(path)
        ssh = self.bin / "ssh"
        ssh.write_text(
            '#!/bin/sh\ncase "$2" in\n'
            f'*memory-import) cat > "{self.received}" ;;\n'
            f'*memory-export) [ -f "{self.output}" ] || exit 1; cat "{self.output}" ;;\nesac\n'
        )
        ssh.chmod(0o755)

    def write(self, path):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("text")

    def make(self, target):
        return subprocess.run(
            ["make", "-f", str(SCRIPT.parents[1] / "Makefile"), target],
            cwd=self.root,
            env={**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def exports(self):
        return list((self.root / JOURNAL_DIR).glob("export-*"))


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


def test_import_sends_only_the_expected_files(mac):
    mac.write(f"{JOURNAL_DIR}/letters/letter.md")
    mac.write(f"{JOURNAL_DIR}/digests/draft.md")
    succeeded(mac.make("assistant-memory-import"))
    with tarfile.open(mac.received) as archive:
        assert sorted(archive.getnames()) == sorted(
            ["CLAUDE.md", CAUSES, f"{JOURNAL_DIR}/journal.md", f"{JOURNAL_DIR}/digests/2026-03-12.md"]
        )


@pytest.mark.parametrize("path", ["CLAUDE.md", CAUSES, f"{JOURNAL_DIR}/journal.md"])
def test_import_names_the_missing_file(mac, path):
    (mac.root / path).unlink()
    result = mac.make("assistant-memory-import")
    assert result.returncode != 0
    assert f"Нет файла {path}" in result.stderr
    assert not mac.received.exists()


def test_export_makes_a_new_folder(mac):
    with tarfile.open(mac.output, "w") as archive:
        archive.add(mac.root / "CLAUDE.md", "journal.md")
    succeeded(mac.make("assistant-memory-export"))
    assert [path.name for path in mac.exports()[0].iterdir()] == ["journal.md"]


def test_failed_export_leaves_no_folder(mac):
    assert mac.make("assistant-memory-export").returncode != 0
    assert mac.exports() == []


def test_nothing_is_built_without_the_env_file(server):
    server.upload(A, "one")
    (server.home / "corporate-portal" / ".env").unlink()
    result = server.deploy(A)
    assert result.returncode != 0
    assert "Нет файла" in result.stderr
    assert server.tag("next") is None
    assert not (server.docker / "calls").exists()
