#!/usr/bin/env python3
"""扫描 sources.json 里的包仓库，打确定性 zip 到 dist/，生成 generated/packs.json。

只打包带 pack.json 的包目录；隐藏项、.godot、缓存、符号链接不进包。
同一个 version_code 内容变化直接报错。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
ID_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
SCAN_SKIP_DIRS = {".git", ".godot", "builds", "logs", "node_modules", "generated", "addons", "tools", ".staging"}
PACK_SKIP_DIRS = {".godot", "__pycache__", "node_modules", ".git", ".staging"}
SKIP_FILES = {"Thumbs.db", "desktop.ini", ".DS_Store"}
SKIP_SUFFIXES = {".tmp", ".bak", ".pyc", ".log"}
MAX_FILE_BYTES = 50 * 1024 * 1024
FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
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


def collect_files(pack_dir: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for base, dirs, files in os.walk(pack_dir, followlinks=False):
        base_path = Path(base)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in PACK_SKIP_DIRS)
        for d in dirs:
            if (base_path / d).is_symlink():
                raise ValueError(f"不允许符号链接目录 {d}")
        for name in sorted(files):
            if name.startswith(".") or name in SKIP_FILES or Path(name).suffix.lower() in SKIP_SUFFIXES:
                continue
            p = base_path / name
            if p.is_symlink():
                raise ValueError(f"不允许符号链接 {p.relative_to(pack_dir).as_posix()}")
            if p.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"文件超过 50MB 上限 {p.relative_to(pack_dir).as_posix()}")
            out.append((p.relative_to(pack_dir).as_posix(), p))
    return out


def write_zip(files: list[tuple[str, Path]], tmp: Path) -> None:
    # stored：不依赖 zlib 版本，跨环境同内容得到同字节。
    with zipfile.ZipFile(tmp, "w") as zf:
        for rel, src in files:
            zi = zipfile.ZipInfo(rel, date_time=FIXED_TIME)
            zi.compress_type = zipfile.ZIP_STORED
            zi.create_system = 3
            zi.external_attr = 0o100644 << 16
            zf.writestr(zi, src.read_bytes())


def expand_artifacts(src_repo: str, manifest: dict, dist_dir: Path, errors: list[str]) -> dict:
    raw = manifest.get("release_artifacts")
    if not raw:
        return {}
    if not isinstance(raw, dict):
        errors.append(f"{src_repo}: release_artifacts 必须是 平台 -> 文件名 的对象")
        return {}
    code = int(manifest["version_code"])
    out = {}
    for platform, file in raw.items():
        if not isinstance(file, str) or not file or "/" in file or "\\" in file or ".." in file:
            errors.append(f"{src_repo}: {platform} 的产物文件名不合法：{file!r}")
            continue
        local = dist_dir / file
        sha = None
        size = 0
        if local.is_file():
            sha = sha256_file(local)
            size = local.stat().st_size
        elif (dist_dir / (file + ".sha256")).is_file():
            txt = (dist_dir / (file + ".sha256")).read_text(encoding="utf-8").split()
            if txt and re.fullmatch(r"[0-9a-fA-F]{64}", txt[0]):
                sha = txt[0].lower()
        if not sha:
            errors.append(f"{src_repo}: 找不到产物 {file}")
            continue
        out[platform] = {
            "file": file,
            "url": f"https://github.com/{src_repo}/releases/download/{code}/{urllib.parse.quote(file)}",
            "sha256": sha,
            "size": size,
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.json")
    ap.add_argument("--dist-dir", default="dist")
    ap.add_argument("--out", default="generated/packs.json")
    ap.add_argument("--artifact-repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--artifact-ref", default="main")
    ap.add_argument("--commit", default="")
    ap.add_argument("--dist-only", action="store_true")
    args = ap.parse_args()

    sources = json.loads(Path(args.sources).read_text(encoding="utf-8"))
    if not sources:
        print("ERROR sources 为空", file=sys.stderr)
        return 1
    dist_dir = Path(args.dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)
    plans = []
    seen_ids: dict[str, str] = {}
    seen_out: set[str] = set()
    errors: list[str] = []
    for src in sources:
        repo = str(src.get("repo", ""))
        source_dir = Path(src.get("dir", ""))
        if not repo or not source_dir.is_dir():
            errors.append(f"{repo or '?'}: 源目录不存在 {source_dir}")
            continue
        for pack_dir in find_pack_dirs(source_dir):
            rel_dir = pack_dir.relative_to(source_dir).as_posix()
            try:
                manifest_path = pack_dir / "pack.json"
                if manifest_path.is_symlink():
                    raise ValueError("pack.json 不允许符号链接")
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("pack.json 不是 JSON 对象")
                pack_id = str(manifest.get("id", ""))
                if not ID_RE.match(pack_id):
                    raise ValueError(f"非法 id：{pack_id!r}")
                code = manifest.get("version_code")
                if not isinstance(code, int) or isinstance(code, bool) or code <= 0:
                    raise ValueError(f"version_code 必须是正整数：{code!r}")
                if pack_id in seen_ids:
                    raise ValueError(f"包 id 重复：{pack_id}（{seen_ids[pack_id]} 与 {repo}/{rel_dir}）")
                slug = pack_id.replace(":", "__")
                out_name = f"{slug}-{code}.zip"
                if out_name in seen_out:
                    raise ValueError(f"产物重名：{out_name}")
                files = collect_files(pack_dir)
                seen_ids[pack_id] = f"{repo}/{rel_dir}"
                seen_out.add(out_name)
                plans.append({
                    "repo": repo, "commit": str(src.get("commit", "")),
                    "commit_time": str(src.get("commit_time", "")),
                    "rel_dir": rel_dir, "pack_id": pack_id, "code": code,
                    "slug": slug, "out_name": out_name, "manifest": manifest, "files": files,
                })
            except Exception as e:
                errors.append(f"{repo}/{rel_dir}: {e}")
    if errors:
        for e in errors:
            print(f"ERROR {e}", file=sys.stderr)
        return 1

    tmps: list[tuple[Path, Path]] = []
    try:
        for plan in plans:
            out_path = dist_dir / plan["out_name"]
            tmp = out_path.with_name(out_path.name + ".tmp")
            write_zip(plan["files"], tmp)
            tmps.append((tmp, out_path))
    except Exception as e:
        for tmp, _ in tmps:
            tmp.unlink(missing_ok=True)
        print(f"ERROR 打包失败：{e}", file=sys.stderr)
        return 1

    diff_errors: list[str] = []
    for tmp, out_path in tmps:
        if out_path.exists() and out_path.read_bytes() != tmp.read_bytes():
            diff_errors.append(f"{out_path.name} 已存在且内容不同；同一个 version_code 不能改内容，请升 version_code")
    if diff_errors:
        for tmp, _ in tmps:
            tmp.unlink(missing_ok=True)
        for e in diff_errors:
            print(f"ERROR {e}", file=sys.stderr)
        return 1
    for tmp, out_path in tmps:
        if out_path.exists():
            tmp.unlink(missing_ok=True)
        else:
            tmp.replace(out_path)
    for plan in plans:
        out_path = dist_dir / plan["out_name"]
        print(f"built {out_path.name} files={len(plan['files'])} size={out_path.stat().st_size}")

    if args.dist_only:
        print(f"OK packs={len(plans)} dist={dist_dir}")
        return 0
    if not args.artifact_repo:
        print("ERROR 缺少 --artifact-repo", file=sys.stderr)
        return 1
    commit = args.commit or args.artifact_ref
    base = args.artifact_repo
    cwd = Path.cwd().resolve()
    entries = []
    for plan in plans:
        out_path = dist_dir / plan["out_name"]
        rel_artifact = out_path.resolve().relative_to(cwd).as_posix()
        sha = sha256_file(out_path)
        size = out_path.stat().st_size
        code = plan["code"]
        downloads = [
            {
                "kind": "jsdelivr",
                "url": f"https://cdn.jsdelivr.net/gh/{base}@{args.artifact_ref}/{rel_artifact}",
                "sha256": sha, "size": size,
            },
            {
                "kind": "raw",
                "url": f"https://raw.githubusercontent.com/{base}/{commit}/{rel_artifact}",
                "sha256": sha, "size": size,
            },
            {
                "kind": "release",
                "url": f"https://github.com/{base}/releases/download/{code}/{plan['out_name']}",
                "sha256": sha, "size": size,
            },
        ]
        artifacts = expand_artifacts(plan["repo"], plan["manifest"], dist_dir, errors)
        entries.append({
            "pack_id": plan["pack_id"],
            "provider": "github",
            "repo": plan["repo"],
            "path": plan["rel_dir"],
            "ref": plan["commit"],
            "version_code": code,
            "version_name": str(plan["manifest"].get("version_name", "")),
            "version": str(plan["manifest"].get("version_name", "")),
            "source_updated_at": plan["commit_time"],
            "source_commit": plan["commit"],
            "sha256": sha,
            "manifest": plan["manifest"],
            "release_artifacts": artifacts,
            "downloads": downloads,
            "page_url": "",
        })
    if errors:
        for e in errors:
            print(f"ERROR {e}", file=sys.stderr)
        return 1
    entries.sort(key=lambda e: (e["pack_id"], e["version_code"]))
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot = {
        "schema": SCHEMA,
        "run_id": os.environ.get("GITHUB_RUN_ID", "") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "content_hash": hashlib.sha256(canonical).hexdigest(),
        "collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "snapshot_commit": commit,
        "entries": entries,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out_path} entries={len(entries)} content_hash={snapshot['content_hash'][:12]} errors=0")
    return 0


if __name__ == "__main__":
    sys.exit(main())