"""
Ghidra script: Extract file-path strings from all D2 1.13C binaries.

Iterates every program in the current Ghidra project, extracts all defined
strings that look like file paths (contain backslashes, known D2 file
extensions, or data\ prefixes), and writes the results to a JSON file.

Usage (inside Ghidra Script Manager):
  1. Open your D2 1.13C Ghidra project with all binaries analyzed
  2. Run this script from Window > Script Manager
  3. It will prompt for an output directory
  4. Results are written to <output_dir>/binary_path_strings.json

Can also be deployed via MCP:
  save_ghidra_script("ExtractFilePathStrings.py", <this file content>)
  run_ghidra_script("ExtractFilePathStrings.py", args="C:\\Diablo2")
"""

# @category D2Workshop
# @menupath Tools.D2 Workshop.Extract Path Strings

import json
import os
import re

from ghidra.program.util import DefinedDataIterator
from ghidra.program.model.data import StringDataType
from ghidra.program.model.mem import MemoryAccessException

# ── Configuration ───────────────────────────────────────────────────────────

# Known D2 file extensions (lowercase, with dot)
FILE_EXTENSIONS = {
    ".txt", ".dc6", ".dcc", ".dt1", ".ds1", ".wav", ".smk", ".tbl",
    ".pal", ".pl2", ".dat", ".bin", ".cof", ".ani", ".mpq", ".bmp",
    ".cel", ".tgz", ".ma", ".mp3", ".dll", ".exe", ".json", ".cfg",
    ".ini", ".log", ".d2s", ".d2x", ".d2i", ".key",
}

# Regex to detect format-string path patterns (e.g. data\global\chars\%s\...)
FORMAT_STRING_RE = re.compile(r"[%][sdc]", re.IGNORECASE)

# Min length for a string to be considered a path candidate
MIN_PATH_LENGTH = 5

# Max length - skip absurdly long strings (likely data blobs)
MAX_PATH_LENGTH = 512


def is_file_path(s):
    """Check if a string looks like a file path reference."""
    if not s or len(s) < MIN_PATH_LENGTH or len(s) > MAX_PATH_LENGTH:
        return False

    # Must be printable ASCII
    if not all(32 <= ord(c) < 127 for c in s):
        return False

    sl = s.lower().strip()

    # Contains backslash path separator (D2 uses backslashes internally)
    if "\\" in sl:
        return True

    # Contains forward slash (some references use forward slashes)
    if "/" in sl and not sl.startswith("http"):
        # Must also look path-like (has extension or directory structure)
        if "." in sl or sl.count("/") >= 2:
            return True

    # Known D2 path prefixes
    path_prefixes = (
        "data\\", "data/",
        "d2data", "d2exp", "d2char", "d2sfx", "d2music", "d2speech", "d2video",
        "patch_d2",
    )
    for prefix in path_prefixes:
        if sl.startswith(prefix):
            return True

    # Has a known file extension
    for ext in FILE_EXTENSIONS:
        if sl.endswith(ext):
            return True

    # Format string pattern for path construction (e.g. "%s\\%s\\%s%s.dcc")
    if FORMAT_STRING_RE.search(s) and ("\\" in s or "/" in s):
        return True

    return False


def get_xref_count(program, addr):
    """Count references to an address."""
    refs = program.getReferenceManager().getReferencesTo(addr)
    count = 0
    for _ in refs:
        count += 1
    return count


def extract_defined_strings(program):
    """Extract all defined string data from a program."""
    results = []
    try:
        for data in DefinedDataIterator.definedStrings(program):
            try:
                value = data.getDefaultValueRepresentation()
                # Strip surrounding quotes if present
                if value and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                    value = value[1:-1]

                if is_file_path(value):
                    addr = data.getAddress()
                    results.append({
                        "address": str(addr),
                        "value": value,
                        "xref_count": get_xref_count(program, addr),
                        "source": "defined",
                    })
            except Exception:
                continue
    except Exception as e:
        print("  Warning: Error iterating defined strings: %s" % str(e))
    return results


def scan_rdata_for_strings(program):
    """Scan .rdata and .data sections for raw ASCII strings not yet defined."""
    results = []
    memory = program.getMemory()
    listing = program.getListing()

    target_sections = [".rdata", ".data", ".text"]
    for block in memory.getBlocks():
        block_name = block.getName().lower()
        if block_name not in target_sections:
            continue
        if not block.isInitialized():
            continue

        start = block.getStart()
        end = block.getEnd()
        size = end.subtract(start) + 1

        if size > 50 * 1024 * 1024:  # Skip blocks > 50MB
            continue

        try:
            # Use Java byte array for Jython compatibility
            from jarray import zeros
            buf = zeros(size, 'b')  # signed byte array
            memory.getBytes(start, buf)

            # Scan for null-terminated ASCII strings
            i = 0
            while i < len(buf):
                # Convert signed byte to unsigned
                b = buf[i] & 0xFF
                if 32 <= b < 127:
                    j = i
                    while j < len(buf) and 32 <= (buf[j] & 0xFF) < 127:
                        j += 1
                    # Must be null-terminated (or at end of block)
                    if j < len(buf) and (buf[j] & 0xFF) == 0:
                        chars = []
                        for k in range(i, j):
                            chars.append(chr(buf[k] & 0xFF))
                        s = "".join(chars)
                        if is_file_path(s):
                            addr = start.add(i)
                            # Skip if already defined as data
                            existing = listing.getDataAt(addr)
                            if existing is None:
                                results.append({
                                    "address": str(addr),
                                    "value": s,
                                    "xref_count": get_xref_count(program, addr),
                                    "source": "raw_scan",
                                })
                        i = j + 1
                    else:
                        i = j + 1
                else:
                    i += 1
        except (MemoryAccessException, Exception) as e:
            print("  Warning: Error scanning block %s: %s" % (block_name, str(e)))
            continue

    return results


