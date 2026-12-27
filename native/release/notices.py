#!/usr/bin/env python3
"""Writes the third-party licence notices and the CycloneDX SBOM of one build.

    notices.py --target TRIPLE --ort DIR|none --binary FILE --version VERSION --out DIR

It reads what cargo resolved for the target, so it covers what is linked: the crates of the
program, the grammars that only the build script reads but whose code ends up in the program, the
C libraries inside those crates, ONNX Runtime with what it links, and the C and C++ runtimes.
A crate whose licence text cannot be found stops the build.
"""

import argparse
import hashlib
import html
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

NATIVE = Path(__file__).resolve().parent.parent
TEXTS = NATIVE / "release" / "licenses"
LICENCE_FILE = re.compile(r"^(licen[cs]e|copying|notice|copyright|unlicense)", re.IGNORECASE)
# Crates published without their licence file; the texts come from the tag of the same release.
# The objc2 crates name MIT there without its text, which their repository holds since ee9a7ada2.
KEPT = {"rustpython-ruff_": "ruff", "objc2-": "objc2"} | {
    name: name
    for name in (
        "tree-sitter-cpp",
        "tree-sitter-java",
        "tree-sitter-kotlin-ng",
        "tree-sitter-ruby",
        "tree-sitter-typescript",
    )
}


def linked(metadata):
    """Packages reachable over normal dependencies, and the grammars from a build dependency."""
    packages = {p["id"]: p for p in metadata["packages"]}
    nodes = {n["id"]: n for n in metadata["resolve"]["nodes"]}
    root = next(i for i in metadata["workspace_members"] if packages[i]["name"] == "mm-cli")
    seen, queue = set(), [root]
    while queue:
        node = queue.pop()
        if node in seen:
            continue
        seen.add(node)
        for dep in nodes[node]["deps"]:
            kinds = {k["kind"] for k in dep["dep_kinds"]}
            grammar = "build" in kinds and packages[dep["pkg"]]["name"].startswith("tree-sitter-")
            if None in kinds or grammar:
                queue.append(dep["pkg"])
    chosen = [packages[i] for i in seen if packages[i]["source"]]
    return sorted(chosen, key=lambda p: (p["name"], p["version"]))


def texts(package):
    root = Path(package["manifest_path"]).parent
    files = {p for p in root.iterdir() if p.is_file() and LICENCE_FILE.match(p.name)}
    if package.get("license_file"):
        files.add((root / package["license_file"]).resolve())
    # A git dependency lives in a subdirectory of its repository.
    if not files and str(package["source"]).startswith("git+"):
        files = {p for p in root.parent.iterdir() if p.is_file() and LICENCE_FILE.match(p.name)}
    if not files:
        for prefix, name in KEPT.items():
            if package["name"].startswith(prefix):
                files = {TEXTS / name}
    if not files:
        sys.exit(f"no licence text for {package['name']} {package['version']}")
    found = [p.read_text("utf-8", "replace").strip() for p in sorted(files)]
    if not all(found):
        sys.exit(f"an empty licence text for {package['name']} {package['version']}")
    return found


def html_text(path):
    text = re.sub(r"(?s)<(script|style).*?</\1>", "", path.read_text("utf-8"))
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()


def component(name, version, licence, purl, kind="library"):
    return {
        "type": kind,
        "bom-ref": purl,
        "name": name,
        "version": version,
        "licenses": [{"expression": licence}],
        "purl": purl,
    }


