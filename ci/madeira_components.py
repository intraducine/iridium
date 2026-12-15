"""Build pinned Madeira runtime modules with receipts, without duplicate binary caches."""
import hashlib
import importlib.util
import inspect
import json
import os
import re
from pathlib import Path
import shutil
import shlex
import subprocess
import tempfile

import madeira_archive

EXTRA = ('windows', 'moltenvk', 'zink', 'mesa-d3d12', 'vulkan-pe', 'kosmickrisp')

# Wine 11.22 builds these modules for i386 only. The pinned Madeira farm
# supplies x64 builds for its ARM64EC runtime.
NIGHTLY_ARM64EC_X64_DLLS = (
    'crtdll.dll', 'd3d8.dll', 'd3dim.dll', 'd3dim700.dll', 'dmband.dll',
    'dmcompos.dll', 'dmime.dll', 'dmscript.dll', 'dmstyle.dll', 'dplay.dll',
    'dplayx.dll', 'dpwsockx.dll', 'msvcp70.dll', 'msvcp71.dll', 'msvcr70.dll',
    'msvcr71.dll', 'msvcrt20.dll', 'msvcrt40.dll', 'olepro32.dll',
)



def contract(upstream):
    spec = importlib.util.spec_from_file_location('madeira_component_contract', upstream / 'tools/build/runtime-components.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if 'windows' in module.CONTRACT:
        module.CONTRACT['windows']['inputs'].append('build/gog-galaxy-service/**')
        if madeira_archive.required(upstream):
            module.CONTRACT['windows']['prebuilt'].extend('arm64ec-windows/' + name for name in NIGHTLY_ARM64EC_X64_DLLS)
        upstream_key = module.input_key

        def input_key(name, sdk):
            key = upstream_key(name, sdk)
            if name == 'windows':
                from madeira_windows_recipes import windows_symbol_recipe

                key = hashlib.sha256(key.encode() + windows_symbol_recipe()).hexdigest()
            if madeira_archive.required(upstream):
                from madeira_windows_recipes import (build_recipe, nightly_kosmickrisp_mesa,
                                                      stage_nightly_graphics_recipe, stage_nightly_windows_recipes)

                key = hashlib.sha256(key.encode() + madeira_archive.ARCHIVE['sha256'].encode()
                                     + inspect.getsource(build_recipe).encode()
                                     + inspect.getsource(stage_nightly_windows_recipes).encode()).hexdigest()
                if name in ('zink', 'kosmickrisp'):
                    key = hashlib.sha256(key.encode()
                                         + inspect.getsource(stage_nightly_graphics_recipe).encode()
                                         + inspect.getsource(nightly_kosmickrisp_mesa).encode()).hexdigest()
            return key

        module.input_key = input_key
    if not (upstream / '.git').exists():
        inventory = json.loads((upstream / 'iridium-runtime-sources.json').read_text())
        if inventory.get('schema') != 1 or not isinstance(inventory.get('files'), list) or not isinstance(inventory.get('pins'), dict):
            raise ValueError('Invalid runtime source inventory')
        for path in inventory['files']: module.safe_path(path)
        def source_git(*args):
            if args == ('ls-files', '--cached', '--others', '--exclude-standard') or args == ('ls-files',):
                return '\n'.join(inventory['files'])
            if args == ('ls-files', 'app/Madeira'):
                return '\n'.join(p for p in inventory['files'] if p.startswith('app/Madeira/'))
            if len(args) == 2 and args[0] == 'rev-parse' and args[1].startswith('HEAD:'):
                return inventory['pins'][args[1][5:]]
            raise ValueError('Unsupported source inventory request: ' + repr(args))
        module.git = source_git
    return module


def source_inventory(upstream):
    module = contract(upstream)
    pins = {p for item in module.CONTRACT.values() for p in item['pins']}
    return {'schema': 1, 'files': module.git('ls-files', '--cached', '--others', '--exclude-standard').splitlines(),
            'pins': {p: module.git('rev-parse', 'HEAD:' + p) for p in sorted(pins)}}


def unsigned_digest(path):
    # Compare actual code after removing only signatures from disposable copies.
    with tempfile.TemporaryDirectory(prefix='iridium-module-signature-') as folder:
        copy = Path(folder) / path.name
        shutil.copyfile(path, copy)
        result = subprocess.run(['/usr/bin/codesign', '--remove-signature', str(copy)], capture_output=True, text=True)
        if result.returncode and 'code object is not signed at all' not in result.stderr:
            raise ValueError('Could not normalize module signature: ' + result.stderr)
        return hashlib.sha256(copy.read_bytes()).hexdigest()


def prepare_source_metadata(upstream):
    """Restore recipe Git metadata after source archive extraction, without checking out files."""
    root = upstream.parents[1]
    if (root / '.git').exists(): return
    revisions = json.loads((root / 'SOURCE-REVISIONS.json').read_text())
    pins = json.loads((root / 'UPSTREAM-SOURCES.json').read_text())['frontend_runtime']
    sources = [(upstream, pins['upstream'], pins['revision'])]
    inventory = json.loads((upstream / 'iridium-runtime-sources.json').read_text())
    for item in inventory.get('gitSources', []):
        name = item['path']
        path = root / name
        if not path.resolve().is_relative_to(upstream.resolve()) or revisions.get(name) != item['revision']:
            raise ValueError('Invalid graphics source metadata: ' + name)
        sources.append((path, item['url'], item['revision']))
    def metadata(repo, url, revision):
        if (repo / '.git').exists(): return
        if not repo.is_dir() or not re.fullmatch('[0-9a-f]{40}', revision) or not url.startswith('https://'):
            raise ValueError('Invalid runtime source checkout: ' + str(repo))
        subprocess.run(['git', '-C', str(repo), 'init', '-q'], check=True)
        subprocess.run(['git', '-C', str(repo), 'fetch', '--depth', '1', url, revision], check=True)
        # Mixed reset changes only the index and HEAD. Replacement source files stay intact.
        subprocess.run(['git', '-C', str(repo), 'reset', '--mixed', revision], check=True, stdout=subprocess.DEVNULL)
    while sources:
        repo, url, revision = sources.pop(0)
        metadata(repo, url, revision)
        config = repo / '.gitmodules'
        if not config.is_file(): continue
        rows = subprocess.check_output(['git', 'config', '-f', str(config), '--get-regexp', r'^submodule\..*\.path$'], text=True)
        for row in rows.splitlines():
            key, path = row.split(' ', 1)
            child = repo / path
            name = child.relative_to(root).as_posix()
            if name not in revisions: continue
            url = subprocess.check_output(['git', 'config', '-f', str(config), '--get', key.removesuffix('.path') + '.url'], text=True).strip()
            sources.append((child, url, revisions[name]))


def build_dock(upstream):
    if not madeira_archive.required(upstream):
        subprocess.run(['bash', 'build/madeira-dock/build.sh', '--check'], cwd=upstream, check=True)
        return
    script = (upstream / 'build/madeira-dock/build.sh').read_text()
    markers = {
        'DIR="$(cd "$(dirname "$0")" && pwd)"': 'DIR=' + shlex.quote(str(upstream / 'build/madeira-dock')),
        'bash "$REPO_ROOT/build/dock-patches/apply.sh"': ': # Applied in the pinned Nightly archive',
        '$(git -C "$SRC" rev-parse HEAD 2>/dev/null || echo unknown)': madeira_archive.SOURCE['dependencies']['madeira-dock'],
    }
    for old, new in markers.items():
        if script.count(old) != 1: raise ValueError('Madeira Dock recipe changed: ' + old)
        script = script.replace(old, new)
    subprocess.run(['bash', '-c', script, '--', '--check'], cwd=upstream, check=True)


def build(upstream, sdk):
    from madeira_windows_recipes import build_recipe, trim_windows_symbols

    prepare_source_metadata(upstream)
    module = contract(upstream)
    for name in EXTRA:
        receipt = upstream / '.build' / ('iridium-' + name + '.json')
        try:
            saved = json.loads(receipt.read_text())
            module.validate_manifest(name, saved, lambda p: module.read_regular(upstream / 'app/Madeira', p), sdk)
            print('Reusing checked Madeira module: ' + name, flush=True)
            continue
        except (OSError, ValueError, KeyError):
            pass
        # Check the reserve before downloads, extraction and compiler output.
        free = shutil.disk_usage(upstream).free
        if free < 40 * 1024**3:
            raise ValueError('Madeira modules need 20 GiB reserve plus 20 GiB working space')
        env = dict(os.environ, JOBS=os.environ.get('JOBS', '6'), MADEIRA_RUNTIME_SDK=sdk)
        build_recipe(upstream, name, env)
        bundle = upstream / 'app/Madeira'
        owned = [p for p in bundle.rglob('*') if p.is_file() and module.owns(name, p.relative_to(bundle).as_posix())]
        if name == 'windows':
            # The ARM64EC translator also belongs to the native build checkpoint.
            unchanged = set(module.CONTRACT[name]['prebuilt']) | {'arm64ec-windows/xtajit64.dll'}
            trim_windows_symbols(upstream, (p for p in owned if p.relative_to(bundle).as_posix() not in unchanged))
        files = {p.relative_to(bundle).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in owned}
        saved = {'schema': 1, 'key': module.input_key(name, sdk), 'files': files}
        module.validate_manifest(name, saved, lambda p: module.read_regular(bundle, p), sdk)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps(saved, sort_keys=True, indent=2) + '\n')


def verify(upstream, bundle, sdk):
    module = contract(upstream)
    receipts = {}
    for name in EXTRA:
        receipt = json.loads((upstream / '.build' / ('iridium-' + name + '.json')).read_text())
        # The source files must still match before Xcode re-signs staged dylibs.
        module.validate_manifest(name, receipt, lambda p: module.read_regular(upstream / 'app/Madeira', p), sdk)
        for path, sha in receipt['files'].items():
            data = module.read_regular(bundle, path)
            module.check_binary(path, data)
            if path.endswith('.dylib'):
                matches = unsigned_digest(upstream / 'app/Madeira' / path) == unsigned_digest(bundle / path)
            else:
                matches = hashlib.sha256(data).hexdigest() == sha
            if not matches: raise ValueError('Staged Madeira module differs: ' + path)
        receipts[name] = dict(receipt, files={p: hashlib.sha256(module.read_regular(bundle, p)).hexdigest() for p in receipt['files']})
    return receipts
