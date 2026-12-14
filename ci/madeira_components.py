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
import struct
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



def strip_pe_symbols(data, objcopy):
    if len(data) < 64 or data[:2] != b'MZ':
        return data
    pe = struct.unpack_from('<I', data, 60)[0]
    if pe < 64 or pe + 26 > len(data) or data[pe:pe + 4] != b'PE\0\0':
        return data
    sections = struct.unpack_from('<H', data, pe + 6)[0]
    fields = pe + 12
    symbols, count = struct.unpack_from('<II', data, fields)
    optional_size = struct.unpack_from('<H', data, pe + 20)[0]
    directories = {0x10b: 96, 0x20b: 112}.get(struct.unpack_from('<H', data, pe + 24)[0])
    if directories is None or optional_size < directories + 5 * 8:
        return data
    optional_end = pe + 24 + optional_size
    certificate = pe + 24 + directories + 4 * 8
    strings = symbols + count * 18
    section_end = optional_end + sections * 40
    if not sections or not count or symbols < section_end or strings + 4 > len(data):
        return data
    # Keep Authenticode and images whose loader can require a nonzero PE checksum.
    checksum = pe + 24 + 64
    if any(data[certificate:certificate + 8]) or any(data[checksum:checksum + 4]):
        return data
    for section in range(optional_end, section_end, 40):
        raw_size, raw_offset, _, _, relocations, lines = struct.unpack_from('<IIIIHH', data, section + 16)
        # Long section names use the COFF string table.
        if (data[section:section + 1] == b'/' or raw_offset + raw_size > symbols
                or relocations or lines):
            return data
    length = struct.unpack_from('<I', data, strings)[0]
    if length < 4 or strings + length > len(data) or any(data[strings + length:]):
        return data

    result = subprocess.run([objcopy, '--strip-all', '-', '-'], input=data, capture_output=True)
    stripped = result.stdout
    # Keep every original byte before the tables except the two COFF symbol fields.
    if (result.returncode or not symbols <= len(stripped) < len(data)
            or stripped[:fields] != data[:fields] or stripped[fields:fields + 8] != bytes(8)
            or stripped[fields + 8:symbols] != data[fields + 8:symbols] or any(stripped[symbols:])):
        return data
    return stripped


def trim_windows_symbols(upstream, paths):
    objcopy = upstream / 'toolchains/llvm-mingw-20260421-ucrt-macos-universal/bin/llvm-objcopy'
    saved = 0
    for path in paths:
        if path.is_symlink() or path.suffix.lower() not in ('.dll', '.exe', '.drv'):
            continue
        original = path.read_bytes()
        stripped = strip_pe_symbols(original, objcopy)
        if stripped is original:
            continue
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(stripped)
            shutil.copymode(path, temporary)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        saved += len(original) - len(stripped)
    print(f'Removed {saved:,} bytes of Windows symbol tables.')


def windows_symbol_recipe():
    return ''.join(inspect.getsource(fn) for fn in (strip_pe_symbols, trim_windows_symbols)).encode()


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
                key = hashlib.sha256(key.encode() + windows_symbol_recipe()).hexdigest()
            if madeira_archive.required(upstream):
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


