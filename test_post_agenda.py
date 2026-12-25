#!/usr/bin/env python3
"""Unit tests for post_agenda.py."""

import base64
import email.message
import http.client
import io
import json
import pathlib
import random
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

import post_agenda


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


class _FailingReadBody:
    def read(self) -> bytes:
        raise http.client.IncompleteRead(b"partial")

    def close(self) -> None:
        return None


def _http_error(
    code: int,
    body: str,
    headers: dict[str, str] | None = None,
    url: str = "https://ponylang.zulipchat.com/api/v1/messages",
) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for key, value in (headers or {}).items():
        hdrs[key] = value
    return urllib.error.HTTPError(
        url,
        code,
        f"HTTP {code}",
        hdrs,
        io.BytesIO(body.encode("utf-8")),
    )


def _format_repo(
    repo: str,
    prs: list[tuple[int, str]],
    issues: list[tuple[int, str]],
) -> str:
    lines = [f"**{repo}**", f"* prs: {len(prs)}"]
    for number, title in prs:
        lines.append(
            f"  * {title} ([{number}](https://github.com/{repo}/pull/{number}))"
        )
    lines.append(f"* issues: {len(issues)}")
    for number, title in issues:
        lines.append(
            f"  * {title} "
            f"([{number}](https://github.com/{repo}/issues/{number}))"
        )
    return "\n".join(lines)


