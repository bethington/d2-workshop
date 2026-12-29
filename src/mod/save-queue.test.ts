import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

const ui = vi.hoisted(() => ({
  config: {} as Record<string, unknown>,
  info: [] as string[],
  warnings: [] as string[],
  errors: [] as string[],
}));

/** Lets a test make individual renames fail. Every other fs call is real. */
const disk = vi.hoisted(() => ({
  failRename: null as ((from: string, to: string) => boolean) | null,
}));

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
    getConfiguration: () => ({
      get: (key: string, fallback: unknown) => ui.config[key] ?? fallback,
    }),
  },
  window: {
    showInformationMessage: async (message: string) => {
      ui.info.push(message);
    },
    showErrorMessage: async (message: string) => {
      ui.errors.push(message);
    },
    showWarningMessage: async (message: string, options?: { modal?: boolean }) => {
      if (options?.modal) return "Publish";
      ui.warnings.push(message);
      return undefined;
    },
  },
}));

vi.mock("fs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("fs")>();
  const renameSync = (from: string, to: string) => {
    if (disk.failRename?.(String(from), String(to))) {
      throw new Error(`EBUSY: resource busy or locked, rename '${path.basename(to)}'`);
    }
    actual.renameSync(from, to);
  };
  return { ...actual, renameSync, default: { ...actual, renameSync } };
});

import { MpqManager } from "../mpq/mpq-manager";
import { SaveQueue } from "./save-queue";

type Files = Record<string, string>;

/** Stand-in for MpqManager. An "archive" is a JSON file on the real disk. */
class FakeMpqManager {
  failWrite: ((archive: string, file: string) => boolean) | null = null;
  failDelete = false;
  corruptWrites = false;

  constructor(private readonly root: string) {}

  writeFile(archive: string, file: string, data: Uint8Array): void {
    if (this.failWrite?.(path.basename(archive), file)) {
      throw new Error("injected write failure");
    }
    const files = this.load(archive);
    files[file] = Buffer.from(data).toString("latin1") + (this.corruptWrites ? "?" : "");
    this.save(archive, files);
  }

  readFile(archive: string, file: string): Uint8Array {
    return Buffer.from(this.load(archive)[file], "latin1");
  }

  deleteFile(archive: string, file: string): void {
    const files = this.load(archive);
    if (!(file in files)) return;
    if (this.failDelete) throw new Error("injected delete failure");
    delete files[file];
    this.save(archive, files);
  }

  invalidate(): void {}
  closeAll(): void {}

  private load(archive: string): Files {
    return JSON.parse(fs.readFileSync(path.resolve(this.root, archive), "utf-8"));
  }

  private save(archive: string, files: Files): void {
    fs.writeFileSync(path.resolve(this.root, archive), JSON.stringify(files));
  }
}

/** Smallest PE image rvaToFileOffset accepts: RVA 0x1000 maps to offset 0x100. */
function makePe(): Buffer {
  const pe = Buffer.alloc(0x200);
  pe.writeUInt32LE(0x40, 0x3c);
  pe.writeUInt16LE(1, 0x46); // one section
  pe.writeUInt16LE(0, 0x54); // no optional header
  pe.writeUInt32LE(0x100, 0x58 + 8); // virtual size
  pe.writeUInt32LE(0x1000, 0x58 + 12); // virtual address
  pe.writeUInt32LE(0x100, 0x58 + 20); // raw data pointer
  return pe;
}

const ARMOR = "data/global/excel/armor.txt";
const ARMOR_BIN = "data/global/excel/armor.bin";

let root: string;
let mpq: FakeMpqManager;
let queue: SaveQueue;

const read = (name: string) => fs.readFileSync(path.join(root, name));
const archive = (name: string): Files => JSON.parse(read(name).toString("utf-8"));
const edit = (name: string, content: string, file = ARMOR) =>
  queue.queueChange({ type: "mpq-file", uri: `d2mpq://${name}/${file}`, content });
const patch = (value: number, rva = 0x1000) =>
  queue.queueChange({
    type: "binary-global",
    filePath: path.join(root, "game.dll"),
    rva,
    value,
    size: 4,
  });
/** What a restarted VS Code would load. */
const savedQueue = () =>
  JSON.parse(read(".d2workshop/queue/pending-changes.json").toString("utf-8"));
const rootFiles = () => fs.readdirSync(root).filter((f) => f !== ".d2workshop").sort();

beforeEach(() => {
  vi.spyOn(console, "log").mockImplementation(() => {});
  ui.config = {};
  ui.info = [];
  ui.warnings = [];
  ui.errors = [];
  disk.failRename = null;
  root = fs.mkdtempSync(path.join(os.tmpdir(), "d2w-publish-"));
  for (const name of ["a.mpq", "b.mpq", "c.mpq"]) {
    fs.writeFileSync(
      path.join(root, name),
      JSON.stringify({ [ARMOR]: `${name} original`, [ARMOR_BIN]: "compiled" })
    );
  }
  fs.writeFileSync(path.join(root, "game.dll"), makePe());
  mpq = new FakeMpqManager(root);
  queue = new SaveQueue(root, mpq as unknown as MpqManager);
});

