"""Run any image next to the fake Discord, with no way out to the real one.

    app container --- internal network --- gate container --- test process
                      (no route out)       (relay, gate.py)    (FakeDiscord)

The image is a black box: it only gets environment variables and read-only
file mounts, exactly like in production, and needs no shell, curl or Python.
On the internal network Discord's host names resolve to the gate, which relays
port 443 to the fake. The image trusts the fake because SSL_CERT_FILE (OpenSSL)
and REQUESTS_CA_BUNDLE (requests/certifi) name a CA that is created for the run
and thrown away; as they replace the image's trust store, it would not even
accept the real Discord's certificate.

    with Harness(publish=[Publish(8080)]) as harness:
        guild = harness.discord.add_guild("Test")
        harness.sandbox.run("postgres:18", name="db", env={...})
        bot = harness.run_bot(image, env={"GUILD_ID": guild["id"], ...})
        bot.wait_http(8080, "/healthz")

Isolation fails closed: ``Sandbox`` refuses to start an image unless a probe on
the same network has just failed to reach the internet, and each container is
checked to be on that one internal network before it is started.

Works with docker or podman (E2E_CONTAINER_RUNTIME picks one), on macOS and, by
design, on Linux CI. E2E_GATE_IMAGE replaces the relay image, which needs
python3, plus sh and ip for ``dead_end_route``. E2E_ARTIFACTS names a directory
that receives the full container logs.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fake_discord import DISCORD_HOSTS, FakeDiscord

GATE_IMAGE = os.environ.get("E2E_GATE_IMAGE", "docker.io/library/python:3.13-alpine")
CA_PATH = "/e2e/ca.pem"
# Matches the shape of real bot tokens; the harness refuses to handle one.
_REAL_TOKEN = re.compile(r"[\w-]{23,30}\.[\w-]{6,7}\.[\w-]{27,}")
# Anything that could give the image another way out.
_FORBIDDEN_ARGS = re.compile(
    r"--(net|network|add-host|dns|privileged|cap-add|device|link|publish|http-proxy"
    r"|volumes-from|pod|userns|security-opt)\b|-p\b|-P\b"
)

_PROBE = """
import socket, sys
gate, names = sys.argv[1], sys.argv[2].split(",")
for name in names:
    found = {i[4][0] for i in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)}
    if found != {gate}:
        sys.exit(f"LEAK: {name} resolves to {found}, not to the gate {gate}")
# Cloudflare: 1.1.1.1, discord.com's own range, and the same over IPv6.
for ip in ("1.1.1.1", "162.159.135.232", "162.159.128.233", "2606:4700:4700::1111"):
    try:
        socket.create_connection((ip, 443), 2).close()
    except OSError:
        continue
    sys.exit(f"LEAK: {ip}:443 is reachable")
query = b"\\0\\1\\1\\0\\0\\1" + bytes(6) + b"\\7discord\\3com\\0\\0\\1\\0\\1"
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
    udp.settimeout(2)
    try:
        udp.sendto(query, ("8.8.8.8", 53))
        udp.recv(512)
    except OSError:
        print("isolated")
    else:
        sys.exit("LEAK: 8.8.8.8 answers over UDP")
