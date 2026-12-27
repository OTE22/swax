import { readFile } from "node:fs/promises";
import { add } from "./store.js";

export async function importFile(csv, storeFile) {
  const lines = (await readFile(csv, "utf8")).trim().split("\n").slice(1);
  let count = 0;
  lines.forEach(async (line) => {
    const [sku, name, pieces] = line.split(",");
    await add(storeFile, { sku, name, pieces: Number(pieces) });
    count++;
  });
  return lines.length;
}