afterEach(() => {
  vi.restoreAllMocks();
  fs.rmSync(root, { recursive: true, force: true });
});

describe("SaveQueue.publish", () => {
  it("changes no file and keeps every edit when the second of three writes fails", async () => {
    const before = ["a.mpq", "b.mpq", "c.mpq"].map((n) => read(n));
    edit("a.mpq", "new a");
    edit("b.mpq", "new b");
    edit("c.mpq", "new c");
    mpq.failWrite = (name) => name.startsWith("b.mpq");

    await queue.publish();

    expect(["a.mpq", "b.mpq", "c.mpq"].map((n) => read(n))).toEqual(before);
    expect(queue.getChangeCount()).toBe(3);
    expect(savedQueue()).toHaveLength(3);
    expect(ui.errors).toHaveLength(1);
    expect(ui.errors[0]).toContain("b.mpq");
    expect(ui.errors[0]).toContain("injected write failure");
    expect(ui.errors[0]).toMatch(/no game files were changed/i);
    expect(ui.info).toEqual([]);
    expect(rootFiles()).toEqual(["a.mpq", "b.mpq", "c.mpq", "game.dll"]);
  });

  it("publishes everything, clears the queue and leaves no working files", async () => {
    edit("a.mpq", "new a");
    edit("a.mpq", "weapons", "data/global/excel/weapons.txt");
    edit("b.mpq", "new b");
    patch(0x12345678);
    patch(7, 0x1004);

    await queue.publish();

    expect(ui.errors).toEqual([]);
    expect(archive("a.mpq")).toEqual({
      [ARMOR]: "new a",
      "data/global/excel/weapons.txt": "weapons",
    });
    expect(archive("b.mpq")).toEqual({ [ARMOR]: "new b" });
    expect(read("game.dll").readUInt32LE(0x100)).toBe(0x12345678);
    expect(read("game.dll").readUInt32LE(0x104)).toBe(7);
    expect(queue.getChangeCount()).toBe(0);
    expect(savedQueue()).toEqual([]);
    expect(ui.info).toEqual(["Successfully published 5 change(s)."]);
    expect(rootFiles()).toEqual(["a.mpq", "b.mpq", "c.mpq", "game.dll"]);
  });

  it("does not touch archives when a binary edit is invalid", async () => {
    const before = read("a.mpq");
    edit("a.mpq", "new a");
    patch(1, 0x9999);

    await queue.publish();

    expect(read("a.mpq")).toEqual(before);
    expect(queue.getChangeCount()).toBe(2);
    expect(ui.errors[0]).toContain("RVA 0x9999");
  });

  it.each([
    ["moving the original aside", (from: string) => path.basename(from) === "b.mpq"],
    ["putting the new file in place", (from: string, to: string) =>
      path.basename(to) === "b.mpq" && from.includes("d2w-new")],
  ])("restores files already replaced when %s fails", async (_step, fail) => {
    const before = ["a.mpq", "b.mpq"].map((n) => read(n));
    edit("a.mpq", "new a");
    edit("b.mpq", "new b");
    disk.failRename = fail;

    await queue.publish();

    expect(["a.mpq", "b.mpq"].map((n) => read(n))).toEqual(before);
    expect(queue.getChangeCount()).toBe(2);
    expect(ui.errors[0]).toMatch(/put back/i);
    expect(ui.errors[0]).toContain("EBUSY");
    expect(rootFiles()).toEqual(["a.mpq", "b.mpq", "c.mpq", "game.dll"]);
  });

  it("keeps the previous version and says where it is when a file cannot be restored", async () => {
    const before = read("a.mpq");
    edit("a.mpq", "new a");
    edit("b.mpq", "new b");
    disk.failRename = (from, to) =>
      path.basename(from) === "b.mpq" ||
      (path.basename(to) === "a.mpq" && from.includes("d2w-old"));

    await queue.publish();

    const kept = rootFiles().filter((f) => f.includes("d2w-old"));
    expect(kept).toHaveLength(1);
    expect(read(kept[0])).toEqual(before);
    expect(ui.errors[0]).toContain(kept[0]);
    expect(ui.errors[0]).not.toMatch(/no game files were changed/i);
    expect(queue.getChangeCount()).toBe(2);
  });

  it("rejects an archive whose contents do not read back as written", async () => {
    const before = read("a.mpq");
    edit("a.mpq", "new a");
    mpq.corruptWrites = true;

    await queue.publish();

    expect(read("a.mpq")).toEqual(before);
    expect(queue.getChangeCount()).toBe(1);
    expect(ui.errors).toHaveLength(1);
  });

  it("does not publish a table when its stale .bin cannot be removed", async () => {
    const before = read("a.mpq");
    edit("a.mpq", "new a");
    mpq.failDelete = true;

    await queue.publish();

    expect(read("a.mpq")).toEqual(before);
    expect(queue.getChangeCount()).toBe(1);
  });

  it("takes the original backup once and never refreshes it", async () => {
    const original = read("a.mpq");
    edit("a.mpq", "first");
    await queue.publish();
    edit("a.mpq", "second");
    await queue.publish();

    expect(archive("a.mpq")[ARMOR]).toBe("second");
    expect(read(".d2workshop/backups/a.mpq.bak")).toEqual(original);
  });
});