def stage_nightly_windows_recipes(upstream, destination):
    root = 'R="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"'
    replacement = 'R=' + shlex.quote(str(upstream))
    patch_call = 'bash "$R/build/fex-patches/apply.sh"'
    for unit in ('fex-arm64ec', 'fex-wow64'):
        text = (upstream / 'build' / unit / 'build.sh').read_text()
        if text.count(root) != 1 or text.count(patch_call) != 1:
            raise ValueError('Madeira Windows translator recipe changed: ' + unit)
        text = text.replace(root, replacement).replace(patch_call, ': # Applied in the pinned Nightly archive')
        (destination / (unit + '.sh')).write_text(text)
    text = (upstream / 'build/windows-runtime/build.sh').read_text()
    if text.count(root) != 1: raise ValueError('Madeira Windows recipe root changed')
    text = text.replace(root, replacement)
    for unit in ('fex-arm64ec', 'fex-wow64'):
        call = 'bash "$R/build/' + unit + '/build.sh"'
        if text.count(call) != 1: raise ValueError('Madeira Windows translator entry changed: ' + unit)
        text = text.replace(call, 'bash ' + shlex.quote(str(destination / (unit + '.sh'))))
    # DXMT links with the MinGW CRT. Its chpe.o owns the ARM64EC adjustor
    # thunk and the loader metadata. Give Meson a private copy of Wine's CRT
    # without the duplicate helper, leaving Wine's own links alone.
    dxmt_paths = {
        '    X="$W/dxmt-$arch.ini"': r'''    X="$W/dxmt-$arch.ini"
    DXMT_WINE="$W"
    if [ "$arch" = arm64ec ]; then
        DXMT_WINE="$W/.iridium-dxmt"
        CRT="libs/winecrt0/arm64ec-windows/libwinecrt0.a"
        symbols=$("$TC/llvm-ar" p "$W/$CRT" arm64ec.o |
            "$TC/llvm-nm" --extern-only --defined-only --just-symbol-name -)
        # Clang may also emit the header's inline fast-fail and its entry thunk.
        if ! grep -Fxq '__icall_helper_arm64ec' <<< "$symbols" ||
            grep -Fxv -e '__icall_helper_arm64ec' -e '#__fastfail' -e '$ientry_thunk$cdecl$v$i8' <<< "$symbols"; then
            echo 'Wine ARM64EC CRT helper exports changed' >&2
            exit 1
        fi
        mkdir -p "$DXMT_WINE/${CRT%/*}"
        ln -sfn "$W/dlls" "$DXMT_WINE/dlls"
        ln -sfn "$W/tools" "$DXMT_WINE/tools"
        cp "$W/$CRT" "$DXMT_WINE/$CRT.tmp"
        "$TC/llvm-ar" d "$DXMT_WINE/$CRT.tmp" arm64ec.o
        mv "$DXMT_WINE/$CRT.tmp" "$DXMT_WINE/$CRT"
    fi''',
        '-Dwine_build_path="$W"': '-Dwine_build_path="$DXMT_WINE"',
        '    fi\n    SDKROOT="$(xcrun --sdk macosx --show-sdk-path)" meson compile':
            '    elif [ "$arch" = arm64ec ]; then\n'
            '        meson configure "$B" -Dwine_build_path="$DXMT_WINE"\n'
            '    fi\n    SDKROOT="$(xcrun --sdk macosx --show-sdk-path)" meson compile',
    }
    for old, new in dxmt_paths.items():
        if text.count(old) != 1:
            raise ValueError('Madeira DXMT link recipe changed: ' + old)
        text = text.replace(old, new)
    driver = upstream / 'build/windows-runtime/targets.py'
    source = driver.read_text()
    driver_root = 'ROOT = Path(__file__).resolve().parents[2]'
    custom = "CUSTOM = {'faultrep.dll', 'madeira_d3d12.dll',"
    owner = "        name = dest.name.lower()"
    if source.count(driver_root) != 1 or source.count(custom) != 1 or source.count(owner) != 1:
        raise ValueError('Madeira Windows PE target inventory changed')
    source = source.replace(driver_root, 'ROOT = Path(' + repr(str(upstream)) + ')')
    # This tracked file records how the D3D12 DLL was built. Keep it in
    # the source and component receipt, and leave it out of Wine targets.
    source = source.replace(custom, custom + " 'madeira_d3d12.dll.source',")
    source = source.replace(owner, owner + '\n'
                            f"        if arch == 'arm64ec' and name in {NIGHTLY_ARM64EC_X64_DLLS!r}:\n"
                            '            continue')
    targets = destination / 'windows-targets.py'
    targets.write_text(source)
    driver_call = 'python3 "$R/build/windows-runtime/targets.py"'
    if text.count(driver_call) != 3:
        raise ValueError('Madeira Windows PE target entry points changed')
    text = text.replace(driver_call, 'python3 ' + shlex.quote(str(targets)))
    recipe = destination / 'windows-runtime.sh'
    recipe.write_text(text)
    return recipe


def nightly_kosmickrisp_mesa(upstream):
    recipe = (upstream / 'build/mesa-ios/build-kosmickrisp.sh').read_text()
    pin = re.search(r'^# Source: Mesa (\d+\.\d+\.\d+) \(https://archive\.mesa3d\.org/'
                    r'mesa-\1\.tar\.xz, sha256\n# ([0-9a-f]{64})\), with$', recipe, re.M)
    if not pin or f'$WORK/mesa-{pin[1]}' not in recipe:
        raise ValueError('Missing matching Mesa version and checksum in the KosmicKrisp recipe')
    return pin.groups()


def stage_nightly_graphics_recipe(upstream, destination, name):
    script = (upstream / 'tools/build/prepare-graphics.sh').read_text()
    root = 'R="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"'
    if script.count(root) != 1:
        raise ValueError('Madeira graphics recipe root changed')
    script = script.replace(root, 'R=' + shlex.quote(str(upstream)))
    if name == 'kosmickrisp':
        # The upstream bootstrap still names the prior Mesa release. Match the
        # actual version required by the driver and the patches it applies.
        version, digest = nightly_kosmickrisp_mesa(upstream)
        old = '    mesa 26.2.4 bce5f7fbebb934373b86c999a064d52fb5065878dc57f287f95346648ec832e9'
        if script.count(old) != 1:
            raise ValueError('Madeira KosmicKrisp source selection changed')
        script = script.replace(old, f'    mesa {version} {digest}')
    else:
        zink = '        MESA_BUILD="$GRAPHICS_WORK/obj" bash "$R/build/mesa-ios/build.sh"'
        if script.count(zink) != 1:
            raise ValueError('Madeira Zink recipe changed')
        # Newer Flex requests POSIX headers in its generated C file. That hides
        # Apple's byte-order names. Use Clang's target macros for this Mesa build.
        script = script.replace(zink, r'''        python3 - "$MESA_SRC/src/util/u_endian.h" <<'PYTHON'
from pathlib import Path
import sys

header = Path(sys.argv[1])
source = header.read_text()
original = '#ifdef HAVE_ENDIAN_H\n#include <endian.h>'
apple = """#if defined(__APPLE__) && defined(__BYTE_ORDER__) && defined(__ORDER_LITTLE_ENDIAN__) && defined(__ORDER_BIG_ENDIAN__)
# define UTIL_ARCH_LITTLE_ENDIAN (__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__)
# define UTIL_ARCH_BIG_ENDIAN (__BYTE_ORDER__ == __ORDER_BIG_ENDIAN__)
#elif defined(HAVE_ENDIAN_H)
#include <endian.h>"""
if source.count(apple) != 1:
    if source.count(original) != 1:
        raise SystemExit('Mesa Zink byte-order header changed')
    header.write_text(source.replace(original, apple))
PYTHON
''' + zink)
    recipe = destination / (name + '.sh')
    recipe.write_text(script)
    return recipe


