#!/usr/bin/env python3
"""按 GitHub topic 搜索包仓库，写 sources.json。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path


def get_json(url: str, token: str):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "jrmd-actions"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--topic", default="jrmd-pack")
    ap.add_argument("--out", default="sources.json")
    args = ap.parse_args()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    query = f"topic:{args.topic} archived:false fork:false"
    items = []
    page = 1
    while page <= 10:
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": query, "per_page": 100, "page": page}
        )
        try:
            data = get_json(url, token)
        except Exception as e:
            print(f"ERROR search failed: {e}", file=sys.stderr)
            return 1
        batch = data.get("items", [])
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    repos = [
        {"repo": it["full_name"], "branch": it.get("default_branch") or "main"}
        for it in items
    ]
    repos.sort(key=lambda r: r["repo"])
    Path(args.out).write_text(json.dumps(repos, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"found {len(repos)} repos for topic {args.topic}: " + ", ".join(r["repo"] for r in repos))
    return 0 if repos else 1


if __name__ == "__main__":
    sys.exit(main())