#!/usr/bin/env python3
"""Build the Phase A test plugin under a distinct identity.

The Desktop refuses a second plugin with an existing id (`duplicate id …`), so
the test build must be a different plugin as far as the app is concerned: its
own id, its own contribution ids, its own backend namespace. Nothing here edits
the installed release; it reads the current tree and writes a copy.

    python3 scripts/build-test-plugin.py --out /path/to/spendsense-test

The backend namespace follows the plugin id (``ctx.rest`` -> `/api/plugins/<id>`),
so the API is mounted under the test name wherever this copy is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SOURCE_ID = "spendsense"
TEST_ID = "spendsense-test"
TEST_VERSION = "0.6.12-test.1"

#: Local contribution ids. The host namespaces them as `<pluginId>:<id>` anyway,
#: but distinct local ids keep a stray log line unambiguous.
CONTRIBUTIONS = ("pane", "chip", "page", "nav")

#: Identity that the *user* sees and the app routes on. The id alone is not
#: enough: `contributedRoutes()` resolves a path with `.find()`, first match
#: wins, so two plugins claiming `/spendsense` means the production page keeps
#: the route and the test page is unreachable — and the production page then
#: calls its own namespace against the test backend and gets 404. Name, route,
#: page title, nav label and pane title must all differ.
IDENTITY = (
    ("name: 'SpendSense',", "name: 'SpendSense (test)',"),
    ("title: 'SpendSense',", "title: 'SpendSense (test)',"),
    ("label: 'SpendSense',", "label: 'SpendSense (test)',"),
    ("title: 'SpendSense',", "title: 'SpendSense (test)',"),
)

COPY = ("plugin.yaml", "__init__.py", "dashboard", "desktop", "wolfmark_ledger", "catalogue",
        "NOTICE", "LICENSE", "licenses", "BRANDING.md", "assets", "README.md")
LICENSE_FILES = ("LICENSE", "NOTICE", "licenses/Apache-2.0.txt")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="output plugin directory")
    parser.add_argument("--source-id", default=SOURCE_ID)
    parser.add_argument("--test-id", default=TEST_ID)
    args = parser.parse_args()

    # Both production identities are reserved: a test build must never claim
    # the current namespace or the retained pre-unification one (its erase
    # path would otherwise reach production legacy data). Names ending in
    # "-legacy" are reserved too: each build's compatibility namespace is
    # "<test-id>-legacy", so no accepted primary id may equal another
    # build's compatibility namespace (cross-build erase would delete the
    # other build's store when both share a profile).
    reserved = {SOURCE_ID, "spend-sense"}
    if (args.test_id == args.source_id or args.test_id in reserved
            or args.test_id.endswith("-legacy")
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", args.test_id)):
        raise SystemExit("Test identity must be a distinct safe plugin name.")
    out = Path(args.out).resolve()
    if out == ROOT or ROOT in out.parents:
        raise SystemExit("Output must be outside the source tree.")
    missing_licensing = [name for name in LICENSE_FILES if not (ROOT / name).is_file()]
    if missing_licensing:
        raise SystemExit("Required licensing material is missing: " + ", ".join(missing_licensing))
    if out.exists():
        raise SystemExit("Output already exists; choose a new empty destination.")
    out.mkdir(parents=True)

    for name in COPY:
        src = ROOT / name
        if src.is_dir():
            shutil.copytree(src, out / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(src, out / name)

    report: list[dict] = []

    # 1. the plugin identity itself
    plugin = out / "desktop" / "plugin.js"
    source = plugin.read_text(encoding="utf-8")
    declaration = f"const ID = '{args.source_id}'"
    if declaration not in source:
        raise SystemExit(f"plugin.js does not declare {declaration!r}; refusing to guess")
    source = source.replace(declaration, f"const ID = '{args.test_id}'", 1)

    # 2. contribution identities
    for local in CONTRIBUTIONS:
        before = f"id: '{local}'"
        after = f"id: '{local}-test'"
        count = source.count(before)
        if count:
            source = source.replace(before, after)
            report.append({"file": "desktop/plugin.js", "change": f"{before} -> {after}", "count": count})

    report.insert(0, {"file": "desktop/plugin.js", "change": f"ID {args.source_id} -> {args.test_id}", "count": 1})

    declaration = re.search(r"^const PLUGIN_VERSION = '([^']+)'", source, re.M)
    if not declaration or source.count(declaration.group(0)) != 1:
        raise SystemExit("Desktop version declaration is missing or ambiguous")
    source = source.replace(declaration.group(0), f"const PLUGIN_VERSION = '{TEST_VERSION}'", 1)

    # 2b. the route the app resolves follows --test-id, so two builds with
    # different ids never claim the same path (first match wins in
    # contributedRoutes(), stranding the other page).
    test_route = f"/{args.test_id}"
    route_before = "const LEDGER_ROUTE = '/spendsense'"
    if source.count(route_before) != 1:
        raise SystemExit(f"expected 1 occurrence of {route_before!r} in plugin.js")
    source = source.replace(route_before, f"const LEDGER_ROUTE = '{test_route}'", 1)
    report.append({"file": "desktop/plugin.js",
                   "change": f"{route_before} -> const LEDGER_ROUTE = '{test_route}'", "count": 1})

    # 2b-bis. compatibility constants must not point a test build at the
    # production legacy route/storage: scope both to the test identity.
    legacy_route_before = "const LEGACY_LEDGER_ROUTE = '/spend-sense'"
    legacy_route_after = f"const LEGACY_LEDGER_ROUTE = '{test_route}-legacy'"
    if source.count(legacy_route_before) != 1:
        raise SystemExit(f"expected 1 occurrence of {legacy_route_before!r} in plugin.js")
    source = source.replace(legacy_route_before, legacy_route_after, 1)
    report.append({"file": "desktop/plugin.js",
                   "change": f"{legacy_route_before} -> {legacy_route_after}", "count": 1})
    legacy_storage_before = "const LEGACY_STORAGE_ID = 'spend-sense'"
    legacy_storage_after = f"const LEGACY_STORAGE_ID = '{args.test_id}-legacy'"
    if source.count(legacy_storage_before) != 1:
        raise SystemExit(f"expected 1 occurrence of {legacy_storage_before!r} in plugin.js")
    source = source.replace(legacy_storage_before, legacy_storage_after, 1)
    report.append({"file": "desktop/plugin.js",
                   "change": f"{legacy_storage_before} -> {legacy_storage_after}", "count": 1})

    # 2c. the identity the user reads
    for index, (before, after) in enumerate(IDENTITY):
        count = source.count(before)
        expected = 2 if index == 1 else 1
        if count != expected:
            raise SystemExit(f"expected {expected} occurrence(s) of {before!r} in plugin.js, found {count}")
        source = source.replace(before, after, 1)
        report.append({"file": "desktop/plugin.js", "change": f"{before} -> {after}", "count": 1})

    plugin.write_text(source, encoding="utf-8")

    # 3. the package name the host reads
    manifest_path = out / "dashboard" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["name"] = args.test_id
    manifest["label"] = "SpendSense (test)"
    manifest["version"] = TEST_VERSION
    manifest["description"] = ("Phase A test build — isolated backend, synthetic data. "
                               "Not the installed release.")
    tab = manifest.get("tab")
    if not isinstance(tab, dict) or tab.get("path") != "/spendsense":
        raise SystemExit("dashboard manifest does not declare the expected production tab route")
    tab["path"] = test_route
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    report.append({"file": "dashboard/manifest.json", "change": f"name -> {args.test_id}, version -> {TEST_VERSION}, tab path -> {tab['path']}", "count": 1})

    # 4. the agent-facing manifest
    yaml_path = out / "plugin.yaml"
    lines = yaml_path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("name:"):
            lines[index] = f"name: {args.test_id}"
        elif line.startswith("version:"):
            lines[index] = f'version: "{TEST_VERSION}"'
        elif line.startswith("description:"):
            lines[index] = ('description: "Phase A test build of SpendSense — '
                            'isolated backend, synthetic data, not the installed release."')
    yaml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report.append({"file": "plugin.yaml", "change": f"name -> {args.test_id}, version -> {TEST_VERSION}", "count": 1})

    # Namespace every copied backend store as well as the Desktop and routes.
    # Refuse to produce a misleading build if the source layout has changed.
    # news.py counts 3: the two storage paths plus the feed host, which the
    # test build deliberately repoints at its own (non-live) host name.
    for relative, expected in (("wolfmark_ledger/store.py", 4),
                               ("wolfmark_ledger/membership_store.py", 2),
                               ("wolfmark_ledger/billing.py", 2),
                               ("wolfmark_ledger/news.py", 3)):
        target = out / relative
        content = target.read_text(encoding="utf-8")
        count = content.count(args.source_id)
        if count != expected:
            raise SystemExit(f"unexpected storage identity count in {relative}: {count}")
        target.write_text(content.replace(args.source_id, args.test_id), encoding="utf-8")
        report.append({"file": relative, "change": "isolate backend storage", "count": count})

    # The retained legacy namespace must also be test-scoped: erase_ledger
    # targets it, so a test build must never point it at production data.
    store_path = out / "wolfmark_ledger" / "store.py"
    store_source = store_path.read_text(encoding="utf-8")
    legacy_before = 'LEGACY_PLUGIN_NAME = "spend-sense"'
    legacy_after = f'LEGACY_PLUGIN_NAME = "{args.test_id}-legacy"'
    if store_source.count(legacy_before) != 1:
        raise SystemExit("store.py legacy namespace declaration missing or ambiguous")
    store_path.write_text(store_source.replace(legacy_before, legacy_after, 1), encoding="utf-8")
    report.append({"file": "wolfmark_ledger/store.py",
                   "change": f"{legacy_before} -> {legacy_after}", "count": 1})

    web_entry = out / "dashboard" / "entry.js"
    web_source = web_entry.read_text(encoding="utf-8")
    registration = f"registry.register('{args.source_id}'"
    if web_source.count(registration) != 1:
        raise SystemExit("dashboard registration identity missing or ambiguous")
    web_entry.write_text(web_source.replace(registration, f"registry.register('{args.test_id}'", 1), encoding="utf-8")

    # 5. the API announces which build it is
    api = out / "dashboard" / "plugin_api.py"
    api_source = api.read_text(encoding="utf-8")
    version = re.search(r'^VERSION = "([^"]+)"', api_source, re.M)
    if not version or api_source.count(version.group(0)) != 1:
        raise SystemExit("plugin_api.py VERSION is missing or ambiguous")
    api.write_text(api_source.replace(version.group(0), f'VERSION = "{TEST_VERSION}"', 1),
                   encoding="utf-8")
    report.append({"file": "dashboard/plugin_api.py", "change": f"VERSION -> {TEST_VERSION}", "count": 1})

    # 6. prove the identity actually changed and nothing else claims it
    final = plugin.read_text(encoding="utf-8")
    if f"const ID = '{args.test_id}'" not in final:
        raise SystemExit("the id rewrite did not take")
    if f"const ID = '{args.source_id}'" in final:
        raise SystemExit("the original id is still present")

    print(f"test plugin: {out}")
    for row in report:
        print(f"  {row['file']:<28} {row['change']} x{row['count']}")
    print(f"  desktop/plugin.js sha256    {sha(plugin)}")
    print(f"  dashboard/plugin_api.py     {sha(api)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
