#!/usr/bin/env python3
"""Refuse third-party versions published less than 24 hours ago.

    tools/ci/check-cooldown.py                # every pin in the repository
    tools/ci/check-cooldown.py FILE...        # every pin in these files
    tools/ci/check-cooldown.py --young LOCK   # "name<version" for each too-new
                                              # package in an apko.lock.json

Most malicious releases are found and pulled within a day. A date that can't be
found is a failure, not a pass. Dates come from the registry, not the publisher:

  uv.lock            upload-time, which PyPI reports
  apko.lock.json     Last-Modified of the .apk
  Bazel modules      Last-Modified of source.json in the Bazel Central Registry
  GitHub downloads   the release and its files (aqua.yaml, .bazelversion, URLs)
  other archives     Last-Modified of the .tar.gz
  container images   Last-Modified of the image's config (name:tag@sha256:...)

GitHub allows 60 anonymous lookups an hour; set GH_TOKEN for more.
COOLDOWN_HOURS can raise the limit, never lower it. Standard library only.
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

HOURS = max(24.0, float(os.environ.get("COOLDOWN_HOURS") or 24))
UTC = timezone.utc  # noqa: UP017 - datetime.UTC needs Python 3.11
BCR = "https://bcr.bazel.build/modules"
IMAGE = re.compile(
    r"\b((?:[a-z0-9-]+\.)+[a-z]+/[a-z0-9._/-]+)(?::[\w][\w.-]*)?@(sha256:[0-9a-f]{64})"
)
DOWNLOAD = re.compile(
    r"https://github\.com/([\w.-]+/[\w.-]+)/releases/download/([\w.%+-]+)/"
)
ARCHIVE = re.compile(r"https://(?!github\.com/)[\w./-]+/([\w.-]+)\.tar\.gz")
MANIFESTS = ", ".join(
    f"application/vnd.{kind}+json"
    for kind in (
        "oci.image.index.v1",
        "oci.image.manifest.v1",
        "docker.distribution.manifest.list.v2",
        "docker.distribution.manifest.v2",
    )
)


def pins(path, text):
    """Every third-party pin in a file: (kind, name, version)."""
    base = path.rsplit("/", 1)[-1]
    if base == "uv.lock":
        for url, rest in re.findall(r'\{ url = "([^"]+)"([^}\n]*)\}', text):
            when = re.search(r'upload-time = "([^"]+)"', rest)
            yield "pypi", url, when[1] if when else ""
    elif base == "apko.lock.json":
        for package in json.loads(text)["contents"]["packages"]:
            yield "wolfi", package["url"], package["version"]
    elif base == "MODULE.bazel.lock":
        # source.json is recorded only for the modules actually selected.
        for url in re.findall(r'"(https://[^"]+/source\.json)": "', text):
            yield "bcr", url, url.split("/")[-2]
    elif base == ".bazelversion":
        yield "github", "bazelbuild/bazel", text.strip()
    else:
        for repo, tag in DOWNLOAD.findall(text):
            yield "github", repo, urllib.parse.unquote(tag)
        for match in ARCHIVE.finditer(text):
            yield "archive", match[0], match[1]
        for repo, digest in IMAGE.findall(text):
            yield "oci", repo, digest
    if base == "aqua.yaml":
        for ref in re.findall(r"^\s*ref: (\S+)", text, re.MULTILINE):
            yield "github", "aquaproj/aqua-registry", ref
        for name, version in re.findall(
            r"^- name: ([\w./-]+)@(\S+)", text, re.MULTILINE
        ):
            yield "github", "/".join(name.split("/")[:2]), version
    if base == "MODULE.bazel":
        module = r'bazel_dep\(name = "([^"]+)", version = "([^"]+)"'
        for name, version in re.findall(module, text):
            yield "bcr", f"{BCR}/{name}/{version}/source.json", version
        for releases in re.findall(r"\breleases = \[([^\]]*)\]", text):
            for tag in re.findall(r'"([^"]+)"', releases):
                yield "github", "astral-sh/python-build-standalone", tag


class DropAuth(urllib.request.HTTPRedirectHandler):
    """Blob stores refuse a request that carries the registry's token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        hosts = [urllib.parse.urlsplit(u).netloc for u in (req.full_url, newurl)]
        if new and hosts[0] != hosts[1]:
            new.remove_header("Authorization")
        return new


