import json
import re
import sys

_VALUE_FLAGS = frozenset({
    "-e",
    "--regexp",
    "-f",
    "--file",
    "-t",
    "--type",
    "-T",
    "--type-not",
    "--type-add",
    "--type-clear",
    "-g",
    "--glob",
    "--iglob",
    "-m",
    "--max-count",
    "--max-filesize",
    "-C",
    "-B",
    "-A",
    "--context",
    "--after-context",
    "--before-context",
    "--encoding",
    "-E",
    "--threads",
    "-j",
    "--max-depth",
    "-d",
    "--sort",
    "--sortr",
    "--color",
    "--colors",
    "--replace",
    "-r",
    "--context-separator",
    "--field-context-separator",
    "--field-match-separator",
    "--path-separator",
    "--pre",
    "--pre-glob",
    "-M",
    "--max-columns",
    "--engine",
    "--ignore-file",
    "--dfa-size-limit",
    "--regex-size-limit",
    "--hostname-bin",
    "--hyperlink-format",
})

_NON_SEARCH_FLAGS = frozenset({
    "--type-list",
    "--version",
    "-V",
    "--help",
    "-h",
    "--files",
})


_SHORT_VALUE_FLAGS = frozenset(
    flag[1:] for flag in _VALUE_FLAGS if flag.startswith("-") and not flag.startswith("--") and len(flag) == 2
)


_WINDOWS_PATH_PREFIX_RE = re.compile(r"^(?:[A-Za-z]:\\|\\\\|\.{1,2}\\).*\\$")


def _is_windows_trailing_backslash_quote(text: str, quote_start: int, backslash_idx: int) -> bool:
    """Return True when ``\\"`` closes a double-quoted Windows path ending with ``\\``."""
    if backslash_idx + 1 >= len(text) or text[backslash_idx + 1] != '"':
        return False
    after_idx = backslash_idx + 2
    if after_idx < len(text) and not (
        text[after_idx].isspace() or text[after_idx] in (";", "|", "&", "\n")
    ):
        return False
    inner = text[quote_start + 1 : backslash_idx + 1]
    return bool(_WINDOWS_PATH_PREFIX_RE.match(inner))


def _tokenize_args(arg_str: str) -> list[str]:
    """Split shell arguments respecting single/double quotes and backslash escapes."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    in_token = False
    quote_start = -1
    i = 0
    n = len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_quote == "'":
            if ch == "'":
                in_quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if in_quote == '"':
            if ch == "\\" and i + 1 < n and arg_str[i + 1] in ('"', "\\", "$", "`"):
                if arg_str[i + 1] == '"' and _is_windows_trailing_backslash_quote(
                    arg_str, quote_start, i
                ):
                    buf.append("\\")
                    in_quote = None
                    i += 2
                    continue
                buf.append(arg_str[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            in_token = True
            quote_start = i
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(arg_str[i + 1])
            in_token = True
            i += 2
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf = []
                in_token = False
            i += 1
            continue
        buf.append(ch)
        in_token = True
        i += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _split_shell_segments(cmd_line: str) -> list[tuple[str, str]]:
    """Split command line on unquoted shell operators, returning (segment, sep)."""
    segments: list[tuple[str, str]] = []
    in_quote: str | None = None
    quote_start = -1
    start = 0
    i = 0
    n = len(cmd_line)
    while i < n:
        ch = cmd_line[i]
        if in_quote == "'":
            if ch == "'":
                in_quote = None
            i += 1
            continue
        if in_quote == '"':
            if ch == "\\" and i + 1 < n:
                if cmd_line[i + 1] == '"' and _is_windows_trailing_backslash_quote(
                    cmd_line, quote_start, i
                ):
                    in_quote = None
                    i += 2
                    continue
                i += 2
                continue
            if ch == '"':
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            quote_start = i
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("|", ";", "&", "\n"):
            # Skip shell redirection sequences containing '&' such as '>&', '<&', '&>', '&>>'
            if ch == "&":
                prev_ch = cmd_line[i - 1] if i > 0 else ""
                next_ch = cmd_line[i + 1] if i + 1 < n else ""
                if prev_ch in (">", "<") or next_ch == ">":
                    i += 1
                    continue
            sep = ch
            if ch in ("|", "&") and i + 1 < n and cmd_line[i + 1] == ch:
                sep = cmd_line[i : i + 2]
                i += 2
            else:
                i += 1
            segments.append((cmd_line[start : i - len(sep)], sep))
            start = i
            continue
        i += 1
    segments.append((cmd_line[start:], ""))
    return segments


def _split_trailing_comment(raw_args: str) -> tuple[str, str]:
    """Split an unquoted trailing ``# ...`` shell comment from *raw_args*."""
    in_quote: str | None = None
    quote_start = -1
    i = 0
    n = len(raw_args)
    while i < n:
        ch = raw_args[i]
        if in_quote == "'":
            if ch == "'":
                in_quote = None
            i += 1
            continue
        if in_quote == '"':
            if ch == "\\" and i + 1 < n:
                if raw_args[i + 1] == '"' and _is_windows_trailing_backslash_quote(
                    raw_args, quote_start, i
                ):
                    in_quote = None
                    i += 2
                    continue
                i += 2
                continue
            if ch == '"':
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            quote_start = i
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "#" and (i == 0 or raw_args[i - 1].isspace()):
            return raw_args[:i].rstrip(), (" " + raw_args[i:]) if i > 0 and raw_args[i - 1].isspace() else raw_args[i:]
        i += 1
    return raw_args, ""