class SplitAgendaTests(unittest.TestCase):
    def test_empty_and_whitespace_return_empty_list(self) -> None:
        self.assertEqual(post_agenda.split_agenda(""), [])
        self.assertEqual(post_agenda.split_agenda("   \n\t\n\r\n  "), [])

    def test_invalid_max_length_raises(self) -> None:
        with self.assertRaises(ValueError):
            post_agenda.split_agenda("**ponylang/ponyc**", max_length=0)
        with self.assertRaises(ValueError):
            post_agenda.split_agenda("**ponylang/ponyc**", max_length=-10)

    def test_single_small_repo_preserved_verbatim(self) -> None:
        repo = _format_repo(
            "ponylang/pony-tutorial",
            [(12, "Fix typo")],
            [(34, "Clarify capabilities")],
        )
        result = post_agenda.split_agenda(repo + "\n\n", max_length=10000)
        self.assertEqual(result, [repo])

    def test_multiple_repos_packed_up_to_exact_boundary(self) -> None:
        repo_a = _format_repo("ponylang/a", [], [(1, "First")])
        repo_b = _format_repo("ponylang/b", [], [(2, "Second")])
        combined = f"{repo_a}\n\n{repo_b}"

        exact = post_agenda.split_agenda(combined, max_length=len(combined))
        self.assertEqual(exact, [combined])

        one_over = post_agenda.split_agenda(
            combined, max_length=len(combined) - 1
        )
        self.assertEqual(one_over, [repo_a, repo_b])

    def test_single_oversized_repo_splits_with_continuation_headers(
        self,
    ) -> None:
        small = _format_repo("ponylang/pony-tutorial", [], [(1, "Small item")])
        prs = [(i, f"PR title number {i}") for i in range(1, 8)]
        issues = [
            (
                1000 + i,
                f"Detailed compiler issue title number {i} describing a bug "
                f"in type checking or LLVM IR generation",
            )
            for i in range(1, 307)
        ]
        big = _format_repo("ponylang/ponyc", prs, issues)
        tail = _format_repo("ponylang/ponyup", [], [(9, "Update release")])
        agenda = f"{small}\n\n{big}\n\n{tail}\n"

        chunks = post_agenda.split_agenda(agenda, max_length=10000)

        self.assertGreater(len(chunks), 4)
        self.assertEqual(chunks[0], small)
        self.assertTrue(chunks[1].startswith("**ponylang/ponyc**\n* prs: 7\n"))
        for chunk in chunks:
            self.assertGreaterEqual(len(chunk), 1)
            self.assertLessEqual(len(chunk), 10000)
            self.assertEqual(chunk, chunk.strip("\n"))

        continuation_chunks = [
            c
            for c in chunks[2:]
            if c.startswith("**ponylang/ponyc** (continued)")
        ]
        self.assertGreater(len(continuation_chunks), 0)
        for chunk in continuation_chunks:
            lines = chunk.split("\n")
            self.assertEqual(lines[0], "**ponylang/ponyc** (continued)")
            self.assertEqual(lines[1], "* issues (continued):")
            self.assertTrue(lines[2].startswith("  * "))

        expected_urls = [
            "https://github.com/ponylang/pony-tutorial/issues/1",
            *[
                f"https://github.com/ponylang/ponyc/pull/{i}"
                for i in range(1, 8)
            ],
            *[
                f"https://github.com/ponylang/ponyc/issues/{1000 + i}"
                for i in range(1, 307)
            ],
            "https://github.com/ponylang/ponyup/issues/9",
        ]
        joined = "\n".join(chunks)
        positions = [joined.index(url) for url in expected_urls]
        self.assertEqual(positions, sorted(positions))
        for url in expected_urls:
            self.assertEqual(joined.count(url), 1)

    def test_oversized_prs_section_uses_prs_continuation_header(self) -> None:
        prs = [
            (i, f"Pull request {i} with enough text to wrap")
            for i in range(1, 10)
        ]
        issues = [(100, "Follow-up issue")]
        agenda = _format_repo("ponylang/ponyc", prs, issues)

        chunks = post_agenda.split_agenda(agenda, max_length=260)

        self.assertGreaterEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 260)
        self.assertTrue(any("* prs (continued):" in chunk for chunk in chunks))
        self.assertTrue(any("* issues: 1" in chunk for chunk in chunks))

    def test_no_orphan_section_header_at_end_of_chunk(self) -> None:
        prs = [(1, "Short PR one"), (2, "Short PR two")]
        issues = [(10, "First issue that will not fit with header")]
        agenda = _format_repo("ponylang/demo", prs, issues)

        # Limit fits the prs section and issues header, not the first issue.
        prs_only = "\n".join(agenda.split("\n")[:4])
        limit = len(prs_only) + len("\n* issues: 1") + 5
        chunks = post_agenda.split_agenda(agenda, max_length=limit)

        self.assertEqual(len(chunks), 2)
        self.assertFalse(chunks[0].endswith("* issues: 1"))
        self.assertTrue(
            chunks[1].startswith("**ponylang/demo** (continued)\n* issues: 1\n")
        )

    def test_empty_leading_and_trailing_sections_inside_oversized_repo(
        self,
    ) -> None:
        issues = [(i, f"Issue description number {i}") for i in range(1, 15)]
        agenda_leading = _format_repo("ponylang/ponyc", [], issues)
        chunks_leading = post_agenda.split_agenda(
            agenda_leading, max_length=300
        )
        self.assertGreater(len(chunks_leading), 1)
        self.assertTrue(
            chunks_leading[0].startswith(
                "**ponylang/ponyc**\n* prs: 0\n* issues: 14\n"
            )
        )
        for chunk in chunks_leading:
            self.assertLessEqual(len(chunk), 300)

        prs = [(i, f"PR summary line {i}") for i in range(1, 6)]
        agenda_trailing = _format_repo("ponylang/ponyc", prs, [])
        chunks_fit = post_agenda.split_agenda(agenda_trailing, max_length=250)
        self.assertGreater(len(chunks_fit), 1)
        self.assertTrue(chunks_fit[-1].endswith("\n* issues: 0"))

        prs_only = agenda_trailing.removesuffix("\n* issues: 0")
        chunks_overflow = post_agenda.split_agenda(
            agenda_trailing, max_length=len(prs_only)
        )
        self.assertEqual(
            chunks_overflow,
            [prs_only, "**ponylang/ponyc** (continued)\n* issues: 0"],
        )

    def test_colonless_section_header_and_four_asterisks_raw_text(
        self,
    ) -> None:
        agenda = (
            "****\n\n"
            "**org/repo**\n"
            "* notes\n"
            "  * First note item with enough text to trigger splitting\n"
            "  * Second note item with enough text to trigger splitting\n"
        )
        chunks = post_agenda.split_agenda(agenda, max_length=100)
        self.assertEqual(chunks[0], "****")
        self.assertTrue(any("* notes (continued)" in c for c in chunks))
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)

    def test_non_ponylang_org_repos(self) -> None:
        repo_a = _format_repo("acme-corp/widget", [], [(1, "Alpha")])
        repo_b = _format_repo("other-org/gadget", [], [(2, "Beta")])
        agenda = f"{repo_a}\n\n{repo_b}"

        chunks = post_agenda.split_agenda(
            agenda, max_length=max(len(repo_a), len(repo_b))
        )
        self.assertEqual(chunks, [repo_a, repo_b])

    def test_adjacent_repos_without_blank_line(self) -> None:
        repo_a = _format_repo("org/a", [], [(1, "A1")])
        repo_b = _format_repo("org/b", [], [(2, "B1")])
        agenda = f"{repo_a}\n{repo_b}"

        chunks = post_agenda.split_agenda(
            agenda, max_length=max(len(repo_a), len(repo_b))
        )
        self.assertEqual(chunks, [repo_a, repo_b])

    def test_prefix_plus_item_overflow_word_boundaries_and_hard_cut(
        self,
    ) -> None:
        # Item itself fits in max_length=120, but prefix + item exceeds 120.
        words = [f"word{i:02d}" for i in range(1, 16)]
        item = "  * " + " ".join(words)
        self.assertLessEqual(len(item), 120)
        agenda = (
            "**ponylang/ponyc**\n"
            "* prs: 0\n"
            "* issues: 2\n"
            "  * short first item ([1](https://example.com/1))\n"
            f"{item}\n"
        )
        chunks = post_agenda.split_agenda(agenda, max_length=120)
        self.assertEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 120)
            self.assertTrue(chunk.strip())
        self.assertIn("short first item", chunks[0])
        self.assertTrue(
            chunks[1].startswith(
                "**ponylang/ponyc** (continued)\n* issues (continued):\n  * "
            )
        )
        split_tokens = (
            chunks[1].split("\n", 2)[2].removeprefix("  * ").split()
            + chunks[2].split()
        )
        self.assertEqual(split_tokens, words)

        # Unbreakable first token after bullet must hard-cut, not leave "  *".
        giant = "  * " + ("x" * 250)
        agenda_giant = f"**ponylang/ponyc**\n* issues: 1\n{giant}\n"
        chunks_giant = post_agenda.split_agenda(agenda_giant, max_length=80)
        for chunk in chunks_giant:
            self.assertLessEqual(len(chunk), 80)
            self.assertTrue(chunk.strip())
            self.assertFalse(chunk.endswith("\n  *"))
        self.assertIn("  * xxx", chunks_giant[0])
        self.assertEqual("".join(chunks_giant).count("x"), 250)

    def test_cut_line_leading_whitespace_branches(self) -> None:
        self.assertEqual(
            post_agenda.split_agenda("   abc", max_length=3), ["abc"]
        )
        self.assertEqual(
            post_agenda.split_agenda("  abcdef", max_length=4),
            ["  ab", "cdef"],
        )

    def test_very_small_max_length_never_produces_blank_chunks(self) -> None:
        agenda = (
            "**ponylang/ponyc**\n"
            "* prs: 0\n"
            "* issues: 1\n"
            "  * Fix   spacing          bug ([1](https://example.com/1))\n"
        )
        expected_compact = "".join(agenda.split())
        for limit in (1, 2, 3, 5, 10, 20):
            chunks = post_agenda.split_agenda(agenda, max_length=limit)
            self.assertGreater(len(chunks), 0)
            for chunk in chunks:
                self.assertGreaterEqual(len(chunk), 1)
                self.assertLessEqual(len(chunk), limit)
                self.assertTrue(chunk.strip(), f"Blank chunk at limit={limit}")
            if limit <= len("**ponylang/ponyc**"):
                self.assertEqual(
                    "".join("".join(chunks).split()), expected_compact
                )

    def test_raw_block_flush_separator_and_tight_prefix_fallback(self) -> None:
        chunks_flush = post_agenda.split_agenda(
            "short\n" + ("a" * 25), max_length=10
        )
        self.assertEqual(
            chunks_flush, ["short", "aaaaaaaaaa", "aaaaaaaaaa", "aaaaa"]
        )

        repo = _format_repo("org/a", [], [(1, "One")])
        combined = f"{repo}\n\nTrailing note\n"
        chunks_joined = post_agenda.split_agenda(combined, max_length=500)
        self.assertEqual(chunks_joined, [f"{repo}\n\nTrailing note"])

        tight_agenda = (
            "**org/very-long-repo**\n"
            "* issues: 1\n"
            "  * tiny\n"
        )
        # Prefix length exceeds limit while the item fits within limit.
        chunks_tight = post_agenda.split_agenda(tight_agenda, max_length=25)
        self.assertGreaterEqual(len(chunks_tight), 2)
        for chunk in chunks_tight:
            self.assertLessEqual(len(chunk), 25)
        self.assertIn("  * tiny", "\n".join(chunks_tight))

    def test_raw_blocks_and_repo_preamble(self) -> None:
        agenda = (
            "Intro line one\n"
            "Intro line two\n\n"
            "**org/repo**\n"
            "Preamble note before sections\n"
            "* issues: 1\n"
            "  * Item one ([1](https://example.com/1))\n\n"
            "Trailing freeform note\n"
        )
        chunks = post_agenda.split_agenda(agenda, max_length=70)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 70)
            self.assertTrue(chunk.strip())
        joined = "\n".join(chunks)
        for expected in (
            "Intro line one",
            "Intro line two",
            "Preamble note before sections",
            "Item one",
            "Trailing freeform note",
        ):
            self.assertIn(expected, joined)

    def test_unicode_code_points_and_crlf_normalization(self) -> None:
        title = "🚀 " + ("é" * 50)
        repo = _format_repo("ponylang/ponyc", [], [(1, title), (2, title)])
        crlf_repo = repo.replace("\n", "\r\n")
        self.assertLess(len(repo), len(repo.encode("utf-8")))

        exact = post_agenda.split_agenda(crlf_repo, max_length=len(repo))
        self.assertEqual(exact, [repo])

        chunks = post_agenda.split_agenda(crlf_repo, max_length=150)
        self.assertGreaterEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertNotIn("\r", chunk)
            self.assertLessEqual(len(chunk), 150)

    def test_randomized_invariants(self) -> None:
        rng = random.Random(20261225)
        for case in range(100):
            repo_count = rng.randint(1, 5)
            blocks: list[str] = []
            markers: list[str] = []
            for r_idx in range(repo_count):
                pr_count = rng.randint(0, 4)
                issue_count = rng.randint(0, 12)
                prs = []
                for p_idx in range(pr_count):
                    marker = f"M{case}R{r_idx}P{p_idx}"
                    markers.append(marker)
                    pad = "w " * rng.randint(1, 25)
                    prs.append((p_idx + 1, f"{marker} {pad.strip()}"))
                issues = []
                for i_idx in range(issue_count):
                    marker = f"M{case}R{r_idx}I{i_idx}"
                    markers.append(marker)
                    pad = "z " * rng.randint(1, 25)
                    issues.append((i_idx + 1, f"{marker} {pad.strip()}"))
                blocks.append(
                    _format_repo(f"org{r_idx}/repo{r_idx}", prs, issues)
                )

            agenda = "\n\n".join(blocks) + "\n"
            limit = rng.choice([20, 60, 120, 250, 500, 1500])
            chunks = post_agenda.split_agenda(agenda, max_length=limit)

            self.assertGreater(len(chunks), 0)
            for chunk in chunks:
                self.assertGreaterEqual(len(chunk), 1)
                self.assertLessEqual(len(chunk), limit)
                self.assertTrue(chunk.strip())
                self.assertEqual(chunk, chunk.strip("\n"))

            joined = "\n".join(chunks)
            if limit >= 250:
                positions = [joined.index(m) for m in markers]
                self.assertEqual(positions, sorted(positions))
            else:
                compact = "".join(joined.split())
                positions = [compact.index(m) for m in markers]
                self.assertEqual(positions, sorted(positions))


