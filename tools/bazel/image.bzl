"""app_image: a multi-arch container image of an app, built and pushed by Bazel.

    app_image(
        name = "image",
        repository = "ghcr.io/<owner>/<name>",
        source = "https://github.com/<owner>/<name>",
        base = "//tools/images/python:base",  # an apko_image
        tars = [":layers"],
        user = "1000:1000",
        workdir = "/app",
        cmd = ["/app/bot"],
    )

makes
    :image        the linux/arm64 + linux/amd64 image index (what ships)
    :image.push   `bazel run :image.push -- --tag <tag>...` pushes it to `repository`
    :image.load   `bazel run :image.load` loads this machine's arch into podman/docker as <name>:dev

The app runs in `workdir`, which it may write to. The commit id is in
`commit_files` and in the image's labels when built with --config=release
(.bazelrc); without, it reads "unknown", so an ordinary build doesn't change
with every commit.
"""

load("@bazel_lib//lib:expand_template.bzl", "expand_template")
load("@bazel_lib//lib:transitions.bzl", "platform_transition_filegroup")
load("@rules_oci//oci:defs.bzl", "oci_image", "oci_image_index", "oci_load", "oci_push")
load("@tar.bzl//tar:tar.bzl", "tar")

PLATFORMS = [
    Label("//tools/platforms:linux_arm64"),
    Label("//tools/platforms:linux_amd64"),
]

# Fixed file times, so builds are reproducible.
_EPOCH = "1672560000"

def _file_entry(path, src):
    return ".%s type=file uid=0 gid=0 mode=0644 time=%s content=$(execpath %s)" % (path, _EPOCH, src)

def file_layer(name, src, path, **kwargs):
    """A layer holding one file, owned by root and readable by all.

    Args:
        name: name of the layer (a tar), for `tars`.
        src: the file.
        path: absolute path in the image.
        **kwargs: passed to the tar rule.
    """
    tar(
        name = name,
        srcs = [src],
        compress = "gzip",
        mtree = [_file_entry(path, src)],
        **kwargs
    )

def _stamped_file(name, out, lines):
    """A file with {COMMIT} and {COMMIT_TIME} filled in when stamping."""
    expand_template(
        name = name,
        out = out,
        stamp_substitutions = {
            "{COMMIT}": "{{STABLE_GIT_COMMIT}}",
            "{COMMIT_TIME}": "{{STABLE_GIT_COMMIT_TIME}}",
        },
        substitutions = {
            "{COMMIT}": "unknown",
            "{COMMIT_TIME}": "1970-01-01T00:00:00Z",
        },
        tags = ["manual"],
        template = lines,
    )

def app_image(
        name,
        repository,
        source,
        base,
        user,
        workdir,
        tars = [],
        writable_dirs = [],
        commit_files = None,
        labels = {},
        visibility = None,
        **kwargs):
    """A multi-arch image plus its push and load targets.

    Args:
        name: the image index target; `.push` and `.load` are added.
        repository: registry/repo the image is pushed to.
        source: URL of the source repository (GitHub links the package to it).
        base: base image (oci_image or apko_image), resolved per platform.
        user: "<uid>:<gid>" the app runs as; numbers, so Kubernetes can check them.
        workdir: directory the app starts in, owned by `user`.
        tars: layers on top of the base.
        writable_dirs: more directories owned by `user`.
        commit_files: absolute paths of the files holding the commit id
            (default: <workdir>/.commit_sha).
        labels: more image labels.
        visibility: of the index target.
        **kwargs: passed to oci_image (entrypoint, cmd, env, exposed_ports).
    """
    _stamped_file(
        name = name + "_labels",
        out = name + "_labels.txt",
        lines = [
            "%s=%s" % label
            for label in (labels | {
                "org.opencontainers.image.created": "{COMMIT_TIME}",
                "org.opencontainers.image.revision": "{COMMIT}",
                "org.opencontainers.image.source": source,
            }).items()
        ],
    )
    _stamped_file(
        name = name + "_created",
        out = name + "_created.txt",
        lines = ["{COMMIT_TIME}"],
    )
    _stamped_file(
        name = name + "_commit",
        out = name + "_commit.txt",
        lines = ["{COMMIT}"],
    )
    uid, gid = user.split(":")
    tar(
        name = name + "_last_layer",
        srcs = [":" + name + "_commit"],
        compress = "gzip",
        mtree = [
            ".%s type=dir uid=%s gid=%s mode=0755 time=%s" % (path, uid, gid, _EPOCH)
            for path in [workdir] + writable_dirs
        ] + [
            _file_entry(path, ":" + name + "_commit")
            for path in commit_files or [workdir + "/.commit_sha"]
        ],
        tags = ["manual"],
    )

    single = name + "_single_arch"
    oci_image(
        name = single,
        base = base,
        created = ":" + name + "_created",
        labels = ":" + name + "_labels",
        # Last, because it changes with every commit, and because the topmost
        # layer with a directory in it decides who owns the directory.
        tars = tars + [":" + name + "_last_layer"],
        # Only meaningful under a Linux platform transition; skip in `bazel build //...`.
        tags = ["manual"],
        user = user,
        workdir = workdir,
        **kwargs
    )
    oci_image_index(
        name = name,
        images = [":" + single],
        platforms = PLATFORMS,
        visibility = visibility,
    )
    oci_push(
        name = name + ".push",
        image = ":" + name,
        repository = repository,
    )
    platform_transition_filegroup(
        name = name + "_host_cpu",
        srcs = [":" + single],
        # Linux with this machine's CPU, for podman on a Mac or docker on a runner.
        target_platform = select({
            Label("@platforms//cpu:aarch64"): Label("//tools/platforms:linux_arm64"),
            "//conditions:default": Label("//tools/platforms:linux_amd64"),
        }),
        tags = ["manual"],
    )
    oci_load(
        name = name + ".load",
        image = ":" + name + "_host_cpu",
        repo_tags = [repository.split("/")[-1] + ":dev"],
        tags = ["manual"],
    )
