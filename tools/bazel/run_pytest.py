"""Run pytest as a Bazel test: run_pytest.py [pytest args...]

Adds what Bazel expects (its XML report, --test_filter), writes coverage to the
test's outputs instead of the current directory, and fails if a test was skipped.
"""

import os
import sys
from pathlib import Path

import pytest


class NoSkips:
    """A skipped test is one nobody ran: say so by failing."""

    skipped = 0

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.skipped += report.skipped and not hasattr(report, "wasxfail")

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.skipped += report.skipped


def main(args: list[str]) -> int:
    outputs = Path(os.environ["TEST_UNDECLARED_OUTPUTS_DIR"])
    os.environ["COVERAGE_FILE"] = os.path.join(os.environ["TEST_TMPDIR"], ".coverage")
    # Programs given as "third_party/x" relative to the runfiles, for any cwd.
    path = os.environ["PATH"].split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(os.path.abspath(p) for p in path)

    # Coverage looks through the links that Bazel's runfiles are made of, so it
    # has to be told where the files really are. That is why addopts, which has
    # the same option for `uv run pytest`, is left out.
    packages = [a.removeprefix("--cov=") for a in args if a.startswith("--cov=")]
    args = [a for a in args if not a.startswith("--cov=")]
    for package in packages:
        real = next(Path(package).glob("*.py")).resolve().parent
        args.append(f"--cov={real}")

    args = [
        "--override-ini=addopts=",
        "-p",
        "no:cacheprovider",
        f"--junitxml={os.environ['XML_OUTPUT_FILE']}",
        "--cov-report=term:skip-covered",
        f"--cov-report=xml:{outputs / 'coverage.xml'}",
        *args,
    ]
    if only := os.environ.get("TESTBRIDGE_TEST_ONLY"):
        args += ["-k", only]
    no_skips = NoSkips()
    status = pytest.main(args, plugins=[no_skips])
    if status == 0 and no_skips.skipped:
        print(f"{no_skips.skipped} skipped: no test may be skipped", file=sys.stderr)
        return 1
    return int(status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
