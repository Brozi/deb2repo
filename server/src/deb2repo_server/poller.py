import filecmp
import os
import re
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import feedparser
import requests

from deb2repo_server.config import settings
from deb2repo_server.utils import extract_package_name, get_deb_version

REQUEST_TIMEOUT = (5, 60)

ARCH_MATRIX = {
    # 1. Universal / Scripts (Checked first to bypass hardware specifics)
    "noarch": "all",
    "universal": "all",
    "all": "all",
    # 2. x86 / 64-bit (Must precede x86 32-bit to prevent false positive matching)
    "x86_64": "amd64",
    "amd64": "amd64",
    "x64": "amd64",
    "64bit": "amd64",
    # 3. x86 / 32-bit
    "x86_32": "i386",
    "i386": "i386",
    "i486": "i386",
    "i586": "i386",
    "i686": "i386",
    "32bit": "i386",
    "x86": "i386",  # Left at the bottom of the x86 block as a dangerous catch-all
    # 4. ARM / 64-bit
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv8": "arm64",
    # 5. ARM / 32-bit (Hard Float)
    "armhf": "armhf",
    "armv7l": "armhf",
    "armv7": "armhf",
    # 6. ARM / 32-bit (Soft Float / Older Embedded)
    "armel": "armel",
    "armv6l": "armel",
    "armv6": "armel",
    # 7. RISC-V
    "riscv64": "riscv64",
    "rv64": "riscv64",
    # 8. PowerPC (Little Endian)
    "ppc64le": "ppc64el",
    "ppc64el": "ppc64el",
    # 9. IBM System z
    "s390x": "s390x",
    # 10. MIPS (Little Endian, 64-bit)
    "mips64le": "mips64el",
    "mips64el": "mips64el",
}

_ARCH_PATTERNS = [
    (
        re.compile(
            rf"(?:^|[._-]){re.escape(search_term)}(?:[._-]|$)",
            re.IGNORECASE,
        ),
        debian_arch,
    )
    for search_term, debian_arch in ARCH_MATRIX.items()
]

_FINAL_PATH_LOCKS: dict[Path, threading.Lock] = {}
_FINAL_PATH_LOCKS_GUARD = threading.Lock()


def _get_keyword_pattern(raw_keywords: str) -> re.Pattern[str] | None:
    keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]
    if not keywords:
        return None
    return re.compile("|".join(re.escape(keyword) for keyword in keywords), re.IGNORECASE)


def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github.v3+json"}

    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"

    return headers


def _final_path_lock(path: Path) -> threading.Lock:
    with _FINAL_PATH_LOCKS_GUARD:
        return _FINAL_PATH_LOCKS.setdefault(path, threading.Lock())


def _detect_debian_architecture(filename: str) -> str | None:
    for pattern, debian_arch in _ARCH_PATTERNS:
        if pattern.search(filename):
            return debian_arch
    return None


def get_unstable_tag_pattern() -> re.Pattern[str] | None:
    return _get_keyword_pattern(settings.unstable_keywords)


def get_asset_exclusion_pattern() -> re.Pattern[str] | None:
    return _get_keyword_pattern(settings.asset_exclude_keywords)


def get_known_codenames() -> list[str]:
    raw_codenames = settings.known_codenames
    return [c.strip().lower() for c in raw_codenames.split(",") if c.strip()]


def filter_assets(release_data: dict[str, Any], target_distro: str) -> list[dict[str, Any]] | None:
    assets: list[dict[str, Any]] = release_data.get("assets", [])
    if not isinstance(assets, list):
        return []

    target_distro = target_distro.strip().lower()
    known_codenames = get_known_codenames()

    if target_distro not in known_codenames:
        print(f"Warning: {target_distro} is not a known codename. Download aborted.")
        return []

    hosted_archs = {
        arch.strip().lower() for arch in settings.hosted_archs.split(",") if arch.strip()
    }

    exclusion_pattern = get_asset_exclusion_pattern()
    other_codenames = [c for c in known_codenames if c != target_distro]
    valid_downloads: list[dict[str, Any]] = []

    for asset in assets:
        if not isinstance(asset, dict):
            continue

        raw_filename = asset.get("name")
        if not isinstance(raw_filename, str):
            continue

        filename = raw_filename.lower()

        if not filename.endswith(".deb"):
            continue

        if exclusion_pattern and exclusion_pattern.search(filename):
            print(f"Skipping packages containing blacklisted keywords: {filename}")
            continue

        if any(codename in filename for codename in other_codenames):
            print(f"Skipping package for other distros: {filename}")
            continue

        debian_arch = _detect_debian_architecture(filename)

        if debian_arch is None:
            print(f"Skipping package with unknown architecture: {filename}")
            continue

        if debian_arch not in hosted_archs:
            print(f"Skipping package for unsupported architecture: {filename}")
            continue

        valid_downloads.append({**asset, "debian_arch": debian_arch})

        return valid_downloads


