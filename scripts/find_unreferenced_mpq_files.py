"""
Cross-reference binary path strings against MPQ file inventories.

Enumerates all files in every D2 1.13C MPQ archive, loads the Ghidra-extracted
path strings, parses indirect file references from .txt data tables, and
produces a report identifying unreferenced MPQ files that could potentially
be removed.

Usage:
  python scripts/find_unreferenced_mpq_files.py <stormlib_dll> <d2_dir> [ghidra_json]

Arguments:
  stormlib_dll  Path to StormLib_x64.dll (e.g. wasm/StormLib_x64.dll)
  d2_dir        Diablo II 1.13C install directory (e.g. C:\\Diablo2)
  ghidra_json   Optional: path to binary_path_strings.json from Ghidra script
                (default: <d2_dir>/binary_path_strings.json)

Output:
  <d2_dir>/mpq_reference_report.json  - Machine-readable results
  <d2_dir>/mpq_reference_report.txt   - Human-readable summary
"""

import ctypes
import json
import os
import re
import sys
from collections import defaultdict

# ── StormLib Setup (reused from generate-schemas.py) ─────────────────────────

def setup_stormlib(dll_path):
    storm = ctypes.WinDLL(dll_path)
    storm.SFileOpenArchive.argtypes = [ctypes.c_char_p, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
    storm.SFileOpenArchive.restype = ctypes.c_bool
    storm.SFileCloseArchive.argtypes = [ctypes.c_void_p]
    storm.SFileCloseArchive.restype = ctypes.c_bool
    storm.SFileFindFirstFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_char_p]
    storm.SFileFindFirstFile.restype = ctypes.c_void_p
    storm.SFileFindNextFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    storm.SFileFindNextFile.restype = ctypes.c_bool
    storm.SFileFindClose.argtypes = [ctypes.c_void_p]
    storm.SFileFindClose.restype = ctypes.c_bool
    storm.SFileOpenFileEx.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
    storm.SFileOpenFileEx.restype = ctypes.c_bool
    storm.SFileGetFileSize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
    storm.SFileGetFileSize.restype = ctypes.c_uint
    storm.SFileReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint), ctypes.c_void_p]
    storm.SFileReadFile.restype = ctypes.c_bool
    storm.SFileCloseFile.argtypes = [ctypes.c_void_p]
    storm.SFileCloseFile.restype = ctypes.c_bool
    storm.SFileHasFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    storm.SFileHasFile.restype = ctypes.c_bool
    return storm

MPQ_OPEN_READ_ONLY = 0x00000100

def list_all_files(storm, archive_handle):
    """List all files in an MPQ archive using wildcard enumeration."""
    files = []
    fd = (ctypes.c_ubyte * 604)()
    fh = storm.SFileFindFirstFile(archive_handle, b"*", fd, None)
    if not fh:
        return files
    name = ctypes.string_at(fd).decode("ascii", errors="replace")
    if not name.startswith("("):  # Skip internal MPQ metadata
        files.append(name)
    while storm.SFileFindNextFile(fh, fd):
        name = ctypes.string_at(fd).decode("ascii", errors="replace")
        if not name.startswith("("):
            files.append(name)
    storm.SFileFindClose(fh)
    return files

def read_mpq_file(storm, archive_handle, file_path):
    """Read a file from an MPQ archive."""
    fh = ctypes.c_void_p()
    if not storm.SFileOpenFileEx(archive_handle, file_path.encode("ascii", "replace"), 0, ctypes.byref(fh)):
        return None
    high = ctypes.c_uint(0)
    sz = storm.SFileGetFileSize(fh.value, ctypes.byref(high))
    if sz == 0 or sz == 0xFFFFFFFF:
        storm.SFileCloseFile(fh.value)
        return None
    buf = (ctypes.c_ubyte * sz)()
    rd = ctypes.c_uint(0)
    storm.SFileReadFile(fh.value, buf, sz, ctypes.byref(rd), None)
    storm.SFileCloseFile(fh.value)
    return bytes(buf[:rd.value])


# ── MPQ Enumeration ──────────────────────────────────────────────────────────

