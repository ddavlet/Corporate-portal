"""Limits and prohibitions of the containers, and what the make targets may do on the server.

The checks go over all services: shell and fetch are covered as soon as they appear.
"""
import re
from pathlib import Path

import pytest
import yaml

from portal_assistant.sandbox import fetch_client, shell_client

ROOT = Path(__file__).parents[2]
SERVICE_DIR = ROOT / "portal-assistant"
COMPOSE = yaml.safe_load((SERVICE_DIR / "docker-compose.yml").read_text("utf-8"))
SERVICES = COMPOSE["services"]
MAKEFILE = (ROOT / "Makefile").read_text("utf-8")
RELEASE = (SERVICE_DIR / "release.sh").read_text("utf-8")

BRAIN = "portal_assistant"
SHELL = "portal_assistant_shell"
FETCH = "portal_assistant_fetch"
SOCKET_DIR = "/run/portal-assistant-shell"
# Memory, CPU, pids of the plan; a new container has to be added here.
LIMITS = {
    BRAIN: ("384m", 0.5, 128),
    SHELL: ("448m", 0.5, 128),
    FETCH: ("128m", 0.25, 64),
}
SECRET_RE = re.compile(r"TOKEN|KEY|PASSWORD|SECRET|USER|_ID$")
TARGETS = (
    "assistant-deploy",
    "assistant-refresh-code",
    "assistant-logs",
    "assistant-status",
    "assistant-stop",
    "assistant-rollback",
    "assistant-check",
    "assistant-memory-import",
    "assistant-memory-export",
)

every_service = pytest.mark.parametrize("name", SERVICES)


def recipe(target):
    match = re.search(rf"^{target}:.*\n((?:\t.*\n|\n)+)", MAKEFILE, re.MULTILINE)
    assert match, target
    return match.group(1)


@every_service
def test_nothing_of_the_host_is_shared(name):
    service = SERVICES[name]
    forbidden = {"ports", "expose", "env_file", "privileged", "cap_add", "devices", "pid", "ipc", "uts", "userns_mode"}
    assert not forbidden & set(service)
    assert service.get("network_mode") in (None, "none")
    for volume in service.get("volumes", []):
        source = volume["source"] if isinstance(volume, dict) else volume.split(":")[0]
        # A name from the top-level section is a volume, anything else would be a path of the host.
        assert source in COMPOSE["volumes"]


def test_volumes_and_networks_are_own():
    for volume in COMPOSE["volumes"].values():
        options = (volume or {}).get("driver_opts", {})
        assert not (volume or {}).get("external")
        assert options.get("type", "tmpfs") == "tmpfs"
    for network in COMPOSE["networks"].values():
        assert not network.get("external")


@every_service
def test_container_is_hardened(name):
    service = SERVICES[name]
    user = str(service["user"]).split(":")[0]
    assert user.isdigit()
    assert int(user) > 0
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]