class ConfigAndTransportTests(unittest.TestCase):
    def test_load_config_valid_and_normalizes_trailing_slash(self) -> None:
        cfg = post_agenda.load_config_from_env(
            {
                "ZULIP_SITE": "https://ponylang.zulipchat.com///",
                "ZULIP_EMAIL": "bot@ponylang.zulipchat.com",
                "ZULIP_API_KEY": "super-secret-api-key",
            }
        )
        self.assertEqual(cfg.site, "https://ponylang.zulipchat.com")
        self.assertEqual(cfg.email, "bot@ponylang.zulipchat.com")
        self.assertNotIn("super-secret-api-key", repr(cfg))

    def test_load_config_and_direct_config_reject_invalid_values(self) -> None:
        with self.assertRaises(post_agenda.PostError) as ctx:
            post_agenda.load_config_from_env({})
        self.assertIn("ZULIP_SITE", str(ctx.exception))
        self.assertIn("ZULIP_EMAIL", str(ctx.exception))
        self.assertIn("ZULIP_API_KEY", str(ctx.exception))

        with self.assertRaises(post_agenda.PostError):
            post_agenda.ZulipConfig(
                site="https://ponylang.zulipchat.com",
                email="",
                api_key="secret",
            )

        invalid_sites = [
            "http://ponylang.zulipchat.com",
            "https://",
            "https://:8080",
            "https://ponylang.zulipchat.com:abc",
            "https://ponylang.zulipchat.com:99999",
            "https://ponylang.zulipchat.com:0",
            "https://[::1",
            "https://ponylang.zulipchat.com\r\nEvil: 1",
            "https://ponylang.zulipchat.com/a\nb",
            "https://ponylang.zulipchat.com/foo bar",
            "https://user:pass@ponylang.zulipchat.com",
            "https://ponylang.zulipchat.com?x=1",
            "https://ponylang.zulipchat.com#frag",
            "ftp://ponylang.zulipchat.com",
        ]
        for bad_site in invalid_sites:
            with self.subTest(site=bad_site):
                with self.assertRaises(post_agenda.PostError):
                    post_agenda.load_config_from_env(
                        {
                            "ZULIP_SITE": bad_site,
                            "ZULIP_EMAIL": "bot@example.com",
                            "ZULIP_API_KEY": "secret-key-value",
                        }
                    )
                with self.assertRaises(post_agenda.PostError):
                    post_agenda.ZulipConfig(
                        site=bad_site,
                        email="bot@example.com",
                        api_key="secret-key-value",
                    )

    def test_no_redirect_handler_refuses_redirects(self) -> None:
        handler = post_agenda._NoRedirectHandler()
        req = urllib.request.Request(
            "https://ponylang.zulipchat.com/api/v1/messages",
            data=b"type=stream",
            headers={"Authorization": "Basic secret"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            handler.redirect_request(
                req,
                io.BytesIO(b""),
                302,
                "Found",
                email.message.Message(),
                "https://evil.example/steal",
            )
        try:
            self.assertEqual(ctx.exception.code, 302)
            self.assertIn("Redirect refused", str(ctx.exception))
        finally:
            ctx.exception.close()

    def test_send_message_validates_retry_and_timeout_arguments(self) -> None:
        cfg = post_agenda.ZulipConfig(
            site="https://ponylang.zulipchat.com",
            email="bot@example.com",
            api_key="secret",
        )
        for bad_retries in (-1, True):
            with self.assertRaises(ValueError):
                post_agenda.send_message(
                    cfg, "sync", "2026-12-25", "hi", max_retries=bad_retries
                )
        for bad_timeout in (0, -5.0, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                post_agenda.send_message(
                    cfg, "sync", "2026-12-25", "hi", timeout=bad_timeout
                )

    def test_post_messages_sends_ordered_requests_with_auth_and_timeout(
        self,
    ) -> None:
        cfg = post_agenda.ZulipConfig(
            site="https://ponylang.zulipchat.com/",
            email="bot@example.com",
            api_key="top-secret-key",
        )
        captured: list[
            tuple[str, dict[str, str], dict[str, list[str]], float]
        ] = []

        def fake_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            body = (req.data or b"").decode("utf-8")
            captured.append(
                (
                    req.full_url,
                    dict(req.header_items()),
                    urllib.parse.parse_qs(body),
                    timeout,
                )
            )
            msg_id = 100 + len(captured)
            return _FakeResponse(
                json.dumps({"result": "success", "id": msg_id}).encode("utf-8")
            )

        ids = post_agenda.post_messages(
            cfg,
            "sync",
            "2026-12-25",
            ["part one", "part two"],
            opener=fake_opener,
            timeout=15.0,
        )

        self.assertEqual(ids, [101, 102])
        self.assertEqual(len(captured), 2)
        expected_auth = "Basic " + base64.b64encode(
            b"bot@example.com:top-secret-key"
        ).decode("ascii")
        for idx, (url, headers, params, timeout) in enumerate(captured):
            self.assertEqual(
                url, "https://ponylang.zulipchat.com/api/v1/messages"
            )
            self.assertEqual(headers["Authorization"], expected_auth)
            self.assertEqual(params["type"], ["stream"])
            self.assertEqual(params["to"], ["sync"])
            self.assertEqual(params["topic"], ["2026-12-25"])
            self.assertEqual(timeout, 15.0)
            self.assertEqual(params["content"], [["part one", "part two"][idx]])

    def test_send_message_retries_on_429_and_handles_retry_after_variants(
        self,
    ) -> None:
        cfg = post_agenda.ZulipConfig(
            site="https://ponylang.zulipchat.com",
            email="bot@example.com",
            api_key="top-secret-key",
        )
        responses: list[object] = [
            _http_error(429, json.dumps({"retry-after": 1.5})),
            _http_error(429, "not json", headers={"Retry-After": "120"}),
            _http_error(
                429,
                json.dumps({"retry-after": True}),
                headers={"Retry-After": "nan"},
            ),
            _http_error(429, "rate limited", headers={"Retry-After": "abc"}),
            _http_error(429, json.dumps({"retry-after": -3})),
            _FakeResponse(b'{"result": "success", "id": 77}'),
        ]
        sleeps: list[float] = []

        def fake_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item  # type: ignore[return-value]

        msg_id = post_agenda.send_message(
            cfg,
            "sync",
            "2026-12-25",
            "hello",
            opener=fake_opener,
            sleep=sleeps.append,
            max_retries=5,
        )
        self.assertEqual(msg_id, 77)
        self.assertEqual(sleeps, [1.5, 60.0, 5.0, 5.0, 0.0])

    def test_send_message_errors_wrapped_and_never_leak_api_key(self) -> None:
        secret = "ultra-secret-api-key-999"
        cfg = post_agenda.ZulipConfig(
            site="https://ponylang.zulipchat.com",
            email="bot@example.com",
            api_key=secret,
        )

        with self.assertRaises(post_agenda.PostError) as ctx_500:
            post_agenda.send_message(
                cfg,
                "sync",
                "2026-12-25",
                "hello",
                opener=lambda req, timeout: (_ for _ in ()).throw(
                    _http_error(500, '{"msg": "internal server error"}')
                ),
            )
        self.assertIn("HTTP 500", str(ctx_500.exception))
        self.assertNotIn(secret, str(ctx_500.exception))

        with self.assertRaises(post_agenda.PostError) as ctx_plain:
            post_agenda.send_message(
                cfg,
                "sync",
                "2026-12-25",
                "hello",
                opener=lambda req, timeout: (_ for _ in ()).throw(
                    _http_error(502, "Bad Gateway plain text")
                ),
            )
        self.assertIn("Bad Gateway plain text", str(ctx_plain.exception))

        with self.assertRaises(post_agenda.PostError) as ctx_empty:
            post_agenda.send_message(
                cfg,
                "sync",
                "2026-12-25",
                "hello",
                opener=lambda req, timeout: (_ for _ in ()).throw(
                    _http_error(504, "")
                ),
            )
        self.assertIn("HTTP 504", str(ctx_empty.exception))

        truncated_err = urllib.error.HTTPError(
            "https://ponylang.zulipchat.com/api/v1/messages",
            502,
            "Bad Gateway",
            email.message.Message(),
            _FailingReadBody(),  # type: ignore[arg-type]
        )
        with self.assertRaises(post_agenda.PostError) as ctx_trunc:
            post_agenda.send_message(
                cfg,
                "sync",
                "2026-12-25",
                "hello",
                opener=lambda req, timeout: (_ for _ in ()).throw(
                    truncated_err
                ),
            )
        self.assertIn("HTTP 502: Bad Gateway", str(ctx_trunc.exception))

        for exc in (
            urllib.error.URLError("dns lookup failed"),
            TimeoutError("timed out"),
            http.client.IncompleteRead(b"cut off"),
            http.client.RemoteDisconnected("closed"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(post_agenda.PostError) as ctx_net:
                    post_agenda.send_message(
                        cfg,
                        "sync",
                        "2026-12-25",
                        "hello",
                        opener=lambda req, timeout, e=exc: (
                            _ for _ in ()
                        ).throw(e),
                    )
                self.assertIn("Network error:", str(ctx_net.exception))
                self.assertNotIn(secret, str(ctx_net.exception))

        for bad_body in (
            b"not-json",
            b'["unexpected", "list"]',
            b'{"result": "error", "msg": "Stream does not exist"}',
            b'{"result": "error", "msg": ""}',
            b'{"result": "error", "msg": null}',
            b'{"result": "success", "id": true}',
        ):
            with self.subTest(body=bad_body):
                with self.assertRaises(post_agenda.PostError) as ctx_bad:
                    post_agenda.send_message(
                        cfg,
                        "sync",
                        "2026-12-25",
                        "hello",
                        opener=lambda req, timeout, b=bad_body: _FakeResponse(
                            b
                        ),
                    )
                self.assertNotIn(secret, str(ctx_bad.exception))
                if b'"msg": ""' in bad_body or b'"msg": null' in bad_body:
                    self.assertIn(
                        "unknown Zulip API error", str(ctx_bad.exception)
                    )

        sleeps: list[float] = []
        with self.assertRaises(post_agenda.PostError) as ctx_429:
            post_agenda.send_message(
                cfg,
                "sync",
                "2026-12-25",
                "hello",
                opener=lambda req, timeout: (_ for _ in ()).throw(
                    _http_error(
                        429, '{"msg": "rate limited", "retry-after": 0}'
                    )
                ),
                sleep=sleeps.append,
                max_retries=1,
            )
        self.assertEqual(sleeps, [0.0])
        self.assertIn("HTTP 429", str(ctx_429.exception))
        self.assertNotIn(secret, str(ctx_429.exception))

    def test_post_messages_reports_failing_index_on_network_error(self) -> None:
        cfg = post_agenda.ZulipConfig(
            site="https://ponylang.zulipchat.com",
            email="bot@example.com",
            api_key="secret",
        )
        calls = 0

        def fake_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeResponse(b'{"result": "success", "id": 10}')
            raise TimeoutError("read timed out")

        with self.assertRaises(post_agenda.PostError) as ctx:
            post_agenda.post_messages(
                cfg,
                "sync",
                "2026-12-25",
                ["first", "second", "third"],
                opener=fake_opener,
            )
        self.assertIn("2/3", str(ctx.exception))


class CliTests(unittest.TestCase):
    def test_main_empty_input_exits_zero_without_http(self) -> None:
        called = False

        def fail_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            nonlocal called
            called = True
            return _FakeResponse(b"{}")

        out = io.StringIO()
        err = io.StringIO()
        code = post_agenda.main(
            ["--channel", "sync", "--topic", "2026-12-25"],
            stdin=io.StringIO("\n"),
            stdout=out,
            stderr=err,
            environ={},
            opener=fail_opener,
        )
        self.assertEqual(code, 0)
        self.assertFalse(called)
        self.assertIn("empty", out.getvalue().lower())
        self.assertEqual(err.getvalue(), "")

    def test_main_reads_non_empty_stdin_and_posts(self) -> None:
        posted: list[str] = []

        def fake_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            params = urllib.parse.parse_qs((req.data or b"").decode("utf-8"))
            posted.append(params["content"][0])
            return _FakeResponse(b'{"result": "success", "id": 55}')

        repo = _format_repo("ponylang/a", [], [(1, "Via stdin")])
        out = io.StringIO()
        err = io.StringIO()
        code = post_agenda.main(
            ["--channel", "sync", "--topic", "2026-12-25"],
            stdin=io.StringIO(repo + "\n"),
            stdout=out,
            stderr=err,
            environ={
                "ZULIP_SITE": "https://ponylang.zulipchat.com",
                "ZULIP_EMAIL": "bot@example.com",
                "ZULIP_API_KEY": "secret-token",
            },
            opener=fake_opener,
        )
        self.assertEqual(code, 0)
        self.assertEqual(posted, [repo])
        self.assertIn("Posted 1 message(s)", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_main_rejects_empty_channel_or_topic(self) -> None:
        for bad_args in (
            ["--channel", "   ", "--topic", "2026-12-25"],
            ["--channel", "sync", "--topic", ""],
        ):
            err = io.StringIO()
            code = post_agenda.main(
                bad_args,
                stdin=io.StringIO("hello"),
                stdout=io.StringIO(),
                stderr=err,
                environ={},
            )
            self.assertEqual(code, 1)
            self.assertIn("Error:", err.getvalue())

    def test_main_handles_os_value_and_post_errors(self) -> None:
        err_os = io.StringIO()
        code_os = post_agenda.main(
            [
                "--channel",
                "sync",
                "--topic",
                "2026-12-25",
                "--input",
                "/nonexistent/path/agenda.md",
            ],
            stdout=io.StringIO(),
            stderr=err_os,
            environ={},
        )
        self.assertEqual(code_os, 1)
        self.assertIn("Error:", err_os.getvalue())

        err_val = io.StringIO()
        code_val = post_agenda.main(
            [
                "--channel",
                "sync",
                "--topic",
                "2026-12-25",
                "--max-length",
                "0",
            ],
            stdin=io.StringIO("hello"),
            stdout=io.StringIO(),
            stderr=err_val,
            environ={},
        )
        self.assertEqual(code_val, 1)
        self.assertIn("Error:", err_val.getvalue())

        err_post = io.StringIO()
        code_post = post_agenda.main(
            ["--channel", "sync", "--topic", "2026-12-25"],
            stdin=io.StringIO("hello"),
            stdout=io.StringIO(),
            stderr=err_post,
            environ={},
        )
        self.assertEqual(code_post, 1)
        self.assertIn("Error: Missing required environment variable",
                      err_post.getvalue())

    def test_main_reads_input_file_and_posts(self) -> None:
        posted: list[str] = []

        def fake_opener(
            req: urllib.request.Request, timeout: float
        ) -> _FakeResponse:
            params = urllib.parse.parse_qs((req.data or b"").decode("utf-8"))
            posted.append(params["content"][0])
            return _FakeResponse(
                json.dumps({"result": "success", "id": len(posted)}).encode()
            )

        repo_a = _format_repo("ponylang/a", [], [(1, "One")])
        repo_b = _format_repo("ponylang/b", [], [(2, "Two")])
        with tempfile.TemporaryDirectory() as tmpdir:
            agenda_path = pathlib.Path(tmpdir) / "agenda.md"
            agenda_path.write_text(f"{repo_a}\n\n{repo_b}\n", encoding="utf-8")

            out = io.StringIO()
            err = io.StringIO()
            code = post_agenda.main(
                [
                    "--channel",
                    "sync",
                    "--topic",
                    "2026-12-25",
                    "--input",
                    str(agenda_path),
                    "--max-length",
                    str(max(len(repo_a), len(repo_b))),
                ],
                stdout=out,
                stderr=err,
                environ={
                    "ZULIP_SITE": "https://ponylang.zulipchat.com/",
                    "ZULIP_EMAIL": "bot@example.com",
                    "ZULIP_API_KEY": "secret-token",
                },
                opener=fake_opener,
            )

        self.assertEqual(code, 0)
        self.assertEqual(posted, [repo_a, repo_b])
        self.assertIn("Posted 2 message(s)", out.getvalue())
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
