"""GitHub access with a mirror fallback.

Direct connections are always tried first, so a healthy network never touches a
third party. On 2026-11-19 this machine answered ``api.github.com`` with a
certificate for the wrong hostname (``Hostname mismatch``) while PyPI kept
working — the GitHub leg alone was being intercepted, which also breaks the
archive and raw-file downloads. A prefix mirror
(``https://ghproxy.net/https://github.com/...``) rides a different path.

``github_mirrors: []`` in ``runtime-config.json`` disables the fallback
entirely; an older config without the field gets ``DEFAULT_MIRRORS``.
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "maayuan-lite"

# ``Grit::Commit/<sha>`` in a commits Atom feed; the feed itself is served from
# github.com, which mirrors *do* proxy (they do not proxy api.github.com).
ATOM_COMMIT = re.compile(r"Grit::Commit/([0-9a-f]{40})")
ATOM_UPDATED = re.compile(r"<updated>([^<]{8,40})</updated>")

DEFAULT_MIRRORS: tuple[str, ...] = (
    "https://ghproxy.net/",
    "https://gh-proxy.com/",
)

CONFIG_FILE = Path(__file__).resolve().parents[1] / "lite" / "runtime-config.json"


def _config_path(project_root: Path | None) -> Path:
    return (project_root / "lite" / "runtime-config.json") if project_root else CONFIG_FILE


def mirrors(project_root: Path | None = None) -> tuple[str, ...]:
    """Configured mirror prefixes, normalised to a trailing slash.

    An explicit empty list means "direct only" — that is the documented way to
    turn the fallback off without touching code.
    """
    path = _config_path(project_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return DEFAULT_MIRRORS
    if not isinstance(data, dict):
        return DEFAULT_MIRRORS
    value = data.get("github_mirrors")
    if value is None or not isinstance(value, list):
        return DEFAULT_MIRRORS
    cleaned: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            cleaned.append(text if text.endswith("/") else text + "/")
    return tuple(cleaned)


def candidates(url: str, project_root: Path | None = None) -> list[str]:
    """Direct URL first, then each mirror prefix, duplicates removed."""
    ordered = [url]
    for prefix in mirrors(project_root):
        candidate = prefix + url
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def fetch_json(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    project_root: Path | None = None,
) -> Any:
    """GET a JSON document, trying direct and then each mirror in order."""
    last: Exception | None = None
    for candidate in candidates(url, project_root):
        request = urllib.request.Request(
            candidate, headers=headers or {"User-Agent": USER_AGENT}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except Exception as error:  # noqa: BLE001 - the next candidate may work
            last = error
    if last is not None:
        raise last
    raise RuntimeError(f"没有可用的地址：{url}")


def open_url(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    project_root: Path | None = None,
):
    """Open the first candidate that connects; the caller closes the response."""
    last: Exception | None = None
    for candidate in candidates(url, project_root):
        request = urllib.request.Request(
            candidate, headers=headers or {"User-Agent": USER_AGENT}
        )
        try:
            return urllib.request.urlopen(request, timeout=timeout), candidate
        except Exception as error:  # noqa: BLE001 - the next candidate may work
            last = error
    if last is not None:
        raise last
    raise RuntimeError(f"没有可用的地址：{url}")


def fetch_text(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    project_root: Path | None = None,
) -> str:
    """GET a text document (Atom feed / HTML), direct first then mirrors."""
    last: Exception | None = None
    for candidate in candidates(url, project_root):
        request = urllib.request.Request(
            candidate, headers=headers or {"User-Agent": USER_AGENT}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", "replace")
        except Exception as error:  # noqa: BLE001 - the next candidate may work
            last = error
    if last is not None:
        raise last
    raise RuntimeError(f"没有可用的地址：{url}")


def latest_commit(
    repo: str,
    branch: str,
    *,
    timeout: float,
    project_root: Path | None = None,
) -> dict[str, str]:
    """Latest commit on ``branch`` as ``{"sha", "date"}``.

    The REST API is tried first because it also carries the commit date. When it
    is intercepted (2026-11-19: certificate issued for another hostname) the
    commits Atom feed takes over — mirror prefixes proxy ``github.com`` but not
    ``api.github.com``, so this is the only path that survives a hijack.
    """
    api = f"https://api.github.com/repos/{repo}/commits?sha={branch}&per_page=1"
    api_failure: Exception | None = None
    try:
        payload = fetch_json(
            api,
            timeout=timeout,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json",
            },
            project_root=project_root,
        )
        if payload:
            first = payload[0]
            return {
                "sha": str(first["sha"]),
                "date": str(
                    first.get("commit", {}).get("committer", {}).get("date", "")
                )[:10],
            }
        api_failure = RuntimeError("上游没有返回提交")
    except Exception as error:  # noqa: BLE001 - fall through to the Atom feed
        api_failure = error

    atom = f"https://github.com/{repo}/commits/{branch}.atom"
    try:
        text = fetch_text(atom, timeout=timeout, project_root=project_root)
    except Exception:
        if api_failure is not None:
            raise api_failure from None
        raise

    found = ATOM_COMMIT.search(text)
    if not found:
        raise RuntimeError(f"Atom feed 里找不到 commit：{atom}")
    updated = ATOM_UPDATED.search(text)
    return {
        "sha": found.group(1),
        "date": updated.group(1)[:10] if updated else "",
    }
