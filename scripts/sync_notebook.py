import datetime
import fnmatch
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import requests

DEFAULT_INCLUDE_EXTS = {
    ".cs", ".xaml", ".csproj", ".sln", ".slnx", ".props", ".targets",
    ".appxmanifest", ".manifest", ".md", ".ps1", ".py", ".xml", ".json",
    ".cpp", ".h", ".hpp", ".rs", ".ts", ".tsx", ".js",
}

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".github", ".gemini", ".vs", "bin", "obj", "packages",
    "TestResults", "node_modules", "publish", "publish_dist",
    "x64", "x86", "ARM64", "Assets", "scripts", "models", "weights",
}

DEFAULT_EXCLUDE_PATTERNS = [
    "*.g.cs", "*.g.i.cs", "*.designer.cs", "*.AssemblyInfo.cs",
    "*.user", "*.suo", "*.lock.json", "package-lock.json",
    "*secret*", "*credential*", "*token*", "appsettings*.json",
    ".env*", "*.pfx", "*.key", "sync_notebook.py", "bundle.ps1", "*_bundle.md",
]

EXT_TO_LANG = {
    ".cs": "csharp", ".xaml": "xml", ".csproj": "xml", ".xml": "xml",
    ".appxmanifest": "xml", ".manifest": "xml", ".slnx": "xml",
    ".json": "json", ".ps1": "powershell", ".py": "python",
    ".md": "markdown", ".sln": "text", ".cpp": "cpp", ".h": "cpp",
    ".hpp": "cpp", ".rs": "rust", ".ts": "ts", ".tsx": "tsx", ".js": "js",
}
FENCE = "`" * 3


def load_config(config_path: str, repo_name: str) -> dict:
    p = Path(config_path)
    cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    return {
        "folder_name": cfg.get("folderName", repo_name),
        "prefix": cfg.get("prefix", repo_name),
        "include_exts": set(cfg.get("includeExts", DEFAULT_INCLUDE_EXTS)),
        "exclude_dirs": DEFAULT_EXCLUDE_DIRS | set(cfg.get("extraExcludeDirs", [])),
        "exclude_patterns": DEFAULT_EXCLUDE_PATTERNS + cfg.get("extraExcludePatterns", []),
        "max_file_bytes": cfg.get("maxFileBytes", 300_000),
        "categories": cfg.get("categories", []),
        "default_category": cfg.get("defaultCategory", f"{cfg.get('prefix', repo_name)}_Core_Other"),
        "overview_doc": cfg.get("overviewDoc", f"{cfg.get('prefix', repo_name)}_00_Overview_and_Tree"),
    }


def run_git(args: list[str]) -> str:
    res = subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return res.stdout


def is_tracked_file(rel_path: str, cfg: dict) -> bool:
    norm = rel_path.replace("\\", "/")
    parts = norm.split("/")
    if any(p in cfg["exclude_dirs"] for p in parts[:-1]):
        return False
    name = parts[-1]
    if Path(name).suffix.lower() not in cfg["include_exts"]:
        return False
    name_lower = name.lower()
    return not any(fnmatch.fnmatch(name_lower, pat.lower()) for pat in cfg["exclude_patterns"])


def classify_file(rel_path: str, cfg: dict) -> str:
    norm = rel_path.replace("\\", "/")
    for rule in cfg["categories"]:
        for pat in rule["patterns"]:
            if re.search(pat, norm, re.IGNORECASE):
                return rule["name"]
    return cfg["default_category"]


def build_file_block(rel_path: str, cfg: dict) -> str | None:
    p = Path(rel_path)
    if not p.exists() or not p.is_file() or p.stat().st_size > cfg["max_file_bytes"]:
        return None
    try:
        content = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            content = p.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return None
    lang = EXT_TO_LANG.get(p.suffix.lower(), "")
    return "\n".join([
        f"=== FILE_START: {rel_path} ===",
        f"## {rel_path}",
        f"{FENCE}{lang}",
        content.rstrip("\n"),
        FENCE,
        f"=== FILE_END: {rel_path} ===",
    ])


def build_header_block(doc_name: str, commit_sha: str, commit_msg: str) -> str:
    now_jst = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).strftime(
        "%Y-%m-%d %H:%M JST"
    )
    return "\n".join([
        "=== HEADER_START ===",
        f"# {doc_name}",
        f"- Last Updated: {now_jst}",
        f"- Commit: {commit_sha[:8]} ({commit_msg})",
        "=== HEADER_END ===",
    ])


