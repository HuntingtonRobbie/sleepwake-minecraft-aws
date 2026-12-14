#!/usr/bin/env python3
"""Download the latest stable Paper build (or a pinned version) plus optional plugins.

Usage: fetch_paper.py <dest_dir> [mc_version] [--plugins=viaversion,viabackwards]

Uses PaperMC's Fill v3 API (requires a User-Agent) and Modrinth's v2 API.
Writes <dest_dir>/server.jar and <dest_dir>/paper-version.txt.
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request

UA = "sleepwake-minecraft/1.0 (course project; github.com)"
FILL = "https://fill.papermc.io/v3/projects/paper"


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = path + ".part"
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
        while chunk := resp.read(1 << 16):
            fh.write(chunk)
    os.replace(tmp, path)


def version_key(v):
    # "26.2" / "1.21.11" / "1.21.4-pre1": release versions sort above pre-releases.
    nums = [int(x) for x in re.findall(r"\d+", v.split("-")[0])]
    return (nums, 0 if "-" in v or "pre" in v or "rc" in v else 1)


def all_versions(project_json):
    found = set()

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and re.fullmatch(r"\d+(\.\d+)+(-[\w.]+)?", node):
            found.add(node)

    walk(project_json.get("versions", project_json))
    return sorted(found, key=version_key, reverse=True)


def latest_build(version):
    build = get_json(f"{FILL}/versions/{version}/builds/latest")
    if build.get("channel", "STABLE").upper() != "STABLE":
        return None
    return build["downloads"]["server:default"]["url"]


def fetch_paper(dest, pinned=None):
    candidates = [pinned] if pinned else all_versions(get_json(FILL))
    for version in candidates[:15]:
        try:
            url = latest_build(version)
        except Exception as exc:
            print(f"  {version}: {exc}")
            continue
        if url:
            print(f"Paper {version}: {url}")
            download(url, os.path.join(dest, "server.jar"))
            with open(os.path.join(dest, "paper-version.txt"), "w") as fh:
                fh.write(version + "\n")
            return version
        print(f"  {version}: no stable build yet")
    raise SystemExit("could not find a stable Paper build")


def fetch_plugin(slug, mc_version, plugin_dir):
    q = urllib.parse.quote(json.dumps(["paper"]))
    versions = get_json(f"https://api.modrinth.com/v2/project/{slug}/version?loaders={q}")
    # Prefer a build that lists our exact game version (release, then beta, then alpha);
    # otherwise the newest release. Some plugins only ship new-version support as alphas.
    rank = {"release": 0, "beta": 1, "alpha": 2}
    exact = sorted((v for v in versions if mc_version in v.get("game_versions", [])),
                   key=lambda v: rank.get(v.get("version_type"), 3))
    releases = [v for v in versions if v.get("version_type") == "release"] or versions
    pick = exact[0] if exact else releases[0]
    f = next((f for f in pick["files"] if f.get("primary")), pick["files"][0])
    print(f"plugin {slug} {pick['version_number']}: {f['filename']}")
    download(f["url"], os.path.join(plugin_dir, f["filename"]))


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--plugins")]
    plugins = []
    for a in sys.argv[1:]:
        if a.startswith("--plugins="):
            plugins = [p for p in a.split("=", 1)[1].split(",") if p]
    dest = args[0]
    pinned = args[1] if len(args) > 1 and args[1] else None
    version = fetch_paper(dest, pinned)
    plugin_dir = os.path.join(dest, "plugins")
    os.makedirs(plugin_dir, exist_ok=True)
    for slug in plugins:
        try:
            fetch_plugin(slug, version, plugin_dir)
        except Exception as exc:  # a plugin failure must not block the server
            print(f"WARNING: plugin {slug} failed: {exc}")


if __name__ == "__main__":
    main()
