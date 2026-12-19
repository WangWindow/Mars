#!/usr/bin/env python3
"""Update PKGBUILDs from upstream GitHub releases.

Scans every */PKGBUILD in the repository. A package is updated automatically
when one of its source URLs points at a GitHub release asset, for example:

    https://github.com/OWNER/REPO/releases/download/v${pkgver}/ASSET

The latest release tag provides pkgver, the matching asset provides its
sha256sums entry via the GitHub API digest, and pkgrel is reset to 1 when
pkgver changes. Variables in asset filenames (such as _build) are matched
against the release asset name and updated in the PKGBUILD when they change.
Other source URLs are expanded with the new variables and hashed directly.

Packages without a GitHub release source (such as facman) are skipped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r"^[0-9]+([.][0-9]+)*([._+-][0-9A-Za-z]+)*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RELEASE_URL_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/releases/download/(.+)$"
)
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def log(message: str) -> None:
    print(message, file=sys.stderr)


def api_get(endpoint: str) -> Any:
    last_error: object = None

    if shutil.which("gh"):
        for attempt in range(3):
            proc = subprocess.run(
                ["gh", "api", endpoint],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0:
                return json.loads(proc.stdout)
            last_error = proc.stderr.strip()
            if attempt < 2:
                time.sleep(2)

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mars-package-updater",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(3):
        try:
            request = urllib.request.Request(
                f"https://api.github.com/{endpoint}", headers=headers
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except Exception as error:  # noqa: BLE001
            last_error = error
            if attempt < 2:
                time.sleep(2)

    raise RuntimeError(f"failed to fetch {endpoint}: {last_error}")


def http_get(url: str) -> bytes:
    last_error: object = None
    headers = {"User-Agent": "mars-package-updater"}
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except Exception as error:  # noqa: BLE001
            last_error = error
            if attempt < 2:
                time.sleep(2)
    raise RuntimeError(f"failed to download {url}: {last_error}")


def parse_assignments(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for match in re.finditer(r"(?m)^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", text):
        name, raw = match.groups()
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
            raw = raw[1:-1]
        elif not re.fullmatch(r"[A-Za-z0-9_.+-]+", raw):
            continue
        values[name] = raw
    return values


def parse_array(text: str, name: str) -> list[str] | None:
    match = re.search(rf"(?ms)^{re.escape(name)}=\((.*?)\)\s*$", text)
    if not match:
        match = re.search(rf"(?ms)^{re.escape(name)}=\((.*?)\)", text)
    if not match:
        return None
    values: list[str] = []
    for item in re.finditer(r"\"([^\"]*)\"|'([^']*)'", match.group(1)):
        values.append(item.group(1) if item.group(1) is not None else item.group(2))
    return values


def expand_vars(template: str, values: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name not in values:
            raise RuntimeError(f"unknown variable ${{{name}}} in {template}")
        return values[name]

    return VAR_RE.sub(replace, template)


def replace_pkgver(value: str, replacement: str) -> str:
    return re.sub(r"\$\{pkgver\}|\$pkgver", replacement, value)


def source_url(entry: str) -> str:
    return entry.split("::", 1)[1] if "::" in entry else entry


def asset_regex(template: str, version: str) -> tuple[re.Pattern[str], list[str]]:
    parts: list[str] = []
    variables: list[str] = []
    position = 0
    for match in VAR_RE.finditer(template):
        parts.append(re.escape(template[position : match.start()]))
        name = match.group(1) or match.group(2)
        if name == "pkgver":
            parts.append(re.escape(version))
        else:
            group = f"var{len(variables)}"
            variables.append(name)
            parts.append(f"(?P<{group}>[^/]+?)")
        position = match.end()
    parts.append(re.escape(template[position:]))
    return re.compile("^" + "".join(parts) + "$"), variables


def replace_sha256sums(text: str, checksums: list[str]) -> str:
    match = re.search(r"(?ms)^sha256sums=\((.*?)\)", text)
    if not match:
        raise RuntimeError("could not find sha256sums array")
    body = match.group(1)
    if "\n" in body:
        quoted = "\n".join(f"  '{checksum}'" for checksum in checksums)
        replacement = f"sha256sums=(\n{quoted}\n)"
    else:
        quoted = " ".join(f"'{checksum}'" for checksum in checksums)
        replacement = f"sha256sums=({quoted})"
    return text[: match.start()] + replacement + text[match.end() :]


def find_release_source(
    sources: list[str],
) -> tuple[int, str, str, str] | None:
    matches = []
    for index, source in enumerate(sources):
        match = RELEASE_URL_RE.match(source_url(source))
        if match:
            owner, repo, rest = match.groups()
            matches.append((index, owner, repo, rest))
    if not matches:
        return None
    repos = {(owner.lower(), repo.lower()) for _, owner, repo, _ in matches}
    if len(repos) != 1 or len(matches) != 1:
        raise RuntimeError("multiple GitHub release sources are not supported")
    return matches[0]


def update_package(pkgbuild: Path) -> str | None:
    pkgdir = pkgbuild.parent.name
    text = pkgbuild.read_text(encoding="utf-8")
    old_vars = parse_assignments(text)
    if old_vars.get("pkgname") != pkgdir:
        raise RuntimeError(
            f"{pkgbuild}: pkgname {old_vars.get('pkgname')!r} does not match directory"
        )

    sources = parse_array(text, "source")
    if not sources:
        log(f"{pkgdir}: no source, skipped")
        return None
    old_sums = parse_array(text, "sha256sums")
    if not old_sums or len(old_sums) != len(sources):
        raise RuntimeError(f"{pkgdir}: sha256sums does not match source count")

    release_source = find_release_source(sources)
    if release_source is None:
        log(f"{pkgdir}: no GitHub release source, skipped")
        return None

    _, owner, repo, rest = release_source
    if "/" not in rest:
        raise RuntimeError(f"{pkgdir}: invalid GitHub release source URL")
    tag_template, _ = rest.split("/", 1)
    normalized_tag = replace_pkgver(tag_template, "@PKGVER@")
    if normalized_tag not in ("@PKGVER@", "v@PKGVER@"):
        raise RuntimeError(f"{pkgdir}: unsupported release tag template: {tag_template}")

    release = api_get(f"repos/{owner}/{repo}/releases/latest")
    tag = release.get("tag_name")
    if not tag:
        raise RuntimeError(f"{pkgdir}: latest release of {owner}/{repo} has no tag")
    version = tag[1:] if tag.startswith("v") else tag
    if not VERSION_RE.match(version):
        raise RuntimeError(f"{pkgdir}: invalid upstream version: {tag}")
    expected_tag = f"v{version}" if normalized_tag == "v@PKGVER@" else version
    if tag != expected_tag:
        raise RuntimeError(
            f"{pkgdir}: upstream tag {tag!r} does not match template {tag_template!r}"
        )

    old_version = old_vars["pkgver"]
    new_vars = dict(old_vars)
    new_vars["pkgver"] = version
    captured_vars: dict[str, str] = {}
    new_sums: list[str] = []

    for source_index, source in enumerate(sources):
        url = source_url(source)
        url_match = RELEASE_URL_RE.match(url)
        if url_match:
            source_owner, source_repo, source_rest = url_match.groups()
            if (
                source_owner.lower() != owner.lower()
                or source_repo.lower() != repo.lower()
            ):
                raise RuntimeError(f"{pkgdir}: multiple release repos are not supported")
            if "/" not in source_rest:
                raise RuntimeError(f"{pkgdir}: invalid release asset URL: {url}")
            _, asset_template = source_rest.split("/", 1)
            pattern, variable_names = asset_regex(asset_template, version)
            matched_assets = [
                asset
                for asset in release.get("assets", [])
                if asset.get("name") and pattern.match(asset["name"])
            ]
            if len(matched_assets) != 1:
                raise RuntimeError(
                    f"{pkgdir}: expected one asset matching {asset_template!r} "
                    f"in release {tag}, found {len(matched_assets)}"
                )
            asset = matched_assets[0]
            match = pattern.match(asset["name"])
            assert match is not None
            for index, name in enumerate(variable_names):
                captured_vars[name] = match.group(f"var{index}")
                new_vars[name] = captured_vars[name]
            digest = asset.get("digest") or ""
            if not digest.startswith("sha256:"):
                raise RuntimeError(
                    f"{pkgdir}: asset {asset['name']!r} has no sha256 digest"
                )
            checksum = digest.split(":", 1)[1]
        else:
            old_url = expand_vars(url, old_vars)
            new_url = expand_vars(url, new_vars)
            if old_url == new_url:
                checksum = old_sums[source_index]
            else:
                checksum = hashlib.sha256(http_get(new_url)).hexdigest()

        if not SHA256_RE.match(checksum):
            raise RuntimeError(f"{pkgdir}: invalid sha256 checksum: {checksum}")
        new_sums.append(checksum)

    changed_vars = {
        name: value
        for name, value in captured_vars.items()
        if old_vars.get(name) != value
    }
    if (
        old_version == version
        and new_sums == old_sums
        and not changed_vars
    ):
        log(f"{pkgdir}: up to date ({version})")
        return None

    new_text = text
    if old_version != version:
        new_text, count = re.subn(
            r"(?m)^pkgver=.*$", f"pkgver={version}", new_text, count=1
        )
        if count != 1:
            raise RuntimeError(f"{pkgdir}: could not update pkgver")
        new_text, count = re.subn(
            r"(?m)^pkgrel=.*$", "pkgrel=1", new_text, count=1
        )
        if count != 1:
            raise RuntimeError(f"{pkgdir}: could not reset pkgrel")
    for name, value in changed_vars.items():
        if name not in old_vars:
            raise RuntimeError(f"{pkgdir}: variable {name} not found in PKGBUILD")
        new_text, count = re.subn(
            rf"(?m)^{re.escape(name)}=.*$", f"{name}={value}", new_text, count=1
        )
        if count != 1:
            raise RuntimeError(f"{pkgdir}: could not update {name}")

    new_text = replace_sha256sums(new_text, new_sums)
    subprocess.run(["bash", "-n"], input=new_text, text=True, check=True)
    pkgbuild.write_text(new_text, encoding="utf-8")

    if old_version == version:
        log(f"{pkgdir}: updated checksum ({version})")
    else:
        log(f"{pkgdir}: {old_version} -> {version}")
    return version


def main() -> int:
    pkgbuilds = sorted(
        path / "PKGBUILD"
        for path in REPO_ROOT.iterdir()
        if path.is_dir() and (path / "PKGBUILD").is_file()
    )
    if not pkgbuilds:
        log("no PKGBUILD found")
        return 0

    for pkgbuild in pkgbuilds:
        version = update_package(pkgbuild)
        if version is not None:
            print(f"{pkgbuild.parent.name} {version}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001
        log(f"error: {error}")
        sys.exit(1)
