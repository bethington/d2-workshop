import { spawn, spawnSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const errors = vi.hoisted(() => [] as string[]);

vi.mock("vscode", () => ({
  EventEmitter: class {
    event = () => ({ dispose() {} });
    fire() {}
  },
  Uri: {
    parse: (value: string) => {
      const match = /^([^:]+):\/\/([^/]*)(.*)$/.exec(value)!;
      return { scheme: match[1], authority: match[2], path: match[3] };
    },
  },
  workspace: {
    getConfiguration: () => ({ get: (_key: string, fallback: unknown) => fallback }),
  },
  window: {
    showInformationMessage: async () => undefined,
    showWarningMessage: async () => "Publish",
    showErrorMessage: async (message: string) => {
      errors.push(message);
    },
  },
}));

import { MpqManager } from "../mpq/mpq-manager";
import { initStormLib } from "../mpq/stormlib-wasm";
import { SaveQueue } from "./save-queue";

const repoRoot = path.resolve(__dirname, "..", "..");
const dll = path.join(repoRoot, "wasm", "StormLib_x64.dll");
const canRun =
  process.platform === "win32" &&
  spawnSync("python", ["-c", `import ctypes; ctypes.WinDLL(r"${dll}")`]).status === 0;

/** Create an empty archive, so the test needs no game files. */
function createMpq(file: string): void {
  const script = `
import ctypes, sys
storm = ctypes.WinDLL(sys.argv[1])
storm.SFileCreateArchive.argtypes = [ctypes.c_char_p, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
storm.SFileCreateArchive.restype = ctypes.c_bool
storm.SFileCloseArchive.argtypes = [ctypes.c_void_p]
h = ctypes.c_void_p()
assert storm.SFileCreateArchive(sys.argv[2].encode(), 0x100000, 64, ctypes.byref(h))
storm.SFileCloseArchive(h)
`;
  const result = spawnSync("python", ["-c", script, dll, file], { encoding: "utf-8" });
  if (result.status !== 0) throw new Error(result.stderr);
}

const ARMOR = "data/global/excel/armor.txt";
const ARMOR_BIN = "data/global/excel/armor.bin";

describe.skipIf(!canRun)("SaveQueue.publish with real MPQ archives", () => {
  let root: string;
  let mpq: MpqManager;
  let queue: SaveQueue;

  const edit = (name: string, content: string) =>
    queue.queueChange({ type: "mpq-file", uri: `d2mpq://${name}/${ARMOR}`, content });
  const text = (name: string) => Buffer.from(mpq.readFile(name, ARMOR)).toString("latin1");

  beforeEach(async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    vi.spyOn(console, "error").mockImplementation(() => {});
    errors.length = 0;
    root = fs.mkdtempSync(path.join(os.tmpdir(), "d2w-storm-"));
    await initStormLib(repoRoot);
    mpq = new MpqManager(root);
    createMpq(path.join(root, "a.mpq"));
    mpq.writeFile("a.mpq", ARMOR, Buffer.from("original"));
    mpq.writeFile("a.mpq", ARMOR_BIN, Buffer.from("compiled"));
    queue = new SaveQueue(root, mpq);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    fs.rmSync(root, { recursive: true, force: true });
  });

  it("writes the edit and removes the stale .bin", async () => {
    edit("a.mpq", "name\tac\r\nCap\t5\r\n");

    await queue.publish();

    expect(errors).toEqual([]);
    expect(text("a.mpq")).toBe("name\tac\r\nCap\t5\r\n");
    expect(mpq.hasFile("a.mpq", ARMOR_BIN)).toBe(false);
    expect(queue.getChangeCount()).toBe(0);
  }, 60_000);

  it("leaves the first archive alone when the second is not a valid archive", async () => {
    fs.writeFileSync(path.join(root, "b.mpq"), "not an archive");
    const before = fs.readFileSync(path.join(root, "a.mpq"));
    edit("a.mpq", "new a");
    edit("b.mpq", "new b");

    await queue.publish();

    expect(fs.readFileSync(path.join(root, "a.mpq")).equals(before)).toBe(true);
    expect(text("a.mpq")).toBe("original");
    expect(queue.getChangeCount()).toBe(2);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("b.mpq");
    expect(fs.readdirSync(root).sort()).toEqual([".d2workshop", "a.mpq", "b.mpq"]);
  }, 60_000);

  it("puts the first archive back when another program has the second one open", async () => {
    createMpq(path.join(root, "b.mpq"));
    const before = fs.readFileSync(path.join(root, "a.mpq"));
    edit("a.mpq", "new a");
    edit("b.mpq", "new b");

    // Reading is allowed, renaming is not (FILE_SHARE_READ without FILE_SHARE_DELETE)
    const holder = spawn("python", [
      "-c",
      `
import ctypes, sys
k = ctypes.WinDLL("kernel32")
k.CreateFileW.restype = ctypes.c_void_p
h = k.CreateFileW(sys.argv[1], 0x80000000, 1, None, 3, 0, None)
assert h != ctypes.c_void_p(-1).value
print("held", flush=True)
sys.stdin.read()
`,
      path.join(root, "b.mpq"),
    ]);
    const exited = new Promise((resolve) => holder.on("exit", resolve));
    await new Promise((resolve) => holder.stdout.once("data", resolve));
    try {
      await queue.publish();
    } finally {
      holder.stdin.end();
      await exited;
    }

    expect(errors[0]).toMatch(/put back/i);
    expect(fs.readFileSync(path.join(root, "a.mpq")).equals(before)).toBe(true);
    expect(queue.getChangeCount()).toBe(2);
  }, 60_000);
});