def get_latest_tag(host: str, owner: str, name: str) -> tuple[str | None, str | None]:
    feed_url = f"https://{host}/{owner}/{name}/releases.atom"

    response = requests.get(feed_url, headers=_github_headers(), timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    feed = feedparser.parse(response.content)
    if not feed.entries:
        print(f"No releases found for {host}/{owner}/{name}")
        return None, None

    unstable_tag_pattern = get_unstable_tag_pattern()

    for entry in feed.entries:
        link = entry["link"]
        if not isinstance(link, str):
            continue

        tag = unquote(urlsplit(link).path.rsplit("/", maxsplit=1)[-1])
        updated_at = getattr(entry, "updated", None)

        if not unstable_tag_pattern or not unstable_tag_pattern.search(tag):
            print(f"Latest stable release tag for {name}: {tag}")
            return tag, updated_at

    print(f"No stable releases found for {host}/{owner}/{name}")
    return None, None


def _publish_package(tmp_filepath: Path, final_filepath: Path):
    """Atomically publish one validated package, serializing only this final path"""
    with _final_path_lock(final_filepath):
        if final_filepath.exists():
            if filecmp.cmp(tmp_filepath, final_filepath, shallow=False):
                print(f"Reusing unchanged package already in the pool: {final_filepath.name}")
                return

            print(f"Updating package in pool with newer build: {final_filepath.name}")

        os.replace(tmp_filepath, final_filepath)


def get_latest_deb(
    host: str, owner: str, repo_name: str, distro: str, package_name: str | None, upstream_tag: str
) -> list[Path] | None:
    target_dir = Path(settings.repo_path) / "pool" / distro / "main"
    target_dir.mkdir(parents=True, exist_ok=True)

    api_tag = quote(upstream_tag, safe="")
    display_tag = upstream_tag.replace("+", "-")

    api_url = f"https://api.{host}/repos/{owner}/{repo_name}/releases/tags/{api_tag}"

    headers: dict[str, str] = _github_headers()

    response = requests.get(api_url, headers=headers, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    release_data: dict[str, Any] = response.json()
    if not isinstance(release_data, dict):
        raise RuntimeError("Error: Unexpected response format from GitHub API")

    deb_assets: list[dict[str, str]] | None = filter_assets(release_data, distro)

    if not deb_assets:
        print(f"No eligible .deb packages found in release {display_tag}")
        return None

    downloaded_paths: list[Path] = []

    selected_paths: dict[Path, str] = {}

    # Each worker gets a private directory, preventing temporary-file races
    with TemporaryDirectory(dir=target_dir, prefix=".incoming-") as tmp_dir:
        tmp_dir_path = Path(tmp_dir)

        for asset in deb_assets:
            download_url: str = asset["browser_download_url"]
            original_filename: str = Path(str(asset["name"])).name
            debian_arch: str = str(asset["debian_arch"])

            if not all(
                isinstance(value, str) for value in (download_url, original_filename, debian_arch)
            ):
                print(f"Warning: skipping malformed release asset metadata: {asset}")
                continue

            tmp_filepath = tmp_dir_path / Path(original_filename).name

            try:
                print(f"Downloading {original_filename} to {target_dir}...")

                with requests.get(
                    download_url, stream=True, headers=headers, timeout=REQUEST_TIMEOUT
                ) as download_response:
                    download_response.raise_for_status()

                    with open(tmp_filepath, "wb") as output:
                        for chunk in download_response.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                _ = output.write(chunk)

                true_package_name = extract_package_name(tmp_filepath)

                if package_name and true_package_name != package_name:
                    print(
                        f"Skipping {original_filename}: package metadata is "
                        f"'{true_package_name}', not requested package '{package_name}'."
                    )
                    continue

                deb_version = get_deb_version(str(tmp_filepath))

                final_filepath = target_dir / f"{true_package_name}_{deb_version}_{debian_arch}.deb"

                selected_asset = selected_paths.get(final_filepath)

                if selected_asset is not None:
                    print(
                        f"Skipping {original_filename}: it would overwrite the package selected "
                        f"from {selected_asset}. Add a precise asset exclusion keyword if needed"
                    )
                    continue
                _publish_package(tmp_filepath, final_filepath)
                selected_paths[final_filepath] = original_filename
                downloaded_paths.append(final_filepath)

                print(f"Successfully processed and saved {final_filepath}.")

            except Exception as error:  # noqa: BLE001
                tmp_filepath.unlink(missing_ok=True)
                print(
                    f"Skipping {original_filename}: could not validate package metadatar: {error}"
                )

        if not downloaded_paths:
            return None

    return downloaded_paths
