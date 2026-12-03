"""Identify or materialize the exact OCR review candidate without staging the user's edits."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path


def git(*args, env=None):
    return subprocess.check_output(["git", *args], env=env).decode("utf-8").strip()


def snapshot(base, revision=None, include=(), patch=None, materialize=False):
    head = git("rev-parse", "--verify", (revision or "HEAD") + "^{commit}")
    upstream = git("rev-parse", "--verify", base + "^{commit}")
    ancestor = git("merge-base", head, upstream)
    with tempfile.TemporaryDirectory(prefix="ocr-review-index-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
        seed = git("rev-parse", head + "^{tree}") if revision else git("write-tree")
        git("read-tree", seed, env=env)
        if include:
            git("--literal-pathspecs", "add", "-A", "--", *include, env=env)
        if patch:
            git("apply", "--cached", "--", str(Path(patch).resolve()), env=env)
        tree = git("write-tree", env=env)
        result = {"base": ancestor, "upstream": upstream, "head": head, "tree": tree}
        if materialize:
            target = Path(tempfile.mkdtemp(prefix="ocr-review-"))
            # A private index supplies tracked files, including renames and deletions.
            # git checkout-index uses the platform's normal checkout filters and modes.
            git("checkout-index", "--all", "--prefix=" + target.as_posix() + "/", env=env)
            result["directory"] = str(target)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="Fetched GitHub target ref")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revision", help="Review a commit instead of the Git index")
    mode.add_argument("--include", nargs="+", help="Overlay the named working-tree paths on the index")
    parser.add_argument("--patch", help="Apply only the supplied fix hunks to the private candidate index")
    parser.add_argument("--materialize", action="store_true", help="Check out the candidate to a new temporary directory")
    args = parser.parse_args()
    if git("rev-parse", "--show-prefix"):
        parser.error("Run from the root of the OCR checkout")
    print(json.dumps(snapshot(args.base, args.revision, args.include or (), args.patch, args.materialize), ensure_ascii=True))
