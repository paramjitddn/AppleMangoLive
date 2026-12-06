import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624200CE-20260818_151000-live.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624500PE-20260818_151000-live.xlsx",
];

for (const path of files) {
  console.log(`\n===== FILE ${path} =====`);
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  for (const request of [
    {
      kind: "workbook,sheet,table,definedName",
      maxChars: 18000,
      tableMaxRows: 12,
      tableMaxCols: 20,
      tableMaxCellChars: 180,
    },
    {
      kind: "match",
      searchTerm: "trade|entry|order|signal|status|reason|reject|skip|position|buy|sell|error|warn|condition|trigger",
      options: { useRegex: true, maxResults: 300 },
      maxChars: 22000,
      summary: "strategy and execution markers",
    },
    {
      kind: "formula",
      options: { maxResults: 300 },
      maxChars: 18000,
    },
  ]) {
    const result = await wb.inspect(request);
    console.log(result.ndjson);
  }
}
