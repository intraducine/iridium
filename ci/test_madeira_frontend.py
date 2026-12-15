"""One migration check: old paths, save conflicts, containment and retry."""
import pathlib
import os
import hashlib
import json
import importlib.util
import plistlib
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import iridium_app_sources
from unittest.mock import patch
import madeira_presentation
import madeira_jit_lifecycle
import build_source_identity as provenance

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('madeira_frontend', ROOT / 'ci/madeira_app.py')
BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILD)


class FrontendImportTests(unittest.TestCase):
    def test_melonx_bundle_requires_matching_license_notices(self):
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory)
            app = source / 'Iridium.app'
            (app / 'licenses').mkdir(parents=True)
            (app / 'Info.plist').write_bytes(plistlib.dumps({'IridiumMeloNXRevision': 'fixture'}))
            receipt = source / 'component.json'
            receipt.write_text('{}')
            component = SimpleNamespace(SOURCE=source, REVISION='fixture', RECEIPT=receipt,
                                        component_record=dict, packaged_files=tuple)
            with patch.object(iridium_app_sources, 'melonx_component', return_value=component):
                for name, path in iridium_app_sources.MELONX_LICENSES.items():
                    fixture = source / path
                    fixture.parent.mkdir(parents=True, exist_ok=True)
                    fixture.write_text(name)
                    with self.assertRaisesRegex(ValueError, re.escape(name)):
                        BUILD.check_bundle(app)
                    (app / 'licenses' / name).write_text(name)
                with self.assertRaisesRegex(ValueError, 'permission descriptions'):
                    BUILD.check_bundle(app)

    def test_converter_signing_obeys_unsigned_build_setting(self):
        project = plistlib.loads((ROOT / 'iridium/apps/ios/AppProject/Madeira.xcodeproj/project.pbxproj').read_bytes())
        script = next(value['shellScript'] for value in project['objects'].values()
                      if value.get('name') == 'Sign bundled dylibs')
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            app = folder / 'Iridium.app'
            (app / 'd3d12').mkdir(parents=True)
            (app / 'licenses').mkdir()
            (app / 'd3d12/libmetalirconverter.dylib').write_bytes(b'fixture')
            for source, target in [('COPYING', 'LICENSE-MADEIRA-GPL-3.0.txt'), ('LICENSE-EXCEPTION.md', 'LICENSE-MADEIRA-EXCEPTION.txt')]:
                (folder / source).write_text(source)
                (app / 'licenses' / target).write_text(source)
            tools = folder / 'tools'; tools.mkdir()
            capture = folder / 'calls'
            signer = tools / 'codesign'
            signer.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
            signer.chmod(0o755)
            env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'],
                       SRCROOT=str(folder / 'source'), CODESIGNING_FOLDER_PATH=str(app), CAPTURE=str(capture))
            (folder / 'source').mkdir()
            for allowed, identity in [('NO', ''), ('NO', 'fixture-identity'), ('YES', ''), ('YES', 'fixture-identity')]:
                capture.unlink(missing_ok=True)
                subprocess.run(['/bin/sh'], input=script, text=True,
                               env=dict(env, CODE_SIGNING_ALLOWED=allowed, EXPANDED_CODE_SIGN_IDENTITY=identity), check=True)
                self.assertEqual(capture.exists(), allowed == 'YES')
                if allowed == 'YES': self.assertEqual(capture.read_text().splitlines()[2], identity or '-')

    def test_preparation_refreshes_only_generated_source_links(self):
        import textwrap
        source = pathlib.Path(BUILD.__file__).read_text()
        start = source.index("    for name in ('FEX', 'wine', 'dxmt', 'madeira-dock', 'madeira-d3d12', 'build', 'LICENSES', 'toolchains'):")
        body = textwrap.dedent(source[start:source.index("    for name in ('COPYING'", start)])
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory)
            output, upstream, old = folder / 'generated', folder / 'new', folder / 'old'
            for path in (output, upstream, old): path.mkdir()
            link = output / 'FEX'; link.symlink_to(old, target_is_directory=True)
            exec(body, {'OUTPUT': output, 'UPSTREAM': upstream})
            self.assertEqual(link.resolve(), (upstream / 'FEX').resolve())
            self.assertTrue(old.is_dir())
            inode = link.lstat().st_ino
            exec(body, {'OUTPUT': output, 'UPSTREAM': upstream})
            self.assertEqual(inode, link.lstat().st_ino)
            link.unlink(); link.mkdir()
            with self.assertRaisesRegex(ValueError, 'Refusing to replace'):
                exec(body, {'OUTPUT': output, 'UPSTREAM': upstream})
            self.assertTrue(link.is_dir())

    def test_psp_jit_interface_rejects_stale_component_before_preparation(self):
        record = {
            'exports': ['_ir_native_psp_check_jit', '_ir_native_psp_set_volume', '_ir_native_psp_check_jit_diagnostic'] + ['_ir_native_psp_exec_' + n for n in ('version', 'prepare_shared', 'prepare', 'prepare_diagnostic', 'detach', 'accept_shutdown', 'restored', 'restored_diagnostic', 'advance', 'cancel', 'end')],
            'sharedMemoryHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITMemory.h').read_bytes()).hexdigest(),
            'executableMemoryHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPSPExecutableMemory.h').read_bytes()).hexdigest(),
            'audioVolumeHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRAudioVolume.h').read_bytes()).hexdigest(),
            'optionsHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPPSSPPOptions.h').read_bytes()).hexdigest(),
            'cheatsHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRCheats.h').read_bytes()).hexdigest(),
            'diagnosticHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITDiagnostic.h').read_bytes()).hexdigest(),
            'adapterSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPPSSPPNative.mm').read_bytes()).hexdigest(),
            'compiledInputSHA256': {'Iridium/IRAudioVolume.c': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRAudioVolume.c').read_bytes()).hexdigest(), 'Iridium/IRPSPExecutableMemory.cpp': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPSPExecutableMemory.cpp').read_bytes()).hexdigest(), 'Iridium/IRJITExecutionProbe.c': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITExecutionProbe.c').read_bytes()).hexdigest()},
        }
        BUILD.check_psp_jit_interface(record)
        for change in ({'exports': []}, {'exports': ['_ir_native_psp_check_jit']},
                       *({'exports': [name for name in record['exports'] if name != missing]}
                         for missing in ('_ir_native_psp_exec_prepare_shared', '_ir_native_psp_exec_prepare_diagnostic', '_ir_native_psp_exec_restored_diagnostic', '_ir_native_psp_set_volume')),
                       {'audioVolumeHeaderSHA256': '0' * 64},
                       {'optionsHeaderSHA256': '0' * 64},
                       {'cheatsHeaderSHA256': '0' * 64},
                       {'diagnosticHeaderSHA256': '0' * 64}, {'sharedMemoryHeaderSHA256': '0' * 64}, {'executableMemoryHeaderSHA256': '0' * 64}, {'adapterSHA256': '0' * 64}, {'compiledInputSHA256': {}}):
            with self.assertRaisesRegex(ValueError, 'matching JIT validation'):
                BUILD.check_psp_jit_interface(dict(record, **change))

    def test_build_generated_root_revision_and_archive_fallback(self):
        head, sameboy = 'a' * 40, 'b' * 40
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            shutil.copy2(ROOT / 'UPSTREAM-SOURCES.json', root / 'UPSTREAM-SOURCES.json')
            with patch.object(provenance.subprocess, 'check_output') as git:
                self.assertEqual(provenance.source_identity(root, BUILD.PSP_REVISION)['IridiumRootRevision'], 'Unknown')
                git.assert_not_called()  # A surrounding checkout cannot identify an extracted source tree.
                for payload in ({'.': head, 'vendor/SameBoy': sameboy}, {'.': 'bad'}, []):
                    (root / 'SOURCE-REVISIONS.json').write_text(json.dumps(payload))
                    result = provenance.source_identity(root, BUILD.PSP_REVISION)
                    self.assertEqual(result['IridiumRootRevision'], head if isinstance(payload, dict) and payload.get('.') == head else 'Unknown')
                (root / 'SOURCE-REVISIONS.json').write_text(json.dumps({'.': head, 'vendor/SameBoy': sameboy}))
                self.assertEqual(provenance.source_identity(root, BUILD.PSP_REVISION)['IridiumRuntimeRevisions']['SameBoy'], sameboy)
            (root / '.git').write_text('worktree marker')
            for dirty in ('', ' M ci/madeira-frontend.py'):
                with patch.object(BUILD.subprocess, 'check_output', side_effect=[head, dirty, sameboy]) as git:
                    result = provenance.source_identity(root, BUILD.PSP_REVISION)
                    self.assertEqual(git.call_args_list[-1].args[0], ['git', '-C', str(root / 'vendor/SameBoy'), 'rev-parse', 'HEAD'])
                    self.assertEqual(result['IridiumRuntimeRevisions']['SameBoy'], sameboy)
                self.assertEqual(result['IridiumRootRevision'], head)
                self.assertEqual(result['IridiumSourceState'], 'Local changes' if dirty else 'Committed source')
            with patch.object(BUILD.subprocess, 'check_output', side_effect=OSError('Git unavailable')):
                self.assertEqual(provenance.source_identity(root, BUILD.PSP_REVISION)['IridiumRootRevision'], 'Unknown')

    def test_bundle_rejects_missing_platform_purpose_descriptions(self):
        with tempfile.TemporaryDirectory() as folder:
            app = pathlib.Path(folder)
            for key in BUILD.PSP_PRIVACY_DESCRIPTIONS:
                info = dict(BUILD.PSP_PRIVACY_DESCRIPTIONS)
                info.pop(key)
                (app / 'Info.plist').write_bytes(plistlib.dumps(info))
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'permission descriptions'):
                    BUILD.check_bundle(app)

    def test_compiler_identity_ignores_only_metal_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = pathlib.Path(folder) / 'tool'
            executable.write_bytes(b'fixed compiler fixture')
            def identity(version, mount):
                def output(command, **kwargs):
                    if 'metal' in command: return f'Metal {version}\nTarget: air64\nInstalledDir: {mount}'
                    return 'fixed compiler version'
                with patch.object(BUILD.shutil, 'which', return_value=str(executable)), \
                     patch.object(BUILD.subprocess, 'check_output', side_effect=output):
                    return BUILD.compiler_identity()
            self.assertEqual(identity('1', '/mount/one'), identity('1', '/mount/two'))
            self.assertNotEqual(identity('1', '/mount/one'), identity('2', '/mount/one'))

    def test_settings_copy_changes_only_notes(self):
        import re
        folder = ROOT / 'ci/fixtures/madeira-build43/app/Madeira'
        original = (folder / 'ConfigCatalog.generated.swift').read_text()
        changed = madeira_presentation.apply('ConfigCatalog.generated.swift', original)
        notes = r'note: "(?:[^"\\]|\\.)*"'
        self.assertEqual(re.sub(notes, '', original), re.sub(notes, '', changed))
        self.assertNotRegex(' '.join(re.findall(notes, changed)), r'\bml\d+\b|as before|previous bar')

    def test_source_package_requires_all_dependency_revisions(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            upstream = root / 'vendor/Madeira'
            dependencies = {'wine': 'wine-pin', 'FEX': 'fex-pin'}
            for name in dependencies: (upstream / name).mkdir(parents=True)
            (root / 'UPSTREAM-SOURCES.json').write_text(json.dumps({'frontend_runtime': {'dependencies': dependencies}}))
            revisions = {'vendor/Madeira': BUILD.REVISION, **{'vendor/Madeira/' + k: v for k, v in dependencies.items()}}
            record = root / 'SOURCE-REVISIONS.json'
            record.write_text(json.dumps(revisions))
            with patch.object(BUILD.compiler, 'ROOT', root), patch.object(BUILD.compiler, 'UPSTREAM', upstream):
                BUILD.compiler.verify_pin()
                revisions['vendor/Madeira/FEX'] = 'wrong-pin'
                record.write_text(json.dumps(revisions))
                with self.assertRaisesRegex(ValueError, 'FEX'): BUILD.compiler.verify_pin()

    def test_packaging_requires_mapped_source_with_matching_checksum(self):
        import hashlib
        import json
        spec = importlib.util.spec_from_file_location('frontend_prerequisites', ROOT / 'ci/check-ipa-prerequisites.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            (root / 'ci').mkdir()
            for name in ('binary-release-blockers.json', 'binary-package-blockers.json'):
                (root / 'ci' / name).write_text('[]')
            with patch.object(module, 'required_for_profile', return_value={}):
                self.assertEqual(module.blockers(root, profile='madeira-frontend'), [])
                self.assertTrue(module.blockers(root, profile='madeira-frontend', package=True))
                self.assertEqual(module.blockers(root, profile='madeira-frontend', package=True, test_build=True), [])
                blocker = root / 'ci/binary-package-blockers.json'
                blocker.write_text('["Final binary review pending"]')
                self.assertEqual(module.blockers(root, profile='madeira-frontend', package=True, test_build=True),
                                 ['Source/license audit: Final binary review pending'])
                blocker.unlink()
                self.assertTrue(module.blockers(root, profile='madeira-frontend', package=True, test_build=True))
                blocker.write_text('[]')
                out = root / '.build/ipa-output'
                out.mkdir(parents=True)
                archive = out / 'Iridium-corresponding-source.tar.gz'
                archive.write_bytes(b'source fixture')
                (out / 'SOURCE-SHA256SUMS').write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + '  ' + archive.name)
                (out / 'COMPONENT-MANIFEST.json').write_text(json.dumps({'binaries': [{'component': 'Wine'}],
                    'static_archives': ['libWine.a'], 'revisions': {'vendor/Madeira': BUILD.REVISION}}))
                self.assertEqual(module.blockers(root, profile='madeira-frontend', package=True), [])
                archive.write_bytes(b'changed')
                self.assertTrue(module.blockers(root, profile='madeira-frontend', package=True))

    def test_both_helper_plists_use_the_same_build_version_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            app = pathlib.Path(folder)
            for name in ('MadeiraJITHelper', 'MadeiraMemoryHost'):
                path = app / name / 'Info.plist'
                path.parent.mkdir()
                path.write_bytes(plistlib.dumps({'CFBundleShortVersionString': '1.0', 'CFBundleVersion': '1',
                    'NSExtension': {'NSExtensionPointIdentifier': 'fixture'}}))
            BUILD.prepare_helper_versions(app)
            for name in ('MadeiraJITHelper', 'MadeiraMemoryHost'):
                data = plistlib.loads((app / name / 'Info.plist').read_bytes())
                self.assertEqual(data['CFBundleShortVersionString'], '$(MARKETING_VERSION)')
                self.assertEqual(data['CFBundleVersion'], '$(CURRENT_PROJECT_VERSION)')
                self.assertEqual(data['NSExtension']['NSExtensionPointIdentifier'], 'fixture')

    def test_source_inventory_rejects_unknown_binary(self):
        spec = importlib.util.spec_from_file_location('frontend_collect', ROOT / 'ci/collect-madeira-source.py')
        collect = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collect)
        for name, component in [('Iridium', 'Iridium, Madeira and SameBoy native libraries'),
                                ('arm64ec-windows/xtajit64.dll', 'FEX'),
                                ('i386-windows/winemetal.dll', 'DXMT'),
                                ('arm64ec-windows/dockhost.exe', 'Madeira Dock and LLVM-MinGW runtime'),
                                ('aarch64-windows/wow64win.dll', 'Wine and its bundled libraries'),
                                ('arm64ec-windows/faultrep.dll', 'Madeira fault-reporting shim'),
                                ('arm64ec-windows/vulkan-1.dll', 'Madeira Vulkan stand-in generated from Wine exports')]:
            self.assertEqual(collect.binary_component(name), component)
        for name in ('unknown.dylib', 'Frameworks/Unknown.framework/Unknown', '../i386-windows/game.dll'):
            with self.assertRaises(ValueError): collect.binary_component(name)

    def test_bundle_rejects_empty_i386_farm_and_missing_wow64_modules(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            app, upstream = root / 'Iridium.app', root / 'upstream'
            app.mkdir()
            (app / 'Info.plist').write_bytes(plistlib.dumps({
                'IridiumMadeiraRevision': BUILD.REVISION, 'IridiumPPSSPPRevision': BUILD.PSP_REVISION,
                **BUILD.PSP_PRIVACY_DESCRIPTIONS}))
            component = app / 'Frameworks/libIridiumPPSSPPNative.dylib'
            component.parent.mkdir(); component.write_bytes(b'PSP component fixture')
            asset = app / 'PSP/PPSSPP/compat.ini'
            asset.parent.mkdir(parents=True); asset.write_bytes(b'PSP asset fixture')
            psp_output = root / 'psp-output'; psp_output.mkdir()
            (psp_output / 'component.json').write_text(json.dumps({
                'revision': BUILD.PSP_REVISION, 'componentType': 'native-ios-player',
                'exports': ['_ir_native_psp_check_jit', '_ir_native_psp_set_volume', '_ir_native_psp_check_jit_diagnostic'] + ['_ir_native_psp_exec_' + n for n in ('version', 'prepare_shared', 'prepare', 'prepare_diagnostic', 'detach', 'accept_shutdown', 'restored', 'restored_diagnostic', 'advance', 'cancel', 'end')],
                'sharedMemoryHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITMemory.h').read_bytes()).hexdigest(),
                'executableMemoryHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPSPExecutableMemory.h').read_bytes()).hexdigest(),
                'audioVolumeHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRAudioVolume.h').read_bytes()).hexdigest(),
                'optionsHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPPSSPPOptions.h').read_bytes()).hexdigest(),
                'cheatsHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRCheats.h').read_bytes()).hexdigest(),
                'diagnosticHeaderSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITDiagnostic.h').read_bytes()).hexdigest(),
                'adapterSHA256': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPPSSPPNative.mm').read_bytes()).hexdigest(),
                'compiledInputSHA256': {'Iridium/IRAudioVolume.c': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRAudioVolume.c').read_bytes()).hexdigest(), 'Iridium/IRPSPExecutableMemory.cpp': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRPSPExecutableMemory.cpp').read_bytes()).hexdigest(), 'Iridium/IRJITExecutionProbe.c': hashlib.sha256((BUILD.RUNTIME_BRIDGE / 'IRJITExecutionProbe.c').read_bytes()).hexdigest()},
                'sha256': hashlib.sha256(component.read_bytes()).hexdigest(),
                'assetSHA256': {'compat.ini': hashlib.sha256(asset.read_bytes()).hexdigest()},
            }))
            for farm in ('arm64ec-windows', 'aarch64-windows', 'i386-windows'):
                for parent in (app, upstream / 'app/Madeira'):
                    (parent / farm).mkdir(parents=True)
                    (parent / farm / '.gitkeep').touch()
                    if farm != 'i386-windows': (parent / farm / 'ntdll.dll').write_bytes(b'binary')
            import madeira_session
            session = app / 'aarch64-windows/iridium-session-native.exe'
            pe = bytearray(256); pe[0x3c:0x40] = (128).to_bytes(4, 'little')
            pe[128:132] = b'PE\0\0'; pe[132:134] = (0xaa64).to_bytes(2, 'little')
            pe[220:222] = (2).to_bytes(2, 'little')
            session.write_bytes(pe)
            (session.parent / 'iridium-session-notices.txt').write_text('Runtime notice fixture')
            (session.parent / 'iridium-session.json').write_text(json.dumps({
                'protocol': 1, 'enginePin': madeira_session.engine_pins.selected('madeira-native'),
                'sources': madeira_session.inputs(), 'toolchainSHA256': madeira_session.toolchain()['sha256'], 'sha256': madeira_session.digest(session)}))
            with patch.object(BUILD, 'UPSTREAM', upstream), patch.object(BUILD, 'PSP_OUTPUT', psp_output), \
                 patch('stikjit_frontend.verify') as jit_verify, patch.object(BUILD.madeira_components, 'verify'), patch.object(BUILD, 'compiler_identity', return_value='fixture-compiler'):
                with self.assertRaisesRegex(ValueError, 'i386-windows'):
                    BUILD.check_bundle(app)
                names = ('arm64ec-windows/xtajit64.dll', 'd3d12/libmetalirconverter.dylib',
                         'aarch64-windows/xtajit.dll', 'aarch64-windows/wow64.dll',
                         'aarch64-windows/wow64win.dll', 'i386-windows/ntdll.dll',
                         'i386-windows/d3d9.dll', 'i386-windows/winemetal.dll')
                for name in names:
                    path = app / name
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(b'binary')
                    source = upstream / 'app/Madeira' / name
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_bytes(b'binary')
                BUILD.check_bundle(app)
                (app / 'aarch64-windows/xtajit.dll').write_bytes(b'')
                with self.assertRaisesRegex(ValueError, 'xtajit.dll'):
                    BUILD.check_bundle(app)
                (app / 'aarch64-windows/xtajit.dll').write_bytes(b'binary')
                original_component = component.read_bytes()
                component.write_bytes(b'changed PSP component')
                with self.assertRaisesRegex(ValueError, 'audited PSP component'):
                    BUILD.check_bundle(app)
                component.write_bytes(original_component)
                original_asset = asset.read_bytes()
                asset.unlink()
                with self.assertRaisesRegex(ValueError, 'PSP runtime asset'):
                    BUILD.check_bundle(app)
                asset.write_bytes(b'changed PSP asset')
                with self.assertRaisesRegex(ValueError, 'PSP runtime asset'):
                    BUILD.check_bundle(app)
                asset.write_bytes(original_asset)
                BUILD.check_bundle(app)
                jit_verify.assert_called_with(app / 'Frameworks/StikJIT.framework')

    def test_generated_psp_project_embeds_without_linking_and_preserves_settings(self):
        # Model plutil's parsed PBX graph; exercise project(), not source text.
        objects = {
            'target': {'isa': 'PBXNativeTarget', 'name': 'Madeira', 'productName': 'Madeira',
                       'productReference': 'product', 'buildPhases': ['sources', 'resources', 'frameworks'],
                       'buildConfigurationList': 'configurations', 'dependencies': []},
            'product': {'isa': 'PBXFileReference', 'path': 'Madeira.app'},
            'group': {'isa': 'PBXGroup', 'path': 'Madeira', 'children': ['existing-reference']},
            'sources': {'isa': 'PBXSourcesBuildPhase', 'files': ['existing-source']},
            'resources': {'isa': 'PBXResourcesBuildPhase', 'files': ['existing-resource']},
            'frameworks': {'isa': 'PBXFrameworksBuildPhase', 'files': ['existing-link']},
            'configurations': {'buildConfigurations': ['debug', 'release']},
            'debug': {'isa': 'XCBuildConfiguration', 'buildSettings': {
                'SWIFT_ACTIVE_COMPILATION_CONDITIONS': '$(inherited) DEBUG',
                'HEADER_SEARCH_PATHS': ['$(inherited)', 'existing-include'],
                'OTHER_LDFLAGS': ['$(inherited)', '-lexisting']}},
            'release': {'isa': 'XCBuildConfiguration', 'buildSettings': {}},
            'helper-debug': {'isa': 'XCBuildConfiguration', 'buildSettings': {
                'MARKETING_VERSION': '0.1.3', 'CURRENT_PROJECT_VERSION': '99'}},
            'helper-release': {'isa': 'XCBuildConfiguration', 'buildSettings': {
                'MARKETING_VERSION': '0.1.3', 'CURRENT_PROJECT_VERSION': '99'}},
        }
        for build_id, reference, path in [('existing-source', 'existing-reference', 'Existing.swift'),
                ('existing-resource', 'existing-resource-ref', 'Existing.dat'), ('existing-link', 'existing-link-ref', 'libExisting.a')]:
            objects[build_id] = {'isa': 'PBXBuildFile', 'fileRef': reference}
            objects[reference] = {'isa': 'PBXFileReference', 'path': path}
        objects['root'] = {'isa': 'PBXProject', 'mainGroup': 'root-group', 'productRefGroup': 'products', 'targets': ['target']}
        objects['root-group'] = {'isa': 'PBXGroup', 'children': ['group', 'products']}
        objects['products'] = {'isa': 'PBXGroup', 'children': ['product']}
        native = subprocess.check_output(['plutil', '-convert', 'xml1', '-o', '-', str(BUILD.UPSTREAM / 'app/Madeira.xcodeproj/project.pbxproj')])
        with patch.object(BUILD.subprocess, 'check_output', side_effect=[plistlib.dumps({'objects': objects, 'rootObject': 'root'}), native]):
            result = BUILD.project(pathlib.Path('/fixture/project.pbxproj'),
                                   ['IRPSPBridge.c', 'IridiumConsoleSession.swift', 'Existing.swift'])['objects']
        target = result['target']
        self.assertEqual(target['name'], 'Iridium')
        self.assertEqual(result['product']['path'], 'Iridium.app')
        for configuration in ('debug', 'release', 'helper-debug', 'helper-release'):
            self.assertEqual(result[configuration]['buildSettings']['MARKETING_VERSION'], '0.3.0')
            self.assertEqual(result[configuration]['buildSettings']['CURRENT_PROJECT_VERSION'], '1')
        embeds = [result[key] for key in target['buildPhases']
                  if result[key]['isa'] == 'PBXCopyFilesBuildPhase']
        self.assertEqual(len(embeds), 2)
        self.assertTrue(any(p.get('name') == 'MadeiraMemoryHost' for p in result.values()))
        embed = next(p for p in embeds if p.get('name') == 'Embed PSP component')
        self.assertEqual(embed['dstSubfolderSpec'], 10)  # App's Frameworks directory.
        self.assertEqual(embed['dstPath'], '')
        self.assertEqual(embed['runOnlyForDeploymentPostprocessing'], 0)
        self.assertEqual(len(embed['files']), 1)
        component_ref = result[embed['files'][0]]['fileRef']
        component = result[component_ref]
        self.assertEqual(component['sourceTree'], 'SOURCE_ROOT')
        self.assertEqual(component['lastKnownFileType'], 'compiled.mach-o.dylib')
        self.assertEqual(component['path'], '../../ppsspp/$(PLATFORM_NAME)/libIridiumPPSSPPNative.dylib')
        for sdk in ('iphoneos', 'iphonesimulator'):
            resolved = (BUILD.OUTPUT / 'app' / component['path'].replace('$(PLATFORM_NAME)', sdk)).resolve()
            self.assertEqual(resolved, (BUILD.ROOT / '.build/ppsspp' / sdk / 'libIridiumPPSSPPNative.dylib').resolve())
        self.assertIn('existing-link', result['frameworks']['files'])
        self.assertGreater(len(result['frameworks']['files']), 1)
        self.assertNotIn(component_ref, [result[k].get('fileRef') for k in result['frameworks']['files'] if k != 'existing-link'])
        self.assertIn(component_ref, result['group']['children'])
        resource_refs = [result[result[key]['fileRef']] for key in result['resources']['files']
                         if key != 'existing-resource']
        self.assertEqual([r for r in resource_refs if r.get('path') == 'PSP'], [{'isa': 'PBXFileReference', 'lastKnownFileType': 'folder',
                                         'path': 'PSP', 'sourceTree': '<group>'}])
        self.assertFalse(any(r.get('path') == 'MenuAudio' for r in resource_refs))
        self.assertIn('existing-resource', result['resources']['files'])
        source_refs = [result[result[key]['fileRef']] for key in result['sources']['files']
                       if key != 'existing-source']
        self.assertEqual({item['path']: item['lastKnownFileType'] for item in source_refs if item['path'].endswith('.swift') or item['path'] == 'IRPSPBridge.c'},
                         {'IRPSPBridge.c': 'sourcecode.c.c', 'IridiumConsoleSession.swift': 'sourcecode.swift'})
        for configuration in ('debug', 'release'):
            settings = result[configuration]['buildSettings']
            self.assertIn('IRIDIUM_PPSSPP', settings['SWIFT_ACTIVE_COMPILATION_CONDITIONS'])
            self.assertIn('$(inherited)', settings['SWIFT_ACTIVE_COMPILATION_CONDITIONS'])
            self.assertIn('$(SRCROOT)/../../ppsspp/$(PLATFORM_NAME)/include', settings['HEADER_SEARCH_PATHS'])
            self.assertIn('-lIridiumSameBoy', settings['OTHER_LDFLAGS'])
            self.assertFalse(any('ppsspp' in flag.lower() for flag in settings['OTHER_LDFLAGS']))
        self.assertIn('DEBUG', result['debug']['buildSettings']['SWIFT_ACTIVE_COMPILATION_CONDITIONS'])
        self.assertIn('existing-include', result['debug']['buildSettings']['HEADER_SEARCH_PATHS'])
        self.assertIn('-lexisting', result['debug']['buildSettings']['OTHER_LDFLAGS'])
        self.assertIn('CodeSignOnCopy', result[embed['files'][0]]['settings']['ATTRIBUTES'])
        with patch.dict(BUILD.os.environ, {'IRIDIUM_PHASE3': '1'}), \
             patch.object(BUILD.subprocess, 'check_output', side_effect=[plistlib.dumps({'objects': objects, 'rootObject': 'root'}), native]):
            signed = BUILD.project(pathlib.Path('/fixture/project.pbxproj'), [])['objects']
        embedded = signed['F20000000000000000000003']['files']
        self.assertEqual(len(embedded), 6)
        for item in embedded:
            self.assertIn('CodeSignOnCopy', signed[item]['settings']['ATTRIBUTES'])
        self.assertIn('existing-link', signed['frameworks']['files'])
        self.assertEqual(signed['frameworks']['files'], result['frameworks']['files'])
        resource_paths = [signed[signed[item]['fileRef']].get('path') for item in signed['resources']['files']]
        self.assertEqual(resource_paths.count('Sys'), 1)
        self.assertNotIn('Phase3/dolphin/Sys', resource_paths)

    def test_generated_tree_refresh_is_repeatable_and_removes_only_stale_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder).resolve()
            source, destination = root / 'source', root / 'generated/PSP/PPSSPP'
            (source / 'flash0/font').mkdir(parents=True)
            (source / 'flash0/font/font.pgf').write_bytes(b'font')
            (source / 'compat.ini').write_bytes(b'first')
            outside = root / 'unrelated'; outside.mkdir()
            retained = outside / 'keep'; retained.write_bytes(b'preserve')
            BUILD.refresh_generated_tree(source, destination)
            (destination / 'stale.ini').write_bytes(b'stale')
            (destination / 'stale-link').symlink_to(outside, target_is_directory=True)
            (source / 'compat.ini').write_bytes(b'second')
            BUILD.refresh_generated_tree(source, destination)
            BUILD.refresh_generated_tree(source, destination)
            self.assertEqual((destination / 'compat.ini').read_bytes(), b'second')
            self.assertEqual((destination / 'flash0/font/font.pgf').read_bytes(), b'font')
            self.assertFalse((destination / 'stale.ini').exists())
            self.assertFalse((destination / 'stale-link').is_symlink())
            self.assertEqual(retained.read_bytes(), b'preserve')
            self.assertEqual((source / 'compat.ini').read_bytes(), b'second')

    def test_generated_tree_refresh_refuses_leaf_and_ancestor_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder).resolve()
            source, outside = root / 'source', root / 'outside'
            source.mkdir(); outside.mkdir()
            (source / 'replacement').write_bytes(b'new')
            retained = outside / 'keep'; retained.write_bytes(b'preserve')
            leaf = root / 'leaf'; leaf.symlink_to(outside, target_is_directory=True)
            ancestor = root / 'parent-link'; ancestor.symlink_to(outside, target_is_directory=True)
            dangling = root / 'dangling'; dangling.symlink_to(root / 'absent', target_is_directory=True)
            for destination in (leaf, ancestor / 'child', dangling):
                with self.subTest(destination=destination.name), self.assertRaisesRegex(ValueError, 'symbolic link'):
                    BUILD.refresh_generated_tree(source, destination)
            self.assertTrue(leaf.is_symlink())
            self.assertTrue(ancestor.is_symlink())
            self.assertTrue(dangling.is_symlink())
            self.assertEqual(retained.read_bytes(), b'preserve')
            ordinary_file = root / 'file'; ordinary_file.write_bytes(b'preserve file')
            with self.assertRaisesRegex(ValueError, 'not a directory'):
                BUILD.refresh_generated_tree(source, ordinary_file)
            self.assertEqual(ordinary_file.read_bytes(), b'preserve file')

    def test_i386_reuse_requires_matching_outputs_and_unexpired_inputs(self):
        compiler = BUILD.compiler
        with tempfile.TemporaryDirectory() as folder:
            upstream = pathlib.Path(folder)
            recipe = upstream / 'build/wine-i386/build.sh'
            recipe.parent.mkdir(parents=True)
            text = (ROOT / 'vendor/Madeira/build/wine-i386/build.sh').read_text()
            recipe.write_text(text)
            def build(*args, **kwargs):
                dll = upstream / 'app/Madeira/i386-windows/ntdll.dll'
                dll.parent.mkdir(parents=True, exist_ok=True)
                dll.write_bytes(b'built')
            with patch.object(compiler, 'UPSTREAM', upstream), patch.object(compiler, 'verify_pin'), patch.object(compiler.madeira_components, 'build'), \
                 patch.object(compiler, 'compiler_tools', return_value={
                     'fixture compiler': {'executable': '/fixture/compiler', 'version': 'fixed version'}}), \
                 patch.object(compiler.subprocess, 'check_output', side_effect=lambda args, **kw: '/tool/Metal.xctoolchain/usr/bin/metal\n' if kw.get('text') else b'tool version'), \
                 patch.object(compiler.subprocess, 'run', side_effect=build) as run, \
                 patch.object(compiler.time, 'time', return_value=100) as now:
                compiler.windows()
                compiler.windows()
                self.assertEqual(run.call_count, 1)
                (upstream / 'app/Madeira/i386-windows/ntdll.dll').unlink()
                compiler.windows()
                self.assertEqual(run.call_count, 2)
                now.return_value = 100 + 15 * 86400
                compiler.windows()
                self.assertEqual(run.call_count, 3)
                recipe.write_text(text + '\n# changed recipe\n')
                compiler.windows()
                self.assertEqual(run.call_count, 4)

    def test_presentation_keeps_upstream_runtime_and_save_actions(self):
        folder = ROOT / 'ci/fixtures/madeira-build43/app/Madeira'
        if not folder.exists(): self.skipTest('Initialize vendor/Madeira first')
        original = (folder / 'Library.swift').read_text()
        rendered = madeira_presentation.apply('Library.swift', original)
        # LibraryModel owns launches, files, saves and input ownership. Its code
        # must not change when reorganizing the pages that call it.
        artwork = 'struct LibraryArtwork: View'
        after_artwork = '/// A pseudo-random sequence'
        library_view = 'struct LibraryView: View'
        # The profile-store integration intentionally updates the control
        # snapshot/apply/save methods. The page overlay may change nothing else.
        import madeira_control_settings
        controls = madeira_control_settings.library_model(original)
        self.assertEqual(controls[:controls.index(artwork)],
                         rendered[:rendered.index(artwork)])
        self.assertEqual(original[original.index(after_artwork):original.index(library_view)],
                         rendered[rendered.index(after_artwork):rendered.index(library_view)])
        # Only the artwork view inside this region adopts the shared renderer.
        self.assertIn('IridiumGameArtwork(game: IridiumGame(windows: entry), backdrop: backdrop)',
                      rendered[rendered.index(artwork):rendered.index(after_artwork)])
        start = '    private func start() {'
        end = '    /// A Steam game without a chosen cover'
        self.assertEqual(madeira_presentation.between(original, start, end),
                         madeira_presentation.between(rendered, start, end))
        for name, boundary in [('JITSetup.swift', 'struct JITSettingsSection: View'),
                               ('SteamGames.swift', 'struct SteamGamesSection: View')]:
            text = (folder / name).read_text()
            changed = madeira_presentation.apply(name, text)
            # The JIT request lifecycle is an explicit overlay. Providers,
            # pairing storage and all other non-view code must remain exact.
            expected = madeira_jit_lifecycle.apply(name, text)
            if name == 'JITSetup.swift':
                expected = expected.replace('let message = "StikDebug is not installed. Install it or choose Built-in StikJIT."', 'let message = IridiumStikDebugRoute.current.unavailableMessage')
                expected = expected.replace('StikDebug is installed, so Madeira will open it directly.', 'The selected StikDebug route is detected.').replace('StikDebug was not detected, so Madeira will use its built-in helper.', 'The selected StikDebug route was not detected. Automatic will use the built-in helper.')
            self.assertEqual(expected[:expected.index(boundary)], changed[:changed.index(boundary)])
            if name == 'JITSetup.swift':
                start = '    private func enableResolved('
                end = '    func prepareBuiltIn('
                text = text.replace('let message = "StikDebug is not installed. Install it or choose Built-in StikJIT."', 'let message = IridiumStikDebugRoute.current.unavailableMessage')
                self.assertEqual(madeira_presentation.between(text, start, end),
                                 madeira_presentation.between(changed, start, end))
        for name in ['GamepadInput.swift', 'HardwareInput.swift', 'SteamCloud.swift', 'SteamInstall.swift', 'SavesAndShortcuts.swift']:
            text = (folder / name).read_text()
            actual = madeira_presentation.apply(name, text)
            expected = madeira_presentation.madeira_player_presentation.hardware_cursor(text) if name == 'HardwareInput.swift' else text
            self.assertEqual(expected, actual, name)
        self.assertIn('if command == "play" { start() }', rendered)
        self.assertNotIn('if command == "accept" { start() }', rendered)
        self.assertIn('IridiumPlayerCloseConfirmation(selection: closeConfirmation.selection', rendered)
        self.assertIn('case .close: confirmClose = false; model.requestQuit()', rendered)
        self.assertIn('height: min(bindsPage ? 650 : menuContentHeight', rendered)
        self.assertIn('action: { menuContentHeight = $0 }', rendered)
        # Native Escape dismissal must pop the submenu before closing its sheet.
        destinations = madeira_presentation.destination_pages({'Display': 'Text("Display")'})
        self.assertIn('.navigationBarBackButtonHidden()', destinations)
        self.assertIn('Button("Back", systemImage: "chevron.backward") { iridiumNavigate("back") }', destinations)
        self.assertIn('.keyboardShortcut(.cancelAction)', destinations)
        # A changed upstream integration must fail rather than silently omit a page.
        with self.assertRaises(ValueError):
            madeira_presentation.apply('Library.swift', original.replace('.navigationTitle("Game details")', '.navigationTitle("Details")'))

    @unittest.skipUnless(shutil.which('swiftc'), 'Swift compiler is required')
    def test_updated_library_preserves_per_game_storage_and_reset(self):
        folder = ROOT / 'ci/fixtures/madeira-build43/app/Madeira'
        if not (folder / 'Library.swift').is_file(): self.skipTest('Pinned Madeira source required')
        original = (folder / 'Library.swift').read_text()
        rendered = BUILD.overlay('Library.swift', original)
        # These Swift blocks come from Madeira 0.2.0 at 5fda6a0e, pinned
        # independently of the native engine. Check them without importing its UI.
        for start, end, expected in [
            ('    private func reloadBCD()', '    /// Apply Shared Setup:',
             'c80e51f93bd23539150ed29445643eeaf9dd4b3f65412155fbf974741b75d6b4'),
            ('struct BCDGameValues {', '/// Game details',
             '22e5bc962c1f4534f5b2240133d4d369e04277a12d9a8fbd22f6dc1e09a51798'),
        ]:
            block = madeira_presentation.between(rendered, start, end)
            self.assertEqual(hashlib.sha256(block.encode()).hexdigest(), expected)
        form = madeira_presentation.between(rendered, 'struct LibraryDetail: View {', 'struct BCDGameValues {')
        self.assertEqual(form.count('Button(recommended == nil ? "Clear Game Configuration" : "Restore Game Configuration"'), 1)
        self.assertIn('GameRecommendations.question(recommended', form)
        self.assertIn('LibraryPrefs.setAVX(on, for: entry.windowsPath)', form)
        self.assertIn('LibraryPrefs.setWineVCRT(on, for: entry.windowsPath)', form)
        self.assertIn('GameProfile(windowsPath: entry.windowsPath)', form)
        pointer = BUILD.overlay('ContentView.swift', (folder / 'ContentView.swift').read_text())
        self.assertIn('static func suppressing(touchpad: Bool, desktop: Bool)', pointer)
        self.assertIn('case .auto: return padOverlay && !touchpad && !desktop', pointer)
        self.assertIn('Section("Systems")', rendered)
        self.assertIn('case "Madeira · Windows": return ["Display"', rendered)
        self.assertIn('ForEach(IridiumConsoleSystem.all) { system in', rendered)
        self.assertIn('IridiumConsoleSystem.all.map(\\.title)', rendered)
        self.assertIn('IridiumConsoleSystem.system(titled: page)', rendered)
        self.assertIn('return IridiumSystemGameSettings.routes(for: system.primaryPlatform)', rendered)
        self.assertIn('IridiumConsoleOptions(game: game, embedded: true)', rendered)
        self.assertIn('.toolbar { settingsToolbar }.navigationBarBackButtonHidden()', rendered)
        toolbar = madeira_presentation.between(rendered, '    @ToolbarContentBuilder private var settingsToolbar:', '    private func switchTab(')
        self.assertNotIn('Enable JIT', toolbar)
        self.assertIn('ToolbarItem(placement: .confirmationAction)', toolbar)
        self.assertIn('.navigationTitle("Madeira")', rendered)
        self.assertIn('.navigationTitle(system.runtime.name)', rendered)
        hardware = BUILD.overlay('HardwareInput.swift', (folder / 'HardwareInput.swift').read_text())
        self.assertIn('iridiumTrackpadActive && baseFocused', hardware)
        self.assertIn('&& cursorState.shown != 0', hardware)
        self.assertIn('iridiumTrackpadActive ? (x: cursorState.x, y: cursorState.y)', hardware)
        self.assertIn('winios_direct_cursor_track(on ? 1 : 0)', hardware)

    def test_import_preserves_originals_and_rejects_conflicts(self):
        source = ROOT / 'iridium/apps/ios/MadeiraFrontend/IridiumLibraryImport.swift'
        with tempfile.TemporaryDirectory() as folder:
            script = pathlib.Path(folder) / 'main.swift'
            script.write_text(r'''
import Foundation
let fm = FileManager.default
let root = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try fm.createDirectory(at: root, withIntermediateDirectories: true)
defer { try? fm.removeItem(at: root) }
func game(_ title: String, save: String) throws -> IridiumLibraryImport.Game {
    let id = UUID()
    let prefix = root.appendingPathComponent("MadeiraTestPrefixes/" + id.uuidString)
    let drive = prefix.appendingPathComponent("drive_c")
    try fm.createDirectory(at: drive.appendingPathComponent("IridiumGame/bin"), withIntermediateDirectories: true)
    try fm.createDirectory(at: drive.appendingPathComponent("IridiumGame/empty"), withIntermediateDirectories: true)
    try fm.createDirectory(at: drive.appendingPathComponent("users/madeira/saves"), withIntermediateDirectories: true)
    try Data("exe".utf8).write(to: drive.appendingPathComponent("IridiumGame/bin/game.exe"))
    try Data(save.utf8).write(to: drive.appendingPathComponent("users/madeira/saves/player.dat"))
    for name in ["user.reg", "system.reg"] { try Data("reg".utf8).write(to: prefix.appendingPathComponent(name)) }
    return .init(id: id, title: title, installPath: "/old/container/game", launchProfile: .init(executablePath: "/old/container/game/bin/game.exe", arguments: []))
}
let first = try game("First", save: "first")
let imported = try IridiumLibraryImport.transfer(first, documents: root)
assert(imported.executable == "IridiumGame/bin/game.exe")
assert(root.appendingPathComponent("wine").resolvingSymlinksInPath().lastPathComponent == "wine")
let second = try game("Second", save: "different")
let firstSave = try String(contentsOf: root.appendingPathComponent("wine/drive_c/users/madeira/saves/player.dat"), encoding: .utf8)
assert(firstSave == "first")
do { _ = try IridiumLibraryImport.transfer(second, documents: root); fatalError("save conflict was accepted") }
catch IridiumLibraryImport.Failure.conflictingSave { }
assert(!fm.fileExists(atPath: root.appendingPathComponent("wine/drive_c/Imported/" + second.id.uuidString).path))
let secondSave = root.appendingPathComponent("MadeiraTestPrefixes/" + second.id.uuidString + "/drive_c/users/madeira/saves/player.dat")
let saved = try String(contentsOf: secondSave, encoding: .utf8)
assert(saved == "different")
try Data("first".utf8).write(to: secondSave)
_ = try IridiumLibraryImport.transfer(second, documents: root)
_ = try IridiumLibraryImport.transfer(second, documents: root)
let original = root.appendingPathComponent("MadeiraTestPrefixes/" + second.id.uuidString + "/drive_c/IridiumGame/bin/game.exe")
assert(fm.fileExists(atPath: original.path))
assert(fm.fileExists(atPath: root.appendingPathComponent("wine/drive_c/Imported/" + second.id.uuidString + "/empty").path))
let third = try game("Linked", save: "first")
let user = root.appendingPathComponent("MadeiraTestPrefixes/" + third.id.uuidString + "/drive_c/users/madeira")
try fm.removeItem(at: user)
try fm.createSymbolicLink(at: user, withDestinationURL: root)
do { _ = try IridiumLibraryImport.transfer(third, documents: root); fatalError("unsafe save link was accepted") }
catch IridiumLibraryImport.Failure.outsideFolder { }
assert(IridiumLibraryImport.commandLine(["", "a b", "a\"b", "tail\\"]) == "\"\" \"a b\" \"a\\\"b\" \"tail\\\\\"")
print("Migration: old sandbox path, save conflict, idempotent retry and link containment passed.")
''')
            exe = pathlib.Path(folder) / 'check'
            subprocess.run(['swiftc', str(source), str(script), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)

    def test_privacy_scans_public_sources_and_ignores_build_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            shutil.copy2(ROOT / 'check-public-source.py', root)
            (root / 'ci').mkdir()
            shutil.copy2(ROOT / 'ci/public-signing-fixtures.json', root / 'ci')
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / '.gitignore').write_text('.build/\n')
            (root / '.build').mkdir()
            key = b'-----BEGIN ' + b'PRIVATE KEY-----\nfixture'
            (root / '.build/generated').write_bytes(key)
            clean = subprocess.run(['python3', str(root / 'check-public-source.py')], capture_output=True, text=True)
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            # A source-only scan must still reject untracked signing material.
            (root / 'accidental-key').write_bytes(key)
            bad = subprocess.run(['python3', str(root / 'check-public-source.py')], capture_output=True, text=True)
            self.assertEqual(bad.returncode, 1)
            self.assertIn('accidental-key: private key', bad.stdout)
            (root / 'accidental-key').unlink()
            archive = root / 'vendor/Madeira/app/Madeira/libgnutls.a'
            archive.parent.mkdir(parents=True)
            archive.write_bytes(key)
            changed = subprocess.run(['python3', str(root / 'check-public-source.py')], capture_output=True, text=True)
            self.assertEqual(changed.returncode, 1)
            self.assertIn('libgnutls.a: private key', changed.stdout)


if __name__ == '__main__': unittest.main()
