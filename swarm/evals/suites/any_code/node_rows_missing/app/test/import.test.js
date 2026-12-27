import assert from "node:assert";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { importFile } from "../src/import.js";
import { add, load } from "../src/store.js";

const room = () => mkdtemp(join(tmpdir(), "stock-"));

test("a delivery is counted", async () => {
  const dir = await room();
  await writeFile(join(dir, "d.csv"), "sku,name,pieces\nA1,Bolt,5\n");
  assert.equal(await importFile(join(dir, "d.csv"), join(dir, "s.json")), 1);
});

test("pieces are added to a sku that is there", async () => {
  const file = join(await room(), "s.json");
  await add(file, { sku: "A1", name: "Bolt", pieces: 5 });
  await add(file, { sku: "A1", name: "Bolt", pieces: 2 });
  assert.equal((await load(file))[0].pieces, 7);
});
