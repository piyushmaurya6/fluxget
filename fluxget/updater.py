"""Direct GitHub Releases update detection for FluxGet."""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_PATTERN = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$")


def is_valid_repo_slug(repo: str) -> bool:
    return bool(_REPO_PATTERN.match((repo or "").strip()))


def parse_version(version_str: str) -> Tuple[int, int, int, int, Tuple[Any, ...]]:
    """Parse semver string into comparable tuple where final releases sort above prereleases."""
    raw = (version_str or "").strip()
    m = _SEMVER_PATTERN.match(raw)
    if not m:
        nums = [int(x) for x in re.findall(r"\d+", raw)[:3]]
        while len(nums) < 3:
            nums.append(0)
        return (nums[0], nums[1], nums[2], 1, ())

    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    pre_raw = m.group(4)
    if not pre_raw:
        return (major, minor, patch, 1, ())

    pre_parts: List[Tuple[int, Any]] = []
    for part in pre_raw.split("."):
        if part.isdigit():
            pre_parts.append((0, int(part)))
        else:
            pre_parts.append((1, part.lower()))
    return (major, minor, patch, 0, tuple(pre_parts))


def is_newer_version(latest: str, current: str) -> bool:
    if not (latest or "").strip():
        return False
    return parse_version(latest) > parse_version(current)


def select_windows_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Select the preferred Windows installer/archive release asset."""
    valid = [
        a for a in (assets or [])
        if isinstance(a, dict) and a.get("browser_download_url") and a.get("name")
    ]
    if not valid:
        return None

    for a in valid:
        name = str(a["name"]).lower()
        if name.startswith("fluxget-setup") and name.endswith(".exe"):
            return a

    for a in valid:
        name = str(a["name"]).lower()
        if name.endswith(".exe"):
            return a

    for a in valid:
        name = str(a["name"]).lower()
        if "portable" in name and name.endswith(".zip"):
            return a

    return valid[0]


def _fetch_release_sync(
    repo: str,
    current_version: str,
    api_url: Optional[str] = None,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    checked_at = time.time()
    clean_repo = (repo or "").strip()
    base_result: Dict[str, Any] = {
        "repo": clean_repo,
        "current_version": current_version,
        "latest_version": current_version,
        "tag_name": "",
        "update_available": False,
        "release_name": "",
        "notes": "",
        "published_at": "",
        "release_url": f"https://github.com/{clean_repo}/releases" if is_valid_repo_slug(clean_repo) else "",
        "installer_url": "",
        "installer_name": "",
        "installer_size": 0,
        "checked_at": checked_at,
        "status": "error",
        "error": "",
    }

    if not api_url and not is_valid_repo_slug(clean_repo):
        base_result["error"] = "Invalid GitHub repository format (expected owner/repo)"
        return base_result

    endpoint = api_url or f"https://api.github.com/repos/{clean_repo}/releases/latest"
    req = urllib.request.Request(
        endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"FluxGet/{current_version}",
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            base_result["status"] = "no_releases"
            base_result["error"] = "No published GitHub releases found yet for this repository."
        elif exc.code in (403, 429):
            base_result["error"] = f"GitHub API rate limit reached (HTTP {exc.code}). Try again shortly."
        else:
            base_result["error"] = f"GitHub API error (HTTP {exc.code})"
        return base_result
    except Exception as exc:
        base_result["error"] = f"Could not reach GitHub: {exc}"
        return base_result

    if not isinstance(data, dict):
        base_result["error"] = "Unexpected response from GitHub Releases API"
        return base_result

    tag_name = str(data.get("tag_name") or "").strip()
    latest_version = tag_name.lstrip("vV") or str(data.get("name") or current_version).strip()
    update_available = is_newer_version(latest_version, current_version)
    asset = select_windows_asset(data.get("assets") if isinstance(data.get("assets"), list) else [])

    return {
        "repo": clean_repo,
        "current_version": current_version,
        "latest_version": latest_version,
        "tag_name": tag_name,
        "update_available": update_available,
        "release_name": str(data.get("name") or tag_name or f"v{latest_version}"),
        "notes": str(data.get("body") or "").strip(),
        "published_at": str(data.get("published_at") or ""),
        "release_url": str(data.get("html_url") or base_result["release_url"]),
        "installer_url": str(asset.get("browser_download_url") or "") if asset else "",
        "installer_name": str(asset.get("name") or "") if asset else "",
        "installer_size": int(asset.get("size") or 0) if asset else 0,
        "checked_at": checked_at,
        "status": "update_available" if update_available else "up_to_date",
        "error": "",
    }


async def check_github_release(
    repo: str,
    current_version: str,
    api_url: Optional[str] = None,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Check GitHub Releases API asynchronously without raising on network failures."""
    return await asyncio.to_thread(_fetch_release_sync, repo, current_version, api_url, timeout)