def process_program(program):
    """Extract all file-path strings from a single program."""
    name = program.getName()
    print("Processing: %s" % name)

    all_strings = []

    # Phase 1: Defined strings (Ghidra-analyzed)
    defined = extract_defined_strings(program)
    print("  Found %d defined path strings" % len(defined))
    all_strings.extend(defined)

    # Phase 2: Raw .rdata/.data scan for undiscovered strings
    raw = scan_rdata_for_strings(program)
    print("  Found %d raw path strings" % len(raw))
    all_strings.extend(raw)

    # Deduplicate by address
    seen_addrs = set()
    unique = []
    for entry in all_strings:
        if entry["address"] not in seen_addrs:
            seen_addrs.add(entry["address"])
            unique.append(entry)

    print("  Total unique: %d" % len(unique))
    return unique


def main():
    import ghidra
    from ghidra.framework.model import ProjectDataUtils

    # Get output directory from script args or prompt
    args = getScriptArgs()
    if args and len(args) > 0:
        output_dir = args[0]
    else:
        from ghidra.util.task import ConsoleTaskMonitor
        output_dir = str(askDirectory("Select output directory", "Save"))

    output_file = os.path.join(output_dir, "binary_path_strings.json")

    # Get project and iterate all programs
    project = state.getProject()
    project_data = project.getProjectData()
    root_folder = project_data.getRootFolder()

    all_results = {}
    counter = [0]  # Mutable container for nested function access

    # Recursively find all program files in the project
    def process_folder(folder):
        files = folder.getFiles()
        for df in files:
            program_name = df.getName()
            print("\n── Opening: %s ──" % program_name)
            try:
                prog = df.getDomainObject(java.lang.Object(), True, False, monitor)
                try:
                    strings = process_program(prog)
                    all_results[program_name] = strings
                    counter[0] += len(strings)
                finally:
                    prog.release(java.lang.Object())
            except Exception as e:
                print("  ERROR opening %s: %s" % (program_name, str(e)))
                # Fallback: if this is the current program, use it directly
                if currentProgram and currentProgram.getName() == program_name:
                    print("  Using currentProgram instead...")
                    strings = process_program(currentProgram)
                    all_results[program_name] = strings
                    counter[0] += len(strings)

        # Recurse into subfolders
        for subfolder in folder.getFolders():
            process_folder(subfolder)

    # Try project-wide iteration first
    try:
        process_folder(root_folder)
    except Exception as e:
        print("Warning: Could not iterate project files: %s" % str(e))
        print("Falling back to currentProgram only...")
        if currentProgram:
            strings = process_program(currentProgram)
            all_results[currentProgram.getName()] = strings
            counter[0] = len(strings)

    total_count = counter[0]

    # Build output
    output = {
        "version": "1.13c",
        "extraction_method": "ghidra_defined_strings_plus_raw_scan",
        "binary_count": len(all_results),
        "total_path_strings": total_count,
        "binaries": {}
    }

    for prog_name, strings in sorted(all_results.items()):
        # Separate format-string patterns from literal paths
        format_strings = []
        literal_paths = []
        for entry in strings:
            if FORMAT_STRING_RE.search(entry["value"]):
                format_strings.append(entry)
            else:
                literal_paths.append(entry)

        output["binaries"][prog_name] = {
            "literal_paths": literal_paths,
            "format_string_patterns": format_strings,
            "literal_count": len(literal_paths),
            "format_string_count": len(format_strings),
        }

    # Write JSON output
    with open(output_file, "w") as f:
        json.dump(output, f, indent=2)

    print("\n" + "=" * 60)
    print("RESULTS SUMMARY")
    print("=" * 60)
    print("Output: %s" % output_file)
    print("Binaries processed: %d" % len(all_results))
    print("Total path strings: %d" % total_count)
    for prog_name, strings in sorted(all_results.items()):
        print("  %s: %d strings" % (prog_name, len(strings)))
    print("=" * 60)


# Entry point
if __name__ == "__main__" or True:  # Always run in Ghidra script context
    import java.lang
    main()
