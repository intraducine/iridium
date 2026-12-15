# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime module checks bind recipes, source inventories and signed code bytes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import madeira_components as components
import madeira_windows_recipes

ROOT = Path(__file__).resolve().parents[1]


class RuntimeComponentTests(unittest.TestCase):
    def test_nightly_windows_recipe_selects_wine_targets_and_scopes_crt_to_dxmt(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            upstream = root / 'Madeira'
            stage = root / 'stage'
            stage.mkdir()
            prefix = 'R="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"\n'
            for unit in ('fex-arm64ec', 'fex-wow64'):
                recipe = upstream / 'build' / unit / 'build.sh'
                recipe.parent.mkdir(parents=True)
                recipe.write_text(prefix + 'bash "$R/build/fex-patches/apply.sh"\n')
            windows = upstream / 'build/windows-runtime'
            windows.mkdir(parents=True)
            (windows / 'build.sh').write_text(prefix +
                'bash "$R/build/fex-arm64ec/build.sh"\n'
                'bash "$R/build/fex-wow64/build.sh"\n'
                'python3 "$R/build/windows-runtime/targets.py" arm64ec list\n'
                'python3 "$R/build/windows-runtime/targets.py" aarch64 install\n'
                'python3 "$R/build/windows-runtime/targets.py" closure\n'
                'TC="$R/bin"\n'
                'xcrun() { echo /sdk; }\n'
                'meson() { printf "%s\\n" "$@" >> "$R/meson.log"; }\n'
                'for arch in arm64ec aarch64; do\n'
                '    W="$R/wine/build-arm64ec"\n'
                '    [ "$arch" != aarch64 ] || W="$R/wine/build-macos"\n'
                '    B="$R/dxmt/build-$arch"\n'
                '    X="$W/dxmt-$arch.ini"\n'
                '    if [ ! -f "$B/build.ninja" ]; then\n'
                '        meson setup "$B" -Dwine_build_path="$W"\n'
                '    fi\n'
                '    SDKROOT="$(xcrun --sdk macosx --show-sdk-path)" meson compile -C "$B"\n'
                'done\n')
            arm64ec = upstream / 'wine/build-arm64ec'
            arm64 = upstream / 'wine/build-macos'
            crt = Path('libs/winecrt0/arm64ec-windows/libwinecrt0.a')
            (arm64ec / crt).parent.mkdir(parents=True)
            (arm64ec / 'dlls').mkdir()
            (arm64ec / 'tools').mkdir()
            arm64.mkdir()
            (arm64ec / crt).write_text('original Wine archive')
            tools = upstream / 'bin'
            tools.mkdir()
            (tools / 'llvm-ar').write_text('#!/bin/sh\n'
                'case "$1" in\n'
                'p) test -f "$2" && test "$3" = arm64ec.o && printf object ;;\n'
                'd) test "$3" = arm64ec.o && printf "DXMT archive" > "$2" ;;\n'
                '*) exit 1 ;;\n'
                'esac\n')
            (tools / 'llvm-nm').write_text('#!/bin/sh\n'
                'test "$(cat)" = object || exit 1\n'
                'printf "%s\\n" "__icall_helper_arm64ec" "#__fastfail" \'$ientry_thunk$cdecl$v$i8\'\n'
                '[ -z "$EXTRA_SYMBOL" ] || printf "%s\\n" "$EXTRA_SYMBOL"\n')
            for tool in tools.iterdir():
                tool.chmod(0o755)
            driver = windows / 'targets.py'
            driver.write_text('from pathlib import Path\n'
                'ROOT = Path(__file__).resolve().parents[2]\n'
                "CUSTOM = {'faultrep.dll', 'madeira_d3d12.dll',}\n"
                'assert ROOT == Path(' + repr(str(upstream)) + ')\n'
                'assert "madeira_d3d12.dll.source" in CUSTOM\n'
                'assert "another.dll.source" not in CUSTOM\n'
                'def select(arch, entries):\n'
                '    result = []\n'
                '    for dest in entries:\n'
                '        name = dest.name.lower()\n'
                '        result.append(name)\n'
                '    return result\n'
                'assert select("arm64ec", [Path("crtdll.dll"), Path("kernelbase.dll")]) == ["kernelbase.dll"]\n'
                'assert select("i386", [Path("crtdll.dll")]) == ["crtdll.dll"]\n')
            before = driver.read_bytes()
            recipe = madeira_windows_recipes.stage_nightly_windows_recipes(upstream, stage)
            subprocess.run(['bash', '-euo', 'pipefail', str(recipe)], check=True)
            self.assertEqual(driver.read_bytes(), before)
            overlay = arm64ec / '.iridium-dxmt'
            self.assertEqual((arm64ec / crt).read_text(), 'original Wine archive')
            self.assertEqual((overlay / crt).read_text(), 'DXMT archive')
            self.assertEqual((overlay / 'dlls').resolve(), (arm64ec / 'dlls').resolve())
            self.assertEqual((overlay / 'tools').resolve(), (arm64ec / 'tools').resolve())
            log = upstream / 'meson.log'
            self.assertIn(f'-Dwine_build_path={overlay}', log.read_text())
            self.assertIn(f'-Dwine_build_path={arm64}', log.read_text())
            ninja = upstream / 'dxmt/build-arm64ec/build.ninja'
            ninja.parent.mkdir(parents=True)
            ninja.touch()
            log.unlink()
            subprocess.run(['bash', '-euo', 'pipefail', str(recipe)], check=True)
            self.assertIn(f'configure\n{ninja.parent}\n-Dwine_build_path={overlay}', log.read_text())
            result = subprocess.run(['bash', '-euo', 'pipefail', str(recipe)], text=True,
                env=dict(os.environ, EXTRA_SYMBOL='other_public_export'), capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Wine ARM64EC CRT helper exports changed', result.stderr)

    def test_nightly_zink_recipe_sets_darwin_byte_order_before_build(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            upstream = root / 'Madeira'
            stage = root / 'stage'
            stage.mkdir()
            graphics = upstream / 'tools/build/prepare-graphics.sh'
            graphics.parent.mkdir(parents=True)
            graphics.write_text('R="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"\n'
                '        MESA_BUILD="$GRAPHICS_WORK/obj" bash "$R/build/mesa-ios/build.sh"\n')
            builder = upstream / 'build/mesa-ios/build.sh'
            builder.parent.mkdir(parents=True)
            builder.write_text('grep -Fq "# define UTIL_ARCH_LITTLE_ENDIAN (__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__)" '
                '"$MESA_SRC/src/util/u_endian.h"\n')
            header = root / 'src/util/u_endian.h'
            header.parent.mkdir(parents=True)
            header.write_text('#ifdef HAVE_ENDIAN_H\n#include <endian.h>\n#endif\n')
            env = dict(os.environ, MESA_SRC=str(root), GRAPHICS_WORK=str(root))
            recipe = madeira_windows_recipes.stage_nightly_graphics_recipe(upstream, stage, 'zink')
            subprocess.run(['bash', '-e', str(recipe)], env=env, check=True)
            patched = header.read_text()
            self.assertIn('#elif defined(HAVE_ENDIAN_H)\n#include <endian.h>', patched)
            subprocess.run(['bash', '-e', str(recipe)], env=env, check=True)
            self.assertEqual(header.read_text(), patched)
            header.write_text('unexpected header\n')
            result = subprocess.run(['bash', '-e', str(recipe)], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Mesa Zink byte-order header changed', result.stderr)

    def test_nightly_kosmickrisp_uses_the_mesa_pin_from_its_driver_recipe(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            driver = root / 'build/mesa-ios/build-kosmickrisp.sh'
            driver.parent.mkdir(parents=True)
            digest = 'f' * 64
            driver.write_text('# Source: Mesa 26.3.1 (https://archive.mesa3d.org/mesa-26.3.1.tar.xz, sha256\n'
                f'# {digest}), with\nSRC="${{KK_MESA_SRC:-$WORK/mesa-26.3.1}}"\n')
            script = root / 'tools/build/prepare-graphics.sh'
            script.parent.mkdir(parents=True)
            script.write_text('R="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"\n'
                '    mesa 25.0.7 old_zink_pin\n'
                '    mesa 26.2.4 bce5f7fbebb934373b86c999a064d52fb5065878dc57f287f95346648ec832e9\n')
            recipe = madeira_windows_recipes.stage_nightly_graphics_recipe(root, root, 'kosmickrisp').read_text()
            self.assertIn(f'    mesa 26.3.1 {digest}\n', recipe)
            self.assertIn('    mesa 25.0.7 old_zink_pin\n', recipe)
            self.assertEqual(madeira_windows_recipes.nightly_kosmickrisp_mesa(root), ('26.3.1', digest))
            driver.write_text(driver.read_text().replace('$WORK/mesa-26.3.1', '$WORK/mesa-26.2.4'))
            with self.assertRaisesRegex(ValueError, 'Missing matching Mesa version'):
                madeira_windows_recipes.nightly_kosmickrisp_mesa(root)

    def test_recipe_installer_cannot_consume_remaining_commands(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            recipes = root / 'tools/build'; recipes.mkdir(parents=True)
            shutil.copy2(ROOT / 'vendor/Madeira/tools/build/build-runtime-component.sh', recipes)
            (recipes / 'prepare-graphics.sh').write_text('printf "%s" "$1" > completed\nexit "${RECIPE_RESULT:-0}"\n')
            tools = root / 'bin'; tools.mkdir()
            brew = tools / 'brew'
            brew.write_text('#!/bin/sh\ncase "$1" in\nlist) exit 1;;\ninstall) cat >/dev/null;;\n--prefix) printf /fixture;;\nesac\n')
            brew.chmod(0o755)
            env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'])
            madeira_windows_recipes.build_recipe(root, 'kosmickrisp', env)
            self.assertEqual((root / 'completed').read_text(), 'kosmickrisp')
            with self.assertRaises(subprocess.CalledProcessError):
                madeira_windows_recipes.build_recipe(root, 'kosmickrisp', dict(env, RECIPE_RESULT='7'))

    def fixture(self, root):
        contract = root / 'tools/build'; contract.mkdir(parents=True)
        shutil.copy2(ROOT / 'vendor/Madeira/tools/build/runtime-components.py', contract / 'runtime-components.py')
        spec = {'moltenvk': {'pins': [], 'inputs': ['recipe.sh'], 'outputs': ['gl/*', 'licenses/*'],
                            'required': ['gl/libMoltenVK.dylib', 'licenses/license.txt']}}
        (contract / 'runtime-components.json').write_text(json.dumps(spec))
        (root / 'recipe.sh').write_text('pinned recipe\n')
        (root / 'iridium-runtime-sources.json').write_text(json.dumps({'schema': 1, 'files': ['recipe.sh'], 'pins': {}}))
        return components.contract(root)

    def test_archive_inventory_binds_replacement_source_and_rejects_escaping_names(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch); module = self.fixture(root)
            before = module.input_key('moltenvk', 'sdk')
            (root / 'recipe.sh').write_text('replacement source\n')
            self.assertNotEqual(before, module.input_key('moltenvk', 'sdk'))
            self.assertNotEqual(module.input_key('moltenvk', 'sdk'), module.input_key('moltenvk', 'different-sdk'))
            (root / 'iridium-runtime-sources.json').write_text(json.dumps({'schema': 1, 'files': ['../escape'], 'pins': {}}))
            with self.assertRaisesRegex(ValueError, 'unsafe runtime path'): components.contract(root)

    @unittest.skipUnless(shutil.which('xcrun') and Path('/usr/bin/codesign').exists(), 'Apple tools required')
    def test_package_allows_signing_changes_but_rejects_changed_code_or_receipts(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch); module = self.fixture(root)
            app = root / 'app/Madeira'; bundle = root / 'staged'
            for base in (app, bundle):
                (base / 'gl').mkdir(parents=True); (base / 'licenses').mkdir()
                (base / 'licenses/license.txt').write_text('fixture licence')
            library = app / 'gl/libMoltenVK.dylib'
            def compile(value, destination):
                subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang', '-target', 'arm64-apple-ios18.0',
                    '-dynamiclib', '-x', 'c', '-', '-o', str(destination), '-Wl,-install_name,@rpath/libMoltenVK.dylib'],
                    input='int fixture(void){return ' + str(value) + ';}', text=True, check=True, capture_output=True, timeout=45)
            compile(1, library)
            shutil.copy2(library, bundle / 'gl/libMoltenVK.dylib')
            subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier', 'iridium.module.fixture',
                            str(bundle / 'gl/libMoltenVK.dylib')], check=True, capture_output=True)
            record = {'schema': 1, 'key': module.input_key('moltenvk', 'sdk'), 'files': {
                name: hashlib.sha256((app / name).read_bytes()).hexdigest()
                for name in ('gl/libMoltenVK.dylib', 'licenses/license.txt')}}
            receipt = root / '.build/iridium-moltenvk.json'; receipt.parent.mkdir(); receipt.write_text(json.dumps(record))
            with patch.object(components, 'EXTRA', ('moltenvk',)):
                self.assertIn('moltenvk', components.verify(root, bundle, 'sdk'))
                compile(2, bundle / 'gl/libMoltenVK.dylib')
                with self.assertRaisesRegex(ValueError, 'Staged Madeira module differs'): components.verify(root, bundle, 'sdk')
                (app / 'licenses/license.txt').write_text('changed licence')
                with self.assertRaisesRegex(ValueError, 'checksum mismatch'): components.verify(root, bundle, 'sdk')
                with self.assertRaisesRegex(ValueError, 'source or SDK'): components.verify(root, bundle, 'different-sdk')

    def test_archive_recipe_metadata_keeps_replacement_source_bytes(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch); original = root / 'original'; original.mkdir()
            def git(*args): return subprocess.check_output(['git', '-C', str(original), *args], text=True).strip()
            git('init', '-q'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
            (original / 'unit.c').write_text('upstream source\n'); git('add', '.'); git('commit', '-qm', 'fixture')
            zip_revision = 'b' * 40
            (original / '.gitmodules').write_text('[submodule "wine"]\n'
                '\tpath = wine\n\turl = https://fixture.invalid/zip-only.git\n')
            git('add', '.gitmodules')
            git('update-index', '--add', '--cacheinfo', f'160000,{zip_revision},wine')
            git('commit', '-qm', 'archive-backed component')
            revision = git('rev-parse', 'HEAD')
            upstream = root / 'vendor/Madeira'; upstream.mkdir(parents=True)
            (upstream / 'wine').mkdir()
            (upstream / 'wine/configure').write_text('packed Wine source')
            file = upstream / 'unit.c'; file.write_text('replacement source\n')
            (upstream / 'iridium-runtime-sources.json').write_text(json.dumps({'gitSources': []}))
            (root / 'SOURCE-REVISIONS.json').write_text(json.dumps({'vendor/Madeira': revision, 'vendor/Madeira/wine': zip_revision}))
            (root / 'UPSTREAM-SOURCES.json').write_text(json.dumps({'frontend_runtime': {
                'upstream': 'https://fixture.invalid/source.git', 'revision': revision,
                'dependencies': {'wine': zip_revision}}}))
            run = subprocess.run
            def local_fetch(args, **kwargs):
                if 'fetch' in args:
                    args = [str(original) if p == 'https://fixture.invalid/source.git' else p for p in args]
                return run(args, **kwargs)
            with patch.object(madeira_windows_recipes.subprocess, 'run', side_effect=local_fetch), \
                 patch.object(madeira_windows_recipes.madeira_archive, 'required', return_value=True):
                madeira_windows_recipes.prepare_source_metadata(upstream)
            self.assertEqual(file.read_text(), 'replacement source\n')
            self.assertEqual((upstream / 'wine/configure').read_text(), 'packed Wine source')
            self.assertFalse((upstream / 'wine/.git').exists())
            self.assertEqual(subprocess.check_output(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], text=True).strip(), revision)
