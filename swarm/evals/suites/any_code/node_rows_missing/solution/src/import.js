import { readFile } from "node:fs/promises";
import { addAll } from "./store.js";

export async function importFile(csv, storeFile) {
  const lines = (await readFile(csv, "utf8")).trim().split("\n").slice(1);
  const items = lines.map((line) => {
    const [sku, name, pieces] = line.split(",");
    return { sku, name, pieces: Number(pieces) };
  });
  await addAll(storeFile, items);
  return items.length;
}
