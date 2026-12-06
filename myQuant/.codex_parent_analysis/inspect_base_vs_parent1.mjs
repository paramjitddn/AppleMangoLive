import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/noRulesBase/ft-0409C-DataFile-20260713_104800-data.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/Parent1/ft-0409C-DataFile-20250904_151000-data.xlsx",
];

for (const path of files) {
  console.log(`\n===== ${path} =====`);
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  for (const range of ["Rules!A1:AE40", "Config!A1:A45", "Run Metadata!A1:D3"]) {
    const result = await wb.inspect({
      kind: "table",
      range,
      include: "values,formulas",
      maxChars: 18000,
      tableMaxRows: 50,
      tableMaxCols: 35,
      tableMaxCellChars: 240,
    });
    console.log(result.ndjson);
  }
}