# D2 MPQ files in load priority order (highest priority first)
# patch_d2.mpq overrides d2exp.mpq overrides d2data.mpq
MPQ_PRIORITY = [
    "patch_d2.mpq",
    "d2exp.mpq",
    "d2data.mpq",
    "d2char.mpq",
    "d2sfx.mpq",
    "d2music.mpq",
    "d2speech.mpq",
    "d2video.mpq",
]

def enumerate_mpqs(storm, d2_dir):
    """Open and enumerate all files in all D2 MPQ archives."""
    mpq_inventory = {}  # {mpq_name: [file_paths]}
    master_files = {}   # {normalized_path: {mpqs: [mpq_names], original: path}}

    # Find all MPQ files (both known priority ones and any extras)
    found_mpqs = []
    for f in os.listdir(d2_dir):
        if f.lower().endswith(".mpq"):
            found_mpqs.append(f)

    # Sort by priority (known ones first, then alphabetical)
    priority_lower = [m.lower() for m in MPQ_PRIORITY]
    def sort_key(name):
        nl = name.lower()
        if nl in priority_lower:
            return (0, priority_lower.index(nl))
        return (1, nl)
    found_mpqs.sort(key=sort_key)

    print(f"Found {len(found_mpqs)} MPQ files:")
    for m in found_mpqs:
        print(f"  {m}")
    print()

    for mpq_name in found_mpqs:
        mpq_path = os.path.join(d2_dir, mpq_name)
        handle = ctypes.c_void_p()
        if not storm.SFileOpenArchive(mpq_path.encode(), 0, MPQ_OPEN_READ_ONLY, ctypes.byref(handle)):
            print(f"  WARNING: Could not open {mpq_name}")
            continue

        files = list_all_files(storm, handle.value)
        mpq_inventory[mpq_name] = files
        print(f"  {mpq_name}: {len(files)} files")

        for f in files:
            norm = normalize_path(f)
            if norm not in master_files:
                master_files[norm] = {"mpqs": [], "original": f}
            master_files[norm]["mpqs"].append(mpq_name)

        storm.SFileCloseArchive(handle.value)

    return mpq_inventory, master_files, found_mpqs


# ── .txt Table Indirect References ───────────────────────────────────────────

# Columns in .txt files known to contain file path values or path fragments.
# Maps txt filename -> list of column names to extract.
TXT_PATH_COLUMNS = {
    "armor.txt":       ["flippyfile", "invfile", "uniqueinvfile", "setinvfile"],
    "weapons.txt":     ["flippyfile", "invfile", "uniqueinvfile", "setinvfile"],
    "misc.txt":        ["flippyfile", "invfile", "uniqueinvfile", "setinvfile"],
    "setitems.txt":    ["invfile", "flippyfile"],
    "uniqueitems.txt": ["invfile", "flippyfile"],
    "itemtypes.txt":   ["invgfx1", "invgfx2", "invgfx3", "invgfx4", "invgfx5", "invgfx6"],
    "Missiles.txt":    ["CelFile"],
    "overlay.txt":     ["Filename"],
    "sounds.txt":      ["FileName"],
    "levels.txt":      ["EntryFile"],
}

# Known path prefixes for item graphics
# D2 inventory graphics live under data\global\items\
# Flippy files also under data\global\items\
ITEM_GFX_PREFIX = "data\\global\\items\\"

# Known path prefixes for other file types
KNOWN_PATH_PATTERNS = {
    "dc6": "data\\global\\items\\",
    "dcc": "data\\global\\",
    "wav": "data\\",
    "smk": "data\\",
}

def parse_txt_data(raw_data):
    """Parse tab-delimited txt file into headers + rows."""
    text = raw_data.decode("latin-1")
    lines = [l for l in text.split("\n") if l.strip()]
    if not lines:
        return [], []
    headers = lines[0].rstrip("\r").split("\t")
    rows = []
    for line in lines[1:]:
        cells = line.rstrip("\r").split("\t")
        if cells and cells[0].strip().lower() == "expansion":
            continue
        rows.append(cells)
    return headers, rows

