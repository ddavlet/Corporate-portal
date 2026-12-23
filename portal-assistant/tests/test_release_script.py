"""release.sh run for real against a fake docker: the rollback point is an image tag, not a line of text."""
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "release.sh"
A, B = "a" * 40, "b" * 40

# Tags are files with an image id, images are files named by id. A release directory says
# what its build gives (file `image`) and whether the build or the start fails.
DOCKER = """
import os, sys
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
    release = Path(args[-1]).parent
    if (release / "build-fails").exists():
        sys.exit(1)
    image = "sha256:" + (release / "image").read_text()
    (state / "images" / image).write_text("uz.kolberg.service=portal-assistant")
    (state / "tags" / args[2]).write_text(image)
elif args[0] == "inspect":
    if not (state / "running").exists():
        sys.exit(1)
    print("true")
elif args[0] == "exec":
    (state / "stdin").write_bytes(sys.stdin.buffer.read())
    print("from the container")
elif args[0] == "compose" and "up" in args:
    compose_file = Path(args[args.index("-f") + 1])
    if (compose_file.parent.parent / "start-fails").exists():
        sys.exit(1)
"""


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

    def _stub(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def upload(self, sha, image, *flags, mtime=1000):
        release = self.base / "releases" / sha
        (release / "portal-assistant").mkdir(parents=True, exist_ok=True)
        shutil.copy(SCRIPT, release / "portal-assistant" / "release.sh")
        (release / "image").write_text(image)
        for flag in flags:
            (release / flag).touch()
        os.utime(release, (mtime, mtime))

    def run(self, sha, *command, stdin=""):
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DOCKER": str(self.docker),
            "FREE_MB": str(self.free_mb),
        }
        script = self.base / "releases" / sha / "portal-assistant" / "release.sh"
        return subprocess.run(
            ["bash", str(script), *command], env=env, input=stdin, capture_output=True, text=True, timeout=60, check=False
        )

    def deploy(self, sha):
        return self.run(sha, "deploy", sha)

    def tag(self, name):
        path = self.docker / "tags" / f"portal-assistant:{name}"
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
    assert server.state("current") == [A, "sha256:one"]
    assert server.tag("previous") is None

    result = server.run(A, "rollback")
    assert result.returncode != 0
    assert "Откатываться некуда" in result.stderr


def test_previous_image_is_tagged(server):
    two_releases(server)
    assert server.tag("latest") == "sha256:two"
    assert server.tag("previous") == "sha256:one"
    assert server.state("previous") == [A, "sha256:one"]


def test_rollback_returns_the_previous_release_once(server):
    two_releases(server)
    succeeded(server.run(B, "rollback"))
    assert server.tag("latest") == "sha256:one"
    assert server.state("current") == [A, "sha256:one"]

    result = server.run(B, "rollback")
    assert result.returncode != 0
    assert "уже на предыдущем" in result.stderr


def test_release_that_did_not_start_is_not_kept_as_good(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "broken", "start-fails")
    assert server.deploy(B).returncode != 0
    assert server.state("current") == [A, "sha256:one"]
    assert server.tag("previous") == "sha256:one"

    succeeded(server.run(B, "rollback"))
    assert server.tag("latest") == "sha256:one"


def test_rollback_that_did_not_start_can_be_repeated(server):
    two_releases(server)
    flag = server.base / "releases" / A / "start-fails"
    flag.touch()
    assert server.run(B, "rollback").returncode != 0
    assert server.state("current") == [B, "sha256:two"]

    flag.unlink()
    succeeded(server.run(B, "rollback"))
    assert server.state("current") == [A, "sha256:one"]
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
    assert server.images() == {"sha256:portal", "sha256:two", "sha256:three"}
    succeeded(server.run(newest, "rollback"))
    assert server.tag("latest") == "sha256:two"


def test_failed_build_leaves_the_running_image(server):
    server.upload(A, "one")
    succeeded(server.deploy(A))
    server.upload(B, "two", "build-fails")
    assert server.deploy(B).returncode != 0
    assert server.tag("latest") == "sha256:one"
    assert server.state("current") == [A, "sha256:one"]


def test_same_image_keeps_the_rollback_point(server):
    two_releases(server)
    succeeded(server.deploy(B))
    assert server.tag("previous") == "sha256:one"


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