def main():
    parser = argparse.ArgumentParser()
    for name in ("target", "ort", "binary", "version", "out"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args()
    out = Path(args.out)

    command = ["cargo", "metadata", "--format-version", "1", "--locked"]
    command += ["--filter-platform", args.target]
    metadata = json.loads(subprocess.check_output(command, cwd=NATIVE))
    packages = linked(metadata)

    # Each text once, under every component that has it.
    sections = {}

    def notice(title, text):
        sections.setdefault(text.replace("\r\n", "\n").strip(), []).append(title)

    components = []
    for package in packages:
        name, version = package["name"], package["version"]
        # `/` is the older spelling of OR.
        licence = re.sub(r"\s*/\s*", " OR ", package["license"] or "NOASSERTION")
        purl = f"pkg:cargo/{name}@{version}"
        if str(package["source"]).startswith("git+"):
            url, _, commit = package["source"][4:].partition("#")
            purl += f"?vcs_url=git%2B{url.split('?')[0]}%40{commit}"
        components.append(component(name, version, licence, purl))
        for text in texts(package):
            notice(f"{name} {version} ({licence})", text)

    by_name = {p["name"]: p for p in packages}
    header = Path(by_name["libsqlite3-sys"]["manifest_path"]).parent / "sqlite3" / "sqlite3.h"
    sqlite = re.search(r'#define SQLITE_VERSION\s+"([^"]+)"', header.read_text("utf-8"))[1]
    components.append(component("sqlite", sqlite, "blessing", f"pkg:generic/sqlite@{sqlite}"))
    notice(f"SQLite {sqlite}", "SQLite is in the public domain: https://sqlite.org/copyright.html")
    csrc = NATIVE / "crates" / "mm-store" / "csrc"
    header = (csrc / "sqlite-vec.h").read_text("utf-8")
    vec = re.search(r'#define SQLITE_VEC_VERSION\s+"v?([^"]+)"', header)[1]
    components.append(
        component("sqlite-vec", vec, "MIT OR Apache-2.0", f"pkg:github/asg017/sqlite-vec@v{vec}")
    )
    notice(f"sqlite-vec {vec} (MIT)", (csrc / "LICENSE-sqlite-vec").read_text("utf-8"))

    if args.ort != "none":
        ort = Path(args.ort)
        version = (ort / "VERSION").read_text().strip()
        components.append(
            component("onnxruntime", version, "MIT", f"pkg:github/microsoft/onnxruntime@v{version}")
        )
        notice(f"ONNX Runtime {version} (MIT)", (ort / "LICENSE").read_text("utf-8"))
        notice(
            f"what ONNX Runtime {version} contains",
            (ort / "ThirdPartyNotices.txt").read_text("utf-8", "replace"),
        )
        for line in (ort / "DEPENDENCIES").read_text().splitlines():
            name, url, sha1 = line.split(";")
            item = {
                "type": "library",
                "bom-ref": f"onnxruntime/{name}",
                "name": name,
                "externalReferences": [
                    {
                        "type": "distribution",
                        "url": url,
                        "hashes": [{"alg": "SHA-1", "content": sha1}],
                    }
                ],
            }
            components.append(item)

    rustc = subprocess.check_output(["rustc", "-vV"], text=True, cwd=NATIVE)
    rust = re.search(r"^release: (.+)$", rustc, re.MULTILINE)[1]
    components.append(
        component("rust-std", rust, "MIT OR Apache-2.0", f"pkg:github/rust-lang/rust@{rust}")
    )
    sysroot = Path(
        subprocess.check_output(["rustc", "--print", "sysroot"], text=True, cwd=NATIVE).strip()
    )
    notice(
        f"the Rust standard library {rust} and what it contains",
        html_text(sysroot / "share" / "doc" / "rust" / "COPYRIGHT-library.html"),
    )
    if args.target.endswith("-musl"):
        components.append(component("musl", "1.2.5", "MIT", "pkg:generic/musl@1.2.5"))
        notice("musl 1.2.5 (MIT)", (TEXTS / "musl").read_text("utf-8"))
        components.append(
            component(
                "libstdc++",
                "14.2.0",
                "GPL-3.0-or-later WITH GCC-exception-3.1",
                "pkg:generic/gcc@14.2.0",
            )
        )
        exception = "libstdc++ and libgcc 14.2.0 (GPL-3.0-or-later WITH GCC-exception-3.1)"
        notice(exception, (TEXTS / "gcc-runtime-exception").read_text("utf-8"))
        notice(exception, (TEXTS / "gpl-3.0").read_text("utf-8"))

    rule = "=" * 80
    body = [
        f"mm {args.version} for {args.target} contains the software below.\n",
        "Every licence text appears once, after the names of what it covers.\n",
    ]
    for text, titles in sorted(sections.items(), key=lambda item: item[1][0].lower()):
        body.append(f"{rule}\n" + "\n".join(dict.fromkeys(titles)) + f"\n{rule}\n\n{text}\n")
    (out / "THIRD-PARTY-NOTICES.txt").write_bytes("\n".join(body).encode())

    digest = hashlib.sha256(Path(args.binary).read_bytes()).hexdigest()
    program = component("mm", args.version, "Apache-2.0", f"pkg:generic/mm@{args.version}")
    program["type"] = "application"
    program["hashes"] = [{"alg": "SHA-256", "content": digest}]
    bom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        # The same program gives the same document.
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, digest)}",
        "version": 1,
        "metadata": {
            "component": program,
            "properties": [{"name": "memtomem:target", "value": args.target}],
        },
        "components": components,
    }
    (out / "sbom.cdx.json").write_bytes((json.dumps(bom, indent=1) + "\n").encode())
    print(f"{len(components)} components, {len(sections)} licence texts")


if __name__ == "__main__":
    main()