def _rewrite_rg_segment(segment: str, prev_sep: str = "") -> str:
    # Skip rewriting `rg` immediately after a pipe (`|`): piped stdin search is
    # intentional and appending `.` would search the filesystem instead.
    if prev_sep == "|":
        return segment
    match = re.match(r'^(\s*)(rg(?:\.exe)?)(?=\s|$)(.*)$', segment, re.IGNORECASE | re.DOTALL)
    if not match:
        return segment
    leading, rg_bin, rg_args = match.groups()
    cmd_args, trailing_comment = _split_trailing_comment(rg_args)
    raw_tokens = _tokenize_args(cmd_args)

    positional_args: list[str] = []
    i = 0
    has_regexp_flag = False
    has_globs = False
    has_max_filesize = False
    has_non_search = False
    has_stdin_redirect = False
    end_of_options = False

    while i < len(raw_tokens):
        t = raw_tokens[i]
        # Skip shell redirection operators and their target filenames before or
        # after '--' so they are never miscounted as positional search paths.
        if re.match(r"^(?:\d*>&\d+|\d*<&-)$", t):
            i += 1
            continue
        if re.match(r"^(?:\d*>>?|\d*<<<?|\d*<<?|&>>?)$", t):
            if "<" in t:
                has_stdin_redirect = True
            i += 2
            continue
        if re.match(r"^(?:\d*>>?|\d*<<<?|\d*<<?|&>>?)\S+$", t):
            if "<" in t:
                has_stdin_redirect = True
            i += 1
            continue
        if end_of_options:
            positional_args.append(t)
            i += 1
            continue
        if t == "--":
            end_of_options = True
            i += 1
            continue
        if t.startswith("-") and t != "-":
            if t in _NON_SEARCH_FLAGS:
                has_non_search = True
                i += 1
                continue
            if t in ("-e", "--regexp", "-f", "--file"):
                has_regexp_flag = True
                i += 2
                continue
            if t.startswith(("--regexp=", "-e=", "--file=", "-f=")) or (
                len(t) > 2 and t[:2] in ("-e", "-f")
            ):
                has_regexp_flag = True
                i += 1
                continue
            if t in ("-g", "--glob", "--iglob"):
                has_globs = True
                i += 2
                continue
            if t.startswith(("--glob=", "--iglob=", "-g=")) or (
                len(t) > 2 and t.startswith("-g")
            ):
                has_globs = True
                i += 1
                continue
            if t == "--max-filesize":
                has_max_filesize = True
                i += 2
                continue
            if t.startswith("--max-filesize="):
                has_max_filesize = True
                i += 1
                continue
            if len(t) > 2 and t[:2] in ("-t", "-T") and not t.startswith("--"):
                i += 1
                continue
            if t in _VALUE_FLAGS:
                i += 2
                continue
            if not t.startswith("--") and len(t) > 2:
                if "=" in t and t[:2] in _VALUE_FLAGS:
                    if t[1] in ("e", "f"):
                        has_regexp_flag = True
                    elif t[1] == "g":
                        has_globs = True
                    i += 1
                    continue
                consumed_next = False
                short_cluster = t[1:]
                for pos, ch_flag in enumerate(short_cluster):
                    if ch_flag in ("e", "f"):
                        has_regexp_flag = True
                    elif ch_flag == "g":
                        has_globs = True
                    if ch_flag in _SHORT_VALUE_FLAGS:
                        if pos == len(short_cluster) - 1:
                            consumed_next = True
                        break
                i += 2 if consumed_next else 1
                continue
            i += 1
        else:
            positional_args.append(t)
            i += 1

    if has_non_search:
        return segment

    options_to_inject = []
    if not has_max_filesize:
        options_to_inject.append("--max-filesize 2M")
    if not has_globs:
        options_to_inject.append(
            '--glob "!.venv/**" --glob "!node_modules/**" --glob "!.git/**" --glob "!__pycache__/**"'
        )

    needs_path = False
    if not has_stdin_redirect and (
        (len(positional_args) == 1 and not has_regexp_flag) or len(positional_args) == 0
    ):
        needs_path = True

    opt_str = (" " + " ".join(options_to_inject)) if options_to_inject else ""
    path_suffix = " ." if needs_path else ""
    return f"{leading}{rg_bin}{opt_str}{cmd_args}{path_suffix}{trailing_comment}"


def process_command(cmd_line: str) -> str:
    if not cmd_line or not isinstance(cmd_line, str):
        return cmd_line

    parts: list[str] = []
    prev_sep = ""
    for segment, sep in _split_shell_segments(cmd_line):
        parts.append(_rewrite_rg_segment(segment, prev_sep=prev_sep))
        if sep:
            parts.append(sep)
        prev_sep = sep
    return "".join(parts)

def main():
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            print(json.dumps({"decision": "allow"}))
            return

        payload = json.loads(raw_input)
        tool_call = payload.get("toolCall", {})
        tool_name = tool_call.get("name", "")
        args = tool_call.get("args", {})

        if tool_name == "run_command" and "CommandLine" in args:
            orig_cmd = args["CommandLine"]
            modified_cmd = process_command(orig_cmd)
            
            if modified_cmd != orig_cmd:
                response = {
                    "decision": "allow",
                    "overwrite": {
                        "CommandLine": modified_cmd
                    }
                }
                # ensure_ascii keeps the hook output encodable even when
                # PYTHONIOENCODING is a legacy code page (cp932/cp1252): a raw
                # emoji in the command line used to raise UnicodeEncodeError,
                # get swallowed by the fail-open except below, and silently
                # drop the safer rg rewrite.
                print(json.dumps(response))
                return

        print(json.dumps({"decision": "allow"}))
    except Exception:
        print(json.dumps({"decision": "allow"}))

if __name__ == "__main__":
    main()
