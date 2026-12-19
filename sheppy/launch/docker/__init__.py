"""The docker launcher: a compose service becomes a supervised container."""
import os

from sheppy.launch.descriptor import LaunchDescriptor
from sheppy.launch.docker.compose import load_service, service_to_docker_args

__all__ = ["DockerLauncher"]

# With no pull_policy or prefer_latest: refresh the image ($2, for platform
# $1), fall back to a cached copy if the pull fails, then exec `docker run`.
_PULL = ('docker pull ${1:+--platform "$1"} "$2" >&2 || {'
         ' docker image inspect "$2" >/dev/null 2>&1 || exit 1;'
         ' echo "sheppy: could not pull $2; using the cached image" >&2; };'
         ' shift 2; exec "$@"')
# An image pinned by digest can't change, so pulling one already here is
# a registry round trip for nothing: pull it only when it is missing (#275).
_PULL_DIGEST = ('docker image inspect "$2" >/dev/null 2>&1 ||'
                ' docker pull ${1:+--platform "$1"} "$2" >&2 || exit 1;'
                ' shift 2; exec "$@"')


class DockerLauncher:
    kind = "docker"

    def _service(self, alt, ctx):
        """The service definition and the directory its relative host
        paths are anchored to: the manifest's for an inline container, the
        compose file's for a compose service."""
        inline = alt.raw.get("container")
        if inline:
            if not isinstance(inline, dict):
                ctx.warn(f"'{ctx.node_name}': 'container' must be a mapping, "
                         f"got {type(inline).__name__}")
                return {}, ctx.manifest_dir
            return dict(inline), ctx.manifest_dir
        ref = alt.raw.get("compose") or {}
        if not isinstance(ref, dict):
            ctx.warn(f"'{ctx.node_name}': 'compose' must be a mapping, "
                     f"got {type(ref).__name__}")
            return {}, ctx.manifest_dir
        path = ref.get("file", "")
        if not os.path.isabs(path):
            path = os.path.join(ctx.manifest_dir, path)
        try:
            service, warns = load_service(path, ref.get("service"), os.environ)
        except (OSError, KeyError) as e:
            ctx.warn(f"'{ctx.node_name}': compose service "
                     f"{ref.get('service')!r} in {ref.get('file')!r}: {e}")
            return {}, ctx.manifest_dir
        for w in warns:
            ctx.warn(f"'{ctx.node_name}': {w}")
        return service, os.path.dirname(path)

    def validate(self, raw_alt) -> list:
        has_compose = bool(raw_alt.get("compose"))
        has_inline = bool(raw_alt.get("container"))
        if has_compose == has_inline:
            return ["docker alternative needs exactly one of "
                    "'compose' or 'container'"]
        if has_inline:
            container = raw_alt["container"]
            if not isinstance(container, dict):
                return [f"docker 'container' must be a mapping, "
                       f"got {type(container).__name__}"]
            _, _, _, errs, _ = service_to_docker_args(container)
            return errs
        if has_compose:
            ref = raw_alt["compose"]
            if not (isinstance(ref, dict) and ref.get("file") and ref.get("service")):
                return ["docker 'compose' needs 'file' and 'service'"]
            return []
        return []

    def launch(self, alt, params, ctx) -> LaunchDescriptor:
        name = f"sheppy-{ctx.node_name}"
        service, base_dir = self._service(alt, ctx)
        flags, image, command, errs, warns = service_to_docker_args(
            service, base_dir)
        for w in warns:
            ctx.warn(w)
        if errs:    # validate() catches these for an inline container; a
                    # compose reference is only read here, so refuse to
                    # build a `docker run ... ''` that crashes with no log
            raise ValueError("; ".join(errs))
        if params:
            host = ctx.write_params_file(params, alt.raw.get("ros_node_name"))
            flags += ["-v", f"{host}:/sheppy/params.yaml:ro"]
            command += ["--ros-args", "--params-file", "/sheppy/params.yaml"]
        start = (["docker", "run", "-d", "--name", name] + flags
                 + [image] + command)
        if service.get("pull_policy") in (None, "prefer_latest"):
            pull = _PULL_DIGEST if "@sha256:" in image else _PULL
            start = (["sh", "-c", pull, "sh", service.get("platform") or "",
                      image, "docker", "run", "--pull", "never"] + start[2:])
        return LaunchDescriptor.detached(
            name, start=start,
            watch=["docker", "wait", name],
            alive=["docker", "top", name],
            stop=["docker", "stop", "--time", "10", name],
            logs=["docker", "logs", "-f", "--tail", "300", name],
            reset=["docker", "rm", "-f", name])

    def summary(self, alt) -> list:
        inline = alt.raw.get("container")
        if isinstance(inline, dict):
            return [("image", inline.get("image", "—")),
                    ("network", str(inline.get("network_mode", "default")))]
        ref = alt.raw.get("compose")
        if isinstance(ref, dict):
            return [("compose", f"{ref.get('file', '—')}#{ref.get('service', '—')}")]
        return [("image", "—"), ("network", "default")]
