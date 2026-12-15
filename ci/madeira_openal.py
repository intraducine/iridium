"""Build and audit Madeira's pinned OpenAL Soft Windows overlay."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

import madeira_components

URL = 'https://github.com/kcat/openal-soft.git'
TAG = '1.24.3'
REVISION = 'dc7d7054a5b4f3bec1dc23a42fd616a0847af948'
FILES = (
    'openal/arm64ec-windows/OpenAL32.dll',
    'openal/i386-windows/OpenAL32.dll',
    'licenses/OpenAL-Soft-LGPL-2.txt',
    'licenses/OpenAL-Soft-pffft.txt',
    'licenses/OpenAL-Soft-BSD-3-Clause.txt',
    'licenses/OpenAL-Soft-HRTF-KEMAR.txt',
)


def source_path(upstream):
    return upstream / 'toolchains/openal-soft-iridium'


def recipe_path(upstream):
    return upstream / 'build/openal-soft/build.sh'


def input_key(upstream, sdk):
    recipes = [Path(__file__), recipe_path(upstream), *sorted(recipe_path(upstream).parent.glob('patches/*.patch'))]
    return hashlib.sha256(json.dumps([REVISION, sdk, [digest(path) for path in recipes]]).encode()).hexdigest()


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def receipt_path(upstream):
    return upstream / '.build/iridium-openal.json'


def component_files(upstream, bundle):
    contract = madeira_components.contract(upstream)
    directory = bundle / 'openal'
    actual = {p.relative_to(bundle).as_posix() for p in directory.rglob('*') if p.is_file() or p.is_symlink()}
    if actual != {name for name in FILES if name.startswith('openal/')}:
        raise ValueError('Missing or unexpected Madeira OpenAL binaries')
    files = {}
    for name in FILES:
        data = contract.read_regular(bundle, name)
        contract.check_binary(name.removeprefix('openal/'), data)
        files[name] = hashlib.sha256(data).hexdigest()
    return files


def verify(upstream, bundle, sdk):
    receipt = json.loads(receipt_path(upstream).read_text())
    expected = dict(schema=1, revision=REVISION, key=input_key(upstream, sdk),
                    files=component_files(upstream, bundle))
    if receipt != expected:
        raise ValueError('Madeira OpenAL revision, compiler inputs or bundled files differ')
    return expected


def build(upstream, sdk):
    bundle = upstream / 'app/Madeira'
    try:
        verify(upstream, bundle, sdk)
        return
    except (OSError, ValueError):
        pass
    source = source_path(upstream)
    source.parent.mkdir(parents=True, exist_ok=True)
    if not (source / '.git').exists():
        subprocess.run(['git', 'clone', '--depth', '1', '--branch', TAG, URL, source], check=True)
    revision = subprocess.check_output(['git', '-C', source, 'rev-parse', 'HEAD'], text=True).strip()
    if revision != REVISION:
        raise ValueError('Unexpected OpenAL Soft source revision')
    script = recipe_path(upstream).read_text()
    # Use the verified checkout and patch a private source copy. The original
    # recipe fetches tags and resets its source worktree on every build.
    start = script.index('if [ ! -d "$OAL_SRC/.git" ];')
    end = script.index('for p in "$BUILD_DIR"/patches/*.patch;', start)
    script = script[:start] + script[end:]
    root = 'BUILD_DIR="$(cd "$(dirname "$0")" && pwd)"'
    if script.count(root) != 1:
        raise ValueError('Madeira OpenAL build recipe root changed')
    script = script.replace(root, 'BUILD_DIR=' + shlex.quote(str(recipe_path(upstream).parent)))
    stamp = receipt_path(upstream)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stamp.parent, prefix='openal-') as folder:
        work = Path(folder)
        private_source = work / 'source'
        subprocess.run(['git', 'clone', '-q', '--shared', source, private_source], check=True)
        staged = work / 'app'
        (staged / 'licenses').mkdir(parents=True)
        env = dict(os.environ, OAL_SRC=str(private_source), OAL_WORK=str(work / 'build'),
                   DEST=str(staged / 'openal'), LIC_DEST=str(staged / 'licenses'),
                   LLVM_MINGW=str(upstream / 'toolchains/llvm-mingw-20260421-ucrt-macos-universal'))
        subprocess.run(['bash', '-c', script], env=env, cwd=upstream, check=True)
        files = component_files(upstream, staged)
        for name in files:
            target = bundle / name
            target.parent.mkdir(parents=True, exist_ok=True)
            (staged / name).replace(target)
        staged_receipt = work / 'receipt.json'
        record = dict(schema=1, revision=REVISION, key=input_key(upstream, sdk), files=files)
        staged_receipt.write_text(json.dumps(record, sort_keys=True, indent=2) + '\n')
        staged_receipt.replace(stamp)
    verify(upstream, bundle, sdk)