opener = urllib.request.build_opener(DropAuth)


def fetch(url, method="GET", **headers):
    headers.setdefault("User-Agent", "check-cooldown")
    request = urllib.request.Request(url, method=method, headers=headers)
    with opener.open(request, timeout=30) as response:
        return response.headers, response.read()


def iso(text):
    text = re.sub(r"\.\d+", "", text).replace("Z", "+00:00")
    when = datetime.fromisoformat(text)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def last_modified(url):
    return parsedate_to_datetime(fetch(url, "HEAD")[0]["Last-Modified"])


def github(repo, tag):
    token = os.environ.get("GH_TOKEN")
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    tag = urllib.parse.quote(tag, safe="")
    url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    release = json.loads(fetch(url, **auth)[1])
    # A file replaced after the release counts as new.
    files = [asset["updated_at"] for asset in release["assets"]]
    return max(map(iso, [release["published_at"], *files]))


def oci(repo, digest):
    host, name = repo.split("/", 1)
    api = f"https://{'registry-1.docker.io' if host == 'docker.io' else host}/v2/{name}"
    headers = {"Accept": MANIFESTS}
    try:
        body = fetch(f"{api}/manifests/{digest}", **headers)[1]
    except urllib.error.HTTPError as error:
        if error.code != 401:
            raise
        ask = dict(re.findall(r'(\w+)="([^"]*)"', error.headers["WWW-Authenticate"]))
        query = {"service": ask.get("service", ""), "scope": f"repository:{name}:pull"}
        answer = fetch(f"{ask['realm']}?{urllib.parse.urlencode(query)}")[1]
        token = json.loads(answer)
        token = token.get("token") or token["access_token"]
        headers["Authorization"] = f"Bearer {token}"
        body = fetch(f"{api}/manifests/{digest}", **headers)[1]
    manifest = json.loads(body)
    images = [manifest]
    if "manifests" in manifest:
        images = [
            json.loads(fetch(f"{api}/manifests/{m['digest']}", **headers)[1])
            for m in manifest["manifests"]
            if m.get("platform", {}).get("architecture") in ("amd64", "arm64")
        ]
    return max(
        parsedate_to_datetime(
            fetch(f"{api}/blobs/{image['config']['digest']}", **headers)[0][
                "Last-Modified"
            ]
        )
        for image in images
    )


def published(pin):
    kind, name, version = pin
    if kind == "pypi":
        return iso(version)
    if kind == "github":
        return github(name, version)
    if kind == "oci":
        return oci(name, version)
    return last_modified(name)  # wolfi, bcr, archive


def too_new(found):
    """(pin, problem, known) for each pin that isn't old enough."""
    now = datetime.now(UTC)

    def check(pin):
        try:
            when = published(pin)
        except Exception as error:  # noqa: BLE001 - any problem fails the check
            problem = f"can't tell when it was published: {error!r}"
            return pin, problem, False
        if now - when < timedelta(hours=HOURS):
            return pin, f"published {when:%Y-%m-%d %H:%M} UTC", True
        return None

    with ThreadPoolExecutor(8) as pool:
        return [bad for bad in pool.map(check, found) if bad]


def in_files(paths):
    found = {}
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as file:
            for pin in pins(path, file.read()):
                found.setdefault(pin, path)
    return found


def main(args):
    if args[:1] == ["--young"]:
        for (_, url, version), problem, known in too_new(in_files(args[1:])):
            if not known:
                sys.exit(f"{url}: {problem}")
            name = url.rsplit("/", 1)[1].removesuffix(f"-{version}.apk")
            print(f"{name}<{version}")
        return 0
    if not args:
        git = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
        listed = subprocess.run(git, check=True, capture_output=True, text=True).stdout
        args = [p for p in listed.split("\0") if os.path.isfile(p)]
        args = [p for p in args if not p.endswith((".md", ".py"))]
    found = in_files(args)
    bad = too_new(found)
    for pin, problem, _ in bad:
        print(f"{found[pin]}: {pin[1]} {pin[2]}: {problem}", file=sys.stderr)
    if bad:
        print(f"Third-party versions wait {HOURS:g} hours.", file=sys.stderr)
        return 1
    print(f"{len(found)} pinned versions are at least {HOURS:g} hours old")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