def verify_nightly_x64_dlls(upstream):
    for name in NIGHTLY_ARM64EC_X64_DLLS:
        relative = 'app/Madeira/arm64ec-windows/' + name
        path = upstream / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError('Missing pinned Madeira x64 DLL: ' + name)
        expected = subprocess.check_output(
            ['git', '-C', str(upstream), 'rev-parse', madeira_archive.SOURCE['revision'] + ':' + relative],
            text=True).strip()
        observed = subprocess.check_output(
            ['git', '-C', str(upstream), 'hash-object', '--no-filters', str(path)], text=True).strip()
        if observed != expected:
            raise ValueError('Pinned Madeira x64 DLL bytes changed: ' + name)


def build_recipe(upstream, name, env):
    script = (upstream / 'tools/build/build-runtime-component.sh').read_text()
    replacements = {
        'ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"': 'ROOT=' + shlex.quote(str(upstream)),
        '[ ${#deps[@]} -eq 0 ] || brew install "${deps[@]}"':
            'for dep in "${deps[@]}"; do brew list --versions "$dep" >/dev/null 2>&1 || brew install "$dep"; done',
        'git -C "$ROOT" submodule update --init --recursive wine dxmt FEX':
            'git -C "$ROOT" submodule update --init wine dxmt FEX\n'
            '    git -C "$ROOT/FEX" submodule update --init External/fmt External/range-v3 External/rpmalloc '
            'External/unordered_dense External/vixl External/xxhash Source/Common/cpp-optparse\n'
            '    git -C "$ROOT/dxmt" submodule update --init --recursive',
        'xcodebuild -downloadComponent MetalToolchain':
            'xcrun --sdk iphoneos --find metal >/dev/null 2>&1 || xcodebuild -downloadComponent MetalToolchain',
    }
    old_brew = '[ ${#deps[@]} -eq 0 ] || brew install "${deps[@]}"'
    if old_brew not in script:
        old = '    brew install "${deps[@]}"'
        replacements[old] = replacements.pop(old_brew)
    if madeira_archive.required(upstream):
        replacements['git -C "$ROOT" submodule update --init --recursive wine dxmt FEX'] = ': # Verified archive dependencies'
        replacements['dock) git -C "$ROOT" submodule update --init madeira-dock ;;'] = 'dock) : ;;'
    for old, new in replacements.items():
        if script.count(old) != 1: raise ValueError('Madeira component bootstrap changed: ' + old)
        script = script.replace(old, new)
    if name == 'windows':
        script += '\nGOG_CC="$ROOT/toolchains/llvm-mingw-20260421-ucrt-macos-universal/bin/aarch64-w64-mingw32-clang" bash "$ROOT/build/gog-galaxy-service/build.sh"\n'
    # Installers may read stdin; keep it separate from the remaining shell program.
    with tempfile.TemporaryDirectory(prefix='iridium-madeira-recipe-') as folder:
        if name == 'windows' and madeira_archive.required(upstream):
            verify_nightly_x64_dlls(upstream)
            entry = 'bash "$ROOT/build/windows-runtime/build.sh"'
            if script.count(entry) != 1: raise ValueError('Madeira runtime build entry changed')
            recipe = stage_nightly_windows_recipes(upstream, Path(folder))
            script = script.replace(entry, 'bash ' + shlex.quote(str(recipe)))
        if name in ('zink', 'kosmickrisp') and madeira_archive.required(upstream):
            command = 'bash "$ROOT/tools/build/prepare-graphics.sh"'
            if script.count(command) != 1:
                raise ValueError('Madeira graphics build entry changed')
            recipe = stage_nightly_graphics_recipe(upstream, Path(folder), name)
            script = script.replace(command, 'bash ' + shlex.quote(str(recipe)))
        subprocess.run(['bash', '-c', script, '--', name], stdin=subprocess.DEVNULL, text=True,
                       cwd=upstream, env=env, check=True)


def build(upstream, sdk):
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
