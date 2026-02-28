#!/usr/bin/env python3

import os
import sys
import sqlite3
import configparser
from pathlib import Path
from typing import List, Optional, Tuple


DEFAULT_CONFIG = Path.home() / ".config" / "google_cleanup" / "config.ini"
PROC_DIR = Path("/proc")

PROC_NAMES = {
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
}


def die(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def chrome_running() -> bool:
    # Linux-only, stdlib-only: scan /proc for process names.
    if not PROC_DIR.is_dir():
        # If /proc isn't present, we can't safely know; fail closed.
        return True

    for pid_dir in PROC_DIR.iterdir():
        if not pid_dir.name.isdigit():
            continue
        comm = pid_dir / "comm"
        try:
            name = comm.read_text(errors="ignore").strip()
        except Exception:
            continue
        if name in PROC_NAMES:
            return True
    return False


def find_user_data_dir() -> Path:
    override = os.environ.get("CHROME_USER_DATA", "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_dir():
            return p
        die(f"CHROME_USER_DATA is set but not a directory: {p}")

    chrome = Path.home() / ".config" / "google-chrome"
    chromium = Path.home() / ".config" / "chromium"
    if chrome.is_dir():
        return chrome
    if chromium.is_dir():
        return chromium
    die("Could not find Chrome/Chromium user data dir. Set CHROME_USER_DATA=/path/to/User Data")


def find_cookie_db(user_data: Path, profile: str) -> Path:
    candidates = [
        user_data / profile / "Network" / "Cookies",
        user_data / profile / "Cookies",
    ]
    for p in candidates:
        if p.is_file():
            return p
    die(f"Could not find cookie DB for profile '{profile}' under: {user_data}")


def load_config() -> Tuple[str, str]:
    cfg_path = Path(os.environ.get("GOOGLE_CLEANUP_CONFIG", str(DEFAULT_CONFIG))).expanduser()
    if not cfg_path.is_file():
        return ("Default", "google.com")

    cp = configparser.ConfigParser()
    try:
        cp.read(cfg_path)
    except Exception as e:
        die(f"Failed to read config {cfg_path}: {e}")

    section = cp["google_cleanup"] if "google_cleanup" in cp else cp["DEFAULT"]

    profile = section.get("profile", fallback="Default").strip() or "Default"
    keep = section.get("keep", fallback="google.com").strip() or "google.com"
    return (profile, keep)


def normalize_keep_spec(keep_spec: str) -> str:
    # Allow "@path" to force file input (nice for config).
    keep_spec = keep_spec.strip()
    if keep_spec.startswith("@"):
        return keep_spec[1:].strip()
    return keep_spec


def read_keep_file(path: Path) -> List[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as e:
        die(f"Failed reading KEEP file {path}: {e}")

    domains: List[str] = []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        domains.append(s)

    if not domains:
        die(f"KEEP file {path} contained no usable domains.")
    return domains


def parse_keep(keep_arg: str) -> Optional[List[str]]:
    """
    Returns:
      None => keep everything (no-op)
      List[str] => domains to keep
    KEEP_ARG:
      "*" => keep everything
      existing file path => newline-delimited keep list (supports # comments)
      otherwise => CSV list
    """
    keep_arg = keep_arg.strip()
    if keep_arg == "*":
        return None

    p = Path(keep_arg).expanduser()
    if p.is_file():
        return read_keep_file(p)

    domains = [d.strip() for d in keep_arg.split(",") if d.strip()]
    if not domains:
        die("No valid domains in KEEP. Provide '*', CSV, or a file path.")
    return domains


def build_where(domains: List[str]) -> Tuple[str, List[str]]:
    # Keep:
    #   host_key == domain
    #   host_key == .domain
    #   host_key endswith .domain  (LIKE %.domain)
    clauses: List[str] = []
    params: List[str] = []
    for d in domains:
        clauses.append("(host_key = ? OR host_key = ? OR host_key LIKE ?)")
        params.extend([d, f".{d}", f"%.{d}"])
    return " OR ".join(clauses), params


def wal_checkpoint_truncate(cur: sqlite3.Cursor) -> None:
    try:
        cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except sqlite3.Error:
        pass


def main(argv: List[str]) -> int:
    # Usage: google_cleanup.py [PROFILE] [KEEP]
    # Defaults come from config (~/.config/google_cleanup/config.ini) if present,
    # otherwise profile=Default, keep=google.com
    cfg_profile, cfg_keep = load_config()

    profile = argv[1] if len(argv) > 1 else cfg_profile
    keep_spec = argv[2] if len(argv) > 2 else cfg_keep
    keep_spec = normalize_keep_spec(keep_spec)

    if chrome_running():
        die("Close Chrome/Chromium first (process detected). Aborting.", 1)

    user_data = find_user_data_dir()
    db = find_cookie_db(user_data, profile)
    print(f"Cookie DB: {db}")

    domains = parse_keep(keep_spec)
    if domains is None:
        print("KEEP='*' => no cookies deleted.")
        return 0

    where_sql, params = build_where(domains)

    try:
        con = sqlite3.connect(str(db), timeout=2.0)
    except sqlite3.Error as e:
        die(f"Failed to open cookie DB: {e}")

    try:
        cur = con.cursor()

        # Best-effort WAL truncation before changes
        wal_checkpoint_truncate(cur)

        cur.execute("BEGIN IMMEDIATE;")
        cur.execute(f"DELETE FROM cookies WHERE NOT ({where_sql});", params)
        con.commit()

        # Best-effort WAL truncation after changes
        wal_checkpoint_truncate(cur)

    except sqlite3.Error as e:
        try:
            con.rollback()
        except Exception:
            pass
        die(f"sqlite error: {e}")
    finally:
        con.close()

    print(f"Done. Kept cookies for: {keep_spec}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
