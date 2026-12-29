import * as fs from "fs";
import * as path from "path";

export interface FileReplacement {
  /** File to replace. It must already exist. */
  target: string;
  /** Edits and checks a private copy of the target. Throwing cancels everything. */
  build(stagedPath: string): void;
}

/** A replaced file that could not be put back, and where its previous version is. */
export interface UnrestoredFile {
  target: string;
  previousVersion: string;
}

export class ReplaceFilesError extends Error {
  constructor(
    message: string,
    /** True if replacing had started, so files had to be put back. */
    readonly rolledBack: boolean,
    readonly unrestored: UnrestoredFile[] = []
  ) {
    super(message);
  }
}

/**
 * Replace several files, or none of them.
 *
 * 1. Copy each target to a temporary file beside it and build the new version
 *    there. A failure here has not touched any target.
 * 2. For each target, rename the original aside and rename the new version into
 *    place. On a failure, rename every original back.
 *
 * This covers errors the process lives to see. No filesystem renames several
 * files as one step, so a power loss or killed process during step 2 can leave
 * some targets replaced, and one missing. Nothing repairs that on the next start:
 * the originals stay beside the targets as `<name>.d2w-old-*` and have to be
 * renamed back by hand.
 *
 * Returns the working files that could not be deleted after a successful replace.
 */
export function replaceFilesTogether(replacements: FileReplacement[]): string[] {
  const id = `${Date.now()}-${process.pid}`;
  const plan = replacements.map(({ target, build }) => ({
    target,
    build,
    staged: `${target}.d2w-new-${id}`,
    previous: `${target}.d2w-old-${id}`,
  }));
  const removeStaged = () => plan.forEach((file) => tryRemove(file.staged));

  for (const file of plan) {
    try {
      fs.copyFileSync(file.target, file.staged, fs.constants.COPYFILE_EXCL);
      file.build(file.staged);
      flushToDisk(file.staged);
    } catch (err) {
      removeStaged();
      throw new ReplaceFilesError(describe(file.target, err), false);
    }
  }

  const movedAside: typeof plan = [];
  for (const file of plan) {
    try {
      fs.renameSync(file.target, file.previous);
      movedAside.push(file);
      fs.renameSync(file.staged, file.target);
    } catch (err) {
      const unrestored: UnrestoredFile[] = [];
      for (const { target, previous } of movedAside.reverse()) {
        try {
          fs.renameSync(previous, target);
        } catch {
          unrestored.push({ target, previousVersion: previous });
        }
      }
      removeStaged();
      throw new ReplaceFilesError(describe(file.target, err), true, unrestored);
    }
  }

  return plan.map((file) => file.previous).filter((file) => !tryRemove(file));
}

function flushToDisk(file: string): void {
  const fd = fs.openSync(file, "r+");
  try {
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

function tryRemove(file: string): boolean {
  try {
    fs.rmSync(file, { force: true });
    return true;
  } catch {
    return false;
  }
}

function describe(target: string, err: unknown): string {
  return `${path.basename(target)}: ${err instanceof Error ? err.message : err}`;
}
