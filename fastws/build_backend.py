r"""Maturin build backend whose editable installs skip Rust when configured with `metadata-only`, and whose wheels can include Cargo binaries.

Configure `build-backend = "fastws.build_backend"` in `pyproject.toml` to share `maturin`'s wheel and sdist hooks while letting editable installs write metadata without rebuilding Rust extensions (`prepare_metadata_for_build_editable`, `build_sdist`, and `get_requires_for_build_*` re-export `maturin`'s hooks).
"""
# - order: 5
# - title: PEP 517 build backend

__all__ = ["build_wheel", "build_editable", "prepare_metadata_for_build_wheel"]
import argparse, base64, csv, hashlib, io
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED
import maturin
from .cargo import CargoProject

METADATA_ONLY = 'metadata-only' # PEP 660 config setting set by fastws (`-C metadata-only=1`) so editable installs leave Rust builds to `cargo develop`


def _stage(config_settings, default_profile='release'):
    project = CargoProject(Path.cwd())
    if not project.native_binaries: return
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--profile')
    parser.add_argument('--release', '-r', action='store_true')
    parser.add_argument('--target')
    parser.add_argument('--features', '-F', action='append')
    parser.add_argument('--all-features', action='store_true')
    parser.add_argument('--no-default-features', action='store_true')
    parser.add_argument('--zig', action='store_true')
    parser.add_argument('--manylinux', '--compatibility')
    args, _ = parser.parse_known_args(maturin.get_maturin_pep517_args(config_settings))
    profile = args.profile or ('release' if args.release else project.maturin.get('profile', default_profile))
    project.stage_binaries(profile, args.target, args.features, args.all_features, args.no_default_features,
        zig=args.zig, manylinux=args.manylinux)


def build_wheel(
    wheel_directory:str|Path, # Directory where the wheel is written
    config_settings:dict=None, # PEP 517 config settings forwarded to `maturin`
    metadata_directory:str|Path=None, # Pre-built `.dist-info` directory, if available
)->str: # Built wheel filename
    "Stage opted-in Cargo binaries when `[tool.fastws].native-binaries` is enabled, then build a wheel with `maturin`."
    _stage(config_settings)
    return maturin.build_wheel(wheel_directory, config_settings, metadata_directory)


def build_editable(
    wheel_directory:str|Path, # Directory where the editable wheel is written
    config_settings:dict=None, # PEP 660 config settings; setting `metadata-only` skips Rust compilation
    metadata_directory:str|Path=None, # Pre-built `.dist-info` directory, if available
)->str: # Built editable wheel filename
    r"Build a metadata-only editable wheel when `config_settings` sets `metadata-only`, or stage binaries and delegate to `maturin` otherwise."
    if str((config_settings or {}).get(METADATA_ONLY, '')).lower() in ('', '0', 'false'):
        _stage(config_settings, default_profile='dev')
        return maturin.build_editable(wheel_directory, config_settings, metadata_directory)
    with TemporaryDirectory() as tmp:
        project = CargoProject(Path.cwd())
        info = Path(metadata_directory) if metadata_directory else Path(tmp)/_prepare_metadata(project, tmp, config_settings)
        name = info.name.removesuffix('.dist-info')
        tag = next(line.removeprefix('Tag: ') for line in (info/'WHEEL').read_text().splitlines() if line.startswith('Tag: '))
        files = {p.relative_to(info.parent).as_posix(): p.read_bytes() for p in info.rglob('*') if p.is_file() and p != info/'RECORD'}
        if py_src := project.py_src: files[f'{name}.pth'] = f'{py_src.resolve()}\n'.encode()
        record = f'{info.name}/RECORD'
        rows = [(path, 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode(), len(data))
            for path, data in files.items()]
        buffer = io.StringIO()
        csv.writer(buffer).writerows([*rows, (record, '', '')])
        files[record] = buffer.getvalue().encode()
        filename = f'{name}-{tag}.whl'
        with ZipFile(Path(wheel_directory)/filename, 'w', ZIP_DEFLATED) as wheel:
            for path, data in files.items(): wheel.writestr(path, data)
        return filename


def prepare_metadata_for_build_wheel(
    metadata_directory:str|Path, # Directory where `.dist-info` metadata is written
    config_settings:dict=None, # PEP 517 config settings forwarded to `maturin`
)->str: # Name of the created `.dist-info` directory
    "Ensure `tool.maturin.data` exists if configured, then delegate metadata preparation to `maturin`."
    return _prepare_metadata(CargoProject(Path.cwd()), metadata_directory, config_settings)

def _prepare_metadata(project, metadata_directory, config_settings):
    if project.data: project.data.mkdir(parents=True, exist_ok=True)
    return maturin.prepare_metadata_for_build_wheel(metadata_directory, config_settings)


prepare_metadata_for_build_editable = prepare_metadata_for_build_wheel
build_sdist = maturin.build_sdist
get_requires_for_build_wheel = maturin.get_requires_for_build_wheel
get_requires_for_build_editable = maturin.get_requires_for_build_editable
get_requires_for_build_sdist = maturin.get_requires_for_build_sdist
