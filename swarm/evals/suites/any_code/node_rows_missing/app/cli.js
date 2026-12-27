import { importFile } from "./src/import.js";

const [csv, store = "stock.json"] = process.argv.slice(2);
if (!csv) {
  console.error("usage: node cli.js delivery.csv [stock.json]");
  process.exit(2);
}
const rows = await importFile(csv, store);
console.log(`${rows} rows imported`);
