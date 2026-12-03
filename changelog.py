"""Deterministic changelog operations for the release-flow sandbox.

Fragments are tracked regular files directly in changes/ ending in .md. They
are nonblank UTF-8 Markdown notes (no level 1 or 2 ATX headings outside
code fences and HTML comments), sorted by Git pathname bytes. Fences and
comments must be closed, standalone blocks. Potential Setext headings,
ambiguous indented blocks after list items, and other raw HTML blocks are
unsupported. Note bytes are copied verbatim, with newlines added as separators.
The new section goes immediately after the Unreleased section.

fold and apply-backport run at the root of a clean checkout. verify-backport
takes the actual PR head, a single commit directly on CURRENT_MAIN, not a
GitHub test merge. The verify and backported commands read Git objects only.
backported returns 3 for a missing section. A conflicting section or one
whose source fragments are still present is an error.
"""

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import NamedTuple


LOG = b"CHANGELOG.md"
CHANGES = b"changes"
REGULAR = (b"100644", b"100755")
HEADING = re.compile(rb"^ {0,3}(#{1,2})(?=[ \t\r\n]|$)[^\n]*(?:\n|$)", re.M)
SETEXT = re.compile(rb"^[ \t]*(?:>[ \t]*)*(?:=+|-+)[ \t]*\r?$")
LIST_MARKER = rb"(?:[-+*]|[0-9]{1,9}[.)])"
LIST_ITEM = re.compile(rb"^ {0,3}" + LIST_MARKER + rb"(?=[ \t\r\n]|$)")
BLOCK_PREFIX = rb"^([ \t]*)((?:" + LIST_MARKER + rb"[ \t]+)*)"
FENCE = re.compile(BLOCK_PREFIX + rb"(`{3,}|~{3,})([^\r\n]*)\r?$")
HTML_BLOCK = re.compile(BLOCK_PREFIX + rb"<(?:[!?]|/?[A-Za-z][A-Za-z0-9-]*(?=[ \t/>\r\n]|$))")


class Invalid(ValueError):
    pass


class Entry(NamedTuple):
    mode: bytes
    kind: bytes
    oid: bytes


def git(*args, data=None):
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", *args],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise Invalid(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def commit(rev):
    return git("rev-parse", "--verify", "--end-of-options", rev + "^{commit}").strip().decode()


def parents(sha):
    headers = git("cat-file", "commit", sha).split(b"\n\n", 1)[0]
    return [line[7:].decode() for line in headers.split(b"\n") if line.startswith(b"parent ")]


def tree(oid):
    entries = {}
    for row in git("ls-tree", "-z", "--full-tree", oid).split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        if name in entries:
            raise Invalid(f"duplicate tree path: {name!r}")
        entries[name] = Entry(*meta.split())
    return entries


def object_id(kind, data):
    # No -w: calculate the ID without writing any objects or a temporary index.
    return git("hash-object", "-t", kind, "--stdin", data=data).strip()


def tree_id(entries):
    # Git orders a directory as if its name ends with a slash.
    ordered = sorted(entries.items(), key=lambda item: item[0] + (b"/" if item[1].kind == b"tree" else b""))
    raw = b"".join(entry.mode.lstrip(b"0") + b" " + name + b"\0" + bytes.fromhex(entry.oid.decode())
                   for name, entry in ordered)
    return object_id("tree", raw)


