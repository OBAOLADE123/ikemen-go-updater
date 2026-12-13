#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ikemen GO Updater
=================
A small GUI tool that installs / updates / switches Ikemen GO versions from the
official GitHub releases (https://github.com/ikemen-engine/Ikemen-GO) while
keeping your own content safe:

  * never adds the default Kung Fu Man characters (optional)
  * never adds the default stages (optional)
  * never overwrites anything in save/ (config.ini, stats, replays)
  * never overwrites existing characters, stages or sounds
  * select.def / system.def / fight.def: Keep yours, Merge (release file with
    your roster + settings put back) or Replace -- your choice, per file
  * every file it touches is backed up first, and a backup can be restored
    with one click

Standard library only (tkinter, urllib, zipfile, json), so it can be packed
into a single .exe with PyInstaller.
"""

import datetime as _dt
import fnmatch
import hashlib
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
import zipfile
import zlib

APP_NAME = "Ikemen GO Updater"
APP_VERSION = "1.0.0"

REPO = "ikemen-engine/Ikemen-GO"
API = "https://api.github.com/repos/" + REPO
LINKS = {
    "Website": "https://ikemen-engine.github.io/",
    "GitHub": "https://github.com/ikemen-engine/Ikemen-GO",
    "Releases": "https://github.com/ikemen-engine/Ikemen-GO/releases",
    "Docs (wiki)": "https://github.com/ikemen-engine/Ikemen-GO/wiki",
    "Discord": "https://discord.com/invite/QWxxwjE",
}

STATE_FILE = "ikemen_updater_state.json"   # lives inside the Ikemen GO folder
BACKUP_DIR = "updater_backups"             # lives inside the Ikemen GO folder
ENGINE_BINARIES = ("Ikemen_GO.exe", "Ikemen_GO_Linux", "Ikemen_GO_MacOS",
                   "Ikemen_GO_MacOSARM", "I.K.E.M.E.N-Go.app")

DEF_MODES = ("Keep mine", "Merge", "Replace")
DEF_FILES = ("select.def", "system.def", "fight.def")

# Folders whose existing files are never overwritten (user content).
NEVER_OVERWRITE_DIRS = ("save", "chars", "stages", "sound")


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #

def app_data_dir():
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "IkemenGOUpdater")
    elif sys.platform == "darwin":
        path = os.path.expanduser("~/Library/Application Support/IkemenGOUpdater")
    else:
        path = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                            "ikemen-go-updater")
    os.makedirs(path, exist_ok=True)
    return path


def platform_key():
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%d B" % n


def fmt_date(iso):
    if not iso:
        return ""
    try:
        d = _dt.datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.timezone.utc)
        return d.astimezone().strftime("%Y-%m-%d")
    except Exception:
        return iso[:10]


def norm_rel(path):
    return path.replace("\\", "/").lstrip("/")


def safe_join(root, rel):
    """Join a zip member path onto root, refusing anything that escapes root."""
    rel = norm_rel(rel)
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise ValueError("unsafe path in zip: %r" % rel)
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("unsafe path in zip: %r" % rel)
    full = os.path.normpath(os.path.join(root, *parts))
    root_n = os.path.normpath(root)
    if os.path.commonpath([full, root_n]) != root_n:
        raise ValueError("unsafe path in zip: %r" % rel)
    return full


def file_crc32(path, chunk=1 << 20):
    crc = 0
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            crc = zlib.crc32(b, crc)
    return crc & 0xFFFFFFFF


def read_text_keep_encoding(data):
    """Decode bytes, remembering BOM / encoding / newline style."""
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data.decode("utf-8-sig")
        enc = "utf-8"
    except UnicodeDecodeError:
        text = data.decode("latin-1")   # round-trips every byte
        enc = "latin-1"
    newline = "\r\n" if b"\r\n" in data else "\n"
    return text, {"bom": bom, "enc": enc, "newline": newline}


def encode_text(text, info):
    lines = text.splitlines()
    out = info["newline"].join(lines) + info["newline"]
    data = out.encode(info["enc"], errors="replace")
    if info["bom"] and info["enc"] == "utf-8":
        data = b"\xef\xbb\xbf" + data
    return data


# --------------------------------------------------------------------------- #
#  Releases
# --------------------------------------------------------------------------- #

def release_kind(tag, prerelease=False):
    t = (tag or "").lower()
    if t == "nightly":
        return "Nightly"
    if t.startswith("branch-"):
        return "Branch build"
    if t == "ci-test":
        return "Test build"
    if "-rc" in t or "rc." in t:
        return "Release candidate"
    if prerelease:
        return "Pre-release"
    return "Stable"


def is_stable_tag(tag):
    return bool(re.match(r"^v?\d+(\.\d+)*$", tag or ""))


def version_tuple(tag):
    nums = re.findall(r"\d+", tag or "")
    return tuple(int(n) for n in nums[:3]) if nums else (0,)


PLATFORM_ALIASES = {
    "windows": ("windows", "win64", "win32", "-win", "_win"),
    "linux": ("linux",),
    "macos": ("macos", "mac", "osx", "darwin"),
}


def pick_asset(release, plat=None):
    plat = plat or platform_key()
    zips = [a for a in release.get("assets", []) if a.get("name", "").lower().endswith(".zip")]
    for alias in PLATFORM_ALIASES[plat]:
        for a in zips:
            if alias in a["name"].lower():
                return a
    return None


def find_checksums_asset(release):
    for a in release.get("assets", []):
        if a.get("name", "").lower() in ("sha256sums.txt", "sha256sums", "checksums.txt"):
            return a
    return None


class RateLimitError(Exception):
    pass


class GitHubClient:
    def __init__(self, cache_dir, token=""):
        self.cache_dir = os.path.join(cache_dir, "api_cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.token = token.strip()
        self.offline = False

    def _headers(self, extra=None):
        h = {"User-Agent": "%s/%s" % (APP_NAME.replace(" ", "-"), APP_VERSION),
             "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        if extra:
            h.update(extra)
        return h

    def _cache_path(self, url):
        return os.path.join(self.cache_dir, hashlib.sha1(url.encode()).hexdigest() + ".json")

    def get_json(self, url):
        """GET with ETag caching (304 replies do not use the hourly limit) and offline fallback."""
        cpath = self._cache_path(url)
        cached = None
        if os.path.exists(cpath):
            try:
                with open(cpath, "r", encoding="utf-8") as fh:
                    cached = json.load(fh)
            except Exception:
                cached = None
        extra = {}
        if cached and cached.get("etag"):
            extra["If-None-Match"] = cached["etag"]
        req = urllib.request.Request(url, headers=self._headers(extra))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                data = json.loads(body.decode("utf-8"))
                try:
                    with open(cpath, "w", encoding="utf-8") as fh:
                        json.dump({"etag": resp.headers.get("ETag"), "data": data}, fh)
                except OSError:
                    pass
                self.offline = False
                return data
        except urllib.error.HTTPError as e:
            if e.code == 304 and cached:
                self.offline = False
                return cached["data"]
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                remaining = e.headers.get("X-RateLimit-Remaining")
                if remaining == "0" or e.code == 429:
                    when = ""
                    if reset and reset.isdigit():
                        when = time.strftime("%H:%M", time.localtime(int(reset)))
                    if cached:
                        self.offline = True
                        return cached["data"]
                    raise RateLimitError(
                        "GitHub's hourly limit for anonymous requests was reached"
                        + (" (resets at %s)." % when if when else ".")
                        + "\nYou can add a free GitHub token in Tools > GitHub token.")
            if e.code == 404:
                raise
            if cached:
                self.offline = True
                return cached["data"]
            raise
        except (urllib.error.URLError, OSError):
            if cached:
                self.offline = True
                return cached["data"]
            raise

    def releases(self, max_pages=5):
        out = []
        for page in range(1, max_pages + 1):
            data = self.get_json("%s/releases?per_page=100&page=%d" % (API, page))
            if not isinstance(data, list):
                break
            out.extend(data)
            if len(data) < 100:
                break
        out.sort(key=lambda r: r.get("published_at") or r.get("created_at") or "", reverse=True)
        return out

    def compare(self, base, head):
        return self.get_json("%s/compare/%s...%s" % (API, base, head))

    def download_text(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": self._headers()["User-Agent"]})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def download(self, url, dest, progress=None, cancel=None):
        req = urllib.request.Request(url, headers={"User-Agent": self._headers()["User-Agent"],
                                                   "Accept": "application/octet-stream"})
        tmp = dest + ".part"
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Download cancelled.")
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        os.replace(tmp, dest)
        return dest


# --------------------------------------------------------------------------- #
#  Changelog summary
# --------------------------------------------------------------------------- #

SKIP_SECTION_TITLES = ("what is a release candidate", "how to help test")
CONVENTIONAL_RE = re.compile(
    r"^(feat|feature|fix|bugfix|perf|refactor|docs|doc|chore|build|ci|style|test|tests|revert)"
    r"(?:\(([^)]*)\))?(!)?\s*:\s*", re.I)
TYPE_TO_GROUP = {
    "feat": "New features", "feature": "New features",
    "fix": "Bug fixes", "bugfix": "Bug fixes",
    "perf": "Performance", "refactor": "Refactors / internal",
    "docs": "Docs", "doc": "Docs", "revert": "Reverts",
}
GROUP_ORDER = ("Breaking changes", "New features", "Bug fixes", "Performance",
               "Other changes", "Refactors / internal", "Reverts", "Docs")
GROUP_LIMIT = {"Breaking changes": 999, "New features": 15, "Bug fixes": 12, "Performance": 8,
               "Other changes": 10, "Refactors / internal": 6, "Reverts": 6, "Docs": 4}
HEADS_UP_RE = re.compile(
    r"select\.def|system\.def|fight\.def|config\.ini|config\b|screenpack|motif|lifebar|"
    r"stats\.json|save data|deprecat|removed?\b|renamed?\b", re.I)


def canonical_group(title):
    t = (title or "").lower()
    if "breaking" in t:
        return "Breaking changes"
    if "feat" in t or "feature" in t or "new" in t or "added" in t or "addition" in t:
        return "New features"
    if "fix" in t or "bug" in t:
        return "Bug fixes"
    if "perf" in t:
        return "Performance"
    if "refactor" in t:
        return "Refactors / internal"
    if "doc" in t:
        return "Docs"
    return None


def clean_item(text):
    t = text.strip()
    t = re.sub(r"\s+by\s+@[\w\-\[\]]+\s+in\s+(\[#\d+\]\([^)]*\)|https?://\S+|#\d+)\s*$", "", t)
    t = re.sub(r"\s+in\s+(\[#\d+\]\([^)]*\)|https?://github\.com/\S+/pull/\d+|#\d+)\s*$", "", t)
    t = re.sub(r"\s+\(#\d+\)\s*$", "", t)
    t = re.sub(r"\[([^\]]+)\]\((?:[^)]*)\)", r"\1", t)  # [text](url) -> text
    t = re.sub(r"[*_`]{1,3}", "", t)
    return t.strip()


def classify_item(text, section_group):
    """Return (group, scope, clean_text)."""
    t = clean_item(text)
    m = CONVENTIONAL_RE.match(t)
    scope = ""
    breaking = False
    group = None
    if m:
        ctype = m.group(1).lower()
        scope = (m.group(2) or "").strip()
        breaking = bool(m.group(3))
        t = t[m.end():].strip()
        group = TYPE_TO_GROUP.get(ctype, "Refactors / internal")
    if section_group == "Breaking changes" or breaking or t.lower().startswith("breaking"):
        group = "Breaking changes"
    if group is None:
        group = section_group or "Other changes"
    if t:
        t = t[0].upper() + t[1:]
    return group, scope, t


def summarize_body(body):
    """Parse a GitHub release body into a structured summary."""
    res = {"groups": {}, "notes": [], "contributors": 0, "compare_url": "", "item_count": 0}
    section_group = None
    skip = False
    in_contrib = False
    prose = []
    for raw in (body or "").splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s:
            if prose:
                res["notes"].append(" ".join(prose))
                prose = []
            continue
        m_full = re.search(r"Full Changelog\**\s*:?\s*\**\s*(https?://\S+)", s, re.I)
        if m_full:
            res["compare_url"] = m_full.group(1)
            continue
        m_head = re.match(r"^#{1,6}\s*(.+?)\s*#*$", s)
        m_label = None if m_head else re.match(r"^\**([A-Za-z][\w /&'’-]{1,40}?)\**\s*:\**\s*$", s)
        if m_head or m_label:
            title = (m_head or m_label).group(1).strip().strip("*")
            tl = title.lower()
            skip = any(k in tl for k in SKIP_SECTION_TITLES)
            in_contrib = "contributor" in tl
            section_group = canonical_group(title)
            if prose:
                res["notes"].append(" ".join(prose))
                prose = []
            continue
        if skip:
            continue
        m_b = re.match(r"^(\s*)[-*+•]\s+(.*)$", line)
        if m_b:
            if in_contrib:
                res["contributors"] += 1
                continue
            if len(m_b.group(1).expandtabs(4)) >= 2:   # nested bullet: append to previous item
                grp = res["groups"]
                if grp:
                    last_group = list(grp.keys())[-1]
                    if grp[last_group]:
                        grp[last_group][-1]["details"].append(clean_item(m_b.group(2)))
                continue
            group, scope, text = classify_item(m_b.group(2), section_group)
            if not text:
                continue
            res["groups"].setdefault(group, []).append({"text": text, "scope": scope, "details": []})
            res["item_count"] += 1
            continue
        if s.startswith("|") or s.startswith("<") or s.startswith("!["):
            continue
        prose.append(clean_item(s))
    if prose:
        res["notes"].append(" ".join(prose))
    return res


def summarize_commits(compare_json):
    """Summarize a GitHub compare result (used for nightly/branch builds)."""
    res = {"groups": {}, "notes": [], "contributors": 0, "compare_url": "", "item_count": 0}
    commits = (compare_json or {}).get("commits") or []
    seen = set()
    for c in reversed(commits):   # newest first
        msg = ((c.get("commit") or {}).get("message") or "").strip()
        first = msg.splitlines()[0] if msg else ""
        if not first or first.lower().startswith("merge "):
            continue
        group, scope, text = classify_item(first, None)
        if group == "Docs":
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        res["groups"].setdefault(group, []).append({"text": text, "scope": scope, "details": []})
        res["item_count"] += 1
    res["total_commits"] = (compare_json or {}).get("total_commits", len(commits))
    res["compare_url"] = (compare_json or {}).get("html_url", "")
    return res


def summary_to_segments(release, summ, extra=None):
    """Turn a summary into (text, tag) segments for display (tags: h1 h2 muted warn bullet link)."""
    segs = []
    add = segs.append
    tag = release.get("tag_name", "")
    kind = release_kind(tag, release.get("prerelease"))
    add((tag + "\n", "h1"))
    title = release.get("name") or ""
    meta = kind + "  ·  published " + fmt_date(release.get("published_at"))
    if title and title != tag:
        meta = title + "  ·  " + meta
    add((meta + "\n\n", "muted"))

    groups = summ.get("groups", {})
    counts = []
    singular = {"Breaking changes": "breaking change", "New features": "new feature", "Bug fixes": "bug fix",
                "Other changes": "other change", "Reverts": "revert"}
    for g in GROUP_ORDER:
        if groups.get(g):
            n = len(groups[g])
            counts.append("%d %s" % (n, singular.get(g, g.lower()) if n == 1 else g.lower()))
    if summ.get("contributors"):
        counts.append("%d new contributor%s" % (summ["contributors"], "s" if summ["contributors"] != 1 else ""))
    if extra and extra.get("base"):
        add(("Changes since %s (%d commits):\n" % (extra["base"], summ.get("total_commits", 0)), "h2"))
    if counts:
        add(("At a glance: ", "h2"))
        add((" · ".join(counts) + "\n\n", None))
    elif not summ.get("notes"):
        add(("This release has no changelog text.\n\n", "muted"))

    heads = []
    for g in GROUP_ORDER:
        for it in groups.get(g, []):
            if HEADS_UP_RE.search(it["text"] + " " + it["scope"]):
                heads.append((g, it))
    if heads:
        add(("⚠ Worth checking before you update (touches your files/settings)\n", "warn"))
        for g, it in heads[:12]:
            add(("  • ", "bullet"))
            add((("[%s] " % it["scope"]) if it["scope"] else "", "muted"))
            add((it["text"] + "\n", None))
        add(("\n", None))

    for g in GROUP_ORDER:
        items = groups.get(g)
        if not items:
            continue
        add(("%s (%d)\n" % (g, len(items)), "h2"))
        limit = GROUP_LIMIT.get(g, 10)
        for it in items[:limit]:
            add(("  • ", "bullet"))
            if it["scope"]:
                add(("[%s] " % it["scope"], "muted"))
            add((it["text"] + "\n", None))
        if len(items) > limit:
            add(("    …and %d more (see the Full changelog tab)\n" % (len(items) - limit), "muted"))
        add(("\n", None))

    notes = [n for n in summ.get("notes", []) if n and len(n) > 3]
    if notes:
        add(("Notes\n", "h2"))
        text = " ".join(notes)
        if len(text) > 900:
            text = text[:900].rsplit(" ", 1)[0] + " …"
        add((text + "\n\n", None))
    if summ.get("compare_url"):
        add(("Full diff: " + summ["compare_url"] + "\n", "link"))
    return segs


# --------------------------------------------------------------------------- #
#  .def merging
# --------------------------------------------------------------------------- #

SEC_RE = re.compile(r"^\s*\[([^\]]+)\]")
KEY_RE = re.compile(r"^\s*([^;=\[\]\s][^;=\[\]]*?)\s*=")
LIST_SECTIONS = {"select.def": ("characters", "extrastages", "storymode")}
KEEP_MARK = "; --- kept from your previous file (Ikemen GO Updater) ---"


def _parse_sections(lines):
    sections = []
    cur = {"name": None, "header": None, "body": []}
    for line in lines:
        m = SEC_RE.match(line)
        if m and not line.lstrip().startswith(";"):
            sections.append(cur)
            cur = {"name": m.group(1).strip().lower(), "header": line, "body": []}
        else:
            cur["body"].append(line)
    sections.append(cur)
    counts = {}
    for s in sections:
        k = s["name"]
        counts[k] = counts.get(k, 0) + 1
        s["occ"] = counts[k] - 1
    return sections


def _is_list_body(body):
    """True if a section holds non 'key = value' content (rosters, [Begin Action] frames, ...)."""
    for line in body:
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        if not KEY_RE.match(line) and not re.match(r"^(clsn\d*(default)?\s*:|loopstart)", s, re.I):
            return True
    return False


def _keys(body):
    keys = {}
    for line in body:
        if line.lstrip().startswith(";"):
            continue
        m = KEY_RE.match(line)
        if m:
            keys[m.group(1).strip().lower()] = line
    return keys


def merge_def(user_text, new_text, filename):
    """
    Release file is the base. Your values are put back for every key you had,
    keys only you had are kept at the end of their section, sections only you had
    are appended, and list sections (select.def roster) are copied from yours verbatim.
    New menu items (menu.itemname.*) in sections you already had are added commented out
    so the update never re-enables menu entries you removed.
    """
    list_secs = LIST_SECTIONS.get(filename.lower(), ())
    user_secs = _parse_sections(user_text.splitlines())
    new_secs = _parse_sections(new_text.splitlines())
    user_map = {(s["name"], s["occ"]): s for s in user_secs}
    stats = {"values_restored": 0, "keys_kept": 0, "sections_kept": 0,
             "lists_copied": 0, "new_keys": 0, "menu_items_commented": 0}
    out = []
    matched = set()
    for s in new_secs:
        key = (s["name"], s["occ"])
        u = user_map.get(key)
        if s["header"] is not None:
            out.append(s["header"])
        if s["name"] is None:            # preamble before first section
            out.extend(s["body"])
            matched.add(key)
            continue
        if u is None:
            out.extend(s["body"])
            stats["new_keys"] += len(_keys(s["body"]))
            continue
        matched.add(key)
        if s["name"] in list_secs or s["name"].startswith("begin action") or _is_list_body(u["body"]):
            out.extend(u["body"])
            stats["lists_copied"] += 1
            continue
        ukeys = _keys(u["body"])
        used = set()
        body = []
        for line in s["body"]:
            m = None if line.lstrip().startswith(";") else KEY_RE.match(line)
            if m:
                k = m.group(1).strip().lower()
                if k in ukeys:
                    body.append(ukeys[k])
                    used.add(k)
                    if ukeys[k].strip() != line.strip():
                        stats["values_restored"] += 1
                    continue
                if k.startswith("menu.itemname."):
                    body.append("; " + line.lstrip() + "   ; new in this release - remove the ';' to enable")
                    stats["menu_items_commented"] += 1
                    continue
                stats["new_keys"] += 1
            body.append(line)
        extra = [ukeys[k] for k in ukeys if k not in used]
        if extra:
            stats["keys_kept"] += len(extra)
            idx = len(body)
            while idx > 0 and (not body[idx - 1].strip() or body[idx - 1].lstrip().startswith(";")):
                idx -= 1
            body[idx:idx] = [KEEP_MARK] + extra
        out.extend(body)
    for s in user_secs:
        key = (s["name"], s["occ"])
        if key in matched or s["name"] is None:
            continue
        if out and out[-1].strip():
            out.append("")
        out.append(s["header"])
        out.extend(s["body"])
        stats["sections_kept"] += 1
    return "\n".join(out) + "\n", stats


# --------------------------------------------------------------------------- #
#  Install planning / applying
# --------------------------------------------------------------------------- #

ADD, UPDATE, SAME, KEEP, SKIP, MERGE, REPLACE = (
    "New file", "Update", "Unchanged", "Kept yours", "Skipped (default)", "Merge", "Replace")


def read_motif_path(ikemen_dir):
    """Motif (screenpack system.def) from save/config.ini (or old save/config.json)."""
    ini = os.path.join(ikemen_dir, "save", "config.ini")
    if os.path.exists(ini):
        try:
            with open(ini, "r", encoding="utf-8-sig", errors="replace") as fh:
                section = ""
                for line in fh:
                    s = line.strip()
                    m = SEC_RE.match(s)
                    if m:
                        section = m.group(1).strip().lower()
                        continue
                    m = re.match(r"^motif\s*=\s*([^;]+)", s, re.I)
                    if m and section in ("config", ""):
                        return norm_rel(m.group(1).strip().strip('"'))
        except OSError:
            pass
    js = os.path.join(ikemen_dir, "save", "config.json")
    if os.path.exists(js):
        try:
            with open(js, "r", encoding="utf-8-sig") as fh:
                d = json.load(fh)
            mp = d.get("Motif") or d.get("motif")
            if mp:
                return norm_rel(mp)
        except Exception:
            pass
    return ""


def looks_like_ikemen(folder):
    if not folder or not os.path.isdir(folder):
        return False
    if any(os.path.exists(os.path.join(folder, b)) for b in ENGINE_BINARIES):
        return True
    return os.path.isdir(os.path.join(folder, "data")) and os.path.isdir(os.path.join(folder, "external"))


def load_state(ikemen_dir):
    try:
        with open(os.path.join(ikemen_dir, STATE_FILE), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(ikemen_dir, state):
    with open(os.path.join(ikemen_dir, STATE_FILE), "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)


def engine_locked(ikemen_dir):
    """True if Ikemen GO appears to be running (Windows locks a running .exe)."""
    exe = os.path.join(ikemen_dir, "Ikemen_GO.exe")
    if not os.path.exists(exe):
        return False
    try:
        with open(exe, "r+b"):
            pass
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def zip_root_prefix(names):
    """Detect a single wrapping folder (e.g. 'Ikemen_GO/') and return it, else ''."""
    tops = set()
    for n in names:
        n = norm_rel(n)
        if not n:
            continue
        tops.add(n.split("/", 1)[0] if "/" in n else "")
    if len(tops) == 1:
        top = tops.pop()
        if top and top.lower() not in ("data", "chars", "stages", "external", "font", "sound", "lib"):
            return top + "/"
    return ""


class Options:
    def __init__(self, d=None):
        d = d or {}
        self.def_modes = {f: d.get("def_modes", {}).get(f, "Keep mine") for f in DEF_FILES}
        self.skip_default_chars = d.get("skip_default_chars", True)
        self.skip_default_stages = d.get("skip_default_stages", True)
        self.keep_art = d.get("keep_art", True)
        self.extra_protected = d.get("extra_protected", "")
        self.verify_checksum = d.get("verify_checksum", True)

    def to_dict(self):
        return {"def_modes": dict(self.def_modes), "skip_default_chars": self.skip_default_chars,
                "skip_default_stages": self.skip_default_stages, "keep_art": self.keep_art,
                "extra_protected": self.extra_protected, "verify_checksum": self.verify_checksum}

    def extra_patterns(self):
        return [p.strip().replace("\\", "/").lower() for p in re.split(r"[,;\n]", self.extra_protected or "")
                if p.strip()]


ART_EXTS = ("def", "sff", "snd", "fnt", "air", "png", "webm", "mp3", "ogg", "wav")


def is_art_path(rel_l, motif_dir_l):
    if motif_dir_l and motif_dir_l != "data" and rel_l.startswith(motif_dir_l + "/"):
        return True
    if rel_l.startswith(("font/", "video/", "data/ikemen1/")):
        return True
    if rel_l.count("/") == 1 and rel_l.startswith("data/"):
        base = rel_l.split("/", 1)[1]
        if base == "system.base.def":
            return False
        if base.startswith(("system.", "fight.")) and base.rsplit(".", 1)[-1] in ART_EXTS:
            return True
    return False


def build_plan(zip_path, ikemen_dir, opts, progress=None):
    """Return a list of plan entries: dict(action, rel, member, size, note)."""
    motif = read_motif_path(ikemen_dir)
    motif_dir_l = os.path.dirname(motif).lower() if motif else ""
    extra = opts.extra_patterns()
    plan = []
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir() and not norm_rel(i.filename).endswith("/")]
        prefix = zip_root_prefix([i.filename for i in infos])
        total = len(infos)
        for n, info in enumerate(infos, 1):
            if progress and (n % 50 == 0 or n == total):
                progress(n, total)
            rel = norm_rel(info.filename)
            if prefix and rel.startswith(prefix):
                rel = rel[len(prefix):]
            if not rel:
                continue
            safe_join(ikemen_dir, rel)       # raises on unsafe paths
            rel_l = rel.lower()
            parts = rel_l.split("/")
            top = parts[0] if len(parts) > 1 else ""
            base = parts[-1]
            local = os.path.join(ikemen_dir, *rel.split("/"))
            exists = os.path.isfile(local)
            entry = {"rel": rel, "member": info.filename, "size": info.file_size, "note": "", "crc": info.CRC}

            if top == "chars" and opts.skip_default_chars:
                entry.update(action=SKIP, note="default character")
            elif top == "stages" and opts.skip_default_stages:
                entry.update(action=SKIP, note="default stage")
            elif top in NEVER_OVERWRITE_DIRS and exists:
                entry.update(action=KEEP, note="your content is never overwritten")
            elif base in DEF_FILES and exists:
                mode = opts.def_modes.get(base, "Keep mine")
                if mode == "Merge":
                    entry.update(action=MERGE, note="release file + your roster/settings")
                elif mode == "Replace":
                    entry.update(action=REPLACE, note="yours is backed up")
                else:
                    entry.update(action=KEEP, note="%s: keep mine" % base)
            elif exists and extra and any(fnmatch.fnmatch(rel_l, p) or rel_l.startswith(p.rstrip("/*") + "/")
                                          for p in extra):
                entry.update(action=KEEP, note="in your protected list")
            elif exists and opts.keep_art and is_art_path(rel_l, motif_dir_l):
                entry.update(action=KEEP, note="your screenpack/lifebar art")
            elif not exists:
                entry.update(action=ADD)
            else:
                lsize = os.path.getsize(local)
                if lsize == info.file_size and file_crc32(local) == info.CRC:
                    entry.update(action=SAME)
                else:
                    entry.update(action=UPDATE)
            if entry["action"] in (KEEP, MERGE, REPLACE) and top not in NEVER_OVERWRITE_DIRS:
                try:   # identical to the release -> nothing to protect or merge
                    if os.path.getsize(local) == info.file_size and file_crc32(local) == info.CRC:
                        entry.update(action=SAME, note="")
                except OSError:
                    pass
            plan.append(entry)
    return plan, {"motif": motif, "prefix": prefix}


def plan_counts(plan):
    c = {}
    for e in plan:
        c[e["action"]] = c.get(e["action"], 0) + 1
    return c


def _write_atomic(path, data_iter):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".updtmp"
    with open(tmp, "wb") as fh:
        for chunk in data_iter:
            fh.write(chunk)
    os.replace(tmp, path)


def apply_plan(zip_path, ikemen_dir, plan, release, asset, progress=None, log=None):
    log = log or (lambda *_: None)
    stamp = _dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    tag = release.get("tag_name", "unknown")
    bdir = os.path.join(ikemen_dir, BACKUP_DIR, "%s_to_%s" % (stamp, re.sub(r"[^\w.\-]", "_", tag)))
    os.makedirs(bdir, exist_ok=True)
    prev_state = load_state(ikemen_dir)
    manifest = {"created": stamp, "to_tag": tag, "from_tag": prev_state.get("tag", "unknown"),
                "from_state": prev_state, "added": [], "replaced": [], "merged": [], "complete": False}

    def save_manifest():
        with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)

    save_manifest()
    work = [e for e in plan if e["action"] in (ADD, UPDATE, MERGE, REPLACE)]
    merge_reports = []
    with zipfile.ZipFile(zip_path) as zf:
        for n, e in enumerate(work, 1):
            if progress:
                progress(n, len(work), e["rel"])
            dest = safe_join(ikemen_dir, e["rel"])
            if e["action"] in (UPDATE, MERGE, REPLACE):
                bpath = os.path.join(bdir, "files", *e["rel"].split("/"))
                os.makedirs(os.path.dirname(bpath), exist_ok=True)
                shutil.copy2(dest, bpath)
            if e["action"] == MERGE:
                new_bytes = zf.read(e["member"])
                rpath = os.path.join(bdir, "release_versions", *e["rel"].split("/"))
                os.makedirs(os.path.dirname(rpath), exist_ok=True)
                with open(rpath, "wb") as fh:
                    fh.write(new_bytes)
                with open(dest, "rb") as fh:
                    user_bytes = fh.read()
                utext, uinfo = read_text_keep_encoding(user_bytes)
                ntext, _ = read_text_keep_encoding(new_bytes)
                merged, stats = merge_def(utext, ntext, os.path.basename(dest))
                _write_atomic(dest, [encode_text(merged, uinfo)])
                manifest["merged"].append(e["rel"])
                merge_reports.append((e["rel"], stats))
                log("Merged %s: %s" % (e["rel"], stats))
            else:
                def chunks(member=e["member"]):
                    with zf.open(member) as src:
                        while True:
                            b = src.read(1 << 20)
                            if not b:
                                break
                            yield b
                _write_atomic(dest, chunks())
                if e["action"] == ADD:
                    manifest["added"].append(e["rel"])
                else:
                    manifest["replaced"].append(e["rel"])
            if n % 25 == 0:
                save_manifest()
    manifest["complete"] = True
    save_manifest()
    state = {"tag": tag, "name": release.get("name") or tag, "kind": release_kind(tag, release.get("prerelease")),
             "asset": asset.get("name"), "asset_id": asset.get("id"), "asset_updated": asset.get("updated_at"),
             "published_at": release.get("published_at"),
             "installed_at": _dt.datetime.now().isoformat(timespec="seconds"), "backup": os.path.basename(bdir)}
    save_state(ikemen_dir, state)
    return {"backup_dir": bdir, "merge_reports": merge_reports, "manifest": manifest}


def _fmt_stamp(stamp):
    try:
        return _dt.datetime.strptime(stamp, "%Y-%m-%d_%H%M%S").strftime("%Y-%m-%d  %H:%M")
    except ValueError:
        return stamp.replace("_", " ")


def list_backups(ikemen_dir):
    root = os.path.join(ikemen_dir, BACKUP_DIR)
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root), reverse=True):
        mp = os.path.join(root, name, "manifest.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as fh:
                    m = json.load(fh)
                m["_dir"] = os.path.join(root, name)
                out.append(m)
            except Exception:
                pass
    return out


def restore_backup(ikemen_dir, manifest, progress=None):
    bdir = manifest["_dir"]
    restored, removed = 0, 0
    files = manifest.get("replaced", []) + manifest.get("merged", [])
    total = len(files) + len(manifest.get("added", []))
    n = 0
    for rel in files:
        n += 1
        src = os.path.join(bdir, "files", *rel.split("/"))
        if os.path.isfile(src):
            dest = safe_join(ikemen_dir, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".updtmp"
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
            restored += 1
        if progress:
            progress(n, total, rel)
    for rel in manifest.get("added", []):
        n += 1
        p = safe_join(ikemen_dir, rel)
        if os.path.isfile(p):
            os.remove(p)
            removed += 1
            d = os.path.dirname(p)
            while d and os.path.normpath(d) != os.path.normpath(ikemen_dir):
                try:
                    os.rmdir(d)
                except OSError:
                    break
                d = os.path.dirname(d)
        if progress:
            progress(n, total, rel)
    prev = manifest.get("from_state") or {}
    if prev:
        save_state(ikemen_dir, prev)
    else:
        try:
            os.remove(os.path.join(ikemen_dir, STATE_FILE))
        except OSError:
            pass
    return restored, removed


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #

def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog

    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("%s %s" % (APP_NAME, APP_VERSION))
            self.geometry("1120x780")
            self.minsize(900, 620)
            self._set_icon()
            self.data_dir = app_data_dir()
            self.settings_path = os.path.join(self.data_dir, "settings.json")
            self.settings = self._load_settings()
            self.gh = GitHubClient(self.data_dir, self.settings.get("token", ""))
            self.q = queue.Queue()
            self.releases = []
            self.compare_cache = {}
            self.busy = False
            self.cancel_event = threading.Event()
            self.opts = Options(self.settings.get("options"))
            self._build_ui()
            self.after(100, self._poll)
            if self.settings.get("ikemen_dir"):
                self.dir_var.set(self.settings["ikemen_dir"])
            self._refresh_folder_info()
            self.after(300, self.refresh_releases)
            self.protocol("WM_DELETE_WINDOW", self._on_close)

        # ---------- infrastructure ----------
        def _set_icon(self):
            base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
            ico = os.path.join(base, "ikemen_updater.ico")
            try:
                if sys.platform.startswith("win") and os.path.exists(ico):
                    self.iconbitmap(ico)
            except Exception:
                pass

        def _load_settings(self):
            try:
                with open(self.settings_path, "r", encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:
                return {}

        def _save_settings(self):
            self.settings["options"] = self._collect_opts().to_dict()
            self.settings["ikemen_dir"] = self.dir_var.get().strip()
            self.settings["show_rc"] = self.show_rc.get()
            self.settings["show_dev"] = self.show_dev.get()
            try:
                with open(self.settings_path, "w", encoding="utf-8") as fh:
                    json.dump(self.settings, fh, indent=2)
            except OSError:
                pass

        def _on_close(self):
            if self.busy and not messagebox.askyesno(APP_NAME, "An operation is still running. Quit anyway?"):
                return
            self.cancel_event.set()
            self._save_settings()
            self.destroy()

        def post(self, fn, *args):
            self.q.put((fn, args))

        def _poll(self):
            try:
                while True:
                    fn, args = self.q.get_nowait()
                    try:
                        fn(*args)
                    except Exception:
                        traceback.print_exc()
            except queue.Empty:
                pass
            self.after(80, self._poll)

        def run_bg(self, work, done=None, fail=None, busy=True):
            if busy:
                self._set_busy(True)

            def worker():
                try:
                    res = work()
                    self.post(self._bg_done, done, res, busy)
                except Exception as e:
                    self.post(self._bg_fail, fail, e, traceback.format_exc(), busy)
            threading.Thread(target=worker, daemon=True).start()

        def _bg_done(self, cb, res, busy):
            if busy:
                self._set_busy(False)
            if cb:
                cb(res)

        def _bg_fail(self, cb, err, tb, busy):
            if busy:
                self._set_busy(False)
            self.log("ERROR: %s" % err)
            if cb:
                cb(err)
            else:
                messagebox.showerror(APP_NAME, str(err) or tb)

        def _set_busy(self, on):
            self.busy = on
            state = "disabled" if on else "normal"
            for b in (self.install_btn, self.restore_btn, self.refresh_btn, self.browse_btn):
                b.configure(state=state)
            self.cancel_btn.configure(state="normal" if on else "disabled")
            if not on:
                self.progress.configure(value=0)
                self.cancel_event.clear()

        def set_progress(self, done, total, text=None):
            if total:
                self.progress.configure(maximum=total, value=done)
            if text is not None:
                self.status_var.set(text)

        def log(self, msg):
            self.log_txt.configure(state="normal")
            self.log_txt.insert("end", time.strftime("[%H:%M:%S] ") + msg + "\n")
            self.log_txt.see("end")
            self.log_txt.configure(state="disabled")

        # ---------- layout ----------
        def _build_ui(self):
            style = ttk.Style(self)
            try:
                if "vista" in style.theme_names():
                    style.theme_use("vista")
                elif "clam" in style.theme_names():
                    style.theme_use("clam")
            except tk.TclError:
                pass
            style.configure("Title.TLabel", font=("Segoe UI", 13, "bold"))
            style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))

            menubar = tk.Menu(self)
            m_file = tk.Menu(menubar, tearoff=0)
            m_file.add_command(label="Choose Ikemen GO folder…", command=self.browse)
            m_file.add_command(label="Open Ikemen GO folder", command=lambda: self._open_path(self.dir_var.get()))
            m_file.add_separator()
            m_file.add_command(label="Exit", command=self._on_close)
            menubar.add_cascade(label="File", menu=m_file)
            m_tools = tk.Menu(menubar, tearoff=0)
            m_tools.add_command(label="Restore a backup…", command=self.restore_dialog)
            m_tools.add_command(label="Open backups folder",
                                command=lambda: self._open_path(os.path.join(self.dir_var.get(), BACKUP_DIR)))
            m_tools.add_separator()
            m_tools.add_command(label="GitHub token (optional)…", command=self.set_token)
            m_tools.add_command(label="Clear download cache", command=self.clear_cache)
            menubar.add_cascade(label="Tools", menu=m_tools)
            m_help = tk.Menu(menubar, tearoff=0)
            for k, v in LINKS.items():
                m_help.add_command(label=k, command=lambda u=v: webbrowser.open(u))
            m_help.add_separator()
            m_help.add_command(label="About", command=lambda: messagebox.showinfo(
                APP_NAME, "%s %s\n\nUpdates Ikemen GO from the official GitHub releases while keeping "
                          "your characters, stages, select.def, system.def and settings safe.\n\n"
                          "Every changed file is backed up to '%s' inside your Ikemen GO folder."
                          % (APP_NAME, APP_VERSION, BACKUP_DIR)))
            menubar.add_cascade(label="Help", menu=m_help)
            self.config(menu=menubar)

            outer = ttk.Frame(self, padding=10)
            outer.pack(fill="both", expand=True)

            # folder row
            top = ttk.Frame(outer)
            top.pack(fill="x")
            ttk.Label(top, text="Ikemen GO folder:").pack(side="left")
            self.dir_var = tk.StringVar()
            ent = ttk.Entry(top, textvariable=self.dir_var)
            ent.pack(side="left", fill="x", expand=True, padx=6)
            ent.bind("<FocusOut>", lambda e: self._refresh_folder_info())
            ent.bind("<Return>", lambda e: self._refresh_folder_info())
            self.browse_btn = ttk.Button(top, text="Browse…", command=self.browse)
            self.browse_btn.pack(side="left")

            info = ttk.Frame(outer)
            info.pack(fill="x", pady=(6, 4))
            self.installed_var = tk.StringVar(value="Installed: —")
            ttk.Label(info, textvariable=self.installed_var, style="Title.TLabel").pack(side="left")
            links = ttk.Frame(info)
            links.pack(side="right")
            for k in ("Website", "Docs (wiki)", "GitHub", "Discord"):
                ttk.Button(links, text=k, width=len(k) + 2,
                           command=lambda u=LINKS[k]: webbrowser.open(u)).pack(side="left", padx=2)
            self.motif_var = tk.StringVar(value="")
            ttk.Label(outer, textvariable=self.motif_var, foreground="#666").pack(anchor="w")

            # main paned
            paned = ttk.PanedWindow(outer, orient="horizontal")
            self._paned = paned

            left = ttk.Frame(paned)
            paned.add(left, weight=2)
            lhead = ttk.Frame(left)
            lhead.pack(fill="x")
            ttk.Label(lhead, text="Releases", font=("Segoe UI", 10, "bold")).pack(side="left")
            self.refresh_btn = ttk.Button(lhead, text="⟳ Refresh", command=self.refresh_releases)
            self.refresh_btn.pack(side="right")
            filt = ttk.Frame(left)
            filt.pack(fill="x", pady=(2, 2))
            self.show_rc = tk.BooleanVar(value=self.settings.get("show_rc", True))
            self.show_dev = tk.BooleanVar(value=self.settings.get("show_dev", True))
            ttk.Checkbutton(filt, text="Release candidates", variable=self.show_rc,
                            command=self._fill_release_list).pack(side="left")
            ttk.Checkbutton(filt, text="Nightly / dev builds", variable=self.show_dev,
                            command=self._fill_release_list).pack(side="left", padx=8)

            cols = ("tag", "kind", "date", "mark")
            self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse", height=18)
            for c, t, w in (("tag", "Version", 125), ("kind", "Type", 112), ("date", "Date", 92), ("mark", "", 90)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, anchor="w", stretch=(c == "tag"))
            vs = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vs.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="left", fill="y")
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
            self.tree.tag_configure("installed", background="#e3f4e3")
            self.tree.tag_configure("latest", foreground="#0a5bb5")

            right = ttk.Frame(paned)
            paned.add(right, weight=5)
            self.nb = ttk.Notebook(right)
            self.nb.pack(fill="both", expand=True)
            self.summary_txt = self._make_text(self.nb)
            self.full_txt = self._make_text(self.nb)
            self.nb.add(self.summary_txt.master, text="Summary")
            self.nb.add(self.full_txt.master, text="Full changelog")
            files_fr = ttk.Frame(self.nb)
            self.assets = ttk.Treeview(files_fr, columns=("name", "size", "dl"), show="headings")
            for c, t, w in (("name", "File", 320), ("size", "Size", 90), ("dl", "Downloads", 90)):
                self.assets.heading(c, text=t)
                self.assets.column(c, width=w, anchor="w")
            self.assets.pack(fill="both", expand=True)
            self.assets.bind("<Double-1>", self._open_asset)
            ttk.Label(files_fr, text="Double-click a file to open it in your browser.",
                      foreground="#666").pack(anchor="w")
            self.nb.add(files_fr, text="Files")

            # options
            opt = ttk.LabelFrame(outer, text="Update options", padding=8)
            self.def_vars = {}
            row0 = ttk.Frame(opt)
            row0.pack(fill="x")
            for f in DEF_FILES:
                ttk.Label(row0, text=f + ":").pack(side="left", padx=(0, 3))
                v = tk.StringVar(value=self.opts.def_modes.get(f, "Keep mine"))
                cb = ttk.Combobox(row0, textvariable=v, values=DEF_MODES, state="readonly", width=10)
                cb.pack(side="left", padx=(0, 14))
                cb.bind("<<ComboboxSelected>>", lambda e: self._save_settings())
                self.def_vars[f] = v
            ttk.Button(row0, text="What do these mean?", command=self._explain_modes).pack(side="left")

            row1 = ttk.Frame(opt)
            row1.pack(fill="x", pady=(6, 0))
            self.skip_chars = tk.BooleanVar(value=self.opts.skip_default_chars)
            self.skip_stages = tk.BooleanVar(value=self.opts.skip_default_stages)
            self.keep_art = tk.BooleanVar(value=self.opts.keep_art)
            self.verify = tk.BooleanVar(value=self.opts.verify_checksum)
            ttk.Checkbutton(row1, text="Don't add default characters (Kung Fu Man)",
                            variable=self.skip_chars, command=self._save_settings).pack(side="left")
            ttk.Checkbutton(row1, text="Don't add default stages", variable=self.skip_stages,
                            command=self._save_settings).pack(side="left", padx=10)
            ttk.Checkbutton(row1, text="Keep my screenpack / lifebar art", variable=self.keep_art,
                            command=self._save_settings).pack(side="left")
            ttk.Checkbutton(row1, text="Verify download (SHA-256)", variable=self.verify,
                            command=self._save_settings).pack(side="left", padx=10)

            row2 = ttk.Frame(opt)
            row2.pack(fill="x", pady=(6, 0))
            ttk.Label(row2, text="Also never overwrite (comma-separated, e.g. data/common.const, external/mods/*):"
                      ).pack(side="left")
            self.extra_var = tk.StringVar(value=self.opts.extra_protected)
            e2 = ttk.Entry(row2, textvariable=self.extra_var)
            e2.pack(side="left", fill="x", expand=True, padx=6)
            e2.bind("<FocusOut>", lambda e: self._save_settings())
            ttk.Label(opt, text="Always protected: save/ (config.ini, stats, replays), and any character, stage or "
                                "sound you already have. Nothing is ever deleted; changed files are backed up first.",
                      foreground="#666", wraplength=1050).pack(anchor="w", pady=(6, 0))

            # action row
            act = ttk.Frame(outer)
            self.install_btn = ttk.Button(act, text="Install / switch to selected release…",
                                          style="Accent.TButton", command=self.start_install)
            self.install_btn.pack(side="left")
            self.restore_btn = ttk.Button(act, text="Restore a backup…", command=self.restore_dialog)
            self.restore_btn.pack(side="left", padx=6)
            self.cancel_btn = ttk.Button(act, text="Cancel", command=self.cancel_event.set, state="disabled")
            self.cancel_btn.pack(side="left")
            self.progress = ttk.Progressbar(act, mode="determinate")
            self.progress.pack(side="left", fill="x", expand=True, padx=8)
            self.status_var = tk.StringVar(value="Ready.")
            status_lbl = ttk.Label(outer, textvariable=self.status_var)

            logf = ttk.Frame(outer)
            self.log_txt = tk.Text(logf, height=4, wrap="word", state="disabled", font=("Consolas", 9),
                                   background="#f6f6f6", relief="flat")
            ls = ttk.Scrollbar(logf, orient="vertical", command=self.log_txt.yview)
            self.log_txt.configure(yscrollcommand=ls.set)
            self.log_txt.pack(side="left", fill="x", expand=True)
            ls.pack(side="left", fill="y")

            # bottom-up packing keeps the buttons visible on small screens
            logf.pack(side="bottom", fill="x", pady=(4, 0))
            status_lbl.pack(side="bottom", anchor="w", pady=(4, 0))
            act.pack(side="bottom", fill="x", pady=(8, 0))
            opt.pack(side="bottom", fill="x")
            paned.pack(fill="both", expand=True, pady=6)
            self.after(200, lambda: self._set_sash(480))

        def _set_sash(self, x):
            try:
                self._paned.sashpos(0, x)
            except Exception:
                pass

        def _make_text(self, parent):
            fr = ttk.Frame(parent)
            txt = tk.Text(fr, wrap="word", font=("Segoe UI", 10), relief="flat", padx=12, pady=10,
                          state="disabled", cursor="arrow")
            sb = ttk.Scrollbar(fr, orient="vertical", command=txt.yview)
            txt.configure(yscrollcommand=sb.set)
            txt.pack(side="left", fill="both", expand=True)
            sb.pack(side="left", fill="y")
            txt.tag_configure("h1", font=("Segoe UI", 16, "bold"))
            txt.tag_configure("h2", font=("Segoe UI", 11, "bold"), spacing1=4)
            txt.tag_configure("muted", foreground="#6b6b6b")
            txt.tag_configure("warn", foreground="#b35c00", font=("Segoe UI", 10, "bold"))
            txt.tag_configure("bullet", foreground="#0a5bb5")
            txt.tag_configure("link", foreground="#0a5bb5", underline=True)
            txt.tag_configure("mono", font=("Consolas", 10))
            txt.tag_bind("link", "<Button-1>", lambda e, t=txt: self._click_link(t, e))
            return txt

        def _click_link(self, txt, event):
            idx = txt.index("@%d,%d" % (event.x, event.y))
            line = txt.get(idx + " linestart", idx + " lineend")
            m = re.search(r"https?://\S+", line)
            if m:
                webbrowser.open(m.group(0))

        def _set_text(self, txt, segments):
            txt.configure(state="normal")
            txt.delete("1.0", "end")
            for s, tag in segments:
                if tag:
                    txt.insert("end", s, tag)
                else:
                    txt.insert("end", s)
            txt.configure(state="disabled")
            txt.yview_moveto(0)

        def _explain_modes(self):
            messagebox.showinfo("select.def / system.def / fight.def", (
                "Keep mine  (recommended)\n"
                "Your file is left exactly as it is. The release's copy is ignored.\n\n"
                "Merge\n"
                "Uses the release's new file, then puts back everything of yours:\n"
                "  • select.def: your whole [Characters], [ExtraStages] and story roster are copied as-is, "
                "and your [Options] values are restored.\n"
                "  • system.def / fight.def: every value you had is restored; settings only you had are "
                "kept at the end of their section; your extra sections are kept.\n"
                "  • New menu items are added commented out, so removed menu entries stay removed.\n"
                "Your old file is backed up, and the release's original is saved next to the backup.\n\n"
                "Replace\n"
                "Uses the release's file as-is. Your old file is backed up first.\n\n"
                "If the file doesn't exist yet in your folder, the release's copy is simply added."))

        # ---------- folder ----------
        def browse(self):
            d = filedialog.askdirectory(title="Choose your Ikemen GO folder",
                                        initialdir=self.dir_var.get() or os.path.expanduser("~"))
            if d:
                self.dir_var.set(os.path.normpath(d))
                self._refresh_folder_info()

        def _open_path(self, p):
            if not p or not os.path.exists(p):
                messagebox.showinfo(APP_NAME, "That folder doesn't exist yet.")
                return
            if sys.platform.startswith("win"):
                os.startfile(p)
            elif sys.platform == "darwin":
                os.system('open "%s"' % p)
            else:
                os.system('xdg-open "%s" >/dev/null 2>&1 &' % p)

        def _refresh_folder_info(self):
            d = self.dir_var.get().strip()
            if not d:
                self.installed_var.set("Choose your Ikemen GO folder to begin")
                self.motif_var.set("")
                return
            if not os.path.isdir(d):
                self.installed_var.set("Folder not found")
                self.motif_var.set("")
                return
            st = load_state(d)
            if st.get("tag"):
                self.installed_var.set("Installed: %s  (%s, via updater on %s)" % (
                    st["tag"], st.get("kind", ""), (st.get("installed_at") or "")[:10]))
            elif looks_like_ikemen(d):
                self.installed_var.set("Installed: unknown version (not yet updated with this tool)")
            else:
                self.installed_var.set("No Ikemen GO found here — a fresh copy can be installed")
            motif = read_motif_path(d)
            nchars = len([x for x in os.listdir(os.path.join(d, "chars"))]) if os.path.isdir(
                os.path.join(d, "chars")) else 0
            nstages = len([x for x in os.listdir(os.path.join(d, "stages")) if x.lower().endswith(".def")]) \
                if os.path.isdir(os.path.join(d, "stages")) else 0
            self.motif_var.set("Screenpack (from save/config.ini): %s   ·   %d character folders   ·   %d stages"
                               % (motif or "default", nchars, nstages))
            self._save_settings()
            self._fill_release_list(keep_selection=True)

        # ---------- releases ----------
        def refresh_releases(self):
            self.status_var.set("Fetching releases from GitHub…")

            def done(rels):
                self.releases = rels
                self._fill_release_list()
                msg = "Loaded %d releases." % len(rels)
                if self.gh.offline:
                    msg += " (offline — showing the last saved list)"
                self.status_var.set(msg)
                self.log(msg)

            def fail(e):
                self.status_var.set("Couldn't load releases.")
                messagebox.showerror(APP_NAME, "Couldn't load releases from GitHub:\n\n%s" % e)
            self.run_bg(self.gh.releases, done, fail)

        def _visible_releases(self):
            out = []
            for r in self.releases:
                k = release_kind(r.get("tag_name"), r.get("prerelease"))
                if r.get("draft"):
                    continue
                if k == "Release candidate" and not self.show_rc.get():
                    continue
                if k in ("Nightly", "Branch build", "Test build", "Pre-release") and not self.show_dev.get():
                    continue
                out.append(r)
            return out

        def _latest_stable(self):
            st = [r for r in self.releases if is_stable_tag(r.get("tag_name")) and not r.get("prerelease")]
            st.sort(key=lambda r: version_tuple(r["tag_name"]), reverse=True)
            return st[0] if st else None

        def _fill_release_list(self, keep_selection=False):
            if not hasattr(self, "tree"):
                return
            sel = self.tree.selection()
            prev = sel[0] if sel else None
            self.tree.delete(*self.tree.get_children())
            st = load_state(self.dir_var.get().strip()) if self.dir_var.get().strip() else {}
            latest = self._latest_stable()
            first = None
            for r in self._visible_releases():
                tag = r.get("tag_name")
                kind = release_kind(tag, r.get("prerelease"))
                tags = []
                mark = ""
                if st.get("tag") == tag:
                    a = pick_asset(r)
                    if a and st.get("asset_id") and a.get("id") != st.get("asset_id"):
                        mark = "newer build!"
                    else:
                        mark = "✔ installed"
                    tags.append("installed")
                elif latest and tag == latest.get("tag_name"):
                    mark = "★ latest"
                    tags.append("latest")
                if not pick_asset(r):
                    mark = (mark + " (no %s zip)" % platform_key()).strip()
                iid = str(r.get("id"))
                self.tree.insert("", "end", iid=iid, values=(tag, kind, fmt_date(r.get("published_at")), mark),
                                 tags=tags)
                first = first or iid
            target = prev if (keep_selection and prev and self.tree.exists(prev)) else None
            if not target and latest and self.tree.exists(str(latest["id"])):
                target = str(latest["id"])
            target = target or first
            if target:
                self.tree.selection_set(target)
                self.tree.see(target)

        def selected_release(self):
            sel = self.tree.selection()
            if not sel:
                return None
            for r in self.releases:
                if str(r.get("id")) == sel[0]:
                    return r
            return None

        def _previous_stable_tag(self, rel):
            pub = rel.get("published_at") or ""
            cands = [r for r in self.releases if is_stable_tag(r.get("tag_name"))
                     and (r.get("published_at") or "") < pub]
            cands.sort(key=lambda r: version_tuple(r["tag_name"]), reverse=True)
            if cands:
                return cands[0]["tag_name"]
            ls = self._latest_stable()
            return ls["tag_name"] if ls and ls is not rel else None

        def _on_select(self):
            r = self.selected_release()
            if not r:
                return
            body = r.get("body") or ""
            summ = summarize_body(body)
            self._set_text(self.summary_txt, summary_to_segments(r, summ))
            self._set_text(self.full_txt, [(r.get("tag_name", "") + "\n", "h1"),
                                           ((r.get("html_url") or "") + "\n\n", "link"),
                                           (body or "(no release notes)", "mono")])
            self.assets.delete(*self.assets.get_children())
            for a in r.get("assets", []):
                self.assets.insert("", "end", iid=str(a["id"]),
                                   values=(a["name"], human_size(a.get("size")), a.get("download_count", "")))
            kind = release_kind(r.get("tag_name"), r.get("prerelease"))
            if summ["item_count"] < 2 and kind in ("Nightly", "Branch build", "Test build", "Pre-release"):
                base = self._previous_stable_tag(r) if kind != "Nightly" else (
                    (self._latest_stable() or {}).get("tag_name"))
                if base:
                    self._load_commit_summary(r, base)

        def _load_commit_summary(self, rel, base):
            key = (rel.get("tag_name"), base, rel.get("published_at"))
            if key in self.compare_cache:
                self._show_commit_summary(rel, base, self.compare_cache[key])
                return
            self.status_var.set("Loading commit list %s…%s for the summary…" % (base, rel.get("tag_name")))

            def work():
                return self.gh.compare(base, rel.get("tag_name"))

            def done(cmp):
                self.compare_cache[key] = cmp
                self.status_var.set("Ready.")
                if self.selected_release() is rel:
                    self._show_commit_summary(rel, base, cmp)

            def fail(e):
                self.status_var.set("Couldn't load the commit list (%s)." % e)
            self.run_bg(work, done, fail, busy=False)

        def _show_commit_summary(self, rel, base, cmp):
            summ = summarize_commits(cmp)
            body_summ = summarize_body(rel.get("body") or "")
            summ["notes"] = body_summ["notes"]
            self._set_text(self.summary_txt, summary_to_segments(rel, summ, {"base": base}))

        def _open_asset(self, _e=None):
            sel = self.assets.selection()
            r = self.selected_release()
            if not sel or not r:
                return
            for a in r.get("assets", []):
                if str(a["id"]) == sel[0]:
                    webbrowser.open(a["browser_download_url"])

        # ---------- settings ----------
        def _collect_opts(self):
            o = Options()
            if hasattr(self, "def_vars"):
                o.def_modes = {f: v.get() for f, v in self.def_vars.items()}
                o.skip_default_chars = self.skip_chars.get()
                o.skip_default_stages = self.skip_stages.get()
                o.keep_art = self.keep_art.get()
                o.extra_protected = self.extra_var.get()
                o.verify_checksum = self.verify.get()
            return o

        def set_token(self):
            t = simpledialog.askstring(
                "GitHub token", "Optional. Without a token GitHub allows 60 requests per hour, which is "
                                "plenty for normal use.\nPaste a token (no scopes needed) or leave empty:",
                initialvalue=self.settings.get("token", ""), parent=self)
            if t is None:
                return
            self.settings["token"] = t.strip()
            self.gh.token = t.strip()
            self._save_settings()

        def clear_cache(self):
            d = os.path.join(self.data_dir, "downloads")
            shutil.rmtree(d, ignore_errors=True)
            messagebox.showinfo(APP_NAME, "Download cache cleared.")

        # ---------- install ----------
        def start_install(self):
            d = self.dir_var.get().strip()
            r = self.selected_release()
            if not d:
                messagebox.showwarning(APP_NAME, "Choose your Ikemen GO folder first.")
                return
            if not r:
                messagebox.showwarning(APP_NAME, "Select a release in the list first.")
                return
            asset = pick_asset(r)
            if not asset:
                messagebox.showwarning(APP_NAME, "This release has no %s .zip to install." % platform_key())
                return
            if not os.path.isdir(d):
                if not messagebox.askyesno(APP_NAME, "The folder doesn't exist. Create it and install there?"):
                    return
                os.makedirs(d, exist_ok=True)
            elif not looks_like_ikemen(d) and os.listdir(d):
                if not messagebox.askyesno(APP_NAME, "This folder doesn't look like an Ikemen GO folder and "
                                                     "isn't empty.\n\n%s\n\nInstall Ikemen GO into it anyway?" % d):
                    return
            if engine_locked(d):
                messagebox.showwarning(APP_NAME, "Ikemen GO seems to be running. Close it, then try again.")
                return
            opts = self._collect_opts()
            self._save_settings()
            self.cancel_event.clear()
            self.log("Preparing %s (%s)…" % (r.get("tag_name"), asset["name"]))

            def work():
                zip_path = self._get_zip(r, asset, opts)
                self.post(self.set_progress, 0, 1, "Comparing files…")
                plan, meta = build_plan(zip_path, d, opts,
                                        progress=lambda n, t: self.post(self.set_progress, n, t,
                                                                        "Comparing files… %d/%d" % (n, t)))
                return zip_path, plan, meta

            def done(res):
                zip_path, plan, meta = res
                self.status_var.set("Review the changes, then press Install.")
                self._preview_dialog(r, asset, zip_path, plan, meta, d)

            def fail(e):
                if isinstance(e, InterruptedError):
                    self.status_var.set("Cancelled.")
                    return
                self.status_var.set("Failed.")
                messagebox.showerror(APP_NAME, "Couldn't prepare the update:\n\n%s" % e)
            self.run_bg(work, done, fail)

        def _get_zip(self, r, asset, opts):
            ddir = os.path.join(self.data_dir, "downloads")
            os.makedirs(ddir, exist_ok=True)
            fname = "%s_%s" % (asset["id"], asset["name"])
            path = os.path.join(ddir, fname)
            if os.path.exists(path) and os.path.getsize(path) == asset.get("size"):
                self.post(self.log, "Using cached download %s" % asset["name"])
            else:
                for old in os.listdir(ddir):           # keep cache small: drop other copies of this file name
                    if old.endswith("_" + asset["name"]) and old != fname:
                        try:
                            os.remove(os.path.join(ddir, old))
                        except OSError:
                            pass
                self.post(self.log, "Downloading %s (%s)…" % (asset["name"], human_size(asset.get("size"))))
                t0 = time.time()

                def prog(done, total):
                    total = total or asset.get("size") or 0
                    speed = done / max(time.time() - t0, 0.001)
                    self.post(self.set_progress, done, total, "Downloading %s  %s / %s  (%s/s)" % (
                        asset["name"], human_size(done), human_size(total), human_size(speed)))
                self.gh.download(asset["browser_download_url"], path, prog, self.cancel_event)
            if opts.verify_checksum:
                ca = find_checksums_asset(r)
                if ca:
                    self.post(self.set_progress, 0, 1, "Verifying checksum…")
                    sums = self.gh.download_text(ca["browser_download_url"])
                    expected = None
                    for line in sums.splitlines():
                        parts = line.strip().split()
                        if len(parts) >= 2 and parts[-1].lstrip("*") == asset["name"]:
                            expected = parts[0].lower()
                    if expected:
                        h = hashlib.sha256()
                        with open(path, "rb") as fh:
                            for b in iter(lambda: fh.read(1 << 20), b""):
                                h.update(b)
                        if h.hexdigest().lower() != expected:
                            os.remove(path)
                            raise RuntimeError("The download is corrupted (SHA-256 mismatch). "
                                               "It was deleted — please try again.")
                        self.post(self.log, "Checksum OK.")
            try:
                with zipfile.ZipFile(path) as zf:
                    bad = zf.testzip() if os.path.getsize(path) < 50 * 1024 * 1024 else None
                if bad:
                    raise zipfile.BadZipFile("corrupt member: " + bad)
            except zipfile.BadZipFile:
                os.remove(path)
                raise RuntimeError("The downloaded file isn't a valid zip. It was deleted — please try again.")
            return path

        def _preview_dialog(self, r, asset, zip_path, plan, meta, d):
            counts = plan_counts(plan)
            win = tk.Toplevel(self)
            win.title("Review update to %s" % r.get("tag_name"))
            win.geometry("860x600")
            win.transient(self)
            fr = ttk.Frame(win, padding=10)
            fr.pack(fill="both", expand=True)
            st = load_state(d)
            ttk.Label(fr, text="%s  →  %s" % (st.get("tag", "current files"), r.get("tag_name")),
                      style="Title.TLabel").pack(anchor="w")
            ttk.Label(fr, text="Folder: %s" % d, foreground="#666").pack(anchor="w")
            lines = []
            for a in (ADD, UPDATE, MERGE, REPLACE, KEEP, SKIP, SAME):
                if counts.get(a):
                    lines.append("%s: %d" % (a, counts[a]))
            ttk.Label(fr, text="   ·   ".join(lines), font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(8, 4))
            if counts.get(MERGE) or counts.get(REPLACE):
                ttk.Label(fr, text="Files marked Merge/Replace are backed up first.",
                          foreground="#b35c00").pack(anchor="w")
            fl = ttk.Frame(fr)
            fl.pack(fill="x", pady=(6, 2))
            ttk.Label(fl, text="Show:").pack(side="left")
            show = tk.StringVar(value="Changes")
            cb = ttk.Combobox(fl, textvariable=show, state="readonly", width=28,
                              values=("Changes", "All files", ADD, UPDATE, MERGE, REPLACE, KEEP, SKIP, SAME))
            cb.pack(side="left", padx=6)
            tv = ttk.Treeview(fr, columns=("action", "path", "note"), show="headings")
            for c, t, w in (("action", "Action", 130), ("path", "File", 450), ("note", "Why", 230)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w")
            sb = ttk.Scrollbar(fr, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="left", fill="y")

            def fill(*_):
                tv.delete(*tv.get_children())
                mode = show.get()
                order = {MERGE: 0, REPLACE: 1, UPDATE: 2, ADD: 3, KEEP: 4, SKIP: 5, SAME: 6}
                for e in sorted(plan, key=lambda x: (order.get(x["action"], 9), x["rel"].lower())):
                    a = e["action"]
                    if mode == "Changes" and a in (SAME,):
                        continue
                    if mode not in ("Changes", "All files") and a != mode:
                        continue
                    tv.insert("", "end", values=(a, e["rel"], e.get("note", "")))
            cb.bind("<<ComboboxSelected>>", fill)
            fill()
            btns = ttk.Frame(win, padding=(10, 0, 10, 10))
            btns.pack(fill="x")
            nwork = sum(counts.get(a, 0) for a in (ADD, UPDATE, MERGE, REPLACE))

            def go():
                win.destroy()
                self._do_install(r, asset, zip_path, plan, d)
            ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
            ib = ttk.Button(btns, text=("Install (%d file%s)" % (nwork, "" if nwork == 1 else "s"))
                            if nwork else "Nothing to change",
                            style="Accent.TButton", command=go)
            ib.pack(side="right", padx=6)
            if not nwork:
                ib.configure(command=lambda: (win.destroy(), self._mark_installed(r, asset, d)))
                ib.configure(text="Nothing to change — mark as installed")
            win.grab_set()

        def _mark_installed(self, r, asset, d):
            st = {"tag": r.get("tag_name"), "name": r.get("name"),
                  "kind": release_kind(r.get("tag_name"), r.get("prerelease")),
                  "asset": asset.get("name"), "asset_id": asset.get("id"),
                  "published_at": r.get("published_at"),
                  "installed_at": _dt.datetime.now().isoformat(timespec="seconds")}
            save_state(d, st)
            self._refresh_folder_info()

        def _do_install(self, r, asset, zip_path, plan, d):
            if engine_locked(d):
                messagebox.showwarning(APP_NAME, "Ikemen GO seems to be running. Close it, then try again.")
                return

            def work():
                return apply_plan(zip_path, d, plan, r, asset,
                                  progress=lambda n, t, f: self.post(self.set_progress, n, t,
                                                                     "Installing %d/%d  %s" % (n, t, f)),
                                  log=lambda m: self.post(self.log, m))

            def done(res):
                m = res["manifest"]
                msg = ("Ikemen GO %s installed.\n\nNew files: %d\nUpdated: %d\nMerged: %d\n\n"
                       "Backup of everything changed:\n%s"
                       % (r.get("tag_name"), len(m["added"]), len(m["replaced"]), len(m["merged"]),
                          res["backup_dir"]))
                for rel, stt in res["merge_reports"]:
                    msg += "\n\n%s merged: %d of your values restored, %d extra settings kept, " \
                           "%d of your sections kept%s" % (
                               rel, stt["values_restored"], stt["keys_kept"], stt["sections_kept"],
                               (", roster copied" if stt["lists_copied"] else ""))
                self.log("Installed %s. Backup: %s" % (r.get("tag_name"), res["backup_dir"]))
                self.status_var.set("Installed %s." % r.get("tag_name"))
                self._refresh_folder_info()
                messagebox.showinfo(APP_NAME, msg)

            def fail(e):
                self.status_var.set("Install failed.")
                messagebox.showerror(APP_NAME, "The install stopped:\n\n%s\n\nFiles changed so far were backed "
                                               "up — use 'Restore a backup…' to undo them." % e)
                self._refresh_folder_info()
            self.run_bg(work, done, fail)

        # ---------- restore ----------
        def restore_dialog(self):
            d = self.dir_var.get().strip()
            if not d or not os.path.isdir(d):
                messagebox.showwarning(APP_NAME, "Choose your Ikemen GO folder first.")
                return
            backups = list_backups(d)
            if not backups:
                messagebox.showinfo(APP_NAME, "There are no backups in this folder yet.")
                return
            win = tk.Toplevel(self)
            win.title("Restore a backup")
            win.geometry("720x380")
            win.transient(self)
            fr = ttk.Frame(win, padding=10)
            fr.pack(fill="both", expand=True)
            ttk.Label(fr, text="Restoring puts back every file the update changed and removes the files it "
                               "added, returning to the version you had before.", wraplength=680).pack(anchor="w")
            tv = ttk.Treeview(fr, columns=("when", "change", "files"), show="headings", selectmode="browse")
            for c, t, w in (("when", "Made", 170), ("change", "Update", 300), ("files", "Files", 180)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w")
            tv.pack(fill="both", expand=True, pady=8)
            for i, m in enumerate(backups):
                tv.insert("", "end", iid=str(i), values=(
                    _fmt_stamp(m.get("created", "")),
                    "%s → %s%s" % (m.get("from_tag", "?"), m.get("to_tag", "?"),
                                   "" if m.get("complete") else "  (interrupted)"),
                    "%d changed, %d added" % (len(m.get("replaced", [])) + len(m.get("merged", [])),
                                              len(m.get("added", [])))))
            tv.selection_set("0")

            def go():
                sel = tv.selection()
                if not sel:
                    return
                m = backups[int(sel[0])]
                if not messagebox.askyesno(APP_NAME, "Undo the update %s → %s?" % (m.get("from_tag"),
                                                                                   m.get("to_tag")), parent=win):
                    return
                if engine_locked(d):
                    messagebox.showwarning(APP_NAME, "Close Ikemen GO first.", parent=win)
                    return
                win.destroy()

                def work():
                    return restore_backup(d, m, progress=lambda n, t, f: self.post(
                        self.set_progress, n, t, "Restoring %d/%d  %s" % (n, t, f)))

                def done(res):
                    self.status_var.set("Backup restored.")
                    self.log("Restored backup %s: %d files put back, %d added files removed"
                             % (os.path.basename(m["_dir"]), res[0], res[1]))
                    self._refresh_folder_info()
                    messagebox.showinfo(APP_NAME, "Restored.\n\n%d files put back, %d added files removed."
                                        % res)
                self.run_bg(work, done)
            b = ttk.Frame(fr)
            b.pack(fill="x")
            ttk.Button(b, text="Close", command=win.destroy).pack(side="right")
            ttk.Button(b, text="Restore selected", style="Accent.TButton", command=go).pack(side="right", padx=6)
            win.grab_set()

    App().mainloop()


if __name__ == "__main__":
    run_gui()
