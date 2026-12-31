#!/usr/bin/env python3
"""Back up and restore the Crosser puzzle queue and local ratings.

Usage (from /workspace/crossword):
  python3 tools/queue_backup.py backup
  python3 tools/queue_backup.py restore

Data goes only to the private backup repository. Run restore before backup
after a filesystem rollback. Output contains counts only.
"""
import argparse
import copy
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = "J-grok-bot/crosser-queue-backup"
URL = "https://github.com/" + REPO + ".git"
QUEUE = Path("/workspace/puzzler-out")
CROSSWORD = Path("/workspace/crossword")
BACKUP = Path("/workspace/crosser-queue-backup")
SUBDIRS = ("", "_hold", "_parked", "_shipped")
ARCHIVES = ("_parked", "_shipped")
# pull_ratings.py defaults to the repository root. Support tools/ratings.json too.
RATINGS = ("ratings.json", "tools/ratings.json")
BRIEF = "ratings_brief.md"
MANIFEST = "manifest.json"


class BackupError(Exception):
    pass


def run(args, cwd=None, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(args, cwd=cwd, env=env, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode:
        # Suppress raw command output so unexpected errors cannot reveal data.
        raise BackupError(f"{args[0]} {args[1] if len(args) > 1 else ''} failed (exit {p.returncode})")
    return p


GH = ["-c", "credential.helper=", "-c",
      "credential.https://github.com.helper=!gh auth git-credential"]


def git(*args, check=True, cwd=None):
    return run(["git", *GH, *args], cwd=cwd or BACKUP, check=check)


def ensure_private():
    info = json.loads(run(["gh", "api", f"repos/{REPO}",
                           "--jq", "{full_name: .full_name, private: .private, visibility: .visibility}"]).stdout)
    if (info.get("full_name", "").lower() != REPO.lower()
            or info.get("private") is not True
            or info.get("visibility") != "private"):
        raise BackupError("Backup repository is not confirmed private; refusing to continue.")


def exists(p):
    return os.path.lexists(p)


def safe_path(root, rel):
    """Reject traversal and symlinks in every component below root."""
    root = Path(root)
    rel = Path(rel)
    if rel.is_absolute() or ".." in rel.parts:
        raise BackupError("Unsafe path encountered.")
    if root.is_symlink():
        raise BackupError("Refusing to use a symlinked data directory.")
    p = root
    for part in rel.parts:
        p = p / part
        if p.is_symlink():
            raise BackupError("Refusing to follow a symlink in backup data.")
    return p


def normalize_url(url):
    url = url.strip()
    for prefix in ("git@github.com:", "ssh://git@github.com/", "http://github.com/", "https://github.com/"):
        if url.startswith(prefix):
            url = url[len(prefix):]
            break
    return url[:-4] if url.endswith(".git") else url


def sync_repo():
    ensure_private()
    if BACKUP.is_symlink():
        raise BackupError("Backup directory is a symlink.")
    if not BACKUP.exists() or (BACKUP.is_dir() and not any(BACKUP.iterdir())):
        BACKUP.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".crosser-backup-clone-", dir=BACKUP.parent))
        try:
            clone = tmp / "repo"
            git("clone", "--quiet", URL, str(clone), cwd=BACKUP.parent)
            if BACKUP.exists():
                BACKUP.rmdir()
            clone.rename(BACKUP)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    if not (BACKUP / ".git").is_dir():
        raise BackupError("Backup directory exists but is not a Git checkout.")
    top = Path(git("rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if top != BACKUP.resolve():
        raise BackupError("Unexpected backup checkout location.")
    fetch_urls = git("remote", "get-url", "--all", "origin").stdout.splitlines()
    push_urls = git("remote", "get-url", "--push", "--all", "origin").stdout.splitlines()
    if not fetch_urls or any(normalize_url(u).lower() != REPO.lower() for u in fetch_urls + push_urls):
        raise BackupError("Backup checkout remote does not match the private backup repository.")

    git("fetch", "--quiet", "origin")
    remote = git("ls-remote", "--symref", "origin", "HEAD").stdout
    default = None
    for line in remote.splitlines():
        m = re.match(r"ref: refs/heads/(.+)\s+HEAD$", line)
        if m:
            default = m.group(1)
    has_head = git("rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode == 0
    current = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
    if not current:
        raise BackupError("Backup checkout is not on a branch.")
    branch = default or (current if has_head else "main")
    if not has_head and current != branch:
        git("symbolic-ref", "HEAD", "refs/heads/" + branch)
    elif has_head and default and current != default:
        raise BackupError("Backup checkout is on an unexpected branch.")

    remote_ref = git("show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False)
    if remote_ref.returncode == 0:
        git("merge", "--ff-only", "--quiet", f"origin/{branch}")

    # Backups are additive: never commit or retain accidental local deletions.
    tracked = set(filter(None, git("ls-files", "-z").stdout.split("\0")))
    for name in tracked:
        if not exists(BACKUP / name):
            raise BackupError("A tracked backup file is missing locally from the backup checkout; recover the checkout first.")
    return branch


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_json(path):
    try:
        return json.loads(Path(path).read_bytes())
    except (ValueError, UnicodeError):
        return None


def parse(data):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        return None


def puzzle_ids(data):
    items = data if isinstance(data, list) else [data]
    result = []
    for p in items:
        if isinstance(p, dict) and "id" in p and isinstance(p["id"], str):
            result.append(p["id"])
    return result


def published_ids():
    p = CROSSWORD / "tools" / "puzzles_src.json"
    data = load_json(p)
    if not isinstance(data, list):
        raise BackupError("Cannot read published puzzle list; refusing to continue.")
    try:
        return {item["id"] for item in data}
    except (TypeError, KeyError):
        raise BackupError("Published puzzle list has an unexpected format.") from None


def collect(root):
    """Relative path -> top-level section marker, for all files in scope."""
    root = Path(root)
    found = []
    if not exists(root):
        return found
    safe_path(root, ".")
    for p in sorted(root.iterdir()):
        if p.name.endswith(".json") and not p.is_dir():
            safe_path(root, p.name)
            if p.is_file():
                found.append(Path(p.name))
    for sub in SUBDIRS[1:]:
        d = safe_path(root, sub)
        if not exists(d):
            continue
        if not d.is_dir():
            raise BackupError("A puzzle subdirectory is not a directory.")
        for base, dirs, files in os.walk(d, followlinks=False):
            for name in dirs + files:
                safe_path(root, (Path(base) / name).relative_to(root))
            for name in files:
                p = Path(base) / name
                if p.is_file() and not name.endswith(".tmp"):
                    found.append(p.relative_to(root))
    return sorted(found)


def section(rel):
    parts = Path(rel).parts
    return parts[0] if len(parts) > 1 else ""


def atomic_write(path, data, mode=0o600, mtime_ns=None, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="_queue-backup-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError:
                return False
        else:
            os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def timestamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            d = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=datetime.timezone.utc)
            return d.timestamp()
        except ValueError:
            pass
    return 0.0


def rating_state_files():
    files = list(RATINGS)
    # pull_ratings.py keeps seenMessages inside ratings.json. Include any other
    # gitignored local ratings state, plus the derived constructor brief.
    candidates = set()
    for d in (CROSSWORD, CROSSWORD / "tools"):
        if d.is_dir():
            for p in d.iterdir():
                if p.name.startswith(("ratings", ".ratings")) and not p.name.endswith((".py", ".pyc", ".tmp")):
                    if p.is_file() or p.is_symlink():
                        candidates.add(p.relative_to(CROSSWORD).as_posix())
    backup_cw = BACKUP / "crossword"
    if backup_cw.is_dir():
        for base, dirs, fs in os.walk(backup_cw, followlinks=False):
            for name in fs:
                rel = (Path(base) / name).relative_to(backup_cw).as_posix()
                n = Path(rel).name
                if Path(rel).parent.as_posix() in (".", "tools") and n.startswith(("ratings", ".ratings")):
                    candidates.add(rel)
    for rel in sorted(candidates):
        if rel in files:
            continue
        ignored = run(["git", "-C", str(CROSSWORD), "check-ignore", "-q", "--", rel], check=False).returncode == 0
        if ignored:
            files.append(rel)
    return files


def is_ratings(rel):
    return Path(rel).name == "ratings.json"


def rating_info(data, fallback_ns=0):
    obj = parse(data) if data is not None else None
    if not isinstance(obj, dict) or not isinstance(obj.get("ratings"), list):
        return None
    t = timestamp(obj.get("updatedAt"))
    if not t:
        t = fallback_ns / 1e9
    return len(obj["ratings"]), t


def device(r):
    d = r.get("deviceId")
    return d if isinstance(d, str) and d.strip() else "legacy"


def merge_ratings(primary, secondary):
    """Union ratings using pull_ratings.py's key and newest-rating rules."""
    a, b = parse(primary), parse(secondary)
    if not (isinstance(a, dict) and isinstance(a.get("ratings"), list)
            and isinstance(b, dict) and isinstance(b.get("ratings"), list)):
        raise BackupError("Ratings file has an unexpected format.")
    merged = copy.deepcopy(a)
    by = {}
    for r in list(b["ratings"]) + list(a["ratings"]):
        if not isinstance(r, dict):
            raise BackupError("Ratings entry has an unexpected format.")
        k = (device(r), r.get("puzzleId"))
        old = by.get(k)
        if old is None or str(r.get("ratedAt", "")) >= str(old.get("ratedAt", "")):
            by[k] = r
    dev_keys = {(r.get("puzzleId"), r.get("ratedAt")) for k, r in by.items() if k[0] != "legacy"}
    for k in list(by):
        r = by[k]
        if k[0] == "legacy" and (r.get("puzzleId"), r.get("ratedAt")) in dev_keys:
            del by[k]
    merged["ratings"] = sorted(by.values(), key=lambda r: (
        str(r.get("ratedAt", "")), device(r), str(r.get("puzzleId", ""))))
    seen = set(b.get("seenMessages") or []) | set(a.get("seenMessages") or [])
    if "seenMessages" in a or "seenMessages" in b:
        # Keep the primary copy's recent messages if the union exceeds the limit.
        bs = list(b.get("seenMessages") or [])
        combined = [x for x in bs if x not in set(a.get("seenMessages") or [])] + list(a.get("seenMessages") or [])
        if len(seen) != len(combined):
            combined = list(dict.fromkeys(combined))
        merged["seenMessages"] = sorted(combined)[-2000:] if len(combined) <= 2000 else combined[-2000:]
    times = [x.get("updatedAt") for x in (a, b) if x.get("updatedAt")]
    if times:
        merged["updatedAt"] = max(times, key=timestamp)
    return (json.dumps(merged, indent=1)).encode()


def same_ratings(a_bytes, b_bytes):
    a, b = parse(a_bytes), parse(b_bytes)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False

    def normalized(obj):
        result = []
        for r in obj.get("ratings") or []:
            r = dict(r)
            r["deviceId"] = device(r)
            result.append(json.dumps(r, sort_keys=True))
        return sorted(result)
    return (normalized(a) == normalized(b)
            and set(a.get("seenMessages") or []) == set(b.get("seenMessages") or []))


def save_history(key, manifest):
    """Keep previous versions available in the private repo as well as Git history."""
    p = safe_path(BACKUP, key)
    if not p.exists():
        return
    data = p.read_bytes()
    h = safe_path(BACKUP, Path("history") / digest(data) / key)
    if not h.exists():
        atomic_write(h, data)


def record(manifest, key, data, st=None, mtime_ns=None, mode=None):
    old = manifest["files"].get(key, {})
    entry = dict(old)
    entry["sha256"] = digest(data)
    if st is not None:
        entry["mtime_ns"] = st.st_mtime_ns
        entry["mode"] = stat.S_IMODE(st.st_mode)
    else:
        if mtime_ns is not None:
            entry["mtime_ns"] = mtime_ns
        if mode is not None:
            entry["mode"] = mode
    entry.setdefault("active", True)
    manifest["files"][key] = entry
    return entry


def read_manifest():
    p = safe_path(BACKUP, MANIFEST)
    if not p.exists():
        return {"version": 1, "files": {}}
    m = load_json(p)
    if not isinstance(m, dict) or not isinstance(m.get("files"), dict):
        raise BackupError("Backup manifest is invalid.")
    return m


def file_mtime(path, manifest, key):
    e = manifest["files"].get(key, {})
    return e.get("mtime_ns", path.stat().st_mtime_ns)


def ahead_behind(branch):
    if git("rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode:
        return 0
    remote = git("show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False)
    if remote.returncode:
        return 1
    return int(git("rev-list", "--count", f"origin/{branch}..HEAD").stdout.strip())


def queued_count(root, published):
    count = set()
    for rel in collect(root):
        if section(rel) in ("", "_hold") and rel.suffix == ".json":
            if section(rel) == "" and rel.name.startswith("_"):
                continue
            for pid in puzzle_ids(load_json(Path(root) / rel)):
                if pid not in published:
                    count.add(pid)
    return count


def backup():
    branch = sync_repo()
    manifest = read_manifest()
    before = copy.deepcopy(manifest)
    added = updated = unchanged = retained = protected = 0
    local_q = collect(QUEUE)
    backup_qroot = BACKUP / "puzzler-out"
    backup_q = collect(backup_qroot)
    local_set = set(local_q)

    local_ids = {}
    for rel in local_q:
        for pid in puzzle_ids(load_json(QUEUE / rel)):
            local_ids.setdefault(pid, set()).add(rel)

    for rel in local_q:
        src = safe_path(QUEUE, rel)
        key = (Path("puzzler-out") / rel).as_posix()
        dst = safe_path(BACKUP, key)
        st = src.stat()
        data = src.read_bytes()
        if not dst.exists():
            atomic_write(dst, data, 0o600)
            record(manifest, key, data, st)
            added += 1
        elif dst.read_bytes() != data:
            save_history(key, manifest)
            atomic_write(dst, data, 0o600)
            record(manifest, key, data, st)
            updated += 1
        else:
            unchanged += 1
            if key not in manifest["files"]:
                record(manifest, key, data, st)
        manifest["files"][key]["active"] = True

    for rel in backup_q:
        if rel in local_set:
            continue
        retained += 1
        key = (Path("puzzler-out") / rel).as_posix()
        ids = puzzle_ids(load_json(QUEUE / rel)) if (QUEUE / rel).exists() else puzzle_ids(load_json(backup_qroot / rel))
        # If every puzzle in this missing file now lives elsewhere locally,
        # remember the move so restore won't duplicate it into its old folder.
        if ids and all(pid in local_ids for pid in ids):
            entry = manifest["files"].setdefault(key, {})
            entry["active"] = False
            entry.setdefault("sha256", digest((backup_qroot / rel).read_bytes()))

    ratings_brief_change_blocked = False
    for rel in rating_state_files():
        src = safe_path(CROSSWORD, rel)
        key = (Path("crossword") / rel).as_posix()
        dst = safe_path(BACKUP, key)
        if not src.exists():
            if dst.exists():
                retained += 1
            continue
        data = src.read_bytes()
        st = src.stat()
        if not dst.exists():
            if is_ratings(rel) and rating_info(data) is None:
                raise BackupError("Cannot back up an invalid ratings file.")
            atomic_write(dst, data, 0o600)
            record(manifest, key, data, st)
            added += 1
            continue
        old = dst.read_bytes()
        if old == data:
            unchanged += 1
            continue

        chosen = data
        preserve = False
        if is_ratings(rel):
            li = rating_info(data, st.st_mtime_ns)
            bi = rating_info(old, file_mtime(dst, manifest, key))
            if li is None:
                raise BackupError("Local ratings file is invalid; existing backup retained.")
            if bi is None:
                raise BackupError("Backed-up ratings file is invalid.")
            merged = merge_ratings(data, old)
            local_contains_all = same_ratings(merged, data)
            backup_contains_all = same_ratings(merged, old)
            if local_contains_all and (li[1] >= bi[1] or li[0] > bi[0]):
                chosen = data
            elif backup_contains_all:
                preserve = True
            elif local_contains_all:
                # Same content would have matched above; prefer the more complete
                # merged result only when neither side contains the other.
                preserve = li[1] < bi[1] and li[0] <= bi[0]
                if not preserve:
                    chosen = data
            else:
                primary, secondary = (data, old) if li[1] >= bi[1] else (old, data)
                chosen = merge_ratings(primary, secondary)
            if preserve:
                ratings_brief_change_blocked = True
        elif rel == BRIEF:
            text = data.decode("utf-8", "replace")
            oldtext = old.decode("utf-8", "replace")
            lm = re.search(r"from (\d+) rating", text)
            bm = re.search(r"from (\d+) rating", oldtext)
            if ratings_brief_change_blocked:
                preserve = True
            elif lm and bm and int(lm.group(1)) < int(bm.group(1)):
                preserve = True
            elif st.st_mtime_ns < file_mtime(dst, manifest, key):
                preserve = True
        elif st.st_mtime_ns < file_mtime(dst, manifest, key):
            preserve = True

        if preserve or chosen == old:
            protected += 1
            continue
        save_history(key, manifest)
        atomic_write(dst, chosen, 0o600)
        record(manifest, key, chosen, st)
        updated += 1

    if manifest != before or (not (BACKUP / MANIFEST).exists() and manifest["files"]):
        atomic_write(BACKUP / MANIFEST, (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode())

    status = git("status", "--porcelain", "--untracked-files=all").stdout
    committed = False
    pushed = False
    if status:
        # Explicitly reject any deletion, including staged deletions.
        git("add", "--all")
        deletions = git("diff", "--cached", "--name-only", "--diff-filter=D").stdout
        if deletions.strip():
            raise BackupError("Refusing to commit deletions from the backup.")
        staged = git("diff", "--cached", "--quiet", check=False)
        if staged.returncode == 1:
            git("-c", "user.name=J-grok-bot",
                "-c", "user.email=J-grok-bot@users.noreply.github.com",
                "commit", "--quiet", "-m", "Update Crosser queue backup")
            committed = True
        elif staged.returncode != 0:
            raise BackupError("Unable to inspect staged backup changes.")
    if ahead_behind(branch):
        ensure_private()
        git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        pushed = True

    files = collect(backup_qroot)
    counts = {s: sum(1 for f in files if section(f) == s) for s in SUBDIRS}
    published = published_ids()
    active_queued = set()
    for rel in files:
        key = (Path("puzzler-out") / rel).as_posix()
        if not manifest["files"].get(key, {}).get("active", True):
            continue
        if section(rel) in ("", "_hold"):
            if section(rel) == "" and rel.name.startswith("_"):
                continue
            active_queued.update(pid for pid in puzzle_ids(load_json(backup_qroot / rel)) if pid not in published)

    rf = [r for r in rating_state_files() if (BACKUP / "crossword" / r).is_file()]
    nr = 0
    for r in rf:
        if is_ratings(r):
            info = rating_info((BACKUP / "crossword" / r).read_bytes())
            nr += info[0] if info else 0
    print(f"backup: {added} added, {updated} updated, {unchanged} unchanged, "
          f"{retained} retained (missing locally), {protected} newer or larger backup files preserved")
    print(f"backup stored: {len(files)} queue/archive files "
          f"(top-level {counts['']}, _hold {counts['_hold']}, "
          f"_parked {counts['_parked']}, _shipped {counts['_shipped']}); "
          f"{len(active_queued)} queued unpublished puzzles; "
          f"{len(rf)} ratings files; {nr} ratings")
    print(f"backup remote: committed={int(committed)}, pushed={int(pushed)}")


def restore():
    sync_repo()
    published = published_ids()  # Fail closed before restoring anything.
    manifest = read_manifest()
    root = BACKUP / "puzzler-out"
    files = collect(root)

    def active(rel):
        return manifest["files"].get((Path("puzzler-out") / rel).as_posix(), {}).get("active", True)

    restored = existing = skipped_published = skipped_moved = skipped_invalid = 0

    def local_locations():
        result = {}
        for rel in collect(QUEUE):
            for pid in puzzle_ids(load_json(QUEUE / rel)):
                result.setdefault(pid, set()).add(rel)
        return result

    # Restore archives first so a parked or shipped puzzle cannot reappear
    # in the active queue.
    priority = {"_parked": 0, "_shipped": 1, "": 2, "_hold": 3}
    files.sort(key=lambda r: (priority[section(r)], str(r)))
    parked_backup = {}
    for rel in files:
        if active(rel) and section(rel) in ARCHIVES:
            for pid in puzzle_ids(load_json(root / rel)):
                parked_backup.setdefault(pid, set()).add(rel)

    for rel in files:
        src = safe_path(root, rel)
        dst = safe_path(QUEUE, rel)
        key = (Path("puzzler-out") / rel).as_posix()
        sec = section(rel)
        if exists(dst):
            existing += 1
            continue
        if not active(rel):
            skipped_moved += 1
            continue
        data = src.read_bytes()
        obj = parse(data)
        ids = puzzle_ids(obj)
        if sec not in ARCHIVES:
            if ids and any(pid in published for pid in ids):
                # Never put a published puzzle back into the queue. A mixed
                # list is also skipped rather than changing its contents.
                if all(pid in published for pid in ids):
                    skipped_published += 1
                    continue
                skipped_published += 1
                continue
            if rel.suffix == ".json":
                metadata = sec == "" and rel.name.startswith("_")
                if not metadata and not ids:
                    skipped_invalid += 1
                    continue
            locations = local_locations()
            if any(pid in locations or pid in parked_backup for pid in ids):
                skipped_moved += 1
                continue

        e = manifest["files"].get(key, {})
        if e.get("sha256") and e["sha256"] != digest(data):
            raise BackupError("Backup file does not match its manifest.")
        mode = e.get("mode", 0o644)
        if atomic_write(dst, data, mode=mode, mtime_ns=e.get("mtime_ns"), exclusive=True):
            restored += 1
        else:
            existing += 1

    rr = kept = 0
    ratings_kept_local_newer = False
    for rel in rating_state_files():
        key = (Path("crossword") / rel).as_posix()
        src = safe_path(BACKUP, key)
        dst = safe_path(CROSSWORD, rel)
        if not src.is_file():
            continue
        data = src.read_bytes()
        e = manifest["files"].get(key, {})
        if e.get("sha256") and e["sha256"] != digest(data):
            raise BackupError("Backup ratings file does not match its manifest.")
        bmtime = file_mtime(src, manifest, key)
        mode = e.get("mode", 0o600)
        if not dst.exists():
            atomic_write(dst, data, mode=mode, mtime_ns=bmtime, exclusive=True)
            rr += 1
            continue
        local = dst.read_bytes()
        if local == data:
            kept += 1
            continue
        lmtime = dst.stat().st_mtime_ns
        chosen = None
        if is_ratings(rel):
            bi = rating_info(data, bmtime)
            li = rating_info(local, lmtime)
            if bi is None:
                raise BackupError("Backed-up ratings file is invalid.")
            if li is None:
                chosen = data
            else:
                merged = merge_ratings(data, local)
                if same_ratings(merged, local):
                    # Local already contains every backed-up rating.
                    if bi[0] > li[0]:
                        chosen = data
                    elif bi[1] > li[1] and not same_ratings(data, local):
                        chosen = data
                elif same_ratings(merged, data):
                    chosen = data
                elif bi[0] > li[0] or bi[1] > li[1]:
                    # Preserve ratings unique to either copy.
                    chosen = merged
                if chosen is None and li[1] > bi[1]:
                    ratings_kept_local_newer = True
        else:
            if rel == BRIEF:
                lm = re.search(r"from (\d+) rating", local.decode("utf-8", "replace"))
                bm = re.search(r"from (\d+) rating", data.decode("utf-8", "replace"))
                lcount = int(lm.group(1)) if lm else 0
                bcount = int(bm.group(1)) if bm else 0
                if bcount > lcount or (bcount >= lcount and bmtime > lmtime and not ratings_kept_local_newer):
                    chosen = data
            elif bmtime > lmtime:
                chosen = data

        if chosen is not None and chosen != local:
            atomic_write(dst, chosen, mode=mode,
                         mtime_ns=bmtime if chosen == data else max(bmtime, lmtime))
            rr += 1
        else:
            kept += 1

    total = 0
    for rel in RATINGS:
        p = CROSSWORD / rel
        if p.is_file():
            info = rating_info(p.read_bytes())
            total += info[0] if info else 0
    print(f"restore: {restored} queue/archive files restored, {existing} existing files kept, "
          f"{skipped_published} published files skipped, {skipped_moved} moved files skipped, "
          f"{skipped_invalid} invalid files skipped")
    print(f"restore: {rr} ratings files restored, {kept} unchanged; "
          f"{total} local ratings; {len(active_local_queue(published, manifest))} local queued unpublished puzzles")


def active_local_queue(published, manifest):
    return queued_count(QUEUE, published)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("backup", "restore"))
    args = ap.parse_args()
    lock = Path(tempfile.gettempdir()) / f"crosser-queue-backup-{os.getuid()}.lock"
    try:
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            backup() if args.command == "backup" else restore()
    except BackupError as e:
        print(f"queue_backup: error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"queue_backup: error ({type(e).__name__}); details suppressed to avoid spoilers", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