def markdown(data, name):
    if b"\0" in data or b"\r" in data.replace(b"\r\n", b""):
        raise Invalid(f"invalid Markdown bytes in {name!r}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Invalid(f"invalid UTF-8 in {name!r}") from error


def blob(entry, path):
    if entry is None or entry.kind != b"blob" or entry.mode not in REGULAR:
        raise Invalid(f"expected a tracked regular file: {path!r}")
    return git("cat-file", "blob", entry.oid.decode())


def standalone(indent, list_prefix):
    return not list_prefix and len(indent) <= 3 and b"\t" not in indent


def section_headings(data, path):
    offset, opening, in_comment = 0, None, False
    list_seen = previous_nonblank = False
    for line in data.splitlines(keepends=True):
        start, offset = offset, offset + len(line)
        after_text, previous_nonblank = previous_nonblank, bool(line.strip(b" \t\r\n"))
        html = heading = None
        fence = FENCE.match(line) if not in_comment else None
        if not opening and not in_comment:
            # A rule after nonblank text may render as a heading; require ATX instead.
            if after_text and SETEXT.match(line):
                raise Invalid(f"potential Setext heading in {path!r}")
            html = HTML_BLOCK.match(line)
            heading = HEADING.match(data, start, offset)
            # Blank lines do not necessarily end a Markdown list.
            list_seen = list_seen or LIST_ITEM.match(line) is not None
            if list_seen and line.startswith((b"  ", b" \t", b"\t")) and (html or fence or heading):
                raise Invalid(f"ambiguous indented block after list item in {path!r}")
        if html or in_comment:
            if html:
                indent, list_prefix = html.groups()
                line = line[len(indent):]
                if not standalone(indent, list_prefix) or not line.startswith(b"<!--"):
                    raise Invalid(f"unsupported raw HTML block in {path!r}")
            # Include the opener: in <!--> the delimiters overlap.
            _, close, tail = line.partition(b"-->")
            if close and tail.strip(b" \t\r\n"):
                raise Invalid(f"expected a standalone HTML comment in {path!r}")
            in_comment = not close
            continue
        if fence:
            indent, list_prefix, marker, tail = fence.groups()
            if opening:
                if standalone(indent, list_prefix) and marker.startswith(opening) and not tail.strip(b" \t"):
                    opening = None
            elif marker[0] != ord("`") or b"`" not in tail:
                if not standalone(indent, list_prefix):
                    raise Invalid(f"unsupported indented or list-item code fence in {path!r}")
                opening = marker
        elif heading:
            list_seen = False
            yield heading
    if opening:
        raise Invalid(f"unclosed code fence in {path!r}")
    if in_comment:
        raise Invalid(f"unclosed HTML comment in {path!r}")


def section_bounds(data, label):
    markdown(data, LOG)
    headings = list(section_headings(data, LOG))
    if (len(headings) < 2 or headings[0].start() != 0
            or headings[0][0].rstrip(b"\r\n") != b"# Changelog"
            or headings[1][0].rstrip(b"\r\n") != b"## [Unreleased]"):
        raise Invalid("expected # Changelog followed by ## [Unreleased]")

    def matching(name):
        prefix = b"[" + name + b"]"
        return [i for i, heading in enumerate(headings) if heading[1] == b"##"
                and heading[0].lstrip(b" ")[2:].lstrip(b" \t").startswith(prefix)]

    if matching(b"Unreleased") != [1] or any(h[1] == b"#" for h in headings[1:]):
        raise Invalid("ambiguous changelog headings")
    matches = matching(label)
    if len(matches) > 1:
        raise Invalid("duplicate release sections")
    if matches:
        i = matches[0]
        end = headings[i + 1].start() if i + 1 < len(headings) else len(data)
        return headings[i].start(), end
    insertion = headings[2].start() if len(headings) > 2 else len(data)
    return insertion, None


class Snapshot:
    def __init__(self, sha):
        self.root = tree(sha)
        folder = self.root.get(CHANGES)
        if folder and folder.kind != b"tree":
            raise Invalid("changes must be a directory")
        self.changes = tree(folder.oid.decode()) if folder else {}
        self.log = blob(self.root.get(LOG), LOG)

    def fragments(self):
        return {name: entry for name, entry in self.changes.items()
                if name.endswith(b".md") and entry.kind != b"tree"}

    def expected_log(self, label, section):
        start, end = section_bounds(self.log, label)
        if end is not None:
            raise Invalid("release section already exists")
        prefix = self.log[:start]
        separator = b"" if prefix.endswith((b"\n\n", b"\n\r\n")) else b"\n"
        if not prefix.endswith(b"\n"):
            separator += b"\n"
        before = prefix + separator
        output = before + section + self.log[start:]
        if section_bounds(output, label) != (len(before), len(before) + len(section)):
            raise Invalid("release insertion has ambiguous section boundaries")
        return output

    def expected_tree(self, log, sources):
        root = self.root.copy()
        root[LOG] = root[LOG]._replace(oid=object_id("blob", log))
        remaining = {name: entry for name, entry in self.changes.items() if name not in sources}
        if remaining:
            root[CHANGES] = Entry(b"040000", b"tree", tree_id(remaining))
        else:
            del root[CHANGES]
        return tree_id(root)


def published_section(label, sources):
    section = [b"## [" + label + b"]\n\n"]
    for name, entry in sorted(sources.items()):
        path = CHANGES + b"/" + name
        note = blob(entry, path)
        if not markdown(note, path).strip() or any(section_headings(note, path)):
            raise Invalid(f"expected a nonblank note without top-level headings: {path!r}")
        section.extend((note, b"\n" if note.endswith(b"\n") else b"\n\n"))
    return b"".join(section)


def require_tree(target, expected):
    actual = git("rev-parse", "--verify", target + "^{tree}").strip()
    if actual != expected:
        raise Invalid("commit tree does not match the exact expected changelog and fragment changes")


def validate_release(base, target, label):
    if parents(target) != [base]:
        raise Invalid("release must have BASE as its only parent")
    snapshot = Snapshot(base)
    sources = snapshot.fragments()
    if not sources:
        raise Invalid("release has no fragments to fold")
    section = published_section(label, sources)
    require_tree(target, snapshot.expected_tree(snapshot.expected_log(label, section), sources))
    return section, sources


def require_sources(snapshot, sources):
    if any(snapshot.changes.get(name) != entry for name, entry in sources.items()):
        raise Invalid("source fragments are missing or differ from the release base")


def require_clean():
    if git("rev-parse", "--show-prefix").rstrip(b"\n"):
        raise Invalid("run from the root of the working tree")
    for entry in git("ls-files", "-v", "-z").split(b"\0"):
        tag = entry[:1]
        if tag == b"S" or tag.islower():
            raise Invalid("index must not use assume-unchanged or skip-worktree")
    diff = ("--name-only", "-z", "--no-ext-diff", "--ignore-submodules=none")
    if (git("-c", "core.fileMode=true", "diff", "--cached", *diff, "HEAD", "--")
            or git("-c", "core.fileMode=true", "diff", *diff, "--")
            or git("ls-files", "-z", "--others", "--exclude-standard")):
        raise Invalid("working tree and index must be clean")


def apply(snapshot, log, sources):
    # Also check the raw inputs (Git's worktree comparison can use filters).
    if not stat.S_ISDIR(Path("changes").lstat().st_mode):
        raise Invalid("changes must be a real working-tree directory")
    changelog = Path("CHANGELOG.md")
    paths = [(changelog, snapshot.log)] + [
        (Path("changes", os.fsdecode(name)), blob(entry, CHANGES + b"/" + name))
        for name, entry in sorted(sources.items())
    ]
    for path, original in paths:
        metadata = path.lstat()
        if path == changelog and metadata.st_nlink > 1:
            raise Invalid("CHANGELOG.md must not be hard-linked")
        if not stat.S_ISREG(metadata.st_mode) or path.read_bytes() != original:
            raise Invalid(f"working-tree bytes differ from HEAD: {path}")
    changelog.write_bytes(log)
    for path, _ in paths[1:]:
        path.unlink()


def run(command, args, label):
    if command == "fold":
        require_clean()
        snapshot = Snapshot(commit("HEAD"))
        sources = snapshot.fragments()
        if not sources:
            section_bounds(snapshot.log, label)
            print("no-change")
            return 0
        log = snapshot.expected_log(label, published_section(label, sources))
        apply(snapshot, log, sources)
        print("folded")
    elif command == "verify-release":
        validate_release(commit(args.base), commit(args.target), label)
    else:
        release = commit(args.release)
        release_parents = parents(release)
        if len(release_parents) != 1:
            raise Invalid("release must have exactly one parent")
        section, sources = validate_release(release_parents[0], release, label)
        if command == "apply-backport":
            require_clean()
        main = commit("HEAD" if command == "apply-backport" else args.main)
        snapshot = Snapshot(main)
        if command == "backported":
            start, end = section_bounds(snapshot.log, label)
            if end is None:
                return 3
            if snapshot.log[start:end] != section or any(name in snapshot.changes for name in sources):
                raise Invalid("published section differs or release fragments were not consumed")
        else:
            require_sources(snapshot, sources)
            log = snapshot.expected_log(label, section)
            if command == "apply-backport":
                apply(snapshot, log, sources)
            else:
                head = commit(args.head)
                if parents(head) != [main]:
                    raise Invalid("expected PR head must have CURRENT_MAIN as its only parent")
                require_tree(head, snapshot.expected_tree(log, sources))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, operands in (
        ("fold", ()), ("verify-release", ("base", "target")),
        ("verify-backport", ("release", "main", "head")),
        ("backported", ("release", "main")), ("apply-backport", ("release",)),
    ):
        cli = commands.add_parser(command)
        for operand in operands:
            names = {"release": "RELEASE_SHA", "main": "CURRENT_MAIN" if command == "verify-backport" else "MAIN_SHA",
                     "head": "EXPECTED_PR_HEAD"}
            cli.add_argument(operand, metavar=names.get(operand, operand.upper()))
        cli.add_argument("number", metavar="N")
    args = parser.parse_args()
    if not re.fullmatch(r"0|[1-9][0-9]*", args.number):
        parser.error("N must be a nonnegative decimal integer without leading zeros")
    try:
        return run(args.command, args, b"0.1.0-dev." + args.number.encode())
    except (Invalid, OSError) as error:
        print(f"changelog: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