def extract_txt_path_references(storm, d2_dir, found_mpqs):
    """Extract file path values from .txt data tables inside MPQ archives."""
    txt_refs = set()  # Set of normalized path values

    # Open patch_d2.mpq first (highest priority), then d2exp, then d2data
    data_mpqs = [m for m in found_mpqs if m.lower() in (
        "patch_d2.mpq", "d2exp.mpq", "d2data.mpq"
    )]

    # Track which txt files we've already read (use highest priority)
    read_txts = set()

    for mpq_name in data_mpqs:
        mpq_path = os.path.join(d2_dir, mpq_name)
        handle = ctypes.c_void_p()
        if not storm.SFileOpenArchive(mpq_path.encode(), 0, MPQ_OPEN_READ_ONLY, ctypes.byref(handle)):
            continue

        for txt_name, columns in TXT_PATH_COLUMNS.items():
            if txt_name.lower() in read_txts:
                continue

            # Try reading from data\global\excel\ path
            full_path = f"data\\global\\excel\\{txt_name}"
            raw = read_mpq_file(storm, handle.value, full_path)
            if raw is None:
                continue

            read_txts.add(txt_name.lower())
            headers, rows = parse_txt_data(raw)
            if not headers:
                continue

            # Build column index map (case-insensitive)
            header_lower = {h.lower(): i for i, h in enumerate(headers)}

            for col_name in columns:
                col_idx = header_lower.get(col_name.lower())
                if col_idx is None:
                    continue

                for row in rows:
                    if col_idx < len(row):
                        val = row[col_idx].strip()
                        if val and val != "0" and val != "none" and val != "xxx":
                            txt_refs.add(val)

        storm.SFileCloseArchive(handle.value)

    return txt_refs


# ── Path Normalization ───────────────────────────────────────────────────────

def normalize_path(p):
    """Normalize a file path for comparison."""
    return p.replace("/", "\\").lower().strip()

def get_path_suffix(p):
    """Get the filename or last path components for suffix matching."""
    norm = normalize_path(p)
    parts = norm.rsplit("\\", 1)
    return parts[-1] if parts else norm

def get_extension(p):
    """Get file extension."""
    _, ext = os.path.splitext(p)
    return ext.lower()

# Known-required files that may not appear in binary strings but are
# essential for the game engine to function.
KNOWN_REQUIRED_PATTERNS = [
    r"^data\\local\\font\\",
    r"^data\\global\\palette\\",
    r"^data\\local\\lng\\",
    r".*\.tbl$",  # String tables
    r"^\(listfile\)$",
    r"^\(attributes\)$",
    r"^\(signature\)$",
]

def is_known_required(norm_path):
    """Check if a file matches a known-required pattern."""
    for pattern in KNOWN_REQUIRED_PATTERNS:
        if re.match(pattern, norm_path):
            return True
    return False


# ── Format String Expansion ─────────────────────────────────────────────────

# Known character class tokens used in path construction
CHAR_TOKENS = ["AM", "SO", "NE", "PA", "BA", "DZ", "AI"]  # Amazon, Sorc, Necro, Pally, Barb, Druid, Assassin

# Known armor types
ARMOR_TOKENS = ["LIT", "MED", "HVY"]

# Known component tokens
COMPONENT_TOKENS = ["HD", "TR", "LG", "RA", "LA", "RH", "LH", "SH", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]

# Known animation mode tokens
ANIM_MODE_TOKENS = [
    "DT", "NU", "WL", "RN", "GH", "TN", "TW", "A1", "A2", "BL", "SC",
    "S1", "S2", "S3", "S4", "DD", "KB", "SQ",
]

def expand_format_strings(format_patterns):
    """Attempt to expand format-string patterns into concrete paths.

    This is best-effort. D2 uses patterns like:
      data\\global\\chars\\%s\\%s%s%s.dcc
    which expand to e.g.:
      data\\global\\chars\\AM\\AMLITNUA1DHS.dcc

    We return a set of 'known prefix' patterns rather than full expansion
    (which would be combinatorially explosive).
    """
    expanded_prefixes = set()

    for entry in format_patterns:
        val = entry.get("value", "")
        norm = normalize_path(val)

        # Extract the fixed prefix before the first format specifier
        match = re.match(r"^(.*?)%[sd]", norm)
        if match:
            prefix = match.group(1)
            if prefix:
                expanded_prefixes.add(prefix)

    return expanded_prefixes


# ── Main Cross-Reference Logic ───────────────────────────────────────────────

