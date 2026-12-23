import json
import re
import urllib.request
import urllib.error

APP_VERSION = "1.0.0"

# Configure with "owner/repo" once the GitHub repository is created.
# Example: GITHUB_REPO = "gabriel/FlingerinoTracker"
GITHUB_REPO = "gabriel10419/FlingerinoTracker"


def _parse_version(tag):
    """Parse version strings like 'v1.2.3' or '1.2' into a comparable tuple."""
    nums = re.findall(r'\d+', str(tag or ""))
    return tuple(int(n) for n in nums[:4]) if nums else ()


def check_for_updates(repo=GITHUB_REPO, current_version=APP_VERSION, timeout=5):
    """
    Best-effort check against GitHub Releases latest endpoint.

    Returns a dict {"version", "tag", "url", "name"} if a newer release is found,
    or None if up-to-date, unconfigured, offline, or any error occurs.
    """
    repo = (repo or "").strip().strip("/")
    if not repo or "/" not in repo:
        return None

    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"FlingerinoTracker/{current_version}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, json.JSONDecodeError):
        return None

    tag = (data.get("tag_name") or "").strip()
    html_url = (data.get("html_url") or f"https://github.com/{repo}/releases/latest").strip()
    name = (data.get("name") or tag).strip()

    remote_ver = _parse_version(tag)
    local_ver = _parse_version(current_version)
    if remote_ver and local_ver and remote_ver > local_ver:
        return {
            "version": ".".join(str(x) for x in remote_ver),
            "tag": tag,
            "url": html_url,
            "name": name,
        }
    return None
