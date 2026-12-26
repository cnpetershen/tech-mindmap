#!/usr/bin/env python3
"""Merge split mindmap JSON shards and embed the result into mindcanvas.html.

This script can resolve a shard folder (``index.mindmap.json`` plus ``$ref`` /
``$refDir`` children) into one canonical merged JSON file and inject the same
document into the ``<script type="application/json" id="mindcanvas-data">``
block of ``mindcanvas.html`` so the single HTML file stays self-contained.

Reference semantics (kept in sync with ``assembleFolder`` in mindcanvas.html):
  * ``{"$ref": "sections/a.json"}`` – mount that file's node in place.  Any
    other keys next to ``$ref`` (except ``$refDir`` and undefined values)
    override fields of the mounted node.  Relative paths resolve against the
    directory of the file that contains the reference.
  * ``{"$refDir": "papers"}`` – mount every direct ``*.json`` file in that
    folder, sorted by each file's ``order`` field (stable for ties).
  * References nested inside mounted files are resolved relative to the file
    they appear in.  Cycles, missing files and broken JSON abort the build.

Usage:
    python tools/build.py            # merge + inject
    python tools/build.py --check    # verify merged JSON and HTML are up to date
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SRC = ROOT / "tech-mindmap.mindmap.json"
DEFAULT_OUT = ROOT / "tech-mindmap.mindmap.json"
DEFAULT_HTML = ROOT / "mindcanvas.html"
DATA_RE = re.compile(
    r'(<script type="application/json" id="mindcanvas-data">)([\s\S]*?)(</script>)'
)
RESERVED = ("$ref", "$refDir")


class BuildError(Exception):
    pass


def norm_path(p: str) -> str:
    parts: list[str] = []
    for seg in str(p).replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


def resolve_rel(base_rel: str, target: str) -> str:
    base_dir = base_rel.rsplit("/", 1)[0] if "/" in base_rel else ""
    joined = f"{base_dir}/{target}" if base_dir else target
    return norm_path(joined)


class Merger:
    def __init__(self, src: Path) -> None:
        self.root_dir = src.parent
        self.index_rel = self.rel(src)
        self.json_cache: dict[str, Any] = {}

    def rel(self, path: Path) -> str:
        return norm_path(path.resolve().relative_to(self.root_dir.resolve()).as_posix())

    def list_json(self) -> list[str]:
        return sorted(p.relative_to(self.root_dir).as_posix() for p in self.root_dir.rglob("*.json"))

    def load_json(self, rel_path: str) -> Any:
        rel_path = norm_path(rel_path)
        if rel_path in self.json_cache:
            return self.json_cache[rel_path]
        path = self.root_dir / rel_path
        if not path.is_file():
            raise BuildError(f"missing referenced file: {rel_path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise BuildError(f"invalid JSON in {rel_path}: {exc}") from exc
        self.json_cache[rel_path] = data
        return data

    def mount_file(self, rel_path: str, overrides: dict[str, Any] | None, stack: tuple[str, ...]) -> dict[str, Any]:
        rel_path = norm_path(rel_path)
        if rel_path in stack:
            chain = " -> ".join((*stack, rel_path))
            raise BuildError(f"circular $ref: {chain}")
        raw = self.load_json(rel_path)
        node = raw.get("root") if isinstance(raw, dict) and isinstance(raw.get("root"), dict) else raw
        if not isinstance(node, dict):
            raise BuildError(f"referenced file is not a node object: {rel_path}")
        # Deep copy so overrides and child expansion never mutate cached JSON.
        cloned: dict[str, Any] = json.loads(json.dumps(node, ensure_ascii=False))
        if overrides:
            for key, value in overrides.items():
                if key not in RESERVED and value is not None:
                    cloned[key] = json.loads(json.dumps(value, ensure_ascii=False))
        self.expand_node(cloned, rel_path, (*stack, rel_path))
        return cloned

    def mount_dir(self, base_rel: str, dir_ref: str, stack: tuple[str, ...]) -> list[dict[str, Any]]:
        dir_path = norm_path(dir_ref)
        prefix = f"{dir_path}/" if dir_path else ""
        all_rel = self.list_json()
        matched = [p for p in all_rel if p.startswith(prefix) and "/" not in p[len(prefix):]]
        if not matched:
            raise BuildError(f"$refDir matched no JSON files: {dir_ref} (from {base_rel})")
        items: list[tuple[float, str, dict[str, Any]]] = []
        for idx, rel_path in enumerate(matched):
            raw = self.load_json(rel_path)
            node = raw.get("root") if isinstance(raw, dict) and isinstance(raw.get("root"), dict) else raw
            order = node.get("order", 1e9) if isinstance(node, dict) else 1e9
            try:
                order_val = float(order)
            except (TypeError, ValueError):
                order_val = 1e9
            items.append((order_val, rel_path, self.mount_file(rel_path, None, stack)))
        # sorted() is stable, so ties keep the alphabetical file order.
        items.sort(key=lambda t: t[0])
        return [t[2] for t in items]

    def expand_node(self, node: dict[str, Any], current_rel: str, stack: tuple[str, ...]) -> None:
        children = node.get("children")
        if not isinstance(children, list):
            return
        expanded: list[Any] = []
        for child in children:
            if not isinstance(child, dict):
                expanded.append(child)
                continue
            if isinstance(child.get("$ref"), str):
                target = norm_path(child["$ref"])
                # Root-relative first (runtime behaviour), then relative to the referencing shard.
                if not (self.root_dir / target).is_file():
                    target = resolve_rel(current_rel, child["$ref"])
                expanded.append(self.mount_file(target, child, stack))
            elif isinstance(child.get("$refDir"), str):
                expanded.extend(self.mount_dir(current_rel, child["$refDir"], stack))
            else:
                self.expand_node(child, current_rel, stack)
                expanded.append(child)
        node["children"] = expanded

    def merge(self) -> dict[str, Any]:
        index_rel = self.index_rel
        index = self.load_json(index_rel)
        if not isinstance(index, dict) or not isinstance(index.get("root"), dict):
            raise BuildError("index shard must be an object with a root node")
        doc: dict[str, Any] = json.loads(json.dumps(index, ensure_ascii=False))
        self.expand_node(doc["root"], index_rel, (index_rel,))
        leftovers = find_refs(doc)
        if leftovers:
            raise BuildError(f"unresolved references remain: {leftovers[:3]}")
        return doc


def find_refs(node: Any, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in RESERVED:
                hits.append(f"{path}.{key}")
            else:
                hits.extend(find_refs(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            hits.extend(find_refs(value, f"{path}[{i}]"))
    return hits


def merge_source(src: Path) -> tuple[dict[str, Any], str, str]:
    """Return (doc, merged_json_with_newline, merged_json_compact)."""
    # The entry file must be index.mindmap.json so relative refs use its folder.
    doc = Merger(src).merge()
    pretty = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    return doc, pretty, pretty.rstrip("\n")


def inject_html(html: str, compact_json: str) -> str:
    matches = list(DATA_RE.finditer(html))
    if not matches:
        raise BuildError('HTML is missing <script type="application/json" id="mindcanvas-data">')
    # Escape "</" so the JSON payload can never terminate its script element.
    payload = compact_json.replace("</", "<\\/")
    m = matches[0]
    return html[: m.start(2)] + payload + html[m.end(2):]


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge split mindmap shards and embed them into mindcanvas.html")
    parser.add_argument("--src", default=str(DEFAULT_SRC), help="entry shard (index.mindmap.json)")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="merged JSON output path")
    parser.add_argument("--html", default=str(DEFAULT_HTML), help="single-file HTML runtime")
    parser.add_argument("--check", action="store_true", help="verify outputs are up to date without writing")
    args = parser.parse_args()

    src, out_path, html_path = Path(args.src), Path(args.out), Path(args.html)
    try:
        _doc, merged, compact = merge_source(src)
        html_old = html_path.read_text(encoding="utf-8")
        html_new = inject_html(html_old, compact)
        out_old = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
    except BuildError as exc:
        print(f"build error: {exc}", file=sys.stderr)
        return 1

    if args.check:
        ok = True
        if out_old != merged:
            print(f"{out_path.name} is out of date. Run: python tools/build.py")
            ok = False
        else:
            print(f"merged JSON OK ({len(merged.encode('utf-8')):,} bytes)")
        if html_old != html_new:
            print(f"embedded data in {html_path.name} is out of date. Run: python tools/build.py")
            ok = False
        else:
            print(f"embedded JSON OK ({len(compact.encode('utf-8')):,} bytes)")
        return 0 if ok else 1

    changed = False
    if out_old != merged:
        out_path.write_text(merged, encoding="utf-8", newline="\n")
        print(f"wrote {out_path.name} ({len(merged.encode('utf-8')):,} bytes)")
        changed = True
    if html_old != html_new:
        html_path.write_text(html_new, encoding="utf-8", newline="\n")
        print(f"embedded data into {html_path.name} ({len(compact.encode('utf-8')):,} bytes)")
        changed = True
    if not changed:
        print("merged JSON and embedded HTML data already up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
