import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/noRulesBase/forward_test_raw_20260719_221746.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/noRulesBase/forward_test_rule_analysis_llm_20260719_221746.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/noRulesBase/forward_test_human_summary_20260719_221746.xlsx",
  "C:/Users/user/Desktop/BotResults/results/Forward Test/data/Analysis/noRulesBase/98/forward_test_raw_20260719_133559.xlsx",
];

for (const path of files) {
  console.log(`\n===== ${path} =====`);
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  const summary = await wb.inspect({
    kind: "workbook,sheet,table,definedName",
    maxChars: 24000,
    tableMaxRows: 8,
    tableMaxCols: 30,
    tableMaxCellChars: 160,
  });
  console.log(summary.ndjson);
}
