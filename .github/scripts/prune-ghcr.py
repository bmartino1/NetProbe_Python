#!/usr/bin/env python3
"""Prune only recognized automated builds after 365 days; fail closed."""
import datetime as dt
import json
import os
import re
import subprocess

UTC = dt.timezone.utc
cutoff = dt.datetime.now(UTC) - dt.timedelta(days=365)
repo = os.environ["GITHUB_REPOSITORY"]
owner, name = repo.split("/")
image = os.environ["IMAGE"]
endpoint = f"/users/{owner}/packages/container/{name.lower()}/versions"
stamp = r"\d{4}\.\d{2}\.\d{2}-\d{6}Z-r\d+-a\d+"
managed = re.compile(rf"(?:dev-|rolling-)?{stamp}(?:-amd64|-arm64)?|\d{{4}}\.\d{{2}}|rolling")
digest_re = re.compile(r"sha256:[0-9a-f]{64}")

def run(*args):
    return subprocess.check_output(args, text=True)

def api(*args):
    return run("gh", "api", *args)

def age(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))

def tags(version):
    return version["metadata"]["container"]["tags"]

pages = json.loads(api("--paginate", "--slurp", endpoint + "?per_page=100"))
versions = [v for page in pages for v in page]
if not versions:
    raise SystemExit("No versions returned; skipping cleanup")
if any(not digest_re.fullmatch(v["name"]) for v in versions):
    raise SystemExit("Unexpected package version name; skipping cleanup")
if not all(isinstance(tags(v), list) for v in versions):
    raise SystemExit("Unexpected package metadata; skipping cleanup")

candidates = {
    v["name"]: v for v in versions
    if tags(v) and all(managed.fullmatch(t) for t in tags(v))
    and age(v["created_at"]) < cutoff
    and age(v["updated_at"]) < cutoff
}
protected = set()
for alias in ("latest", "dev"):
    found = [v for v in versions if alias in tags(v)]
    if len(found) != 1:
        raise SystemExit(f"Cannot verify {alias}; skipping cleanup")
    protected.add(found[0]["name"])

# Untagged and unknown versions are preserved. Inspect every retained
# manifest to protect children, including nested indexes and shared images.
by_digest = {v["name"]: v for v in versions}
manifests = {}
def children(digest):
    if digest not in manifests:
        data = json.loads(run("docker", "buildx", "imagetools", "inspect",
                              "--raw", f"{image}@{digest}"))
        if "manifests" in data:
            children = [m["digest"] for m in data["manifests"]]
            if any(not digest_re.fullmatch(d) for d in children):
                raise ValueError("Unexpected manifest child")
            manifests[digest] = children
        elif "config" in data and "layers" in data:
            manifests[digest] = []
        else:
            raise ValueError("Unknown manifest format; aborting cleanup")
    return manifests[digest]

def protect(digest):
    if digest in protected:
        return
    protected.add(digest)
    for child in children(digest):
        protect(child)

protected.clear()
for digest in by_digest.keys() - candidates.keys():
    protect(digest)

# Inspect all candidates before any deletion. Delete parents before children.
remaining = set(candidates) - protected
for digest in remaining:
    children(digest)
while remaining:
    referenced = {child for d in remaining for child in children(d)}
    roots = sorted(remaining - referenced)
    if not roots:
        raise RuntimeError("Manifest dependency cycle; aborting")
    for digest in roots:
        v = candidates[digest]
        # Recheck mutable tags and timestamps immediately before deletion.
        live = json.loads(api(f"{endpoint}/{v['id']}"))
        if (live["name"] != digest or not tags(live)
                or not all(managed.fullmatch(t) for t in tags(live))
                or age(live["created_at"]) >= cutoff
                or age(live["updated_at"]) >= cutoff):
            raise RuntimeError("Version changed during cleanup; aborting")
        print(f"Deleting expired automated version {digest}: {tags(live)}", flush=True)
        api("--method", "DELETE", f"{endpoint}/{v['id']}")
        remaining.remove(digest)

# Only old releases created with this workflow's exact naming convention.
# Keep their source Git tags and manually authored releases untouched.
release_pages = json.loads(api("--paginate", "--slurp", f"/repos/{repo}/releases?per_page=100"))
for release in (r for page in release_pages for r in page):
    tag = release["tag_name"]
    if (re.fullmatch(rf"(?:build|rolling)-{stamp}", tag)
            and release.get("published_at")
            and age(release["published_at"]) < cutoff
            and (release.get("body") or "").startswith(("Automated GHCR staging build:", "Monthly maintenance build:"))):
        print(f"Deleting expired automated release {tag}", flush=True)
        api("--method", "DELETE", f"/repos/{repo}/releases/{release['id']}")
print("Retention maintenance complete.")
