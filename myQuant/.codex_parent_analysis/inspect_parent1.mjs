import fs from "node:fs/promises";
import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/Parent1/ft-0409C-DataFile-20250904_151000-data.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/Parent1/ft-1010C -DataFile-20251010_151000-data.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/Parent1/ft-1411P-DataFile-20251114_145650-data.xlsx",
];

for (const path of files) {
  console.log(`\n===== ${path} =====`);
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  const summary = await wb.inspect({
    kind: "workbook,sheet,table,definedName",
    maxChars: 30000,
    tableMaxRows: 8,
    tableMaxCols: 40,
    tableMaxCellChars: 180,
  });
  console.log(summary.ndjson);

  const sheetNames = wb.worksheets.items.map((sheet) => sheet.name);
  const preferred = sheetNames.find((name) => name === "Forward Test Results") ?? sheetNames[0];
  const preview = await wb.render({ sheetName: preferred, range: "A1:Z25", scale: 1.2, format: "png" });
  const safeName = path.split("/").at(-1).replace(/[^A-Za-z0-9_.-]/g, "_");
  await fs.writeFile(`.codex_parent_analysis/${safeName}.png`, new Uint8Array(await preview.arrayBuffer()));
}
