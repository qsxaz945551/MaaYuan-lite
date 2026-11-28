"""Mirror fallback for GitHub access.

2026-11-19: ``api.github.com`` answered with a certificate for another
hostname while PyPI kept working, so the direct leg fails permanently on that
machine — the resource updater could never even see a new commit. These tests
pin the order (direct first) and the failover behaviour.
"""

from __future__ import annotations

import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from lite import github_net


def _config(root: Path, payload: dict) -> None:
    path = root / "lite" / "runtime-config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class _Response:
    """Just enough of an HTTP response for ``json.load`` and ``_fetch``."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _size: int = -1) -> bytes:
        return self._payload


class CandidateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_direct_url_stays_first(self) -> None:
        _config(self.root, {"github_mirrors": ["https://m1/", "https://m2/"]})
        self.assertEqual(
            github_net.candidates("https://api.github.com/x", self.root),
            [
                "https://api.github.com/x",
                "https://m1/https://api.github.com/x",
                "https://m2/https://api.github.com/x",
            ],
        )

    def test_empty_list_disables_fallback(self) -> None:
        """显式空数组是"只用直连"的开关，别再偷偷加镜像。"""
        _config(self.root, {"github_mirrors": []})
        self.assertEqual(github_net.candidates("https://u", self.root), ["https://u"])

    def test_missing_field_uses_defaults(self) -> None:
        """老配置没有这个字段时用内置候选，升级后不用手改配置。"""
        _config(self.root, {})
        self.assertEqual(github_net.mirrors(self.root), github_net.DEFAULT_MIRRORS)

    def test_prefix_gets_trailing_slash(self) -> None:
        _config(self.root, {"github_mirrors": ["https://m1"]})
        self.assertEqual(github_net.mirrors(self.root), ("https://m1/",))


class FailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        _config(self.root, {"github_mirrors": ["https://mirror/"]})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_mirror_answers_when_direct_fails(self) -> None:
        seen: list[str] = []

        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            seen.append(request.full_url)
            if request.full_url.startswith("https://api.github.com"):
                raise OSError("certificate verify failed: Hostname mismatch")
            return _Response(b'{"ok": true}')

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            payload = github_net.fetch_json(
                "https://api.github.com/repos/x", timeout=1, project_root=self.root
            )

        self.assertEqual(payload, {"ok": True})
        self.assertEqual(
            seen,
            [
                "https://api.github.com/repos/x",
                "https://mirror/https://api.github.com/repos/x",
            ],
        )

    def test_all_candidates_failing_raises_the_last_error(self) -> None:
        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            raise OSError(f"boom {request.full_url}")

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            with self.assertRaises(OSError) as ctx:
                github_net.fetch_json("https://u", timeout=1, project_root=self.root)

        self.assertIn("https://mirror/https://u", str(ctx.exception))

    def test_open_url_reports_the_working_candidate(self) -> None:
        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            if request.full_url.startswith("https://u"):
                raise OSError("unreachable")
            return _Response(b"payload")

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            response, used = github_net.open_url(
                "https://u", timeout=1, project_root=self.root
            )

        self.assertEqual(used, "https://mirror/https://u")
        self.assertEqual(response.read(), b"payload")


class LatestCommitTest(unittest.TestCase):
    """镜像只代理 github.com，不代理 api.github.com —— API 挂了必须靠 Atom。"""

    SHA = "b" * 40

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        _config(self.root, {"github_mirrors": ["https://mirror/"]})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _atom(self) -> bytes:
        return (
            "<feed><entry><id>tag:github.com,2008:Grit::Commit/"
            + self.SHA
            + "</id><updated>2026-11-06T07:08:09Z</updated></entry></feed>"
        ).encode()

    def test_api_still_wins_when_it_answers(self) -> None:
        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            return _Response(
                json.dumps(
                    [{"sha": "a" * 40, "commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}]
                ).encode()
            )

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            head = github_net.latest_commit(
                "syoius/MaaYuan", "v5", timeout=1, project_root=self.root
            )

        self.assertEqual(head, {"sha": "a" * 40, "date": "2026-11-01"})

    def test_atom_feed_takes_over_when_api_is_intercepted(self) -> None:
        seen: list[str] = []

        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            seen.append(request.full_url)
            if "api.github.com" in request.full_url:
                raise OSError("certificate verify failed: Hostname mismatch")
            return _Response(self._atom())

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            head = github_net.latest_commit(
                "syoius/MaaYuan", "v5", timeout=1, project_root=self.root
            )

        self.assertEqual(head, {"sha": self.SHA, "date": "2026-11-06"})
        # 直连 API → 镜像 API → 直连 Atom；Atom 直连就通了，不再碰镜像
        self.assertEqual(
            seen,
            [
                "https://api.github.com/repos/syoius/MaaYuan/commits?sha=v5&per_page=1",
                "https://mirror/https://api.github.com/repos/syoius/MaaYuan/commits?sha=v5&per_page=1",
                "https://github.com/syoius/MaaYuan/commits/v5.atom",
            ],
        )

    def test_api_error_is_reported_when_both_paths_fail(self) -> None:
        def fake_urlopen(request, timeout=None):  # noqa: ANN001
            raise OSError(f"boom {request.full_url}")

        with unittest.mock.patch.object(
            github_net.urllib.request, "urlopen", fake_urlopen
        ):
            with self.assertRaises(OSError) as ctx:
                github_net.latest_commit(
                    "syoius/MaaYuan", "v5", timeout=1, project_root=self.root
                )

        # 报 API 的原始错误，比 "atom 也挂了" 更有诊断价值
        self.assertIn("api.github.com", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
