import { readFile, rename, writeFile } from "node:fs/promises";

export async function load(file) {
  let text;
  try {
    text = await readFile(file, "utf8");
  } catch (error) {
    if (error.code === "ENOENT") return [];
    throw error;
  }
  return JSON.parse(text);
}

export async function addAll(file, added) {
  const items = await load(file);
  for (const item of added) {
    const old = items.find((x) => x.sku === item.sku);
    if (old) old.pieces += item.pieces;
    else items.push({ ...item });
  }
  await writeFile(file + ".new", JSON.stringify(items, null, 1));
  await rename(file + ".new", file);
}

export const add = (file, item) => addAll(file, [item]);
