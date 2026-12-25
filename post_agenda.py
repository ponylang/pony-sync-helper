#!/usr/bin/env python3
"""Split and post a pony-sync-helper markdown agenda to Zulip."""

import argparse
import base64
import collections.abc
import dataclasses
import http.client
import json
import math
import os
import pathlib
import sys
import time
import typing
import urllib.error
import urllib.parse
import urllib.request

# Zulip's default MAX_MESSAGE_LENGTH is 10,000 Unicode code points.
DEFAULT_MAX_LENGTH = 10000
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_AFTER_SECONDS = 5.0
MAX_RETRY_AFTER_SECONDS = 60.0

_BARE_BULLET_MARKERS = frozenset({"*", "-", "+"})


class PostError(RuntimeError):
    """Failure while configuring or sending a message to Zulip."""


@dataclasses.dataclass(frozen=True)
class Section:
    """One bullet section (such as PRs or issues) inside a repository block."""

    header: str
    items: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class RepoBlock:
    """One repository entry in a pony-sync-helper agenda."""

    header: str
    preamble: tuple[str, ...]
    sections: tuple[Section, ...]


@dataclasses.dataclass(frozen=True)
class RawBlock:
    """Contiguous non-blank lines outside any repository block."""

    lines: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class ZulipConfig:
    """Validated Zulip connection settings."""

    site: str
    email: str
    api_key: str = dataclasses.field(repr=False)

    def __post_init__(self) -> None:
        site = self.site.strip()
        email = self.email.strip()
        api_key = self.api_key.strip()
        if not site or not email or not api_key:
            raise PostError(
                "Zulip site, email, and api_key must be non-empty."
            )
        if any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in site
        ):
            raise PostError(
                "ZULIP_SITE must not contain whitespace or control characters."
            )
        try:
            parsed = urllib.parse.urlsplit(site)
            port = parsed.port
        except ValueError:
            raise PostError(
                "ZULIP_SITE must be a clean https:// URL without credentials, "
                "query, or fragment."
            ) from None
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or not parsed.hostname
            or (port is not None and port == 0)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise PostError(
                "ZULIP_SITE must be a clean https:// URL without credentials, "
                "query, or fragment."
            )
        object.__setattr__(self, "site", site.rstrip("/"))
        object.__setattr__(self, "email", email)
        object.__setattr__(self, "api_key", api_key)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so urllib does not forward Authorization headers
    or turn POST into GET.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: typing.IO[bytes],
        code: int,
        msg: str,
        headers: typing.Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect refused ({code})",
            headers,
            fp,
        )


def _is_repo_header(line: str) -> bool:
    return line.startswith("**") and line.endswith("**") and len(line) > 4


def _continuation_section_header(header: str) -> str:
    if ":" in header:
        return header.split(":", 1)[0] + " (continued):"
    return f"{header} (continued)"


def _repo_lines(repo: RepoBlock) -> list[str]:
    lines = [repo.header]
    lines.extend(repo.preamble)
    for section in repo.sections:
        lines.append(section.header)
        lines.extend(section.items)
    return lines


