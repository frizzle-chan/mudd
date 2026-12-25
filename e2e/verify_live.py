"""Check that the mudd in the cluster is the right one and works.

Strictly read-only: it gets objects, reads logs and forwards a port to
/healthz. It never prints log messages, because they can quote players; of the
log only counts, logger names and exception types are shown.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from recfile import read_records

REPO = Path(__file__).resolve().parent.parent
NAMESPACE = "mudd"
FLUX = "flux-system"
CHECKS = {"discord", "guild", "database", "world"}

# An error is excused only if a Postgres restart explains it: it happened this
# close to the start of the new Postgres, and it was about connecting.
RESTART_WINDOW = (timedelta(minutes=5), timedelta(minutes=3))
CONNECTION_ERRORS = {
    "AdminShutdownError",
    "CancelledError",
    "CannotConnectNowError",
    "ConnectionDoesNotExistError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "TimeoutError",
}

# Time for the loops that run each minute to go wrong, as the pod has no probes
MIN_UPTIME = 180

type Obj = dict[str, Any]


class NotYet(Exception):
    """The rollout has not got this far; says which stage it is stuck at."""


class Broken(Exception):
    """A check failed and waiting will not mend it."""


class Cluster:
    """kubectl, limited to the verbs that cannot change anything."""

    def __init__(self) -> None:
        self.binary = os.environ.get("KUBECTL", "kubectl")
        version = [self.binary, "version", "--client"]
        try:
            done = subprocess.run(version, capture_output=True, check=False)
        except OSError:
            done = None
        if done is None or done.returncode:
            raise Broken(
                f"{self.binary!r} does not run here; install kubectl or set KUBECTL"
                " to its full path"
            )

    def read(self, verb: str, *args: str) -> str:
        assert verb in {"get", "logs"}
        command = [self.binary, "--request-timeout=30s", verb, *args]
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,  # kubectl may ask for a login and wait
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            raise NotYet(f"kubectl {verb} failed: {done.stderr.strip()[-300:]}")
        return done.stdout

    def get(self, *args: str, namespace: str = NAMESPACE) -> Obj:
        return json.loads(self.read("get", *args, "-n", namespace, "-o", "json"))

    def healthz(self, pod: str) -> Obj:
        """GET /healthz through a port-forward, so the image needs no curl."""
        forward = [self.binary, "port-forward", "-n", NAMESPACE, f"pod/{pod}", ":8080"]
        with subprocess.Popen(
            forward,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as tunnel:
            watchdog = threading.Timer(60, tunnel.kill)  # it has no timeout itself
            watchdog.start()
            try:
                assert tunnel.stdout is not None
                line = tunnel.stdout.readline()  # empty if kubectl gave up
                found = re.search(r"127\.0\.0\.1:(\d+)", line)
                if not found:
                    raise NotYet("cannot forward a port to the pod")
                url = f"http://127.0.0.1:{found[1]}/healthz"
                try:
                    with urllib.request.urlopen(url, timeout=30) as response:
                        return json.load(response)
                except urllib.error.HTTPError as unhealthy:  # 503 has a body too
                    return json.load(unhealthy)
                except (OSError, ValueError) as error:
                    raise NotYet(
                        f"/healthz does not answer yet ({type(error).__name__});"
                        " it listens once the migrations have succeeded"
                    ) from None
            finally:
                watchdog.cancel()
                tunnel.terminate()


@dataclass
class Running:
    pod: str
    uid: str
    commit: str
    health: Obj
    restarts: int
    created: datetime
    started: datetime
    last_exit: Obj


def when(stamp: str) -> datetime:
    """A Kubernetes time stamp in UTC (kubectl logs uses the local offset)."""
    microseconds = re.sub(r"(\.\d{6})\d*", r"\1", stamp)
    return datetime.fromisoformat(microseconds).astimezone(UTC)


def tag_commit(image: str) -> str:
    """The short sha in an image tag made for Flux (<time>-<sha>)."""
    found = re.search(r":\d{14}-([0-9a-f]{7,40})(?:@|$)", image)
    return found[1] if found else ""


def same_commit(one: str, other: str) -> bool:
    shorter, longer = sorted((one, other), key=len)
    return len(shorter) >= 7 and longer.startswith(shorter)


def condition(obj: Obj, kind: str) -> Obj:
    conditions = obj.get("status", {}).get("conditions", [])
    return next((c for c in conditions if c["type"] == kind), {})


def why_not_deployed(cluster: Cluster, expected: str, image: str) -> str:
    """Which part of the pipeline has not brought the commit here."""
    here = f"the Deployment still has {tag_commit(image) or image}"
    policy = cluster.get("imagepolicies.image.toolkit.fluxcd.io/mudd", namespace=FLUX)
    latest = policy.get("status", {}).get("latestRef", {}).get("tag", "")
    if not same_commit(tag_commit(f":{latest}"), expected):
        return (
            f"{here}, and Flux knows no image of {expected[:7]} (its newest is"
            f" {latest}). Did the image build push it? Flux looks every 10 minutes"
        )
    apps = cluster.get(
        "kustomizations.kustomize.toolkit.fluxcd.io/apps", namespace=FLUX
    )
    ready = condition(apps, "Ready")
    return (
        f"{here}, although Flux has found the image of {expected[:7]}. Kustomization"
        f" apps: Ready={ready.get('status')}, {ready.get('message', '')[:300]}"
    )


def rolled_out(cluster: Cluster, expected: str | None) -> Running:
    """The one pod that runs the wanted image and is healthy, or NotYet."""
    deployment = cluster.get("deployment/mudd")
    [container] = deployment["spec"]["template"]["spec"]["containers"]
    image = container["image"]
    if expected and not same_commit(tag_commit(image), expected):
        raise NotYet(why_not_deployed(cluster, expected, image))

    pods = cluster.get("pods", "-l", "app=mudd")["items"]
    pods = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    pods = [p for p in pods if p["spec"]["containers"][0]["image"] == image]
    if len(pods) != 1:
        raise NotYet(f"{len(pods)} pods run the Deployment's image instead of one")
    [pod] = pods
    [status] = pod["status"].get("containerStatuses") or [{}]
    running = status.get("state", {}).get("running")
    if not running or not status.get("ready"):
        waiting = status.get("state", {}).get("waiting", {})
        reason = waiting.get("reason") or pod["status"].get("phase")
        raise NotYet(f"the new pod is not ready: {reason}")
    digest = image.partition("@")[2]
    if digest and digest not in status["imageID"]:
        raise NotYet("the pod runs another digest than the Deployment asks for")
    state = deployment["status"]
    generation = deployment["metadata"]["generation"]
    if (
        state.get("observedGeneration") != generation
        or state.get("updatedReplicas") != 1
        or state.get("availableReplicas") != 1
    ):
        raise NotYet("the Deployment has not finished rolling out")

    name = pod["metadata"]["name"]
    health = cluster.healthz(name)
    checks = health.get("checks", {})
    bad = {k: c.get("detail") for k, c in checks.items() if not c.get("ok")}
    if health.get("status") != "ok" or bad or not set(checks) >= CHECKS:
        raise NotYet(f"/healthz is not ok: {bad or sorted(checks)}")
    return Running(
        pod=name,
        uid=pod["metadata"]["uid"],
        commit=health.get("commit", ""),
        health=health,
        restarts=status["restartCount"],
        created=when(pod["metadata"]["creationTimestamp"]),
        started=when(running["startedAt"]),
        last_exit=status.get("lastState", {}).get("terminated", {}),
    )


# ------------------------------------------------------------------- the log


@dataclass
class Incident:
    """One ERROR line, or one traceback without such a line, and what it raised."""

    at: datetime
    logger: str
    exceptions: list[str] = field(default_factory=list)


ERROR_LINE = re.compile(
    r"(?:ERROR|CRITICAL):([\w.]+):|\[[^\]]+\] \[(?:ERROR|CRITICAL) *\] ([\w.]+):"
)
OTHER_LINE = re.compile(r"(?:DEBUG|INFO|WARNING):[\w.]+:|\[[^\]]+\] \[[A-Z]+ *\] ")


def incidents(log: str) -> list[Incident]:
    """Group a log (with kubectl's time stamps) into incidents."""
    found: list[Incident] = []
    current: Incident | None = None
    in_traceback = False
    for stamped in log.splitlines():
        stamp, _, line = stamped.partition(" ")
        if error := ERROR_LINE.match(line):
            current = Incident(when(stamp), error[1] or error[2])
            found.append(current)
            in_traceback = False
        elif OTHER_LINE.match(line):
            current = None
            in_traceback = False
        elif line.startswith("Traceback (most recent call last)"):
            if current is None:
                current = Incident(when(stamp), "(no logger)")
                found.append(current)
            in_traceback = True
        elif in_traceback and current and line and not line[0].isspace():
            # The first line that is not indented names the exception.
            name = re.match(r"[A-Za-z_][\w.]*(?=:|$)", line)
            current.exceptions.append(name[0] if name else "(unreadable)")
            in_traceback = False
    return found


def explained(incident: Incident, bot: datetime, postgres: datetime | None) -> bool:
    """Whether a restart of Postgres under a running bot accounts for it."""
    if postgres is None or postgres < bot:
        return False
    before, after = RESTART_WINDOW
    names = {name.rpartition(".")[2] for name in incident.exceptions}
    return (
        postgres - before <= incident.at <= postgres + after
        and bool(names)
        and names <= CONNECTION_ERRORS
    )


def summary(found: list[Incident]) -> str:
    kinds = Counter(
        f"{i.logger} ({', '.join(sorted(set(i.exceptions))) or 'no traceback'})"
        for i in found
    )
    times = f"{found[0].at:%Y-%m-%d %H:%M:%S} to {found[-1].at:%H:%M:%S} UTC"
    return "; ".join(f"{n}x {kind}" for kind, n in kinds.items()) + f", {times}"


def check_log(cluster: Cluster, bot: Running, since: float | None) -> None:
    window = [f"--since={round(since * 60)}s"] if since else []
    log = cluster.read(
        "logs", bot.pod, "-n", NAMESPACE, "--timestamps", "--tail=-1", *window
    )
    lines = log.splitlines()
    if not lines and not since:
        raise Broken("the log is empty, so it cannot be judged")
    if lines and not since:
        first = when(lines[0].partition(" ")[0])
        if first - bot.started > timedelta(minutes=5):
            print(f"note   the log only goes back to {first:%Y-%m-%d %H:%M} UTC")
    texts = [line.partition(" ")[2] for line in lines]
    if not since and not any(map(OTHER_LINE.match, texts)):
        raise Broken("the log has an unknown format, so errors would not be noticed")
    pods = cluster.get("pods", "-l", "app=mudd-postgres")["items"]
    starts = [
        when(status["state"]["running"]["startedAt"])
        for pod in pods
        for status in pod["status"].get("containerStatuses", [])
        if "running" in status["state"]
    ]
    postgres = max(starts, default=None)
    found = incidents(log)
    excused = [i for i in found if explained(i, bot.started, postgres)]
    rest = [i for i in found if i not in excused]
    if excused:
        print(
            f"note   {len(excused)} error(s) excused: could not connect while"
            f" Postgres restarted at {postgres:%Y-%m-%d %H:%M:%S} UTC:"
            f" {summary(excused)}"
        )
    if rest:
        raise Broken(
            f"{len(rest)} error(s) in the log: {summary(rest)}."
            f" Read them with: kubectl logs -n {NAMESPACE} {bot.pod}"
        )
    print(f"ok     no unexplained error or traceback in {len(lines)} log lines")


# ---------------------------------------------------------------- everything


def expected_rooms(commit: str) -> int | None:
    """How many rooms that commit's world file has, if git can tell."""
    show = ["git", "-C", str(REPO), "show", f"{commit}:data/worlds/mansion.rec"]
    done = subprocess.run(show, capture_output=True, text=True, check=False)
    return len(read_records(done.stdout, "Room")) if done.returncode == 0 else None


def wait_for_rollout(cluster: Cluster, expected: str | None, minutes: float) -> Running:
    deadline = time.monotonic() + minutes * 60
    said = ""
    while True:
        try:
            return rolled_out(cluster, expected)
        except NotYet as reason:
            if time.monotonic() >= deadline:
                raise Broken(f"{reason} (waited {minutes:g} min)") from None
            if str(reason) != said:
                said = str(reason)
                print(f"wait   {datetime.now(UTC):%H:%M:%S} {said}", flush=True)
        time.sleep(15)


def verify(args: argparse.Namespace) -> None:
    cluster = Cluster()
    bot = wait_for_rollout(cluster, args.expect_sha, args.wait)
    image = cluster.get(f"pod/{bot.pod}")["spec"]["containers"][0]["image"]
    if not re.fullmatch(r"[0-9a-f]{40}", bot.commit):
        raise Broken(f"/healthz reports the commit {bot.commit!r}, not a sha")
    wanted = args.expect_sha or tag_commit(image)
    if not same_commit(bot.commit, wanted):
        raise Broken(f"/healthz reports commit {bot.commit}, expected {wanted}")
    print(f"ok     {bot.pod} is ready and runs commit {bot.commit}")
    print(f"ok     /healthz: {', '.join(sorted(bot.health['checks']))} are fine")

    detail = bot.health["checks"]["world"]["detail"]
    found = re.match(r"(\d+) rooms", detail)
    rooms = int(found[1]) if found else 0
    if rooms == 0:
        raise Broken(f"no rooms are loaded: {detail!r}")
    wanted_rooms = expected_rooms(bot.commit)
    if wanted_rooms is not None and rooms != wanted_rooms:
        raise Broken(f"{rooms} rooms are loaded, the world file has {wanted_rooms}")
    if wanted_rooms is None:
        print(
            f"note   {rooms} rooms are loaded; NOT COMPARED with the world file,"
            f" because this git checkout does not have {bot.commit[:7]} (git fetch?)"
        )
    else:
        print(f"ok     {rooms} rooms, as in the world file")
    print(
        "note   /healthz does not report a schema version; it only listens after"
        " all migrations in the image have succeeded"
    )

    # An old restart (say, of the node) is no news; a recent one is, and so is
    # a bot that keeps crashing every few hours.
    now = datetime.now(UTC)
    last = bot.last_exit.get("finishedAt")
    recent = bool(last) and now - when(last) < timedelta(hours=1)
    often = bot.restarts > 1 + (now - bot.created).days
    history = f"{bot.restarts} time(s), last {bot.last_exit.get('reason')} at {last}"
    if bot.restarts and (args.expect_sha or recent or often):
        raise Broken(f"the container restarted {history}")
    if bot.restarts:
        print(f"note   the container restarted {history}")
    uptime = (now - bot.started).total_seconds()
    observe = max(args.observe, MIN_UPTIME - uptime)
    if observe > 30:
        print(f"wait   {observe:.0f} s, until it has been up for {MIN_UPTIME} s")
    time.sleep(observe)
    after = rolled_out_again(cluster, args.expect_sha)
    if (after.uid, after.restarts) != (bot.uid, bot.restarts):
        raise Broken(f"the bot restarted within {observe:.0f} s of the first look")
    print("ok     no new restart, and still healthy")
    check_log(cluster, after, args.since)


def rolled_out_again(cluster: Cluster, expected: str | None) -> Running:
    try:
        return rolled_out(cluster, expected)
    except NotYet as reason:
        raise Broken(f"it did not stay healthy: {reason}") from None


def commit_sha(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{7,40}", text.lower()):
        raise argparse.ArgumentTypeError("needs 7 to 40 hexadecimal digits")
    return text.lower()


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="e2e/verify-live", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "--expect-sha",
        type=commit_sha,
        metavar="SHA",
        help="the commit that must be live (default: the one in the image tag)",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=0,
        metavar="MIN",
        help="how long Flux may take to roll it out (default: not at all;"
        " 60 should do after a merge, CI included)",
    )
    parser.add_argument(
        "--observe",
        type=float,
        default=20,
        metavar="SEC",
        help="how long the bot must then stay up (default: 20, or longer until"
        f" it has been up for {MIN_UPTIME} s)",
    )
    parser.add_argument(
        "--since",
        type=float,
        metavar="MIN",
        help="judge only the last MIN minutes of the log (default: all of it)",
    )
    args = parser.parse_args()
    try:
        verify(args)
    except (Broken, NotYet) as reason:
        print(f"FAILED {reason}", file=sys.stderr)
        return 1
    print("The live mudd is fine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
