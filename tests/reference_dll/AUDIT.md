# Four-way XRK and XRZ audit

The suite compares the Cython and Rust extension entry points, the executable Construct specification and a real export from the AiM MatLabXRK DLL. Generating test inputs and testing the three open readers requires no Wine installation. Keep captures, manifests and reports outside the checkout. They contain filenames, driver information and telemetry. Use a fresh directory for each revision and DLL. Only read locally generated, trusted pickles.

## Run

Use the Python and native toolchains required by libxrk. The example assumes Wine, a 64-bit Windows embeddable Python, a dedicated Wine prefix and either the August 2018 build or the [November 2026 official x64 build](https://www.aim-sportline.com/docs/racestudio3/html/xrk-dll.html). Keep the accompanying DLL dependencies together. Set `WIN_PYTHON` to the absolute path of python.exe and `AIM_DLL` to the absolute path of the selected vendor DLL. Use a writable ASCII path for the audit directory. The DLL creates files beside its input, so the extractor copies each source to its own temporary directory and checks the SHA-256.

```bash
uv sync --locked
out=$(mktemp -d)
uv run python -m spec.audit_inventory tests/test_data/aim_official > "$out/manifest.jsonl"
uv run python -m spec.tests.synthetic_cases "$out/synthetic" > "$out/synthetic.jsonl"
uv run python -m spec.tests.synthetic_cases "$out/controls" --src-controls > "$out/controls.jsonl"
cat "$out/manifest.jsonl" "$out/synthetic.jsonl" "$out/controls.jsonl" > "$out/all.jsonl"
uv run python -m spec.audit_parsers "$out/all.jsonl" "$out/core" \
  --spec-output "$out/spec" --jobs 2

# Wine can use an already initialized prefix.
export WINEPREFIX="$out/wine64"
mkdir -p "$WINEPREFIX"
WINEDEBUG=-all wineboot -u
uv run python -m tests.reference_dll.extract_manifest "$out/all.jsonl" "$out/dll" \
  --python "$WIN_PYTHON" --dll "$AIM_DLL" --workers 2 --per-lap --timeout 600 || echo "Review DLL sidecars"
# Retain rejections in the inventory. Only score rows with completed exports.
uv run python - "$out" > "$out/accepted.jsonl" <<'PYTHON'
import json, sys
from tests.reference_dll.audit_pairs import failed_raw_slots
from pathlib import Path
root = Path(sys.argv[1])
for entry in map(json.loads, (root / "all.jsonl").read_text().splitlines()):
    data = json.loads((root / "dll" / (entry["id"] + ".json")).read_text())
    try:
        failed_raw_slots(data)
    except ValueError:
        if data["status"] not in {"partial", "rejected"}:
            raise
    else:
        print(json.dumps(entry))
PYTHON
uv run python -m tests.reference_dll.audit_pairs "$out/accepted.jsonl" "$out" --jobs 2
uv run pytest -q spec/tests/test_src_controls.py spec/tests/test_audit_parsers.py \
  tests/reference_dll/test_extract_manifest.py tests/reference_dll/test_audit_pairs.py
# Optional integration assertions on locally generated synthetic captures
LIBXRK_AUDIT_DIR="$out" uv run pytest -q tests/reference_dll/test_audit_exports.py
```

The inventory groups exact byte copies and records all alternate paths. It preserves distinct compressed inputs. The real corpus can take tens of minutes or longer on a many-core machine and requires substantial disk space for uncompressed double arrays. Large Construct parses can take several GB each. Increase parallelism only after measuring memory on the largest inputs.

The extractor exits nonzero even for partial captures. Check every sidecar. The 2018 DLL can return -3 from both GPS count APIs on inputs without usable GPS. The 2026 DLL can return unnamed raw slots with sample-count errors. Distinguish these cases from successful reads of zero samples. For timeouts retry the affected manifest subset in a new output directory, omitting `--per-lap` if necessary. An optional `--xrz-fallback` result is explicitly labeled and does not establish that the DLL read the original XRZ. The comparator accepts unavailable GPS groups (-3), raw GPS slot failures and raw GPS lap errors. Missing groups contribute no samples. Failed whole-session slots retain their errors and receive no score. Per-lap arrays are separate from the whole-session comparison. Inspect partial and rejected sidecars separately. To audit more recordings, pass their directories as additional arguments to `spec.audit_inventory`.

The separate `--src-controls` suite inserts one SRC frame from the public sample after the first CNF. On the 2026 DLL this lets the decoder tests proceed through the configuration check. The intentionally damaged Adler checksum still prevents opening. Preserve the original and paired outcomes separately.

When using Wine, check that a known-good vendor XRZ opens before interpreting a batch of −2 failures. Wine 9.0 on Linux was observed to create private `.aim-extract-*` directories with no owner permissions. Reproduce on Windows or correct the host staging-directory permissions in a private test environment. For a comparison of compressed input, require `mode == "native"` and the original hash.

## Read the evidence

* Each `core/ID.json` records parser status, warnings, message counts, channel sizes and three pairwise comparisons. Inspect missing streams and lengths before comparing positional counters. Equal numeric floating-point values may differ in sign bits or NaN payloads. Arrow field nullability, physical types, metadata and ordering are separate dimensions.
* The reference adapter builds a LogFile view from Construct data. It projects V2/V3 expansion messages using the documented sample priorities and reports the original accessor row counts in `expansion_projection`. The adapter, Cython and Rust all use the Rust GPS processor. This is one GPS algorithm with three input collectors. The audit also checks raw NAV-SOL ECEF values against the separate DLL implementation.
* Each `dll/ID.json` records library identification, query errors and counts. `ID.bin` holds whole-session samples. Optional `ID.laps.bin` holds the separately queried lap arrays. See the extractor for layout. The DLL exposes no Arrow schema, source IDs or complete session dictionary.
* Each `comparisons/ID.json` compares the DLL with each successful parser. Sample counts, unmatched names, units, time shifts and value deltas are independent. Regular and raw GPS timestamps use seconds in both builds. Whole-session derived GPS timestamps use milliseconds on August 1, 2018 and seconds on November 25, 2026. The comparator selects this convention by DLL SHA-256 and stops on unknown builds. ITOW values remain milliseconds. Week N values count weeks. Regular display aliases allow spaces for underscores and a trailing ` (not logged)` only for unique targets, reserving synthesized GPS names when present. Unnamed raw placeholders have null targets. Check both unit fields before interpreting value deltas. The comparator uses exported values without unit conversions. The join permits 1 ns of conversion noise at an integer millisecond and matches the nth duplicate to the nth duplicate. Positional comparison also runs when the grids differ. No clock offset is fitted. Off-grid and one-sided rows cannot count as exact matches. Zero overlap is untested.
* Values are widened to binary64 for the DLL comparison. `bits` counts differing bit patterns. `unequal` treats two NaNs as equal. `beyond` counts nonfinite disagreements and finite errors above `1e-8 + 1e-5 * abs(DLL)`. This diagnostic does not define equivalence. `maximum` is the largest finite absolute error. Aligned witnesses contain the joined index, DLL value, reader value, millisecond, DLL index and reader index. `interpolation` evaluates a second view of derived GPS by linear interpolation of the DLL series at covered library times, with no extrapolation. Raw ECEF also has integer centimeter or centimeter-per-second comparisons.
* Session strings in the binary preserve the DLL's bytes using a Latin-1 mapping. The API exposes no reliable encoding tag. Compare only the six calendar and clock fields in its session time structure. Compare lap starts and durations in milliseconds. Lap type and lap number have no equivalent on this DLL interface.

### GPS controls (#197)

Use the November 25 2026 build (15:24:36), SHA-256
`a137bd447889f99d90fc34b7fc515edae5c4d2f95024c77d1a0c228abe4c3da4`.
Each input runs in a fresh process with vendor default GPS sampling
(`set_GPS_sample_freq` uncalled). The sidecar fingerprints this setting and the loaded
DLL. With `--gps-only`, the regular section is empty and whole-session laps are retained.

```bash
uv run python -m spec.tests.synthetic_cases "$out/gps" --gps-controls > "$out/gps.jsonl"
uv run python -m tests.reference_dll.extract_manifest "$out/gps.jsonl" "$out/gps-dll" \
  --python "$WIN_PYTHON" --dll "$AIM_DLL" --gps-only
(cd "$out/gps-dll" && python -m zipfile -c "$out/gps_controls.zip" syn-*.bin syn-*.json)
```

For recordings, run the inventory above, capture into `$out/dll` with
`--gps-only` and run the following command. Keep its output private.

```bash
uv run python -m tests.reference_dll.audit_gps "$out/manifest.jsonl" "$out" --jobs 4 > "$out/gps-report.jsonl"
```

The last line totals files and distinct GPS byte streams. Raw comparisons
preserve source order, aligning unequal lengths by ordered iTOW matches.
Field changes use cm, cm/s, satellite count, ms and weeks. Time differences
compare the DLL clock to public timestamps. Corrected logger counts cover
unmatched rows only. Derived comparisons use the units in each row and
the exact and interpolated grids described above.

| November 2026 baseline | Files | Distinct GPS streams |
|---|---:|---:|
| Inputs | 872 | 437 |
| Raw GPS rows | 22,298,039 | 11,126,319 |
| Scored inputs | 870 | 436 |
| Matched DLL rows | 22,203,684 | 11,079,141 |
| DLL-only rows or changed raw measurements | 0 | 0 |
| Source-only rows | 93,079 | 46,540 |
| Supported partial positions | 2 | 1 |
| Supported full duplicate-time fixes | 2 | 1 |
| Matched rows with clock differences | 152,120 | 76,060 |

All original inputs opened. One XRK/XRZ pair returned -2 on every raw
sample count and no derived channels. Its 638 rows per file are unscored.
The DLL and library also differ on lap boundaries or counts in 332 files.
Before and after the change, both backends agreed on every GPS channel
and lap. No lap changed. The three streams with clock differences were unchanged.

Review of the two layouts found a partial position within a metre of both
neighbors, with the second logger word within 2 ms of GNFI, and a complete
fix with distinct position and velocity on a continuous 40 ms receiver clock.
Only the former changed output, at that row and the next velocity differences.
The latter already retained all 506 observations. No estimate or other
source-only row counts as a recovery. This measures coverage, not accuracy.