def cross_reference(master_files, binary_strings, txt_refs, format_prefixes):
    """Cross-reference MPQ files against binary strings and txt table values.

    Returns categorized results:
      referenced:    MPQ files matched by binary strings or txt tables
      unreferenced:  MPQ files not matched by anything
      known_required: Files matching essential patterns despite no string match
      broken_refs:   Binary strings pointing to files not in any MPQ
    """
    # Build lookup sets for binary string values (normalized)
    binary_norm = set()       # Exact normalized paths from binaries
    binary_suffixes = set()   # Just filenames/suffixes for fuzzy matching
    binary_raw = {}           # norm -> original entry for reporting

    for prog_name, data in binary_strings.get("binaries", {}).items():
        for entry in data.get("literal_paths", []):
            val = entry.get("value", "")
            norm = normalize_path(val)
            binary_norm.add(norm)
            binary_raw[norm] = {"binary": prog_name, **entry}

            suffix = get_path_suffix(norm)
            binary_suffixes.add(suffix)

    # Normalize txt refs and build suffix set
    txt_norm = set()
    txt_suffixes = set()
    for val in txt_refs:
        norm = normalize_path(val)
        txt_norm.add(norm)
        txt_suffixes.add(get_path_suffix(norm))

        # Also try with common path prefixes
        ext = get_extension(val)
        if ext in (".dc6", ".dcc"):
            # Item graphics often stored as just filename without path
            full = normalize_path(ITEM_GFX_PREFIX + val)
            txt_norm.add(full)

    # Categorize each MPQ file
    referenced = {}       # norm_path -> {mpqs, match_type, matched_by}
    unreferenced = {}     # norm_path -> {mpqs, original}
    known_required = {}   # norm_path -> {mpqs, original, pattern}

    for norm_path, info in master_files.items():
        original = info["original"]
        mpqs = info["mpqs"]
        suffix = get_path_suffix(norm_path)

        match_type = None
        matched_by = None

        # Check 1: Exact match against binary strings
        if norm_path in binary_norm:
            match_type = "binary_exact"
            matched_by = binary_raw[norm_path].get("binary", "unknown")
        # Check 2: Suffix match against binary strings (binary may use relative path)
        elif suffix in binary_suffixes:
            match_type = "binary_suffix"
            # Find which binary had this suffix
            for n, entry in binary_raw.items():
                if get_path_suffix(n) == suffix:
                    matched_by = entry.get("binary", "unknown")
                    break
        # Check 3: Exact match against txt table values
        elif norm_path in txt_norm:
            match_type = "txt_table_exact"
            matched_by = "data_tables"
        # Check 4: Suffix match against txt table values
        elif suffix in txt_suffixes:
            match_type = "txt_table_suffix"
            matched_by = "data_tables"
        # Check 5: Format string prefix match
        else:
            for prefix in format_prefixes:
                if norm_path.startswith(prefix):
                    match_type = "format_string_prefix"
                    matched_by = f"pattern:{prefix}%s..."
                    break

        if match_type:
            referenced[norm_path] = {
                "mpqs": mpqs,
                "original": original,
                "match_type": match_type,
                "matched_by": matched_by,
            }
        elif is_known_required(norm_path):
            known_required[norm_path] = {
                "mpqs": mpqs,
                "original": original,
                "pattern": "known_required",
            }
        else:
            unreferenced[norm_path] = {
                "mpqs": mpqs,
                "original": original,
            }

    # Find broken references (binary strings not in any MPQ)
    all_mpq_norms = set(master_files.keys())
    all_mpq_suffixes = {get_path_suffix(n) for n in all_mpq_norms}

    broken_refs = {}
    for norm, entry in binary_raw.items():
        suffix = get_path_suffix(norm)
        if norm not in all_mpq_norms and suffix not in all_mpq_suffixes:
            # Neither exact nor suffix match in MPQ inventory
            broken_refs[norm] = entry

    return referenced, unreferenced, known_required, broken_refs


# ── Reporting ────────────────────────────────────────────────────────────────