"""


class ContainerError(AssertionError):
    pass


# ------------------------------------------------------------------- runtime


@dataclass(frozen=True)
class Runtime:
    """The docker or podman command line."""

    binary: str
    is_podman: bool

    @classmethod
    def detect(cls) -> Runtime:
        chosen = os.environ.get("E2E_CONTAINER_RUNTIME")
        candidates = (
            [chosen] if chosen else ["docker", "podman", "/opt/podman/bin/podman"]
        )
        for name in candidates:
            path = shutil.which(name)
            if path is None:
                continue
            probe = subprocess.run([path, "info"], capture_output=True, text=True)
            if probe.returncode == 0:
                version = subprocess.run(
                    [path, "--version"], capture_output=True, text=True
                )
                return cls(path, "podman" in version.stdout.lower())
        raise ContainerError(f"no working container runtime among {candidates}")

    def __call__(self, *args: str, timeout: float = 300, check: bool = True) -> str:
        done = subprocess.run(
            [self.binary, *args], capture_output=True, text=True, timeout=timeout
        )
        if check and done.returncode != 0:
            raise ContainerError(f"{args[0]} failed: {done.stderr.strip()}")
        return done.stdout.strip()


# -------------------------------------------------------------- certificates


class ThrowawayCA:
    """A CA that exists for one test run. Needs the openssl command."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "ca.pem"
        config = directory / "openssl.cnf"
        config.write_text(
            "[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ca\n"
            "[dn]\nCN=e2e throwaway CA\n"
            "[ca]\nbasicConstraints=critical,CA:TRUE\n"
            "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
        )
        self._key("ca.key")
        self._openssl(
            *("req", "-x509", "-new", "-key", "ca.key", "-sha256", "-days", "2"),
            *("-config", "openssl.cnf", "-out", "ca.pem"),
        )
        self.path.chmod(0o644)  # read by whatever user the image runs as

    def _openssl(self, *args: str) -> None:
        done = subprocess.run(
            ["openssl", *args], cwd=self.directory, capture_output=True, text=True
        )
        if done.returncode != 0:
            raise ContainerError(f"openssl {args[0]} failed: {done.stderr}")

    def _key(self, name: str) -> None:
        curve = ("-name", "prime256v1", "-genkey", "-noout", "-out", name)
        self._openssl("ecparam", *curve)

    def server_context(self, names: Iterable[str]) -> ssl.SSLContext:
        """A TLS server context with a certificate for exactly these names."""
        sans = ",".join(f"DNS:{name}" for name in names)
        (self.directory / "leaf.ext").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\n"
            f"authorityKeyIdentifier=keyid\nsubjectAltName={sans}\n"
        )
        self._key("leaf.key")
        self._openssl(
            *("req", "-new", "-key", "leaf.key", "-subj", "/CN=e2e fake"),
            *("-config", "openssl.cnf", "-out", "leaf.csr"),
        )
        self._openssl(
            *("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key"),
            *("-CAcreateserial", "-days", "2", "-sha256", "-extfile", "leaf.ext"),
            *("-out", "leaf.pem"),
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            self.directory / "leaf.pem", self.directory / "leaf.key"
        )
        return context


# ------------------------------------------------------------------- sandbox


@dataclass(frozen=True)
class Publish:
    """Let the test process reach ``port`` of the container called ``target``."""

    port: int
    target: str = "app"
    proto: str = "tcp"


@dataclass(frozen=True)
class HostService:
    """Let containers reach a server of the test process as ``name:port``.

    That server must listen on ``bind_host()``: loopback is enough on macOS,
    but not on Linux.
    """

    name: str
    port: int
    host_port: int
    proto: str = "tcp"


