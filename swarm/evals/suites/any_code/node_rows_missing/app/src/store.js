import { readFile, writeFile } from "node:fs/promises";

export async function load(file) {
  try {
    return JSON.parse(await readFile(file, "utf8"));
  } catch {
    return [];
  }
}

export async function add(file, item) {
  const items = await load(file);
  const old = items.find((x) => x.sku === item.sku);
  if (old) old.pieces += item.pieces;
  else items.push(item);
  await writeFile(file, JSON.stringify(items, null, 1));
}
