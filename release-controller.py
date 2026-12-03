"""Trusted controller for the private pi-release-flow-sandbox-898 fixture."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


REPO = "rfairburn/pi-release-flow-sandbox-898"
WEB = f"https://github.com/{REPO}"
API = f"https://api.github.com/repos/{REPO}"
UPLOADS = f"https://uploads.github.com/repos/{REPO}"
NUMBERED_TAG = re.compile(r"b([1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40}")
PUBLIC_KEY = "fixtures/signing-public.pem"
ASSETS = Path("release-assets")
PAYLOAD = ASSETS / "payload.tar"
MANIFEST = ASSETS / "metadata.json"
SIGNATURE = ASSETS / "metadata.sig"


class ControllerError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ControllerError(message)


def run(operation, *args, env=None, data=None):
    try:
        result = subprocess.run(args, env=env, input=data, stdout=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        raise ControllerError(f"{operation}: command timed out after 120 seconds") from None
    require(result.returncode == 0, f"{operation}: command exited {result.returncode}")
    return result.stdout.decode().strip()


def git(*args, operation=None, env=None):
    return run(operation or f"git {args[0]}", "git", *args, env=env)


def changelog(operation, *args):
    return run(operation, "python3", "changelog.py", *map(str, args))


def fold(number):
    result = changelog(f"fold b{number}", "fold", number)
    require(result in ("folded", "no-change"), f"fold b{number}: unexpected result {result!r}")
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Never forward the repository token to a redirected endpoint.
        return None


def api(operation, method, path, body=None, asset=None):
    token = os.environ["GH_TOKEN"]
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
               "X-GitHub-Api-Version": "2022-11-28"}
    base, data = API, None
    if asset is not None:
        base, data = UPLOADS, asset.read_bytes()
        path += "?" + urlencode({"name": asset.name})
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = Request(base + path, data=data, method=method, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            details = json.load(exc)
            pieces = [details.get("message", ""), details.get("errors", "")]
            message = " ".join(" ".join(str(part).split()) for part in pieces if part)
            message = message.replace(token, "[redacted]")[:500]
        except (ValueError, AttributeError):
            message = ""
        raise ControllerError(f"{operation}: HTTP {exc.code} {message}".rstrip()) from None
    except (URLError, OSError, ValueError) as exc:
        raise ControllerError(f"{operation}: no valid response ({type(exc).__name__})") from None


def summary(message):
    print(message, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with Path(path).open("a") as file:
            print(message, file=file)


def output(name, value):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as file:
        print(f"{name}={value}", file=file)


def checked_sha(value, description):
    require(isinstance(value, str) and SHA.fullmatch(value), f"{description}: expected exact SHA")
    return value


def positive_int(value, description):
    require(type(value) is int and value > 0, f"{description}: expected positive integer")
    return value


def source():
    main_sha = checked_sha(os.environ["GITHUB_SHA"], "triggering main SHA")
    require(git("rev-parse", "HEAD") == main_sha, f"trusted checkout is not at {main_sha}")
    return main_sha


def ref_object(ref, operation):
    result = api(operation, "GET", f"/git/ref/{ref}")
    require(result.get("ref") == f"refs/{ref}", f"{operation}: did not return the exact ref")
    obj = result["object"]
    checked_sha(obj.get("sha"), operation)
    return obj


def release_history():
    published = {}
    seen_numbers = set()
    for page in range(1, 11):
        releases = api(f"list releases (page {page})", "GET", f"/releases?per_page=100&page={page}")
        for release in releases:
            match = NUMBERED_TAG.fullmatch(release["tag_name"])
            if not match:
                continue
            number = int(match[1])
            seen_numbers.add(number)
            if release["draft"] is True:
                continue
            require(release["draft"] is False and release.get("published_at"),
                    f"cannot determine publication state of b{number}")
            require(number not in published, f"multiple published releases for b{number}")
            published[number] = match[0]
        if len(releases) < 100:
            return published, seen_numbers
    raise ControllerError("list releases: reached bounded page limit; cannot reconcile history")


def successful_ci(main_sha):
    query = urlencode({"branch": "main", "event": "push", "head_sha": main_sha,
                       "status": "success", "per_page": 100})
    runs = api(f"check ci.yml for exact push to main at {main_sha}", "GET",
               f"/actions/workflows/ci.yml/runs?{query}")["workflow_runs"]
    for ci in runs:
        if (ci.get("head_sha") == main_sha and ci.get("head_branch") == "main"
                and ci.get("event") == "push" and ci.get("status") == "completed"
                and ci.get("conclusion") == "success"
                and (ci.get("head_repository") or {}).get("full_name") == REPO):
            return (positive_int(ci.get("id"), "CI run ID"),
                    positive_int(ci.get("run_attempt"), "CI run attempt"))
    raise ControllerError(f"no completed successful ci.yml push/main run for exact SHA {main_sha}")


def preflight():
    main_sha = source()
    published, seen_numbers = release_history()
    previous = None
    if published:
        number = max(published)
        tag = published[number]
        obj = ref_object(f"tags/{tag}", f"read exact published tag {tag}")
        ref = f"refs/tags/{tag}"
        require(git("rev-parse", "--verify", ref) == obj["sha"],
                f"published tag {tag} differs from the fetched tag; stop and reconcile manually")
        release_sha = checked_sha(git("rev-parse", "--verify", f"{ref}^{{commit}}"), tag)
        try:
            changelog(f"check backport of {tag}", "backported", release_sha, main_sha, number)
        except ControllerError:
            summary(f"Blocked: cannot prove published `{tag}` (`{release_sha}`) was backported "
                    f"to main (`{main_sha}`). Backport it on main and rerun after CI passes.")
            raise
        previous = {"tag": tag, "sha": release_sha}

    # Checkout fetch-depth: 0 supplies all tags. Even an orphan tag that never had
    # a draft reserves its number forever, but only a published release consumes notes.
    for tag in git("for-each-ref", "--format=%(refname:strip=2)", "refs/tags").splitlines():
        if match := NUMBERED_TAG.fullmatch(tag):
            seen_numbers.add(int(match[1]))
    number = max(seen_numbers, default=0) + 1
    # Dry-run the fold in the disposable read-only checkout. Nothing is reserved.
    if fold(number) == "no-change":
        summary(f"No change: no release fragments at `{main_sha}`.")
        return
    ci_run, ci_attempt = successful_ci(main_sha)
    run_id, attempt = run_identity()
    plan = {"number": number, "base_sha": main_sha, "previous_release": previous,
            "source_ci_run": ci_run, "source_ci_attempt": ci_attempt,
            "preflight_run_id": run_id, "preflight_attempt": attempt}
    output("plan", json.dumps(plan, separators=(",", ":")))
    output("attempt", attempt)
    summary(f"Preflight passed: main `{main_sha}`; exact ci.yml push/main "
            f"[run {ci_run} attempt {ci_attempt}]({WEB}/actions/runs/{ci_run}/attempts/{ci_attempt}); "
            f"candidate `b{number}` (not reserved).")


def read_plan():
    plan = json.loads(os.environ["RELEASE_PLAN"])
    require((plan.get("preflight_run_id"), plan.get("preflight_attempt")) == run_identity(),
            "preflight did not run in this workflow attempt; use Re-run all jobs or start a fresh dispatch")
    require(plan["base_sha"] == source(), "release plan does not match the trusted source SHA")
    positive_int(plan["number"], "release number")
    return plan


def run_identity():
    return (positive_int(int(os.environ["GITHUB_RUN_ID"]), "release run ID"),
            positive_int(int(os.environ["GITHUB_RUN_ATTEMPT"]), "release run attempt"))


def branch_name(number):
    run_id, attempt = run_identity()
    # An unpublished failure before tag creation can retry the same number on a new branch.
    return f"release/b{number}-{run_id}-{attempt}"


def branch():
    token = os.environ.pop("GH_TOKEN")
    plan = read_plan()
    number, base_sha = plan["number"], plan["base_sha"]
    require(fold(number) == "folded", f"fold b{number}: fragments changed since preflight")
    require(git("rev-parse", "HEAD") == base_sha, f"fold b{number} unexpectedly changed HEAD")
    git("add", "-A", "--", ".", operation=f"stage fold b{number}")
    git("-c", "user.name=github-actions[bot]",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", f"Release b{number}", operation=f"commit fold b{number}")
    target = checked_sha(git("rev-parse", "HEAD"), "release target")
    changelog(f"verify release b{number}", "verify-release", base_sha, target, number)
    ref = f"refs/heads/{branch_name(number)}"
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    # Scope the ephemeral checkout auth to this exact push. The empty lease forbids overwrites.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
           "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {auth}"}
    git("-c", "credential.helper=", "-c", "http.followRedirects=false", "push", "--no-follow-tags",
        f"--force-with-lease={ref}:", f"{WEB}.git", f"{target}:{ref}",
        operation=f"push new {ref} at {target}", env=env)
    output("target_sha", target)
    summary(f"Created `{ref}` at `{target}` from `{base_sha}`. Running the reusable exact-SHA matrix.")


def metadata():
    plan = read_plan()
    run_id, attempt = run_identity()
    return {**plan, "repository": REPO, "branch": branch_name(plan["number"]),
            "target_sha": checked_sha(os.environ["TARGET_SHA"], "release target"),
            "full_check_run": run_id, "full_check_attempt": attempt}


def checked_metadata(expected):
    require({p.name for p in ASSETS.iterdir()} == {PAYLOAD.name, MANIFEST.name, SIGNATURE.name},
            "verify signed artifact: unexpected or missing asset names")
    run("verify release signature", "openssl", "pkeyutl", "-verify", "-pubin", "-rawin",
        "-inkey", PUBLIC_KEY, "-sigfile", str(SIGNATURE), "-in", str(MANIFEST))
    checksums = {PAYLOAD.name: hashlib.sha256(PAYLOAD.read_bytes()).hexdigest()}
    require(json.loads(MANIFEST.read_text()) == {**expected, "sha256": checksums},
            "verify signed artifact: metadata binding or payload checksum mismatch")


def sign():
    expected = metadata()
    key = os.environ.pop("SANDBOX_SIGNING_KEY", "")
    require(key.strip(), "sign payload: sandbox-signing secret SANDBOX_SIGNING_KEY is not configured")
    ASSETS.mkdir()
    with tarfile.open(PAYLOAD, "w") as archive:
        data = f"Sandbox fixture for {expected['target_sha']}\n".encode()
        member = tarfile.TarInfo("fixture.txt")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    checksums = {PAYLOAD.name: hashlib.sha256(PAYLOAD.read_bytes()).hexdigest()}
    MANIFEST.write_text(json.dumps({**expected, "sha256": checksums}, sort_keys=True, indent=2) + "\n")
    run("sign release metadata", "openssl", "pkeyutl", "-sign", "-rawin", "-inkey", "/dev/stdin",
        "-in", str(MANIFEST), "-out", str(SIGNATURE), data=key.encode())
    checked_metadata(expected)
    summary(f"Signed and verified the fixture payload for `{expected['target_sha']}`.")


def publish():
    expected = metadata()
    checked_metadata(expected)
    target = expected["target_sha"]
    branch_ref = f"heads/{expected['branch']}"
    obj = ref_object(branch_ref, f"read exact release branch {branch_ref}")
    require(obj["sha"] == target and obj["type"] == "commit",
            f"release branch {branch_ref} no longer points to the verified SHA {target}")

    tag = f"b{expected['number']}"
    tag_ref = f"tags/{tag}"
    base = expected["base_sha"]
    previous = expected["previous_release"]
    source_ci = f"{expected['source_ci_run']}/attempts/{expected['source_ci_attempt']}"
    full_check = f"{expected['full_check_run']}/attempts/{expected['full_check_attempt']}"
    body = (f"Sandbox dummy release (not for installation).\n\n"
            f"- Release branch: `{expected['branch']}`\n"
            f"- Exact SHA: `{target}`\n- Verified fold range: `{base}..{target}`\n"
            + (f"- Previous published range: `{previous['sha']}..{target}` ({previous['tag']})\n"
               if previous else "- Previous published release: none\n")
            + f"- Exact push/main CI: {WEB}/actions/runs/{source_ci}\n"
            f"- Full-check reusable workflow: {WEB}/actions/runs/{full_check}\n")
    summary(f"Verified publication candidate `{tag}`.\n\n{body}")

    # Only this call reserves bN. Never recover an ambiguous/conflicting write by
    # recycling a tag or silently trying another SHA/credential in the same run.
    obj = api(f"create lightweight tag refs/{tag_ref} at {target}", "POST", "/git/refs",
              {"ref": f"refs/{tag_ref}", "sha": target})
    require(obj.get("ref") == f"refs/{tag_ref}" and obj.get("object", {}).get("sha") == target
            and obj["object"].get("type") == "commit", f"create {tag}: unexpected ref response")
    summary(f"Reserved `{tag}` at `{target}`; it will not be reused if a later step fails.")

    release_args = {"tag_name": tag, "target_commitish": target, "name": tag, "body": body,
                    "prerelease": True, "make_latest": "false"}
    draft = api(f"create draft {tag} at {target}", "POST", "/releases", {**release_args, "draft": True})
    require(draft.get("tag_name") == tag and draft.get("draft") is True,
            f"create draft {tag}: unexpected release response")
    release_id = positive_int(draft.get("id"), f"draft {tag} ID")
    for asset in (PAYLOAD, MANIFEST, SIGNATURE):
        uploaded = api(f"upload {asset.name} to draft {tag}", "POST",
                       f"/releases/{release_id}/assets", asset=asset)
        require(uploaded.get("name") == asset.name and uploaded.get("state") == "uploaded"
                and uploaded.get("size") == asset.stat().st_size,
                f"upload {asset.name} to draft {tag}: unexpected asset response")

    obj = ref_object(tag_ref, f"recheck reserved tag {tag} before publishing")
    require(obj["sha"] == target and obj["type"] == "commit", f"{tag} no longer points to {target}")
    published = api(f"publish non-latest prerelease {tag}", "PATCH", f"/releases/{release_id}",
                    {**release_args, "draft": False})
    require(published.get("tag_name") == tag and published.get("draft") is False
            and published.get("prerelease") is True and published.get("published_at"),
            f"publish {tag}: unexpected release response; reconcile before further writes")
    summary(f"Published [{tag}]({WEB}/releases/tag/{tag}).")


def main():
    operation = sys.argv[1]
    try:
        require(os.environ.get("GITHUB_REPOSITORY") == REPO
                and os.environ.get("GITHUB_REF") == "refs/heads/main"
                and os.environ.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"},
                "controller is only allowed from this sandbox's main schedule or dispatch")
        {"preflight": preflight, "branch": branch, "sign": sign, "publish": publish}[operation]()
    except (ControllerError, OSError, ValueError, KeyError) as exc:
        summary(f"Failed during {operation}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