class Container:
    """A running (or finished) container in a sandbox."""

    def __init__(self, sandbox: Sandbox, name: str, alias: str) -> None:
        self.sandbox, self.name, self.alias = sandbox, name, alias

    def _inspect(self, template: str) -> str:
        return self.sandbox.runtime("inspect", "--format", template, self.name)

    @property
    def running(self) -> bool:
        return self._inspect("{{.State.Running}}") == "true"

    @property
    def exit_code(self) -> int:
        return int(self._inspect("{{.State.ExitCode}}"))

    @property
    def user(self) -> str:
        """The user the image runs as ("" means root)."""
        return self._inspect("{{.Config.User}}")

    def logs(self, tail: int | None = None) -> str:
        limit = [] if tail is None else ["--tail", str(tail)]
        done = subprocess.run(
            [self.sandbox.runtime.binary, "logs", *limit, self.name],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        return done.stdout

    def stop(self, timeout: int = 10) -> int:
        """SIGTERM, as Kubernetes does; the exit code is 137 if it was ignored."""
        self.sandbox.runtime("stop", "-t", str(timeout), self.name)
        return self.exit_code

    def restart(self) -> None:
        self.sandbox.runtime("restart", "-t", "10", self.name)

    def wait(self, timeout: float = 60) -> int:
        """Wait for a container that is meant to finish; returns its exit code."""
        deadline = time.monotonic() + timeout
        while self.running:
            if time.monotonic() > deadline:
                raise ContainerError(f"{self.alias} still runs after {timeout}s")
            time.sleep(0.2)
        return self.exit_code

    def assert_running(self) -> None:
        if not self.running:
            raise ContainerError(
                f"{self.alias} exited with {self.exit_code}; its last output:\n"
                f"{self.logs(tail=60)}"
            )

    def wait_log(self, pattern: str, timeout: float = 60) -> re.Match[str]:
        deadline = time.monotonic() + timeout
        while True:
            if match := re.search(pattern, self.logs()):
                return match
            self.assert_running()
            if time.monotonic() > deadline:
                raise ContainerError(
                    f"{self.alias} never logged {pattern!r}:\n{self.logs(tail=60)}"
                )
            time.sleep(0.2)

    def url(self, port: int, path: str = "/") -> str:
        host, published = self.sandbox.address(port, self.alias)
        return f"http://{host}:{published}{path}"

    def wait_http(
        self, port: int, path: str = "/", *, status: int = 200, timeout: float = 60
    ) -> bytes:
        """Poll a published HTTP port until it answers with ``status``."""
        deadline = time.monotonic() + timeout
        last = "no answer"
        while True:
            try:
                with urllib.request.urlopen(self.url(port, path), timeout=5) as reply:
                    got, body = reply.status, reply.read()
            except urllib.error.HTTPError as error:
                got, body = error.code, error.read()
            except OSError as error:
                got, body, last = 0, b"", repr(error)
            if got == status:
                return body
            if got:
                last = f"HTTP {got}: {body[:500]!r}"
            self.assert_running()
            if time.monotonic() > deadline:
                raise ContainerError(
                    f"{self.alias}{path} never answered {status}; last: {last}\n"
                    f"{self.logs(tail=60)}"
                )
            time.sleep(0.25)


class Sandbox:
    """An internal network, its gate, and the containers under test."""

    def __init__(
        self,
        *,
        discord_port: int,
        ca: ThrowawayCA,
        publish: Sequence[Publish] = (),
        host_services: Sequence[HostService] = (),
        runtime: Runtime | None = None,
    ) -> None:
        self.runtime = runtime or Runtime.detect()
        self.ca = ca
        self.id = f"e2e-{secrets.token_hex(4)}"
        self.gate_ip = ""
        self._gate = f"{self.id}-gate"
        self._containers: list[Container] = []
        self._helpers = [f"{self.id}-probe"]
        self._addresses: dict[tuple[str, int, str], tuple[str, int]] = {}
        self._publish = {rule: 20000 + n for n, rule in enumerate(publish)}
        self._services = [
            *host_services,
            *(HostService(name, 443, discord_port) for name in DISCORD_HOSTS),
        ]
        self._closed = False
        atexit.register(self.close)
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _open(self) -> None:
        self.runtime(
            "network", "create", "--internal", "--label", "e2e-harness=1", self.id
        )
        rules: dict[tuple[str, int], dict[str, Any]] = {}
        for service in self._services:
            key = (service.proto, service.port)
            rule = {"proto": service.proto, "listen": service.port}
            rule |= {"host": "e2e-host", "port": service.host_port}
            if rules.setdefault(key, rule) != rule:
                raise ValueError(f"two host services share port {service.port}")
        ports: list[str] = []
        for item, listen in self._publish.items():
            rules[item.proto, listen] = {
                "proto": item.proto,
                "listen": listen,
                "host": item.target,
                "port": item.port,
            }
            ports += ["-p", f"127.0.0.1::{listen}/{item.proto}"]
        script = Path(__file__).with_name("gate.py").resolve()
        self.runtime(
            *("create", "--name", self._gate, "--label", "e2e-harness=1"),
            *("--add-host", "e2e-host:host-gateway", "--memory", "128m"),
            *self._no_proxy(),
            *("-v", f"{script}:/gate.py:ro", *ports),
            *(GATE_IMAGE, "python3", "-I", "-u", "/gate.py"),
            json.dumps(list(rules.values())),
        )
        aliases = sorted({service.name for service in self._services})
        flags = [flag for name in aliases for flag in ("--alias", name)]
        self.runtime("network", "connect", *flags, self.id, self._gate)
        self.runtime("start", self._gate)
        gate = Container(self, self._gate, "gate")
        gate.wait_log("gate ready", timeout=30)
        networks = json.loads(gate._inspect("{{json .NetworkSettings.Networks}}"))
        self.gate_ip = networks[self.id]["IPAddress"]
        for item, listen in self._publish.items():
            shown = self.runtime("port", self._gate, f"{listen}/{item.proto}")
            host, _, port = shown.splitlines()[0].rpartition(":")
            self._addresses[item.target, item.port, item.proto] = (host, int(port))
        self._prove_isolation(self.id)

    def _no_proxy(self) -> list[str]:
        # podman copies the host's proxy variables into containers by default
        return ["--http-proxy=false"] if self.runtime.is_podman else []

    def _prove_isolation(self, network: str) -> None:
        """Try to reach the internet from where the app will be; it must fail."""
        internal = self.runtime(
            "network", "inspect", "--format", "{{.Internal}}", self.id
        )
        if internal != "true":
            raise ContainerError(f"network {self.id} is not internal")
        verdict = self.runtime(
            *("run", "--rm", "--name", f"{self.id}-probe", "--network", network),
            *("--memory", "64m", *self._no_proxy()),
            *(GATE_IMAGE, "python3", "-I", "-c", _PROBE),
            *(self.gate_ip, ",".join(DISCORD_HOSTS)),
        )
        if verdict != "isolated":
            raise ContainerError(f"isolation probe said {verdict!r}")

    def _dead_end(self, name: str) -> str:
        """A network namespace whose default route leads nowhere.

        Some programs find their own address by "connecting" a UDP socket to a
        public address. That sends nothing, but it needs a route. This one ends
        on the internal network, where nobody answers for outside addresses.
        """
        holder = f"{self.id}-{name}-net"
        script = "ip route add default dev eth0 && echo routed && exec sleep 86400"
        self._helpers.append(holder)
        self.runtime(
            *("run", "--detach", "--name", holder, "--label", "e2e-harness=1"),
            *("--network", self.id, "--network-alias", name, "--memory", "32m"),
            *("--cap-add", "NET_ADMIN", GATE_IMAGE, "sh", "-c", script),
        )
        container = Container(self, holder, holder)
        container.wait_log("routed", timeout=20)
        self._check_networks(container)
        self._prove_isolation(f"container:{holder}")
        return holder

    def _check_networks(self, container: Container) -> None:
        networks = json.loads(container._inspect("{{json .NetworkSettings.Networks}}"))
        if set(networks) != {self.id}:
            raise ContainerError(f"refusing to start: on networks {set(networks)}")

    def address(
        self, port: int, target: str = "app", proto: str = "tcp"
    ) -> tuple[str, int]:
        """Where the test process reaches a published container port."""
        try:
            return self._addresses[target, port, proto]
        except KeyError:
            raise ValueError(
                f"{target}:{port}/{proto} is not published; pass Publish({port}, "
                f"{target!r}, {proto!r}) when creating the sandbox"
            ) from None

    def run(
        self,
        image: str,
        command: Sequence[str] = (),
        *,
        name: str = "app",
        env: Mapping[str, str] | None = None,
        mounts: Mapping[Path, str] | None = None,
        writable_mounts: Mapping[Path, str] | None = None,
        memory: str = "512m",
        platform: str | None = None,
        dead_end_route: bool = False,
        extra_args: Sequence[str] = (),
    ) -> Container:
        """Start ``image``; other containers reach it under ``name``.

        Set ``dead_end_route`` for an app that needs a default route to exist
        (it fails with "Network is unreachable" otherwise).
        """
        environment = {
            "SSL_CERT_FILE": CA_PATH,
            "SSL_CERT_DIR": "/e2e/no-other-certificates",
            "REQUESTS_CA_BUNDLE": CA_PATH,
            "CURL_CA_BUNDLE": CA_PATH,
            **(env or {}),
        }
        for key, value in environment.items():
            if _REAL_TOKEN.search(value):
                raise ContainerError(f"{key} looks like a real Discord token")
        if bad := [arg for arg in extra_args if _FORBIDDEN_ARGS.match(arg)]:
            raise ContainerError(f"{bad} could break the isolation")
        container = Container(self, f"{self.id}-{name}", name)
        args = ["create", "--name", container.name, "--label", "e2e-harness=1"]
        if dead_end_route:
            args += ["--network", f"container:{self._dead_end(name)}"]
        else:
            args += ["--network", self.id, "--network-alias", name]
        args += ["--memory", memory]
        args += [*self._no_proxy(), "-v", f"{self.ca.path.resolve()}:{CA_PATH}:ro"]
        for source, target in (mounts or {}).items():
            args += ["-v", f"{Path(source).resolve()}:{target}:ro"]
        for source, target in (writable_mounts or {}).items():
            args += ["-v", f"{Path(source).resolve()}:{target}"]
        for key, value in environment.items():
            args += ["-e", f"{key}={value}"]
        if platform is not None:
            args += ["--platform", platform]
        self.runtime(*args, *extra_args, image, *command, timeout=900)
        self._containers.append(container)
        if dead_end_route:  # shares the namespace that was just checked
            mode = container._inspect("{{.HostConfig.NetworkMode}}")
            if not mode.startswith("container:"):
                raise ContainerError(f"refusing to start: network mode {mode}")
        else:
            self._check_networks(container)
        self.runtime("start", container.name)
        return container

    def close(self) -> None:
        """Print the logs (pytest shows them if a test failed) and clean up."""
        if self._closed:
            return
        self._closed = True
        atexit.unregister(self.close)
        artifacts = os.environ.get("E2E_ARTIFACTS")
        for container in self._containers:
            output = container.logs()
            print(f"----- {container.name}: end of its output -----")
            print("\n".join(output.splitlines()[-80:]))
            if artifacts:
                Path(artifacts).mkdir(parents=True, exist_ok=True)
                Path(artifacts, f"{container.name}.log").write_text(output)
        names = [c.name for c in self._containers] + [*self._helpers, self._gate]
        # docker kills at once; podman would first wait out the stop timeout
        kill = ["-t", "0"] if self.runtime.is_podman else []
        for name in names:
            self.runtime("rm", "--force", *kill, "--volumes", name, check=False)
        self.runtime("network", "rm", self.id, check=False)


class Harness:
    """A fake Discord plus a sandbox wired to it: what most tests want."""

    def __init__(
        self,
        *,
        publish: Sequence[Publish] = (),
        host_services: Sequence[HostService] = (),
        discord: FakeDiscord | None = None,
    ) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix="e2e-", dir=_mountable())
        self.discord = discord or FakeDiscord()
        try:
            self.ca = ThrowawayCA(Path(self._directory.name))
            self.discord.start(ssl_context=self.ca.server_context(DISCORD_HOSTS))
            self.sandbox = Sandbox(
                discord_port=self.discord.port,
                ca=self.ca,
                publish=publish,
                host_services=host_services,
            )
        except BaseException:
            self.discord.stop()
            self._directory.cleanup()
            raise

    def __enter__(self) -> Harness:
        return self

    def run_bot(
        self,
        image: str,
        *,
        env: Mapping[str, str] | None = None,
        token_variable: str = "DISCORD_TOKEN",
        ready_timeout: float = 60,
        **kwargs: Any,
    ) -> Container:
        """Start the bot under test and wait until it is on the gateway."""
        env = {token_variable: self.discord.token, **(env or {})}
        bot = self.sandbox.run(image, env=env, **kwargs)
        self.discord.check_bot_alive = bot.assert_running
        self.discord.wait_ready(timeout=ready_timeout)
        return bot

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.sandbox.close()
        self.discord.stop()
        self._directory.cleanup()


def bind_host() -> str:
    """Where a server in the test process must listen to be a HostService."""
    return "127.0.0.1" if sys.platform == "darwin" else "0.0.0.0"


def _mountable() -> str | None:
    """A temp directory that the podman VM on macOS shares with the host."""
    return "/private/tmp" if sys.platform == "darwin" else None
