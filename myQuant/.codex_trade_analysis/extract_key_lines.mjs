import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const files = [
  ["CE", "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624200CE-20260818_151000-live.xlsx"],
  ["PE", "C:/Users/user/Desktop/BotResults/results/Forward Test/live/ft-NIFTY18AUG2624500PE-20260818_151000-live.xlsx"],
];

for (const [label, path] of files) {
  const wb = await SpreadsheetFile.importXlsx(await FileBlob.load(path));
  const rows = wb.worksheets.getItem("SessionLog").getUsedRange(true).values.flat().map(String);
  console.log(`\n===== ${label} warnings/errors =====`);
  rows.forEach((line, i) => {
    if (/\[(WARNING|ERROR|CRITICAL)\]/.test(line)) console.log(`${i + 1}: ${line}`);
  });
  console.log(`===== ${label} rule-loading / shutdown =====`);
  rows.forEach((line, i) => {
    if (/EntryRules|AvoidRules|rule compatibility|configuration hash|EPE enabled|session (ended|stopped|complete)|forward test|export|shutdown|disconnect/i.test(line)) {
      console.log(`${i + 1}: ${line}`);
    }
  });
  console.log(`===== ${label} tail =====`);
  rows.slice(-45).forEach((line, i) => console.log(`${rows.length - 44 + i}: ${line}`));
}
