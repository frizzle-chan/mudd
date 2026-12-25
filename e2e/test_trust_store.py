"""Whether the image could verify the certificate of the real Discord.

Every other scenario replaces the image's trust store by the fake's, so they
all pass on an image without any CA certificates, which could never log in.
Here the fake's CA is only added to the bundles that the image already has,
and the bot must find one of them by itself.
"""

from __future__ import annotations

import secrets
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from conftest import IMAGE, image_config
from container import Harness, Runtime

# Where OpenSSL looks: Debian and Wolfi, python-build-standalone, Fedora, SUSE
USUAL_PLACES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
)
# Mozilla's list has well over a hundred.
ENOUGH = 50


@dataclass(frozen=True)
class OwnTrustStore(Runtime):
    """Creates containers without the variables that name the fake's CA."""

    def __call__(self, *args: str, **kwargs: Any) -> str:
        if args[0] == "create":
            hidden = ("SSL_CERT_", "REQUESTS_CA_", "CURL_CA_")
            pairs = list(zip(args, (*args[1:], ""), strict=True))
            drop = {
                i
                for i, (a, b) in enumerate(pairs)
                if a == "-e" and b.startswith(hidden)
            }
            args = tuple(a for i, a in enumerate(args) if not {i, i - 1} & drop)
        return super().__call__(*args, **kwargs)


@pytest.fixture
def bundles(tmp_path: Path) -> Iterator[dict[str, bytes]]:
    """The image's own CA bundles by path, read without running anything."""
    environment = image_config("{{range .Config.Env}}{{println .}}{{end}}")
    told = [
        line.partition("=")[2]
        for line in environment.splitlines()
        if line.startswith("SSL_CERT_FILE=")
    ]
    runtime = Runtime.detect()
    container = f"e2e-{secrets.token_hex(4)}-files"
    runtime("create", "--name", container, "--network", "none", IMAGE)
    found = {}
    try:
        for number, path in enumerate(dict.fromkeys([*told, *USUAL_PLACES])):
            copy = tmp_path / str(number)
            # -L, since many of them are links
            command = [runtime.binary, "cp", "-L", f"{container}:{path}", str(copy)]
            if runtime.is_podman:  # always follows links and has no such option
                command.remove("-L")
            done = subprocess.run(command, capture_output=True, check=False)
            if done.returncode == 0 and copy.is_file():
                found[path] = copy.read_bytes()
        yield found
    finally:
        runtime("rm", "--force", container)


def test_the_image_trusts_public_certificates(bundles: dict[str, bytes]) -> None:
    sizes = {p: data.count(b"BEGIN CERTIFICATE") for p, data in bundles.items()}
    full = [path for path, number in sizes.items() if number >= ENOUGH]
    assert full, (
        "the image has no CA certificates, so it cannot connect to the real"
        f" Discord (certificates found: {sizes or 'none'})"
    )
    with Harness() as harness:
        sandbox = harness.sandbox
        sandbox.runtime = OwnTrustStore(
            sandbox.runtime.binary, sandbox.runtime.is_podman
        )
        mounts = {}
        for number, path in enumerate(full):
            extended = harness.ca.directory / f"extended-{number}.crt"
            extended.write_bytes(bundles[path] + b"\n" + harness.ca.path.read_bytes())
            mounts[extended] = path
        guild = harness.discord.add_guild("Mudd")
        env = {
            "DISCORD_TOKEN": harness.discord.token,
            "GUILD_ID": guild["id"],
            "DATABASE_URL": "postgresql://nobody@db:5432/none",  # it gets no further
        }
        bot = sandbox.run(IMAGE, env=env, mounts=mounts)
        harness.discord.check_bot_alive = bot.assert_running
        harness.discord.wait_until(
            lambda: ("GET", "/api/v10/users/@me", 200) in harness.discord.requests,
            what=f"the bot to log in, trusting only its own {full}. Does it look"
            " elsewhere for certificates (SSL_CERT_FILE, OpenSSL's default)?",
        )
