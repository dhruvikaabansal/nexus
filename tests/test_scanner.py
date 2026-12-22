"""
The Semgrep step: rebuilding files from a diff, choosing findings, and what the
reviewer is told when the scan cannot run.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from evals.cases import CASES
from tools import scanner
from tools.scanner import ChangedFile, apply_patch_view, describe, files_from_diff

needs_semgrep = pytest.mark.skipif(
    not Path(scanner.settings.semgrep_path).exists(), reason="Semgrep is not installed here"
)


def whole(code: str, path: str = "app.py") -> ChangedFile:
    return ChangedFile(path, code, frozenset(range(1, len(code.splitlines()) + 1)))


class TestPatchView:
    def test_lines_keep_their_real_numbers(self):
        content, added = apply_patch_view("@@ -10,2 +20,3 @@ def f():\n a = 1\n-b = 2\n+b = 3\n+c = 4")
        lines = content.splitlines()
        assert lines[19:22] == ["a = 1", "b = 3", "c = 4"]
        assert added == {21, 22}

    def test_two_hunks(self):
        content, added = apply_patch_view("@@ -1 +1 @@\n+a = 1\n@@ -9 +9 @@\n+b = 2")
        assert content.splitlines()[0] == "a = 1"
        assert content.splitlines()[8] == "b = 2"
        assert added == {1, 9}

    def test_missing_newline_marker_is_not_code(self):
        content, _ = apply_patch_view("@@ -0,0 +1 @@\n+a = 1\n\\ No newline at end of file")
        assert content == "a = 1\n"

    def test_every_eval_case_can_be_rebuilt(self):
        for case in CASES:
            files = files_from_diff(case.diff)
            assert len(files) == case.diff.count("### "), case.number
            assert all(f.added_lines for f in files), case.number


class TestDescribe:
    def test_not_scanned_never_reads_as_clean(self):
        assert "could not run" in describe(None)
        assert "could not run" not in describe([])
        assert "not an all-clear" in describe([])


@pytest.mark.asyncio
class TestScanFailures:
    async def test_missing_program_is_none_not_empty(self, monkeypatch):
        monkeypatch.setattr(scanner.settings, "semgrep_path", "/no/such/semgrep")
        assert await scanner.scan([whole("eval(x)\n")]) is None

    async def test_other_languages_are_not_scanned(self, monkeypatch):
        monkeypatch.setattr(scanner.settings, "semgrep_path", "/no/such/semgrep")
        assert await scanner.scan([whole("eval(x)", "app.js")]) == []

    async def test_a_hostile_path_does_not_choose_where_we_write(self, monkeypatch):
        written = []

        async def fake(root):
            written.extend(p.name for p in root.rglob("*") if p.is_file())
            return {"results": []}

        monkeypatch.setattr(scanner, "_run_semgrep", fake)
        await scanner.scan([whole("x = 1", "../../etc/evil.py")])
        assert written == ["0.py"]


@needs_semgrep
@pytest.mark.asyncio
class TestRules:
    """One test, one scan: starting Semgrep is the slow part."""

    async def test_rules_match_what_they_should_and_nothing_else(self):
        bad = {
            "sql-built-from-strings": 'def f(db, x):\n    db.execute(f"SELECT {x}")\n',
            "secret-in-source": 'API_KEY = "abcdefghijklmnop"\n',
            "query-in-loop": 'def f(db, xs):\n    for x in xs:\n        db.execute("S", (x,))\n',
            "write-route-without-auth": "@router.delete('/x')\ndef f(i: int):\n    return i\n",
            "exception-swallowed": "try:\n    f()\nexcept ValueError:\n    pass\n",
            "signature-compared-with-equals": (
                "def f(k, b, s):\n    e = hmac.new(k, b).hexdigest()\n    return s == e\n"
            ),
            "sensitive-value-logged": 'log.info("got %s", api_token)\n',
            "blocking-call-in-async": "async def f():\n    time.sleep(1)\n",
            "runs-untrusted-input": "eval(x)\n",
            "tls-check-disabled": "httpx.get(u, verify=False)\n",
            "mutable-default-argument": "def f(a, b=[]):\n    return b\n",
        }
        good = {
            "ok-sql": 'def f(db, x):\n    db.execute("SELECT %s", (x,))\n',
            "ok-secret": 'API_KEY = os.environ["API_KEY"]\n',
            "ok-route": "@router.delete('/x')\ndef f(i: int, _a=Depends(admin)):\n    return i\n",
            "ok-except": "try:\n    f()\nexcept ValueError:\n    log.exception('f failed')\n",
            "ok-compare": (
                "def f(k, b, s):\n    e = hmac.new(k, b).hexdigest()\n"
                "    return hmac.compare_digest(s, e)\n"
            ),
        }
        files = [whole(code, f"{name}.py") for name, code in {**bad, **good}.items()]
        findings = await scanner.scan(files)

        found = {(f.path.removesuffix(".py"), f.rule) for f in findings}
        assert found == {(name, name) for name in bad}

    async def test_untouched_code_and_nosem_comments(self):
        code = "eval(old)\neval(new)  # nosem\n"
        findings = await scanner.scan([ChangedFile("a.py", code, frozenset({2}))])
        assert [f.line for f in findings] == [2]


def test_rules_are_shipped_with_the_code():
    assert os.listdir(scanner.RULES) == ["python.yml"]


@pytest.mark.asyncio
async def test_the_scanner_gets_a_writable_home_and_none_of_our_secrets(monkeypatch):
    """
    On a server the file system is read-only, and Semgrep failed there because
    it saves settings in its home folder.
    """
    seen = {}

    class Finished:
        returncode = 0

        async def communicate(self):
            return b'{"results": []}', b""

    async def fake_exec(*args, env, **kwargs):
        seen.update(env, target=args[-1])
        (Path(env["HOME"]) / "settings.yml").write_text("ok")
        return Finished()

    monkeypatch.setenv("GROQ_API_KEY", "not-for-semgrep")
    monkeypatch.setattr(scanner.asyncio, "create_subprocess_exec", fake_exec)
    assert await scanner.scan([scanner.ChangedFile("a.py", "x = 1\n", frozenset({1}))]) == []
    assert "GROQ_API_KEY" not in seen
    assert seen["HOME"] != seen["target"], "Semgrep's own files must not be scanned"
