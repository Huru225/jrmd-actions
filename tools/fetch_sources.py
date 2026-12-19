#!/usr/bin/env python3
"""把 sources.json 里的仓库克隆到 --dest，并写回 commit 信息；保留完整历史供按目录取最后提交时间。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.json")
    ap.add_argument("--dest", default="_sources")
    args = ap.parse_args()
    src_path = Path(args.sources)
    sources = json.loads(src_path.read_text(encoding="utf-8"))
    dest_root = Path(args.dest)
    dest_root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for src in sources:
        repo = src["repo"]
        branch = src.get("branch") or "main"
        dest = dest_root / repo.replace("/", "__")
        if dest.exists():
            shutil.rmtree(dest)
        url = f"https://github.com/{repo}.git"
        res = subprocess.run(
            ["git", "clone", "--quiet", "--single-branch", "--branch", branch, url, str(dest)],
            env=env, capture_output=True, text=True,
        )
        if res.returncode != 0:
            print(f"ERROR clone {repo}: {res.stderr.strip()}", file=sys.stderr)
            return 1
        src["dir"] = dest.as_posix()
        src["commit"] = subprocess.check_output(
            ["git", "-C", str(dest), "rev-parse", "HEAD"], text=True
        ).strip()
        src["commit_time"] = subprocess.check_output(
            ["git", "-C", str(dest), "log", "-1", "--format=%cI"], text=True
        ).strip()
        print(f"fetched {repo} {src['commit'][:12]} {branch}")
    src_path.write_text(json.dumps(sources, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())