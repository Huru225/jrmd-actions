#!/usr/bin/env python3
"""扫描 sources.json 里的包仓库，生成索引 generated/packs.json 与收录状态 status/。

本仓只存信息，不打包、不存任何二进制：
- 条目唯一标识是 pack_key（repo + 包目录在仓库内的相对路径，如 owner/repo:packs/foo）；
  pack.json 的 id（pack_id）只是作者声明的元数据，允许重复，仅打 WARN，不中断构建。
- 包目录内容哈希（dir_hash）与宿主 PackValidate.compute_installed_hash 同口径，客户端装完比对。
- 包根 .jrmdignore 命中的文件不进哈希、不参与树校验（与宿主同一套匹配规则）。
- 没声明 release_artifacts 的包给 codeload 整仓快照候选（commit 钉死，装时切出包目录）。
- 声明了 release_artifacts 的包，产物在作者仓库的 Release 里，这里只展开 URL 并抓 sha256。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
ID_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
SCAN_SKIP_DIRS = {".git", ".godot", "builds", "logs", "node_modules", "generated", "addons", "tools", ".staging"}
PACK_SKIP_DIRS = {".godot", "__pycache__", "node_modules", ".git", ".staging"}
IGNORE_FILE = ".jrmdignore"
MAX_FILE_BYTES = 50 * 1024 * 1024  # 与 GitHub 单文件硬限一致
TYPE_LABELS = {
    "stage": "舞台", "entity": "实体", "character": "人物", "scroll": "秘卷", "summon": "通灵", "effect": "特效", "ui": "界面",
    "audio": "音频", "music": "音乐", "sound": "音效", "voice_announcement": "语音播报", "voice": "语音包", "component": "组件", "plugin": "插件",
    "rules": "规则", "tool": "工具", "content": "内容", "other": "其他",
}
TYPE_PARENTS = {
    "character": "entity", "scroll": "entity", "summon": "entity",
    "music": "audio", "sound": "audio", "voice_announcement": "audio", "voice": "audio",
}
TYPE_ORDER = list(TYPE_LABELS)
TYPE_INSTALL_PARENTS = {
    "stage": "res://content/stages",
    "character": "res://content/entities",
    "scroll": "res://content/entities",
    "summon": "res://content/entities",
    "music": "res://content/audio/music",
    "sound": "res://content/audio/sound",
    "voice_announcement": "res://content/audio/voice_announcement",
    "voice": "res://content/audio/voice",
}
DEFAULT_INSTALL_PARENT = "res://plugins"
TYPE_TOKEN_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")


def clean_type_token(raw) -> str:
    if not isinstance(raw, str):
        return ""
    t = raw.strip().lower()
    return t if TYPE_TOKEN_RE.fullmatch(t) else ""


def types_from_manifest(manifest: dict) -> list[str]:
    """分类口径与宿主 pack_manifest.gd、Hub store.php 一致：types -> runtime_kinds -> provides 槽位 -> other。"""
    out: list[str] = []
    for field in ("types", "runtime_kinds"):
        raw = manifest.get(field)
        if isinstance(raw, list):
            for v in raw:
                t = clean_type_token(v)
                if t == "block":
                    t = "plugin"
                if t and t not in out:
                    out.append(t)
        if out:
            return out
    provides = manifest.get("provides")
    if isinstance(provides, dict):
        for entry in provides.values():
            slot = str(entry.get("slot", "")).strip().lower() if isinstance(entry, dict) else ""
            mapped = slot if slot in ("stage", "component") else ("plugin" if slot in ("block", "service", "hook", "interface") else "")
            if mapped and mapped not in out:
                out.append(mapped)
    return out or ["other"]


def pack_key_for(repo: str, rel_dir: str) -> str:
    """索引内唯一标识：repo + 包目录在仓库内的相对路径（冒号分隔）。"""
    return f"{repo}:{rel_dir}"


def build_categories(entries: list[dict]) -> list[dict]:
    by_id: dict[str, set[str]] = {}
    for e in entries:
        for cid in types_from_manifest(e.get("manifest", {})):
            by_id.setdefault(cid, set()).add(str(e["pack_key"]))
    order = {cid: i for i, cid in enumerate(TYPE_ORDER)}

    def label(cid: str) -> str:
        return TYPE_LABELS.get(cid, "其他")

    cats = []
    for cid in sorted(by_id, key=lambda c: (order.get(c, len(TYPE_ORDER)), c)):
        packs = sorted(by_id[cid])
        label_text = label(cid)
        parent = TYPE_PARENTS.get(cid, "")
        cats.append({
            "id": cid,
            "label": label_text,
            "parent": parent,
            "parent_label": TYPE_LABELS.get(parent, parent) if parent else "",
            "path_label": f"{TYPE_LABELS.get(parent, parent)} / {label_text}" if parent else label_text,
            "recommended_parent": TYPE_INSTALL_PARENTS.get(cid, DEFAULT_INSTALL_PARENT),
            "count": len(packs),
            "packs": packs,
        })
    return cats


def _ignore_glob_to_regex(pattern: str) -> str:
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c in ".+^${}()|[]":
            out.append("\\" + c)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def load_ignore_rules(root: Path) -> list[dict]:
    p = root / IGNORE_FILE
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
        if not line:
            continue
        line = line.replace("\\", "/")
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        if not line:
            continue
        anchored = line.startswith("/") or "/" in line
        if line.startswith("/"):
            line = line[1:]
        if not line:
            continue
        body = _ignore_glob_to_regex(line)
        prefix = "^" if anchored else "(?:^|/)"
        try:
            rules.append({
                "negated": negated,
                "dir_only": dir_only,
                "any": re.compile(prefix + body + r"(?:/.*)?$"),
                "exact": re.compile(prefix + body + r"$"),
            })
        except re.error:
            continue
    return rules


def _ignore_rule_matches(rule: dict, rel: str, is_dir: bool) -> bool:
    if rule["dir_only"]:
        if is_dir and rule["exact"].search(rel) is not None:
            return True
        anc = ""
        for part in rel.split("/")[:-1]:
            anc = part if not anc else anc + "/" + part
            if rule["exact"].search(anc) is not None:
                return True
        return False
    return rule["any"].search(rel) is not None


def is_ignored(rules: list[dict], rel: str, is_dir: bool = False) -> bool:
    if not rules:
        return False
    path = rel.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    while path.endswith("/"):
        path = path[:-1]
    if not path or path in (IGNORE_FILE, "pack.json"):
        return False
    ignored = False
    for rule in rules:
        if _ignore_rule_matches(rule, path, is_dir):
            ignored = not rule["negated"]
    return ignored


def dir_hash(root: Path) -> str:
    """相对路径 + 字节，排除 .uid/.import；顺序必须与宿主 walk_files 一致（排序后拼）。"""
    rules = load_ignore_rules(root)
    rels = []
    for base, dirs, files in os.walk(root, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(d for d in dirs if d not in PACK_SKIP_DIRS and not (base_path / d).is_symlink())
        for name in files:
            p = base_path / name
            rel = p.relative_to(root).as_posix()
            if is_ignored(rules, rel, False):
                continue
            if p.suffix.lower() in (".uid", ".import"):
                continue
            rels.append(rel)
    h = hashlib.sha256()
    for rel in sorted(rels):
        h.update((rel + "\n").encode("utf-8"))
        h.update((root / rel).read_bytes())
        h.update(b"\n")
    return h.hexdigest()


def find_pack_dirs(repo_root: Path) -> list[Path]:
    found: list[Path] = []
    for base, dirs, files in os.walk(repo_root, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".") and d not in SCAN_SKIP_DIRS and not (base_path / d).is_symlink()
        )
        if "pack.json" in files:
            found.append(base_path)
    return found


def check_pack_tree(pack_dir: Path) -> None:
    rules = load_ignore_rules(pack_dir)
    for base, dirs, files in os.walk(pack_dir, followlinks=False):
        base_path = Path(base)
        for d in dirs:
            rel_d = (base_path / d).relative_to(pack_dir).as_posix()
            if is_ignored(rules, rel_d, True):
                continue
            if (base_path / d).is_symlink():
                raise ValueError(f"不允许符号链接目录 {rel_d}")
        for name in files:
            p = base_path / name
            rel = p.relative_to(pack_dir).as_posix()
            if is_ignored(rules, rel, False):
                continue
            if p.is_symlink():
                raise ValueError(f"不允许符号链接 {rel}")
            if p.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"文件超过 50MB 上限 {rel}")


def github_json(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def folder_commit_time_local(source_dir: Path, rel_dir: str) -> str:
    if not (source_dir / ".git").exists():
        return ""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(source_dir), "log", "-1", "--format=%cI", "--", rel_dir],
            stderr=subprocess.DEVNULL, timeout=10,
        )
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def folder_commit_time_github(repo: str, rel_dir: str, token: str) -> str:
    """取仓库里该包目录最后一次提交时间，而不是整仓最后一次提交。"""
    url = f"https://api.github.com/repos/{repo}/commits?path={urllib.parse.quote(rel_dir)}&per_page=1"
    try:
        commits = github_json(url, token)
        if isinstance(commits, list) and commits:
            commit = commits[0].get("commit", {}) if isinstance(commits[0], dict) else {}
            when = commit.get("committer") or commit.get("author") or {}
            return str(when.get("date", "") or "")
    except Exception as e:
        print(f"WARN {repo}/{rel_dir}: folder commit time failed: {e}", file=sys.stderr)
    return ""


def release_asset_sha(repo: str, code: int, name: str, token: str) -> tuple[str, int]:
    """去作者仓库的 Release 上找产物，下载一遍算 sha256（只在本机/CI 内存里过，不落仓）。"""
    rel = github_json(f"https://api.github.com/repos/{repo}/releases/tags/{code}", token)
    for asset in rel.get("assets", []):
        if asset.get("name") != name:
            continue
        req = urllib.request.Request(asset["url"], headers={"Accept": "application/octet-stream"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        h = hashlib.sha256()
        size = 0
        with urllib.request.urlopen(req, timeout=120) as resp:
            for chunk in iter(lambda: resp.read(1 << 20), b""):
                h.update(chunk)
                size += len(chunk)
        return h.hexdigest(), size
    raise ValueError(f"Release {code} 里没有产物 {name}")


def expand_artifacts(repo: str, manifest: dict, token: str, errors: list[str]) -> dict:
    raw = manifest.get("release_artifacts")
    if not raw:
        return {}
    if not isinstance(raw, dict):
        errors.append(f"{repo}: release_artifacts 必须是 平台 -> 文件名 的对象")
        return {}
    code = int(manifest["version_code"])
    out = {}
    for platform, file in raw.items():
        if not isinstance(file, str) or not file or "/" in file or "\\" in file or ".." in file:
            errors.append(f"{repo}: {platform} 的产物文件名不合法：{file!r}")
            continue
        try:
            sha, size = release_asset_sha(repo, code, file, token)
        except Exception as e:
            errors.append(f"{repo}: {platform} 的产物取不到哈希：{e}")
            continue
        out[platform] = {
            "file": file,
            "url": f"https://github.com/{repo}/releases/download/{code}/{urllib.parse.quote(file)}",
            "sha256": sha,
            "size": size,
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.json")
    ap.add_argument("--out", default="generated/packs.json")
    ap.add_argument("--categories-out", default="generated/categories.json")
    ap.add_argument("--status-dir", default="status")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    sources = json.loads(Path(args.sources).read_text(encoding="utf-8"))
    if not sources:
        print("ERROR sources 为空", file=sys.stderr)
        return 1
    errors: list[str] = []
    entries = []
    seen_ids: dict[str, str] = {}
    seen_keys: set[str] = set()
    repo_packs: dict[str, list[str]] = {}
    folder_times: dict[tuple[str, str], str] = {}
    for src in sources:
        repo = str(src.get("repo", ""))
        source_dir = Path(src.get("dir", ""))
        repo_packs.setdefault(repo, [])
        if not repo or not source_dir.is_dir():
            errors.append(f"{repo or '?'}: 源目录不存在 {source_dir}")
            continue
        for pack_dir in find_pack_dirs(source_dir):
            rel_dir = pack_dir.relative_to(source_dir).as_posix()
            try:
                manifest_path = pack_dir / "pack.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("pack.json 不是 JSON 对象")
                pack_id = str(manifest.get("id", ""))
                if not ID_RE.match(pack_id):
                    raise ValueError(f"非法 id：{pack_id!r}")
                code = manifest.get("version_code")
                if not isinstance(code, int) or isinstance(code, bool) or code <= 0:
                    raise ValueError(f"version_code 必须是正整数：{code!r}")
                check_pack_tree(pack_dir)
                key = pack_key_for(repo, rel_dir)
                if key in seen_keys:
                    raise ValueError(f"包目录重复：{key}")
                if pack_id in seen_ids:
                    print(f"WARN 包 id 重复：{pack_id}（{seen_ids[pack_id]} 与 {key}）；按 repo+path 分别收录", file=sys.stderr)
                else:
                    seen_ids[pack_id] = key
                seen_keys.add(key)
                content_sha = dir_hash(pack_dir)
                commit = str(src.get("commit", ""))
                time_key = (repo, rel_dir)
                if time_key not in folder_times:
                    folder_times[time_key] = (
                        folder_commit_time_local(source_dir, rel_dir)
                        or folder_commit_time_github(repo, rel_dir, token)
                    )
                source_updated_at = folder_times[time_key] or str(src.get("commit_time", ""))
                artifacts = expand_artifacts(repo, manifest, token, errors)
                if manifest.get("release_artifacts") and not artifacts:
                    raise ValueError("release_artifacts 声明的产物没有全部展开")
                if artifacts:
                    downloads = [
                        {"kind": "release", "url": art["url"], "sha256": art["sha256"], "size": art["size"]}
                        for art in artifacts.values()
                    ]
                elif re.fullmatch(r"[0-9a-f]{7,40}", commit.lower()):
                    # 整仓快照：sha256 留空，客户端用 entry.sha256（包目录哈希）在装完后比对
                    downloads = [{
                        "kind": "codeload",
                        "url": f"https://codeload.github.com/{repo}/zip/{commit}",
                        "sha256": "", "size": 0,
                    }]
                else:
                    downloads = []
                    errors.append(f"{repo}/{rel_dir}: 没有可用的下载来源（无 release_artifacts，commit 也不是哈希）")
                entries.append({
                    "pack_key": key,
                    "pack_id": pack_id,
                    "provider": "github",
                    "repo": repo,
                    "path": rel_dir,
                    "ref": commit,
                    "version_code": code,
                    "version_name": str(manifest.get("version_name", "")),
                    "version": str(manifest.get("version_name", "")),
                    "source_updated_at": source_updated_at,
                    "source_commit": commit,
                    "sha256": content_sha,
                    "manifest": manifest,
                    "release_artifacts": artifacts,
                    "downloads": downloads,
                    "page_url": "",
                })
                repo_packs[repo].append(key)
            except Exception as e:
                errors.append(f"{repo}/{rel_dir}: {e}")
    if errors:
        for e in errors:
            print(f"ERROR {e}", file=sys.stderr)
        return 1

    entries.sort(key=lambda e: (e["pack_key"], e["version_code"]))
    categories = build_categories(entries)
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snapshot = {
        "schema": SCHEMA,
        "run_id": os.environ.get("GITHUB_RUN_ID", "") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "content_hash": hashlib.sha256(canonical).hexdigest(),
        "collected_at": collected_at,
        "snapshot_commit": "",
        "categories": categories,
        "entries": entries,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    cat_canonical = json.dumps(categories, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    cat_index = {
        "schema": 1,
        "collected_at": collected_at,
        "content_hash": hashlib.sha256(cat_canonical).hexdigest(),
        "categories": categories,
    }
    cat_path = Path(args.categories_out)
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(json.dumps(cat_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    status_dir = Path(args.status_dir)
    status_dir.mkdir(parents=True, exist_ok=True)
    for repo, packs in repo_packs.items():
        if not repo:
            continue
        name = repo.replace("/", "__")
        if packs:
            message = f"{len(packs)} pack" if len(packs) == 1 else f"{len(packs)} packs"
            badge = {"schemaVersion": 1, "label": "indexed", "message": message, "color": "blue"}
        else:
            badge = {"schemaVersion": 1, "label": "indexed", "message": "pending", "color": "lightgrey"}
        (status_dir / f"{name}.json").write_text(json.dumps(badge, ensure_ascii=False) + "\n", encoding="utf-8")
    # 本仓自己的徽章：索引里一共多少个包
    (status_dir / "total.json").write_text(
        json.dumps({"schemaVersion": 1, "label": "packs", "message": str(len(entries)), "color": "blue"}) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {out_path} entries={len(entries)} content_hash={snapshot['content_hash'][:12]} repos={len(repo_packs)} categories={len(categories)}")
    print(f"wrote {cat_path} categories={len(categories)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())