@every_service
def test_container_is_limited(name):
    service = SERVICES[name]
    memory, cpus, pids = LIMITS[name]
    assert service["mem_limit"] == service["memswap_limit"] == memory
    assert service["cpus"] == cpus
    assert service["pids_limit"] == pids
    assert service["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
    assert all("size=" in mount for mount in service.get("tmpfs", []))


@every_service
def test_variables_are_passed_by_name(name):
    environment = SERVICES[name].get("environment", {})
    assert isinstance(environment, dict)
    for variable, value in environment.items():
        # A literal value would be a secret or a setting hidden in the repository.
        assert re.fullmatch(rf"\$\{{{variable}(:\?|:-)\}}", str(value)), variable
        if name != BRAIN:
            assert not SECRET_RE.search(variable)


def test_variables_are_documented():
    example = (ROOT / ".env.example").read_text("utf-8")
    for service in SERVICES.values():
        for variable in service.get("environment", {}):
            assert re.search(rf"^{variable}=", example, re.MULTILINE), variable


def test_shell_has_no_network_and_no_variables():
    service = SERVICES[SHELL]
    assert service["network_mode"] == "none"
    assert not {"networks", "environment", "env_file", "ports"} & set(service)
    assert service["user"] != SERVICES[BRAIN]["user"]
    work = next(mount for mount in service["tmpfs"] if mount.startswith("/work:"))
    assert "size=200m" in work


def test_server_of_the_shell_is_the_first_process():
    """Commands have its uid: any other process they could stop and take its place."""
    assert not SERVICES[SHELL].get("init")
    dockerfile = (SERVICE_DIR / "shell" / "Dockerfile").read_text("utf-8")
    # Not the shell form: PID 1 would be sh.
    assert re.search(r'^CMD \["python", "/app/server\.py"\]$', dockerfile, re.MULTILINE)
    assert "ENTRYPOINT" not in dockerfile


def test_shell_restarts_and_checks_its_own_health():
    service = SERVICES[SHELL]
    assert service["restart"] == "unless-stopped"
    assert service["healthcheck"]["test"] == ["CMD", "python", "/app/server.py", "--healthcheck"]
    dockerfile = (SERVICE_DIR / "shell" / "Dockerfile").read_text("utf-8")
    assert re.search(r"^COPY server\.py /app/server\.py$", dockerfile, re.MULTILINE)


def test_containers_share_only_the_socket():
    assert SERVICES[SHELL]["volumes"] == [f"portal_assistant_shell_socket:{SOCKET_DIR}"]
    shared = [volume for volume in SERVICES[BRAIN]["volumes"] if "shell" in volume]
    assert shared == [f"portal_assistant_shell_socket:{SOCKET_DIR}:ro"]
    options = COMPOSE["volumes"]["portal_assistant_shell_socket"]["driver_opts"]
    assert options["type"] == "tmpfs"
    assert "size=1m" in options["o"].split(",")
    server = (SERVICE_DIR / "shell" / "server.py").read_text("utf-8")
    assert f'SOCKET = "{SOCKET_DIR}/shell.sock"' in server
    assert str(shell_client.SOCKET) == f"{SOCKET_DIR}/shell.sock"


def test_every_container_of_the_plan_is_here():
    assert set(SERVICES) == set(LIMITS)


def test_fetch_has_its_own_network_and_no_variables():
    service = SERVICES[FETCH]
    assert service["networks"] == ["fetch"]
    assert SERVICES[BRAIN]["networks"] == ["brain"]
    assert not {"network_mode", "environment", "env_file", "tmpfs"} & set(service)
    assert len({service["user"] for service in SERVICES.values()}) == len(SERVICES)
    # The rules of the firewall name these subnets.
    subnets = {name: network["ipam"]["config"][0]["subnet"] for name, network in COMPOSE["networks"].items()}
    assert subnets == {"brain": "10.213.10.0/28", "fetch": "10.213.20.0/28"}


def test_names_are_not_resolved_by_the_host():
    for name in (BRAIN, FETCH):
        assert SERVICES[name]["dns"] == ["1.1.1.1", "8.8.8.8"]


def test_fetch_shares_only_its_socket():
    directory = "/run/portal-assistant-fetch"
    assert SERVICES[FETCH]["volumes"] == [f"portal_assistant_fetch_socket:{directory}"]
    assert [volume for volume in SERVICES[BRAIN]["volumes"] if "fetch" in volume] == [
        f"portal_assistant_fetch_socket:{directory}:ro"
    ]
    options = COMPOSE["volumes"]["portal_assistant_fetch_socket"]["driver_opts"]
    assert options["type"] == "tmpfs"
    assert {"size=1m", "uid=10003", "gid=10003"} <= set(options["o"].split(","))
    assert str(fetch_client.SOCKET) == f"{directory}/fetch.sock"


def test_fetch_image():
    dockerfile = (SERVICE_DIR / "fetch" / "Dockerfile").read_text("utf-8")
    assert re.search(r"^USER 10003:10003$", dockerfile, re.MULTILINE)
    assert re.search(r'^CMD \["python", "/app/server\.py"\]$', dockerfile, re.MULTILINE)
    copied = re.search(r"^COPY (.+) /app/$", dockerfile, re.MULTILINE).group(1).split()
    ignored = (SERVICE_DIR / "fetch" / "Dockerfile.dockerignore").read_text("utf-8").split()
    assert ignored == ["*", *(f"!{name}" for name in copied)]
    assert all((SERVICE_DIR / "fetch" / name).is_file() for name in copied)
    service = SERVICES[FETCH]
    assert service["restart"] == "unless-stopped"
    assert service["healthcheck"]["test"] == ["CMD", "python", "/app/server.py", "--healthcheck"]


def test_address_of_the_server_is_not_in_the_repository():
    known = {"1.1.1.1", "8.8.8.8", "127.0.0.1"}
    for name in ("docker-compose.yml", "release.sh", "portal_assistant/selfcheck.py"):
        found = set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", (SERVICE_DIR / name).read_text("utf-8")))
        assert {address for address in found if not address.startswith("10.213.")} <= known


def test_brain_does_not_wait_for_the_shell():
    assert all("depends_on" not in service for service in SERVICES.values())


def test_shell_image():
    dockerfile = (SERVICE_DIR / "shell" / "Dockerfile").read_text("utf-8")
    assert re.search(r"^USER 10002:10002$", dockerfile, re.MULTILINE)
    ignored = (SERVICE_DIR / "shell" / "Dockerfile.dockerignore").read_text("utf-8").split()
    assert ignored == ["*", "!server.py", "!code"]


def test_portal_directory_is_only_asked_for_its_version():
    pack = re.search(r"^ASSISTANT_PACK_CODE +=((?:.*\\\n)*.*)", MAKEFILE, re.MULTILINE).group(1)
    assert re.findall(r"ssh .*", pack) == ['ssh $(SERVER) "git -C $(REMOTE_DIR) rev-parse HEAD" </dev/null); \\']


def test_image_runs_without_root_and_copies_only_code():
    dockerfile = (SERVICE_DIR / "Dockerfile").read_text("utf-8")
    assert re.search(r"^USER 10001:10001$", dockerfile, re.MULTILINE)
    assert (SERVICE_DIR / ".dockerignore").read_text("utf-8").splitlines()[0] == "*"


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "shell/Dockerfile", "fetch/Dockerfile"])
def test_image_has_the_label_its_removal_looks_for(dockerfile):
    label = re.search(r"^IMAGE_LABEL=(\S+)$", RELEASE, re.MULTILINE).group(1)
    assert re.search(rf"^LABEL {re.escape(label)}$", (SERVICE_DIR / dockerfile).read_text("utf-8"), re.MULTILINE)