def generate_report(mpq_inventory, referenced, unreferenced, known_required,
                    broken_refs, binary_strings, txt_refs, output_dir):
    """Generate JSON and text reports."""

    # ── JSON Report ──

    total_mpq_files = sum(len(files) for files in mpq_inventory.values())

    json_report = {
        "version": "1.13c",
        "summary": {
            "total_mpq_files": total_mpq_files,
            "unique_mpq_files": len(referenced) + len(unreferenced) + len(known_required),
            "referenced_count": len(referenced),
            "unreferenced_count": len(unreferenced),
            "known_required_count": len(known_required),
            "broken_reference_count": len(broken_refs),
            "ghidra_string_count": binary_strings.get("total_path_strings", 0) if binary_strings else 0,
            "txt_table_ref_count": len(txt_refs),
        },
        "mpq_inventories": {
            mpq: {"file_count": len(files)} for mpq, files in mpq_inventory.items()
        },
        "referenced": {k: v for k, v in sorted(referenced.items())},
        "unreferenced": {k: v for k, v in sorted(unreferenced.items())},
        "known_required": {k: v for k, v in sorted(known_required.items())},
        "broken_references": {k: v for k, v in sorted(broken_refs.items())},
    }

    json_path = os.path.join(output_dir, "mpq_reference_report.json")
    with open(json_path, "w") as f:
        json.dump(json_report, f, indent=2)
    print(f"\nJSON report: {json_path}")

    # ── Text Report ──

    txt_path = os.path.join(output_dir, "mpq_reference_report.txt")
    with open(txt_path, "w") as f:
        f.write("=" * 80 + "\n")
        f.write("DIABLO II 1.13C - MPQ FILE REFERENCE ANALYSIS\n")
        f.write("=" * 80 + "\n\n")

        f.write("SUMMARY\n")
        f.write("-" * 40 + "\n")
        f.write(f"Total files across all MPQs:  {total_mpq_files}\n")
        f.write(f"Unique files (deduplicated):  {len(referenced) + len(unreferenced) + len(known_required)}\n")
        f.write(f"Referenced by binaries/tables: {len(referenced)}\n")
        f.write(f"Known-required (engine):      {len(known_required)}\n")
        f.write(f"Potentially unreferenced:     {len(unreferenced)}\n")
        f.write(f"Broken references in binary:  {len(broken_refs)}\n")
        if binary_strings:
            f.write(f"Ghidra path strings found:    {binary_strings.get('total_path_strings', 0)}\n")
        f.write(f"Txt table path values:        {len(txt_refs)}\n")
        f.write("\n")

        # MPQ breakdown
        f.write("MPQ ARCHIVE BREAKDOWN\n")
        f.write("-" * 40 + "\n")
        for mpq, files in mpq_inventory.items():
            f.write(f"  {mpq}: {len(files)} files\n")
        f.write("\n")

        # Match type distribution
        match_types = defaultdict(int)
        for info in referenced.values():
            match_types[info["match_type"]] += 1
        f.write("REFERENCE MATCH TYPES\n")
        f.write("-" * 40 + "\n")
        for mt, count in sorted(match_types.items()):
            f.write(f"  {mt}: {count}\n")
        f.write("\n")

        # Unreferenced files by extension
        f.write("POTENTIALLY UNREFERENCED FILES\n")
        f.write("-" * 40 + "\n")
        f.write("(These files exist in MPQ but were NOT found in any binary\n")
        f.write(" string or data table column. Some may still be loaded by\n")
        f.write(" the engine via internal logic not captured by string analysis.)\n\n")

        ext_groups = defaultdict(list)
        for norm, info in sorted(unreferenced.items()):
            ext = get_extension(norm) or "(no ext)"
            ext_groups[ext].append((norm, info))

        for ext in sorted(ext_groups.keys()):
            items = ext_groups[ext]
            f.write(f"\n  {ext.upper() if ext != '(no ext)' else ext} ({len(items)} files):\n")
            for norm, info in items:
                mpq_list = ", ".join(info["mpqs"])
                f.write(f"    {info['original']}  [{mpq_list}]\n")

        # Broken references
        if broken_refs:
            f.write("\n\nBROKEN REFERENCES (in binaries, not in any MPQ)\n")
            f.write("-" * 40 + "\n")
            f.write("(Strings found in game binaries that don't match any MPQ file.\n")
            f.write(" May be debug paths, removed files, or runtime-constructed.)\n\n")
            for norm, info in sorted(broken_refs.items()):
                binary = info.get("binary", "?")
                f.write(f"  {info.get('value', norm)}  [from: {binary}]\n")

        # Known-required
        f.write("\n\nKNOWN-REQUIRED FILES (no string match but essential)\n")
        f.write("-" * 40 + "\n")
        for norm, info in sorted(known_required.items()):
            mpq_list = ", ".join(info["mpqs"])
            f.write(f"  {info['original']}  [{mpq_list}]\n")

    print(f"Text report: {txt_path}")

    return json_path, txt_path


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)

    stormlib_dll = os.path.abspath(sys.argv[1])
    d2_dir = os.path.abspath(sys.argv[2])
    ghidra_json_path = sys.argv[3] if len(sys.argv) > 3 else os.path.join(d2_dir, "binary_path_strings.json")

    if not os.path.isfile(stormlib_dll):
        print(f"ERROR: StormLib DLL not found: {stormlib_dll}")
        sys.exit(1)
    if not os.path.isdir(d2_dir):
        print(f"ERROR: D2 directory not found: {d2_dir}")
        sys.exit(1)

    print("=" * 60)
    print("D2 1.13C MPQ Reference Analysis")
    print("=" * 60)
    print(f"StormLib:    {stormlib_dll}")
    print(f"D2 Dir:      {d2_dir}")
    print(f"Ghidra JSON: {ghidra_json_path}")
    print()

    # Load StormLib
    print("Loading StormLib...")
    storm = setup_stormlib(stormlib_dll)

    # Phase 1: Enumerate all MPQ archives
    print("\n── Phase 1: Enumerating MPQ archives ──")
    mpq_inventory, master_files, found_mpqs = enumerate_mpqs(storm, d2_dir)
    total_files = sum(len(f) for f in mpq_inventory.values())
    unique_files = len(master_files)
    print(f"\nTotal files across all MPQs: {total_files}")
    print(f"Unique files (deduplicated): {unique_files}")

    # Phase 2: Load Ghidra binary strings
    print("\n── Phase 2: Loading binary path strings ──")
    binary_strings = None
    if os.path.isfile(ghidra_json_path):
        with open(ghidra_json_path, "r") as f:
            binary_strings = json.load(f)
        bin_count = binary_strings.get("binary_count", 0)
        str_count = binary_strings.get("total_path_strings", 0)
        print(f"Loaded {str_count} path strings from {bin_count} binaries")
    else:
        print(f"WARNING: Ghidra output not found: {ghidra_json_path}")
        print("Continuing with txt table references only.")
        print("Run the Ghidra script first for full analysis.")
        binary_strings = {"binaries": {}, "total_path_strings": 0}

    # Phase 3: Extract indirect references from .txt tables
    print("\n── Phase 3: Extracting .txt table path references ──")
    txt_refs = extract_txt_path_references(storm, d2_dir, found_mpqs)
    print(f"Found {len(txt_refs)} unique values from data tables")

    # Phase 4: Expand format string patterns
    print("\n── Phase 4: Expanding format string patterns ──")
    format_patterns = []
    for prog_name, data in binary_strings.get("binaries", {}).items():
        format_patterns.extend(data.get("format_string_patterns", []))
    format_prefixes = expand_format_strings(format_patterns)
    print(f"Extracted {len(format_prefixes)} format-string prefixes")
    for p in sorted(format_prefixes):
        print(f"  {p}*")

    # Phase 5: Cross-reference
    print("\n── Phase 5: Cross-referencing ──")
    referenced, unreferenced, known_required, broken_refs = cross_reference(
        master_files, binary_strings, txt_refs, format_prefixes
    )
    print(f"Referenced:        {len(referenced)}")
    print(f"Unreferenced:      {len(unreferenced)}")
    print(f"Known-required:    {len(known_required)}")
    print(f"Broken references: {len(broken_refs)}")

    # Phase 6: Generate reports
    print("\n── Phase 6: Generating reports ──")
    json_path, txt_path = generate_report(
        mpq_inventory, referenced, unreferenced, known_required,
        broken_refs, binary_strings, txt_refs, d2_dir
    )

    print("\n" + "=" * 60)
    print("DONE!")
    print(f"  JSON: {json_path}")
    print(f"  Text: {txt_path}")
    print("=" * 60)


if __name__ == "__main__":
    main()