# Coupled to sync_helper.pony:_output. Expects "**<repo>**" repository headers,
# "* <name>: <count>" section headers, indented item lines, and blank lines
# between repositories. Format drift causes oversized-message splitting to lose
# repository and section continuation headers.
def parse_agenda(text: str) -> list[RepoBlock | RawBlock]:
    """Parse markdown agenda text into repository and raw blocks."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks: list[RepoBlock | RawBlock] = []

    raw_lines: list[str] = []
    repo_header: str | None = None
    repo_preamble: list[str] = []
    repo_sections: list[tuple[str, list[str]]] = []

    def flush_raw() -> None:
        if raw_lines:
            blocks.append(RawBlock(tuple(raw_lines)))
            raw_lines.clear()

    def flush_repo() -> None:
        nonlocal repo_header
        if repo_header is not None:
            sections = tuple(
                Section(hdr, tuple(items)) for hdr, items in repo_sections
            )
            blocks.append(
                RepoBlock(repo_header, tuple(repo_preamble), sections)
            )
            repo_header = None
            repo_preamble.clear()
            repo_sections.clear()

    for line in normalized.split("\n"):
        if not line.strip():
            flush_raw()
            flush_repo()
            continue

        if _is_repo_header(line):
            flush_raw()
            flush_repo()
            repo_header = line
            continue

        if repo_header is not None:
            if line.startswith("* "):
                repo_sections.append((line, []))
            elif repo_sections:
                repo_sections[-1][1].append(line)
            else:
                repo_preamble.append(line)
        else:
            raw_lines.append(line)

    flush_raw()
    flush_repo()
    return blocks


def _cut_line(line: str, limit: int) -> tuple[str, str]:
    """Split a non-blank line so the first piece is non-blank and at most
    limit characters.
    """
    if len(line) <= limit:
        return (line, "")

    if not line[:limit].strip():
        line = line.lstrip()
        if len(line) <= limit:
            return (line, "")

    idx = line.rfind(" ", 0, limit + 1)
    if idx > 0:
        candidate = line[:idx].rstrip()
        if candidate.strip() and candidate.strip() not in _BARE_BULLET_MARKERS:
            rest = line[idx + 1 :].lstrip()
            return (candidate, rest)

    first = line[:limit]
    rest = line[limit:].lstrip()
    return (first, rest)


def _split_long_line(line: str, limit: int) -> list[str]:
    pieces: list[str] = []
    remaining = line
    while remaining:
        first, remaining = _cut_line(remaining, limit)
        pieces.append(first)
    return pieces


def _append_raw_lines(
    messages: list[str],
    current: str,
    lines: collections.abc.Sequence[str],
    max_length: int,
) -> str:
    sep = "\n\n"
    for line in lines:
        if len(line) > max_length:
            if current:
                messages.append(current)
                current = ""
            messages.extend(_split_long_line(line, max_length))
            sep = "\n"
        elif not current:
            current = line
            sep = "\n"
        elif len(current) + len(sep) + len(line) <= max_length:
            current = f"{current}{sep}{line}"
            sep = "\n"
        else:
            messages.append(current)
            current = line
            sep = "\n"
    return current


def _emit_prefixed_line(
    messages: list[str],
    current: str,
    prefix: str,
    line: str,
    max_length: int,
) -> str:
    if current and len(current) + 1 + len(line) <= max_length:
        return f"{current}\n{line}"

    if current:
        messages.append(current)

    if len(prefix) + 1 + len(line) <= max_length:
        return f"{prefix}\n{line}"

    if len(prefix) + 1 < max_length:
        first_piece, rest = _cut_line(line, max_length - len(prefix) - 1)
        messages.append(f"{prefix}\n{first_piece}")
        if rest:
            messages.extend(_split_long_line(rest, max_length))
        return ""

    rem = _append_raw_lines(
        messages, "", [*prefix.split("\n"), line], max_length
    )
    if rem:
        messages.append(rem)
    return ""


def _split_oversized_repo(
    messages: list[str], repo: RepoBlock, max_length: int
) -> str:
    if len(repo.header) >= max_length:
        return _append_raw_lines(messages, "", _repo_lines(repo), max_length)

    current = ""
    repo_started = False

    def repo_header() -> str:
        if repo_started:
            return f"{repo.header} (continued)"
        return repo.header

    for line in repo.preamble:
        current = _emit_prefixed_line(
            messages, current, repo_header(), line, max_length
        )
        repo_started = True

    for section in repo.sections:
        cont_section = _continuation_section_header(section.header)
        if not section.items:
            if current and len(current) + 1 + len(section.header) <= max_length:
                current = f"{current}\n{section.header}"
            else:
                if current:
                    messages.append(current)
                    current = ""
                current = _emit_prefixed_line(
                    messages, "", repo_header(), section.header, max_length
                )
                repo_started = True
            continue

        first_item = section.items[0]
        if (
            current
            and len(current) + 1 + len(section.header) + 1 + len(first_item)
            <= max_length
        ):
            current = f"{current}\n{section.header}\n{first_item}"
        else:
            if current:
                messages.append(current)
                current = ""
            start_prefix = f"{repo_header()}\n{section.header}"
            current = _emit_prefixed_line(
                messages, "", start_prefix, first_item, max_length
            )
            repo_started = True

        mid_prefix = f"{repo.header} (continued)\n{cont_section}"
        for item in section.items[1:]:
            current = _emit_prefixed_line(
                messages, current, mid_prefix, item, max_length
            )

    return current


def split_agenda(text: str, max_length: int = DEFAULT_MAX_LENGTH) -> list[str]:
    """Split markdown agenda text into ordered messages <= max_length chars."""
    if max_length < 1:
        raise ValueError("max_length must be at least 1.")

    if not text.strip():
        return []

    messages: list[str] = []
    current = ""

    for block in parse_agenda(text):
        if isinstance(block, RawBlock):
            current = _append_raw_lines(
                messages, current, block.lines, max_length
            )
            continue

        rendered = "\n".join(_repo_lines(block))
        if not current and len(rendered) <= max_length:
            current = rendered
        elif current and len(current) + 2 + len(rendered) <= max_length:
            current = f"{current}\n\n{rendered}"
        elif len(rendered) <= max_length:
            messages.append(current)
            current = rendered
        else:
            if current:
                messages.append(current)
            current = _split_oversized_repo(messages, block, max_length)

    if current:
        messages.append(current)

    return messages


def load_config_from_env(
    environ: collections.abc.Mapping[str, str],
) -> ZulipConfig:
    """Read and validate ZULIP_SITE, ZULIP_EMAIL, and ZULIP_API_KEY."""
    raw_site = environ.get("ZULIP_SITE", "").strip()
    email = environ.get("ZULIP_EMAIL", "").strip()
    api_key = environ.get("ZULIP_API_KEY", "").strip()

    missing = [
        name
        for name, value in (
            ("ZULIP_SITE", raw_site),
            ("ZULIP_EMAIL", email),
            ("ZULIP_API_KEY", api_key),
        )
        if not value
    ]
    if missing:
        raise PostError(
            "Missing required environment variable(s): " + ", ".join(missing)
        )

    return ZulipConfig(site=raw_site, email=email, api_key=api_key)


def _parse_retry_after(body: str, headers: typing.Any) -> float:
    candidates: list[typing.Any] = []
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict) and "retry-after" in parsed:
            candidates.append(parsed["retry-after"])
    except json.JSONDecodeError:
        pass

    if headers is not None:
        header_val = headers.get("Retry-After")
        if header_val is not None:
            candidates.append(header_val)

    for candidate in candidates:
        if isinstance(candidate, bool):
            continue
        try:
            delay = float(candidate)
        except (TypeError, ValueError):
            continue
        if math.isfinite(delay):
            return min(max(delay, 0.0), MAX_RETRY_AFTER_SECONDS)

    return DEFAULT_RETRY_AFTER_SECONDS


def _extract_error_detail(body: str, fallback: str) -> str:
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            msg = parsed.get("msg")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    except json.JSONDecodeError:
        pass
    stripped = body.strip()
    return stripped if stripped else fallback


def _default_opener(req: urllib.request.Request, timeout: float) -> typing.Any:
    opener = urllib.request.build_opener(_NoRedirectHandler)
    return opener.open(req, timeout=timeout)


def send_message(
    config: ZulipConfig,
    channel: str,
    topic: str,
    content: str,
    *,
    opener: collections.abc.Callable[
        [urllib.request.Request, float], typing.Any
    ]
    | None = None,
    sleep: collections.abc.Callable[[float], None] = time.sleep,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> int:
    """Send one channel message to Zulip and return its message ID."""
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or max_retries < 0
    ):
        raise ValueError("max_retries must be a non-negative integer.")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a finite positive number.")

    request_opener = _default_opener if opener is None else opener
    url = f"{config.site}/api/v1/messages"
    encoded = urllib.parse.urlencode(
        {
            "type": "stream",
            "to": channel,
            "topic": topic,
            "content": content,
        }
    ).encode("utf-8")
    token = base64.b64encode(
        f"{config.email}:{config.api_key}".encode()
    ).decode("ascii")
    headers = {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url, data=encoded, headers=headers, method="POST"
        )
        try:
            with request_opener(req, timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except (http.client.HTTPException, OSError):
                    body = ""
            finally:
                exc.close()

            if exc.code == 429 and attempt < max_retries:
                delay = _parse_retry_after(body, exc.headers)
                sleep(delay)
                continue

            detail = _extract_error_detail(body, str(exc.reason))
            raise PostError(f"HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise PostError(f"Network error: {exc.reason}") from None
        except (http.client.HTTPException, OSError) as exc:
            raise PostError(f"Network error: {exc}") from None

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PostError(f"Invalid JSON response: {exc}") from None

        if not isinstance(payload, dict):
            raise PostError("Unexpected non-object JSON response from Zulip.")

        if payload.get("result") != "success":
            raw_msg = payload.get("msg")
            if isinstance(raw_msg, str) and raw_msg.strip():
                detail = raw_msg.strip()
            else:
                detail = "unknown Zulip API error"
            raise PostError(f"Zulip API error: {detail}")

        msg_id = payload.get("id")
        if not isinstance(msg_id, int) or isinstance(msg_id, bool):
            raise PostError("Zulip response did not include an integer id.")

        return msg_id

    raise PostError("Exhausted rate-limit retries.")


def post_messages(
    config: ZulipConfig,
    channel: str,
    topic: str,
    messages: collections.abc.Sequence[str],
    *,
    opener: collections.abc.Callable[
        [urllib.request.Request, float], typing.Any
    ]
    | None = None,
    sleep: collections.abc.Callable[[float], None] = time.sleep,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> list[int]:
    """Post messages in order and return their created Zulip message IDs."""
    total = len(messages)
    posted_ids: list[int] = []
    for index, message in enumerate(messages, start=1):
        try:
            msg_id = send_message(
                config,
                channel,
                topic,
                message,
                opener=opener,
                sleep=sleep,
                timeout=timeout,
                max_retries=max_retries,
            )
        except PostError as exc:
            raise PostError(
                f"Failed to post message {index}/{total}: {exc}"
            ) from None
        posted_ids.append(msg_id)
    return posted_ids


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Split a pony-sync-helper markdown agenda into Zulip-sized "
            "messages and post them."
        )
    )
    parser.add_argument(
        "--channel",
        required=True,
        help="Target Zulip channel (stream) name.",
    )
    parser.add_argument(
        "--topic",
        required=True,
        help="Target Zulip topic name.",
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        default=None,
        help="Path to the agenda file. Reads standard input when omitted.",
    )
    parser.add_argument(
        "--max-length",
        type=int,
        default=DEFAULT_MAX_LENGTH,
        help=(
            f"Maximum characters per Zulip message "
            f"(default: {DEFAULT_MAX_LENGTH})."
        ),
    )
    return parser


def main(
    argv: collections.abc.Sequence[str] | None = None,
    *,
    stdin: typing.TextIO | None = None,
    stdout: typing.TextIO | None = None,
    stderr: typing.TextIO | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
    opener: collections.abc.Callable[
        [urllib.request.Request, float], typing.Any
    ]
    | None = None,
    sleep: collections.abc.Callable[[float], None] = time.sleep,
) -> int:
    """Run the CLI and return a process exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    env = os.environ if environ is None else environ
    in_stream = sys.stdin if stdin is None else stdin

    args = _build_parser().parse_args(argv)
    channel = args.channel.strip()
    topic = args.topic.strip()
    if not channel:
        print("Error: --channel must not be empty.", file=err)
        return 1
    if not topic:
        print("Error: --topic must not be empty.", file=err)
        return 1

    try:
        if args.input_path is not None:
            text = pathlib.Path(args.input_path).read_text(encoding="utf-8")
        else:
            text = in_stream.read()

        messages = split_agenda(text, max_length=args.max_length)
        if not messages:
            print("Agenda is empty; nothing to post.", file=out)
            return 0

        config = load_config_from_env(env)
        ids = post_messages(
            config,
            channel,
            topic,
            messages,
            opener=opener,
            sleep=sleep,
        )
    except (PostError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=err)
        return 1

    id_list = ", ".join(str(msg_id) for msg_id in ids)
    print(
        f"Posted {len(ids)} message(s) to #{channel} > {topic}: {id_list}",
        file=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
