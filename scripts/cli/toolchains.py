"""Validate and provision the compiler contract used by the project wrappers.

Standard-library dependencies let callers validate or provision the SDK
before creating the CLI virtual environment.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = (
    "COMPILERS",
    "C_COMPILERS",
    "TOOLCHAINS",
    "ToolchainError",
    "check_toolchain",
    "get_toolchain_root",
    "main",
    "prepare_toolchains",
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOOLCHAINS = ("gcc-glibc", "gcc-musl", "clang-glibc", "clang-musl")
COMPILERS = {
    name: "bin/clang++"
    if name.startswith("clang")
    else (
        "bin/x86_64-unknown-linux-musl-g++"
        if name.endswith("musl")
        else "bin/x86_64-unknown-linux-gnu-g++"
    )
    for name in TOOLCHAINS
}
C_COMPILERS = {
    name: compiler.removesuffix("g++") + "gcc"
    if name.startswith("gcc")
    else "bin/clang"
    for name, compiler in COMPILERS.items()
}


def get_toolchain_root(extra_env_vars: Sequence[str] = ()) -> Path:
    for variable in ("TOOLCHAIN_ROOT", "UARCH_TOOLCHAIN_ROOT", *extra_env_vars):
        if value := os.environ.get(variable):
            return Path(value).expanduser().resolve()
    return Path.home() / ".local" / "toolchain"


RELEASE_TAG = "v0.0.1"
REPOSITORIES = {
    "gcc-glibc": "gcc-cross",
    "gcc-musl": "gcc-cross",
    "clang-glibc": "clang-cross",
    "clang-musl": "clang-cross",
}


class ToolchainError(ValueError):
    """The requested compiler contract cannot be satisfied safely."""


@dataclass(frozen=True)
class ReleaseAsset:
    """One snapshot of an asset in the mutable v0.0.1 release."""

    name: str
    filename: str
    url: str
    sha256: str
    asset_id: int
    size: int

    def __post_init__(self) -> None:
        if self.name not in TOOLCHAINS or not re.fullmatch(
            r"[0-9a-f]{64}", self.sha256
        ):
            raise ToolchainError(
                "Release metadata must contain a valid toolchain and SHA-256 digest"
            )
        if self.size <= 0:
            raise ToolchainError("Release asset is empty")


class ReleaseClient(Protocol):
    """GitHub is the external boundary; never cache release metadata locally."""

    def latest_asset(self, name: str, system: str) -> ReleaseAsset: ...

    def download(self, asset: ReleaseAsset, destination: Path) -> None: ...


@contextmanager
def https_response(
    url: str, headers: dict[str, str], *, redirects: bool = False
) -> Iterator[http.client.HTTPResponse]:
    """Use HTTPS only; never forward API credentials through a redirect."""
    for _ in range(6):
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ToolchainError(
                "Toolchain metadata and downloads require HTTPS URLs without embedded credentials"
            )
        connection = http.client.HTTPSConnection(
            parsed.hostname, parsed.port, timeout=60
        )
        try:
            path = urllib.parse.urlunsplit(
                ("", "", parsed.path or "/", parsed.query, "")
            )
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not redirects or "Authorization" in headers or not location:
                    raise ToolchainError(
                        "Unexpected authenticated/API redirect while fetching a toolchain"
                    )
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200:
                raise ToolchainError(
                    f"Toolchain server returned HTTP {response.status} from {parsed.hostname}"
                )
            yield response
            return
        finally:
            connection.close()
    raise ToolchainError("Too many redirects while downloading a toolchain")


class GitHubReleaseClient:
    """Read current GitHub release digests, not a repository-pinned hash."""

    def latest_asset(self, name: str, system: str) -> ReleaseAsset:
        repository = REPOSITORIES[name]
        target = (
            "x86_64-unknown-linux-musl"
            if name.endswith("musl")
            else "x86_64-unknown-linux-gnu"
        )
        filename = f"{target}-{system}.tar.xz"
        endpoint = f"https://api.github.com/repos/trunkszi/{repository}/releases/tags/{RELEASE_TAG}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "cpp26-toolchain-setup",
            "Cache-Control": "no-cache",
        }
        token = (
            os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("CI_PAT")
        )
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with https_response(endpoint, headers) as response:
                release = json.load(response)
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ToolchainError(
                f"Cannot refresh {repository}/{RELEASE_TAG}: {error}. "
                "No stale release fallback is allowed; check release availability, network and API permissions."
            ) from error
        if (
            not isinstance(release, dict)
            or release.get("tag_name") != RELEASE_TAG
            or release.get("draft")
        ):
            raise ToolchainError(
                f"Expected published {repository}/{RELEASE_TAG} release metadata"
            )
        matching = [
            asset
            for asset in release.get("assets", [])
            if isinstance(asset, dict) and asset.get("name") == filename
        ]
        if len(matching) != 1:
            raise ToolchainError(
                f"{repository}/{RELEASE_TAG} has no unique {filename} asset; the build may still be running"
            )
        asset = matching[0]
        digest = asset.get("digest", "")
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            raise ToolchainError(
                f"{filename}: GitHub has not supplied a SHA-256 digest; refusing an unverified download"
            )
        download_url = asset.get("browser_download_url", "")
        expected_prefix = (
            f"https://github.com/trunkszi/{repository}/releases/download/{RELEASE_TAG}/"
        )
        if not isinstance(download_url, str) or not download_url.startswith(
            expected_prefix
        ):
            raise ToolchainError(
                f"{filename}: unexpected download URL in release metadata"
            )
        try:
            return ReleaseAsset(
                name,
                filename,
                download_url,
                digest[7:],
                int(asset["id"]),
                int(asset["size"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ToolchainError(
                f"{filename}: invalid release asset identity"
            ) from error

    def download(self, asset: ReleaseAsset, destination: Path) -> None:
        # Public release downloads must not receive the API Authorization header
        # (including when GitHub redirects them to its asset storage).
        if not asset.url.startswith("https://github.com/"):
            raise ToolchainError(
                "Toolchain downloads must use HTTPS GitHub release URLs"
            )
        try:
            with (
                https_response(
                    asset.url, {"User-Agent": "cpp26-toolchain-setup"}, redirects=True
                ) as response,
                destination.open("wb") as output,
            ):
                shutil.copyfileobj(response, output, length=1024 * 1024)
        except (OSError, http.client.HTTPException) as error:
            raise ToolchainError(
                f"Download failed for {asset.filename}: {error}"
            ) from error


def host_system() -> str:
    """Choose an existing release variant, then let actual probes check its ABI."""
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise ToolchainError(
            "Precompiled toolchains currently require an x86_64 Linux host"
        )
    try:
        release = platform.freedesktop_os_release()
    except OSError as error:
        raise ToolchainError("Cannot identify the host platform") from error
    distribution = release.get("ID", "")
    version = release.get("VERSION_ID", "")
    if distribution == "centos" and version == "7":
        return "centos7"
    if distribution == "alinux" and version.startswith("3"):
        return "alinux3"
    if distribution == "amzn" and version == "2":
        return "amazonlinux2"
    libc, libc_version = platform.libc_ver()
    if libc == "glibc" and tuple(int(part) for part in libc_version.split(".")) >= (
        2,
        35,
    ):
        return "ubuntu22"
    raise ToolchainError(
        f"No supported toolchain release variant for {distribution} {version} ({libc} {libc_version})"
    )


def cache_directory() -> Path:
    override = os.environ.get("TOOLCHAIN_CACHE_ROOT")
    if override:
        return Path(override).expanduser()
    return (
        Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
        / "cpp26-toolchains"
    )


@dataclass(frozen=True)
class PreparedToolchains:
    root: Path
    digest: str
    assets: tuple[ReleaseAsset, ...]


def prepare_toolchains(
    name: str,
    *,
    cache: Path | None = None,
    client: ReleaseClient | None = None,
    system: str | None = None,
    root: Path | None = None,
) -> PreparedToolchains:
    """Refresh release metadata, then atomically install a target + host SDK set.

    The x64-linux host triplet uses gcc-glibc, even when the target uses Clang
    or musl. Each immutable set therefore contains both required compilers.
    Existing SDKs and sets are never overwritten or garbage-collected here.
    """
    if name not in TOOLCHAINS:
        raise ToolchainError(f"Unknown toolchain: {name}")
    local_root = root if root is not None else get_toolchain_root()
    if (local_root / name / COMPILERS[name]).exists():
        check_toolchain(name, local_root)
        return PreparedToolchains(root=local_root, digest="local", assets=())
    cache = cache if cache is not None else cache_directory()
    client = client if client is not None else GitHubReleaseClient()
    system = system if system is not None else host_system()
    names = sorted({name, "clang-glibc", "gcc-glibc"})
    assets = tuple(client.latest_asset(item, system) for item in names)
    identities = {asset.name: asset.sha256 for asset in assets}
    identity_json = json.dumps(identities, sort_keys=True)
    digest = hashlib.sha256(identity_json.encode()).hexdigest()
    cache = cache.expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    objects = cache / "objects"
    sets = cache / "sets"
    objects.mkdir(exist_ok=True)
    sets.mkdir(exist_ok=True)

    # flock serializes publication on this host, including independent CI jobs.
    with (cache / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        roots: dict[str, Path] = {}
        for asset in assets:
            object_root = objects / f"{asset.name}-{asset.sha256}"
            if not object_root.exists():
                with tempfile.TemporaryDirectory(
                    prefix=".install-", dir=objects
                ) as directory:
                    scratch = Path(directory)
                    archive = scratch / "download.tar"
                    client.download(asset, archive)
                    with archive.open("rb") as stream:
                        actual_digest = hashlib.file_digest(
                            stream, "sha256"
                        ).hexdigest()
                    if (
                        actual_digest != asset.sha256
                        or archive.stat().st_size != asset.size
                    ):
                        raise ToolchainError(
                            f"{asset.name}: downloaded asset differs from the current release digest/size; "
                            "the release may have changed during download. Retry to fetch fresh metadata."
                        )
                    unpacked = scratch / "unpacked"
                    unpacked.mkdir()
                    try:
                        with tarfile.open(archive) as package:
                            package.extractall(unpacked, filter="data")
                    except (tarfile.TarError, OSError) as error:
                        raise ToolchainError(
                            f"Unsafe or invalid archive for {asset.name}: {error}"
                        ) from error
                    target = (
                        "x86_64-unknown-linux-musl"
                        if asset.name.endswith("musl")
                        else "x86_64-unknown-linux-gnu"
                    )
                    entries = list(unpacked.iterdir())
                    if (
                        len(entries) != 1
                        or entries[0].name not in (asset.name, target)
                        or not entries[0].is_dir()
                    ):
                        raise ToolchainError(
                            f"{asset.name}: expected one SDK directory named {target} or {asset.name}"
                        )
                    sdk_root = scratch / "root"
                    sdk_root.mkdir()
                    entries[0].rename(sdk_root / asset.name)
                    check_portable_sdk(sdk_root / asset.name)
                    check_toolchain(asset.name, sdk_root)
                    (sdk_root / "identity.json").write_text(
                        json.dumps(
                            {"name": asset.name, "sha256": asset.sha256}, sort_keys=True
                        )
                        + "\n"
                    )
                    sdk_root.rename(object_root)
            else:
                expected = {"name": asset.name, "sha256": asset.sha256}
                try:
                    identity = json.loads((object_root / "identity.json").read_text())
                except (OSError, ValueError) as error:
                    raise ToolchainError(
                        f"Invalid toolchain cache at {object_root}; preserved without changes"
                    ) from error
                if identity != expected:
                    raise ToolchainError(
                        f"Toolchain identity mismatch at {object_root}; preserved without changes"
                    )
                check_portable_sdk(object_root / asset.name)
                check_toolchain(asset.name, object_root)
            roots[asset.name] = object_root / asset.name

        root = sets / digest
        if not root.exists():
            with tempfile.TemporaryDirectory(prefix=".set-", dir=sets) as directory:
                scratch = Path(directory)
                for item, sdk in roots.items():
                    (scratch / item).symlink_to(
                        os.path.relpath(sdk, scratch), target_is_directory=True
                    )
                (scratch / "identity.json").write_text(identity_json + "\n")
                scratch.rename(root)
        for item, sdk in roots.items():
            if (root / item).resolve() != sdk.resolve():
                raise ToolchainError(
                    f"Toolchain set has been changed: {root}; preserved without changes"
                )
            check_toolchain(item, root)
    return PreparedToolchains(root=root, digest=digest, assets=assets)


def check_portable_sdk(sdk: Path) -> None:
    """Reject known installation-path leaks rather than changing verified content."""
    sdk = sdk.resolve()
    for path in sdk.rglob("*"):
        if path.is_symlink() and (
            os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(sdk)
        ):
            raise ToolchainError(f"Non-relocatable SDK symlink: {path}")
    for config in (sdk / "bin").glob("*.cfg"):
        for line in config.read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            if re.search(
                r"(?:^|\s)(?:--sysroot|--gcc-toolchain|-resource-dir|--resource-dir)(?:=|\s+)/",
                line,
            ):
                raise ToolchainError(
                    f"SDK has an absolute installation path in {config.name}; "
                    "publish a relocatable configuration using <CFGDIR> before retrying"
                )


def check_toolchain(name: str, root: Path | None = None) -> None:
    """Compile, link and run with the real wrappers without modifying the SDK."""
    if name not in TOOLCHAINS:
        raise ToolchainError(f"Unknown toolchain: {name}")
    root = get_toolchain_root() if root is None else root.resolve()
    executable = root / name / COMPILERS[name]
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ToolchainError(
            f"Missing executable compiler: {executable}; existing installations are never overwritten"
        )

    environment = {**os.environ, "TOOLCHAIN_ROOT": str(root.resolve())}
    flags = ["-static"] if name.endswith("musl") else []
    if name.startswith("clang"):
        flags.append("-fuse-ld=lld")
    else:
        flags.append("-fuse-ld=mold")
    if name == "gcc-glibc":
        # The vcpkg host triplet links both GCC runtimes statically. A plain
        # dynamic hello-world can pass while this actual build contract fails.
        flags.extend(["-static-libgcc", "-static-libstdc++"])
    wrapper = PROJECT_ROOT / "cmake" / "toolchain" / "wrappers"
    probe_root = PROJECT_ROOT / "build" / ".toolchain-probes"
    probe_root.mkdir(parents=True, exist_ok=True)
    environment.update(
        TMPDIR=str(probe_root), TMP=str(probe_root), TEMP=str(probe_root)
    )
    with tempfile.TemporaryDirectory(
        prefix="toolchain-check-", dir=probe_root
    ) as directory:
        scratch = Path(directory)
        c_source = scratch / "probe.c"
        c_source.write_text(
            '#include <stdio.h>\nint main(void) { return puts("C runtime OK") < 0; }\n'
        )
        cxx_source = scratch / "probe.cc"
        reflection = "#include <meta>\nstatic_assert(std::meta::is_type(^^int));\n"
        cxx_source.write_text(
            "#include <string>\n#include <vector>\n"
            + reflection
            + 'int main() { std::vector<std::string> v{"toolchain"}; return v.at(0) != "toolchain"; }\n'
        )
        for language, source, standard in (
            ("cc", c_source, "c17"),
            ("cxx", cxx_source, "c++26"),
        ):
            output = scratch / language
            driver = wrapper / f"{name}-{language}"
            direct = not os.access(driver, os.X_OK)
            if direct:
                driver = (
                    root
                    / name
                    / (COMPILERS if language == "cxx" else C_COMPILERS)[name]
                )
            tool_flags = (
                ["-stdlib=libc++"]
                if direct and name.startswith("clang") and language == "cxx"
                else []
            )
            command = [str(driver), *tool_flags, f"-std={standard}"]
            if language == "cxx":
                command.append(
                    "-freflection-latest"
                    if name.startswith("clang")
                    else "-freflection"
                )
            object_file = scratch / f"{language}.o"
            command.extend(["-fPIE", "-c", str(source), "-o", str(object_file)])
            link = [
                str(driver),
                *tool_flags,
                *flags,
                str(object_file),
                "-o",
                str(output),
            ]
            for invocation in (command, link, [str(output)]):
                try:
                    result = subprocess.run(
                        invocation,
                        env=environment,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=60,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise ToolchainError(
                        f"{name} {language} probe could not run: {error}"
                    ) from error
                if result.returncode:
                    raise ToolchainError(
                        f"{name} {language} compile/link/runtime probe failed:\n{result.stdout}{result.stderr}"
                    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "ensure"])
    parser.add_argument("name", choices=TOOLCHAINS)
    parser.add_argument(
        "--root", type=Path, help="Existing SDK root to validate (check only)"
    )
    parser.add_argument(
        "--cache-root", type=Path, help="Content-addressed installation cache"
    )
    parser.add_argument(
        "--system", choices=["ubuntu22", "centos7", "alinux3", "amazonlinux2"]
    )
    arguments = parser.parse_args()
    try:
        if arguments.command == "check":
            root = arguments.root or get_toolchain_root()
            check_toolchain(arguments.name, root)
            print(
                f"Validated {arguments.name}: C/C++ compile, link and runtime probes passed",
                file=sys.stderr,
            )
        else:
            if arguments.root:
                raise ToolchainError(
                    "ensure does not overwrite --root; use --cache-root for isolated installation"
                )
            prepared = prepare_toolchains(
                arguments.name,
                cache=arguments.cache_root,
                system=arguments.system,
            )
            for asset in prepared.assets:
                print(
                    f"{asset.name}: {RELEASE_TAG}, asset {asset.asset_id}, sha256={asset.sha256}",
                    file=sys.stderr,
                )
            print(prepared.root)
    except (ToolchainError, OSError) as error:
        print(f"Toolchain error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
