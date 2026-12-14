#!/usr/bin/env python3
"""Check common private-data patterns; prints paths and categories, never values."""
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import os
import re
import sys
import subprocess
import hashlib
import json

ROOT = Path(__file__).resolve().parent
PATTERNS = {
    "private key": rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    "access token": rb"\b(?:ghp_|github_pat_|AKIA)[A-Za-z0-9_]{16,}\b",
    "device identifier": rb"\b00008[0-9A-Fa-f]{3}-[0-9A-Fa-f]{16}\b",
    "configured signing team": rb"(?m)^\s*DEVELOPMENT_TEAM\s*:\s*[A-Z0-9]{10}\s*$",
}
MARKERS = {
    "private key": (b"private key-----",),
    "access token": (b"ghp_", b"github_pat_", b"akia"),
    "device identifier": (b"00008",),
    "configured signing team": (b"development_team",),
}
# Pass private identifiers as arguments for a targeted local scan. Do not commit them.
for index, value in enumerate(sys.argv[1:]):
    PATTERNS[f"private identifier {index + 1}"] = re.escape(value.encode())
# This published archive includes GnuTLS's RSA self-test fixture. The key matches
# gnutls-3.8.9/lib/crypto-selftests-pk.c in the supplied source tarball. Any changed
# archive still fails this check; no maintainer key or other pattern is exempt.
PUBLIC_SELF_TEST = {
    'vendor/Madeira/app/Madeira/libgnutls.a': {
        '1d514008193616c017131714e74b585d8e09753c3681875a128db93cd2abaf7b',
        # Local source rebuild: all 11 PEM blocks exactly match the same public
        # gnutls-3.8.9/lib/crypto-selftests-pk.c fixture; no other patterns bypass.
        '687032df65f8aca7da181b8667de33df20dd94ebdeb55a2652a7e941c85c1e88',
        # Reused producer cache: its 11 complete PEM blocks exactly match the
        # pinned upstream archive's self-test block multiset, byte for byte.
        'cbcc2d7a0a6e9aa9b1a78013f00f9ff9ffe7102bf3074106511f2a07908a30e9',
        # Xcode 27.1 rebuild: every complete PEM block is byte-identical
        # to the pinned public crypto-selftests-pk.c source fixture.
        '791f856b68f4f5d8af72f2198712cec7b5d7e7ee4e90658a1f76f23cb16a8e17',
        # Isolated Xcode 27.1 rebuilds: all 12 complete key blocks match the
        # pinned public source, including the 11 headers this scanner matches.
        '25b616afd4774c41736160d3b32baef64fc7576ae7324ac78c4f93abdd68041a',
        'de7c32a4a193a0ce333f8edf8abe94e9b2a15a8bb8a666a4d09afef65749a586',
        # Xcode 27.2 build: all complete PEM blocks match the pinned public archive.
        '23788ad34f613f1e2d3556a99c7b6c4a61809981255ff2eecda36e3b7b6d72d0',
    },
}
# Only reviewed public upstream bytes may bypass the signing-file suffix check.
# The source collector omits these files; other privacy patterns still apply.
PUBLIC_SIGNING_FIXTURES = json.loads((ROOT / 'ci/public-signing-fixtures.json').read_text())
key_manifest = ROOT / 'ci/public-key-source-fixtures.json'
PUBLIC_KEY_SOURCES = json.loads(key_manifest.read_text()) if key_manifest.exists() else {}
unused_manifest = ROOT / 'ci/public-unused-archives.json'
PUBLIC_UNUSED_ARCHIVES = json.loads(unused_manifest.read_text()) if unused_manifest.exists() else {}
def source_files(root):
    if (root / '.git').exists():
        result = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'])
        for name in set(result.decode().split('\0')) - {''}:
            path = root / name
            if path.is_dir() and (path / '.git').exists(): yield from source_files(path)
            elif path.is_file(): yield path
    else:
        yield from root.rglob('*')
    if root == ROOT / 'vendor/Madeira':
        sys.path.insert(0, str(ROOT / 'ci'))
        import madeira_archive
        if madeira_archive.ARCHIVE and madeira_archive.archive_path(root).exists():
            files, _ = madeira_archive.file_modes(root)
            for name in files:
                yield root / name

def scan(path):
    relative = path.relative_to(ROOT)
    name = relative.as_posix()
    findings = []
    data = path.read_bytes()
    folded = data.lower()
    if path.stat().st_size >= 50 * 1024 * 1024:
        unused = PUBLIC_UNUSED_ARCHIVES.get(name)
        if not unused or path.is_symlink() or unused.get('sha256') != hashlib.sha256(data).hexdigest():
            findings.append("large file; use release assets")
    if any(part.endswith((".app", ".xcarchive")) or part in {"_CodeSignature", "xcuserdata"} for part in relative.parts):
        findings.append("generated app or personal metadata")
    if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
        findings.append("LFS pointer")
    for category, pattern in PATTERNS.items():
        # Most upstream files have no candidate. Avoid four full regex scans.
        if category in MARKERS and not any(marker in folded for marker in MARKERS[category]):
            continue
        if re.search(pattern, data, re.IGNORECASE):
            if category == 'private key' and hashlib.sha256(data).hexdigest() in PUBLIC_SELF_TEST.get(str(relative), set()):
                continue
            if (category == 'private key' and not path.is_symlink()
                    and PUBLIC_KEY_SOURCES.get(name, {}).get('sha256') == hashlib.sha256(data).hexdigest()):
                continue
            findings.append(category)
    if path.suffix.lower() in {".p12", ".pfx", ".mobileprovision", ".provisionprofile"}:
        fixture = PUBLIC_SIGNING_FIXTURES.get(name, {})
        if path.is_symlink() or fixture.get('sha256') != hashlib.sha256(data).hexdigest():
            findings.append("signing material")
    return [(relative, category) for category in findings]


if __name__ == '__main__':
    script = Path(__file__).resolve()
    paths = (path for path in source_files(ROOT)
             if path != script and ".git" not in path.relative_to(ROOT).parts and path.is_file())
    with ProcessPoolExecutor(max_workers=min(os.cpu_count() or 1, 8)) as workers:
        findings = sorted(finding for batch in workers.map(scan, paths, chunksize=128) for finding in batch)
    for path, category in findings:
        print(f"{path}: {category}")
    print(f"Privacy scan: {len(findings)} finding(s)")
    sys.exit(bool(findings))