def build_overview_block(all_files: list[str], cfg: dict) -> str:
    by_cat: dict[str, list[str]] = defaultdict(list)
    for f in sorted(all_files):
        by_cat[classify_file(f, cfg)].append(f)
    lines = ["=== FILE_START: _PROJECT_INDEX ===", "## Repository Structure & Document Mapping", ""]
    for cat in sorted(by_cat.keys()):
        lines.append(f"### {cat} ({len(by_cat[cat])} files)")
        lines.extend(f"- {f}" for f in by_cat[cat])
        lines.append("")
    lines.append("=== FILE_END: _PROJECT_INDEX ===")
    return "\n".join(lines)


def post_to_gas(url: str, payload: dict) -> dict:
    resp = requests.post(url, json=payload, timeout=180, allow_redirects=True)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"GAS returned error: {data}")
    return data


def get_diff_changes(before_sha: str, after_sha: str, cfg: dict) -> tuple[set[str], set[str]]:
    out = run_git(["diff", "--name-status", "-M", before_sha, after_sha])
    upserts, deletes = set(), set()
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            if is_tracked_file(parts[1], cfg):
                deletes.add(parts[1])
            if is_tracked_file(parts[2], cfg):
                upserts.add(parts[2])
        elif status.startswith("C") and len(parts) >= 3:
            if is_tracked_file(parts[2], cfg):
                upserts.add(parts[2])
        elif status == "D" and len(parts) >= 2:
            if is_tracked_file(parts[1], cfg):
                deletes.add(parts[1])
        elif len(parts) >= 2 and is_tracked_file(parts[1], cfg):
            upserts.add(parts[1])
    return upserts, deletes


def main() -> None:
    gas_url = os.environ["GAS_WEBAPP_URL"]
    gas_token = os.environ["GAS_SYNC_TOKEN"]
    repo_name = os.environ.get("GITHUB_REPOSITORY", "Project").split("/")[-1]
    config_path = os.environ.get("SYNC_CONFIG_PATH", ".gemini/notebook-sync.json")
    sync_mode = os.environ.get("SYNC_MODE", "auto").lower()
    before_sha = os.environ.get("BEFORE_SHA", "")
    after_sha = os.environ.get("AFTER_SHA", "HEAD")

    cfg = load_config(config_path, repo_name)
    commit_sha = run_git(["rev-parse", "HEAD"]).strip()
    commit_msg = run_git(["log", "-1", "--pretty=%s"]).strip()

    is_full = sync_mode == "full" or not before_sha or before_sha == "0" * 40
    all_files = [l.strip() for l in run_git(["ls-files"]).splitlines() if l.strip() and is_tracked_file(l.strip(), cfg)]

    cat_upserts: dict[str, list[dict]] = defaultdict(list)
    cat_deletes: dict[str, list[str]] = defaultdict(list)

    if is_full:
        print(f"[INFO] FULL sync -> folder={cfg['folder_name']} ({len(all_files)} files)")
        for path in sorted(all_files):
            block = build_file_block(path, cfg)
            if block:
                cat_upserts[classify_file(path, cfg)].append({"path": path, "block": block})
        target_cats = sorted(cat_upserts.keys())
        send_mode = "full"
    else:
        upserts, deletes = get_diff_changes(before_sha, after_sha, cfg)
        if not upserts and not deletes:
            print("[INFO] No tracked source files changed.")
            return
        print(f"[INFO] PATCH sync -> folder={cfg['folder_name']} (upserts={len(upserts)}, deletes={len(deletes)})")
        for path in sorted(upserts):
            block = build_file_block(path, cfg)
            if block:
                cat_upserts[classify_file(path, cfg)].append({"path": path, "block": block})
        for path in sorted(deletes):
            cat_deletes[classify_file(path, cfg)].append(path)
        target_cats = sorted(set(cat_upserts.keys()) | set(cat_deletes.keys()))
        send_mode = "patch"

    for cat in target_cats:
        res = post_to_gas(gas_url, {
            "token": gas_token,
            "folderName": cfg["folder_name"],
            "docName": cat,
            "mode": send_mode,
            "headerBlock": build_header_block(cat, commit_sha, commit_msg),
            "upserts": cat_upserts[cat],
            "deletes": cat_deletes[cat],
        })
        print(f"[OK] {cat}: upserts={res['upserts']}, deletes={res['deletes']}, chars={res['chars']}")

    res = post_to_gas(gas_url, {
        "token": gas_token,
        "folderName": cfg["folder_name"],
        "docName": cfg["overview_doc"],
        "mode": "full",
        "headerBlock": build_header_block(cfg["overview_doc"], commit_sha, commit_msg),
        "upserts": [{"path": "_PROJECT_INDEX", "block": build_overview_block(all_files, cfg)}],
        "deletes": [],
    })
    print(f"[OK] {cfg['overview_doc']}: chars={res['chars']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
