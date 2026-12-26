# AIM Official DLL Reference Wrapper

Tools to compare libxrk lap times against the official AIM MatLabXRK DLL.

**Note:** The DLL is proprietary AIM software and is NOT included in this repository.

See the [four-way audit](AUDIT.md) for whole-corpus and synthetic tests against the Cython, Rust and Construct readers.

## Quick Start

### 1. Install Wine (if not already installed)

```bash
# Ubuntu/Debian
sudo apt-get update && sudo apt-get install -y wine64

# Fedora
sudo dnf install wine

# macOS (not recommended - use a Linux VM)
brew install --cask wine-stable
```

### 2. Run the Setup Script

```bash
cd tests/reference_dll
./setup_dll_comparison.sh
```

This script will:
- Verify Wine is installed
- Download the DLL from https://github.com/laz-/xrk
- Set up Windows Python (embeddable) for Wine
- Test that everything works

### 3. Run the Comparison

```bash
# From project root
poetry run python tests/reference_dll/full_comparison.py
```

## Manual Setup

If you prefer to set things up manually:

### Download the DLL

Option A - Clone the xrk repo:
```bash
git clone --depth 1 https://github.com/laz-/xrk.git /tmp/xrk
cp /tmp/xrk/MatLabXRK-2017-64-ReleaseU.dll tests/reference_dll/
```

Option B - Download from AIM (if available):
- Documentation: https://www.aim-sportline.com/download/software/doc/how-to-access-xrk-files-data-without-aim-software_101.pdf

### Setup Windows Python for Wine

```bash
cd /tmp
curl -L -o python-3.12.0-embed-amd64.zip \
  "https://www.python.org/ftp/python/3.12.0/python-3.12.0-embed-amd64.zip"
mkdir -p python-embed
python3 -c "import zipfile; zipfile.ZipFile('python-3.12.0-embed-amd64.zip').extractall('python-embed')"
```

### Run Comparison Manually

```bash
WINEDEBUG=-all wine /tmp/python-embed/python.exe \
  Z:/path/to/libxrk/tests/reference_dll/wine_compare.py \
  Z:/tmp/dll-scratch/test.xrk
```

Give the DLL a copy of the file under an ASCII path in a scratch directory
(here `cp tests/test_data/aim_official/test.xrk /tmp/dll-scratch/`), not the
original:

- The DLL cannot open a non-ASCII path, such as a RaceStudio export with a
  Japanese session name. Its `open_file` takes an ANSI string, and Wine mangles
  non-ASCII command-line arguments outside a UTF-8 locale.
- The DLL writes next to its input: an `.xrz` gets a decompressed sibling
  `.xrk`, and `<name>.NNN.tmp` scratch files are left behind.

The spec tests do this for every DLL call (`_run_dll_script` in
`spec/tests/conftest.py`). The comparison scripts in this directory pass the
path they are given straight to Wine.

## Selecting the 2026 DLL

Follow the [four-way audit](AUDIT.md) for both builds. Keep the 64-bit
2026 distribution and its dependencies together outside the checkout.
Select the vendor library with `--dll`. The default remains the 2018 DLL.
Use `audit_pairs` for comparisons of manifest exports. The older
`exhaustive_comparison.py` command assumes legacy GPS units.

The DLL-backed spec tests (`spec/tests/conftest.py`) use the 2018 DLL and
`/usr/lib/wine/wine64` by default. Set `LIBXRK_AIM_DLL` to the path of
another DLL file and `LIBXRK_WINE` to another Wine binary or wrapper script
to select them; a path that does not exist fails the tests instead of
skipping them. `WINEPREFIX` is passed on to Wine when it is set. For the
2026 DLL under Wine 9.0, which cannot open an XRZ otherwise, use a wrapper
that fixes the staging-directory permissions with a prefix whose Wine server
was started through that wrapper:
`LIBXRK_AIM_DLL=/path/to/MatLabXRK-2022-64-ReleaseU.dll
LIBXRK_WINE=/path/to/wine-wrapper WINEPREFIX=/path/to/prefix just spec-test`.

## Corpus Extraction

Use `extract_manifest.py` to capture the DLL's whole-session output. Each
manifest line is a JSON object with a unique `id`, an absolute XRK or XRZ
`path` and a lowercase hex `sha256`. The runner verifies the copied input before
opening it under its original extension in an ASCII scratch directory.

```bash
out=$(mktemp -d)
uv run --no-project python tests/reference_dll/extract_manifest.py \
  manifest.jsonl "$out" --per-lap --xrz-fallback
```

Use `--wine`, `--python` and `--dll` to point to existing setup files, and
`--workers` to process multiple inputs concurrently. The output directory
should be dedicated to this run. `--resume` reuses successful outputs that
match the manifest hash, extension, extractor fingerprint and requested
options. The process exits nonzero if any input lacks a complete extract.

- `<id>.bin` uses the existing XDLL v1 format. Read it with
  `exhaustive_comparison.read_dll_binary`. It contains the DLL's float64
  timestamps and sample values for every regular, derived GPS and raw GPS
  channel, followed by laps and the five textual session fields. In the
  2018 DLL build, whole-session derived GPS timestamps are in milliseconds.
  Regular and raw GPS timestamps and lap start and duration are in seconds.
- `<id>.json` contains the DLL build date and time, raw session `struct tm`,
  query totals, null strings, return codes and extraction status.
  `partial` marks a completed binary with failed queries. Refer to the
  corresponding API and indexes in `errors` before comparing those entries.
  `rejected`, `timeout` and `error` have no binary.
- `<id>.laps.bin`, enabled by `--per-lap`, stores time and value arrays
  returned directly from the DLL's per-lap API. Each
  `groups[group].lap_channels[channel_index][lap_index]` entry in the JSON
  gives the sample count and byte offset. At that offset are the little-endian
  float64 times in seconds followed by the same number of little-endian
  float64 values.
- `--xrz-fallback` retries a failed native XRZ extraction with its zlib payload
  as a separate XRK. The JSON marks this as `decompressed_xrz` and retains the
  native attempt. If the manifest includes `payload`, the runner also verifies
  the decompressed SHA-256 before opening the fallback.

## Files

| File | Description |
|------|-------------|
| `setup_dll_comparison.sh` | Automated setup script |
| `wine_compare.py` | Standalone script for Wine Python (no dependencies) |
| `full_comparison.py` | Compares DLL vs libxrk for all test files |
| `compare_laps.py` | Detailed comparison with formatted output |
| `print_laps.py` | Print libxrk lap times (no Wine/DLL needed) |
| `aim_dll_wrapper.py` | Python ctypes wrapper (reference only) |
| `COMPARISON_REPORT.md` | Latest comparison results |

## Troubleshooting

### "wine: failed to open" error
The Wine Python setup may be missing. Re-run the setup script.

### "Failed to open file", or a result with no channels
The DLL could not open the path. Check that it exists and is ASCII; see "Run
Comparison Manually" above.

### DLL not loading
Make sure you're using 64-bit Wine (`wine64` or `wine` on 64-bit systems).

### Permission denied
Make the setup script executable: `chmod +x setup_dll_comparison.sh`
