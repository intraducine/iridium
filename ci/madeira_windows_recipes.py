"""Build the Windows and optional graphics recipes for pinned Madeira sources."""
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import tempfile

import madeira_archive
from madeira_components import NIGHTLY_ARM64EC_X64_DLLS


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
            if name not in revisions:
                continue
            # The packaged ZIP trees already contain their pinned source and
            # patches. Their original Git commits may not be fetchable.
            if repo == upstream and madeira_archive.required(upstream) and path in pins['dependencies']:
                continue
            url = subprocess.check_output(['git', 'config', '-f', str(config), '--get', key.removesuffix('.path') + '.url'], text=True).strip()
            sources.append((child, url, revisions[name]))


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
