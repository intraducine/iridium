"""Initialize the public Madeira Nightly sources that lack fetchable Git refs."""
import argparse
import functools
import hashlib
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
from zipfile import ZipFile

import engine_pins
import madeira_threads

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / 'vendor/Madeira'
SOURCE = engine_pins.get('madeira')
ARCHIVE = SOURCE.get('sourceArchive')
ADAPTERS = {
    'FEX/FEXCore/Source/Utils/AllocWatch.cpp': madeira_threads.apply_fex,
    'FEX/Source/Windows/ARM64EC/Module.cpp': madeira_threads.apply_fex_arm64ec,
    'dxmt/src/airconv/nt/dxbc_io_helper.hpp': madeira_threads.apply_vertex_io_header,
}


def required(upstream):
    return ARCHIVE is not None and upstream == UPSTREAM


def archive_path(upstream):
    return upstream.parents[1] / '.build/madeira-source' / ARCHIVE['url'].rsplit('/', 1)[1]


@functools.lru_cache(maxsize=2)
def verify_archive(path, size, mtime_ns):
    del mtime_ns  # A replaced file must be checked again.
    with path.open('rb') as stream:
        if size != ARCHIVE['size'] or hashlib.file_digest(stream, 'sha256').hexdigest() != ARCHIVE['sha256']:
            raise ValueError('Madeira archive size or SHA-256 does not match its pin')


def verified_path(upstream):
    path = archive_path(upstream)
    info = path.stat()
    verify_archive(path, info.st_size, info.st_mtime_ns)
    return path


def inventory(archive):
    origin = archive.read('SOURCE-INFO.txt').decode()
    if f'commit {SOURCE["revision"]}\n' not in origin:
        raise ValueError('Unexpected Madeira archive root revision')
    revisions = {path: revision for revision, path in re.findall(
        r'^   ([a-f0-9]{40}) (\S+) \(', origin, re.MULTILINE)}
    for name, revision in SOURCE['dependencies'].items():
        if revisions.get(name) != revision:
            raise ValueError('Unexpected Madeira archive component: ' + name)
    files = {}
    seen = set()
    for info in archive.infolist():
        name = info.filename.rstrip('/')
        path = PurePosixPath(name)
        mode = info.external_attr >> 16
        if (str(path) != name or path.is_absolute() or any(part in ('..', '.git') for part in path.parts)
                or '\\' in name or name.casefold() in seen
                or stat.S_IFMT(mode) not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)):
            raise ValueError('Unsafe or duplicate Madeira archive member: ' + name)
        seen.add(name.casefold())
        if path.parts[0] == 'Madeira' and len(path.parts) > 2 and path.parts[1] in SOURCE['dependencies']:
            if not info.is_dir():
                files[path.relative_to('Madeira').as_posix()] = info
        elif path.parts[0] not in ('Madeira', 'SOURCE-INFO.txt'):
            raise ValueError('Unknown Madeira archive root: ' + name)
    if set(name.split('/')[0] for name in files) != set(SOURCE['dependencies']):
        raise ValueError('Incomplete Madeira archive')
    return files, revisions


def file_modes(upstream):
    with ZipFile(verified_path(upstream)) as archive:
        files, revisions = inventory(archive)
        return {name: '100755' if info.external_attr >> 16 & 0o111 else '100644'
                for name, info in files.items()}, revisions


def verify_sources(upstream):
    with ZipFile(verified_path(upstream)) as archive:
        files, _ = inventory(archive)
        for name, info in files.items():
            path = upstream / name
            if path.is_symlink() or not path.resolve().is_relative_to(upstream.resolve()) or not path.is_file():
                raise ValueError('Missing or invalid Madeira archive source: ' + name)
            mode = path.stat().st_mode & 0o111
            if bool(mode) != bool(info.external_attr >> 16 & 0o111):
                raise ValueError('Madeira archive source mode changed: ' + name)
            original = archive.read(info)
            actual = path.read_bytes()
            if actual != original and (name not in ADAPTERS or actual != ADAPTERS[name](original.decode()).encode()):
                raise ValueError('Madeira archive source has local changes: ' + name)


def require_root(upstream):
    revision = subprocess.check_output(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], text=True).strip()
    if revision != SOURCE['revision']:
        raise ValueError('Check out the pinned Madeira root before extracting its dependencies')
    for name, expected in SOURCE['dependencies'].items():
        revision = subprocess.check_output(['git', '-C', str(upstream), 'rev-parse', 'HEAD:' + name], text=True).strip()
        if revision != expected:
            raise ValueError('Madeira root component pin does not match the archive: ' + name)


def initialize(upstream=UPSTREAM, local_archive=None):
    require_root(upstream)
    path = archive_path(upstream)
    if path.exists():
        verify_sources(upstream)
        return
    if shutil.disk_usage(upstream).free < 22 * 1024**3:
        raise ValueError('Madeira source setup needs 20 GiB reserve plus 2 GiB for extraction')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='extract-', dir=path.parent) as scratch:
        stage = Path(scratch)
        download = stage / path.name
        if local_archive:
            shutil.copyfile(local_archive, download)
        else:
            subprocess.run(['curl', '--fail', '--location', '--retry', '3', '--max-time', '300',
                            '--max-filesize', str(ARCHIVE['size']), '--output', str(download), ARCHIVE['url']], check=True)
        info = download.stat()
        verify_archive(download, info.st_size, info.st_mtime_ns)
        for name in SOURCE['dependencies']:
            dest = upstream / name
            if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
                raise ValueError('Preserve the existing Madeira component before initializing: ' + str(dest))
        with ZipFile(download) as archive:
            files, _ = inventory(archive)
            for name, info in files.items():
                dest = stage / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, dest.open('xb') as output:
                    shutil.copyfileobj(source, output)
                dest.chmod(0o755 if info.external_attr >> 16 & 0o111 else 0o644)
        installed = []
        try:
            for name in SOURCE['dependencies']:
                (stage / name).rename(upstream / name)
                installed.append(name)
            download.rename(path)
        except OSError:
            for name in installed:
                (upstream / name).rename(stage / name)
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='Use an existing verified download')
    args = parser.parse_args()
    initialize(local_archive=args.archive)