def test_image_has_no_test_packages():
    assert "requirements-dev" not in (SERVICE_DIR / "Dockerfile").read_text("utf-8")
    assert not re.search(r"pytest|yaml", (SERVICE_DIR / "requirements.txt").read_text("utf-8"), re.IGNORECASE)


def test_healthcheck_does_not_load_the_service():
    assert SERVICES[BRAIN]["healthcheck"]["test"] == ["CMD", "python", "-m", "portal_assistant.healthcheck"]


@pytest.mark.parametrize("target", TARGETS)
def test_target_is_listed(target):
    assert target in MAKEFILE.split(".PHONY:", 1)[1].split("\n", 1)[0].split()
    assert f"make {target}" in MAKEFILE


@pytest.mark.parametrize("text", [*(recipe(target) for target in TARGETS), RELEASE], ids=[*TARGETS, "release.sh"])
def test_portal_and_data_are_not_touched(text):
    commands = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for forbidden in (r"git pull", r"\bdown\b", r"\bprune\b", r"volume rm", r"--volumes", r"docker-compose\.ya?ml.*n8n", r"deploy\.sh"):
        assert not re.search(forbidden, commands), forbidden
    # The portal directory is only the place of the .env file.
    for match in re.finditer(r"corporate-portal\S*", commands):
        assert match.group(0).strip("\"'") == "corporate-portal/.env"
    assert "REMOTE_DIR" not in commands


def test_only_main_is_released():
    text = recipe("assistant-deploy")
    assert "git archive" in text
    assert "origin/main" in text


def test_previous_image_is_made_and_checked_before_the_start():
    deploy = RELEASE.split("\ndeploy() {", 1)[1].split("\n}", 1)[0]
    order = [deploy.index(step) for step in ("check_space", "docker build", "save_previous", '"$IMAGE:latest"', "start ")]
    assert order == sorted(order)
    save = RELEASE.split("\nsave_previous() {", 1)[1].split("\n}", 1)[0]
    assert 'docker tag "$current_id" "$IMAGE:previous"' in save
    assert '[ "$(image_id "$IMAGE:previous")" = "$current_id" ] || fail' in save


@pytest.mark.parametrize("function", ["deploy", "refresh_code", "rollback"])
def test_release_is_recorded_only_after_the_check(function):
    body = RELEASE.split(f"\n{function}() {{", 1)[1].split("\n}", 1)[0]
    order = [body.index(step) for step in ("stop_unless_checked", "check_or_fail", '>"$BASE/current"')]
    assert order == sorted(order)
    assert body.count("check_or_fail") >= 1


def test_rollback_refuses_without_the_previous_image():
    rollback = RELEASE.split("\nrollback() {", 1)[1].split("\n}", 1)[0]
    assert rollback.index("Откатываться некуда") < rollback.index("docker tag")
