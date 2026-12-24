# Gate G7 — F38-B file paper

Open **Paper Test**. Choose **Use File Simulation** and an existing tick
CSV, or **Serial Simulation** and a folder of CSVs. Check the maximum
file count for a serial run. Choose **F38-B** under **File policy**.
The reserve field accepts a nonnegative rupee amount, including zero.
The original G6 settings used INR 300,000 ordinary capital and an INR
100,000 special reserve. Review any personal edits before confirming.

Select **START F38-B**. Review the policy, risk limits and reserve.
Choose **Start Forward Test** for one file or **Start Serial Simulation**
for a folder. **Cancel** starts no worker. F38-B requires both APPLE
1D + 2C and three-zone sizing. Those two checkboxes show the required
settings while selected. **Standard** restores the prior checkbox choices.
Leaving both file modes returns the selector to Standard and disables it.

The reviewed frozen configuration goes to the normal file reader, paper
executor and dummy capital provider. In serial mode each file gets its own
validated copy with only its input path bound. The Config sheet identifies
the batch. The individual workbook's Run Metadata contains the file's
configuration hash. F38-B is unavailable to either streaming profile.

## Verification

G7 retired the preview-only field. A prior frozen preview cannot start.
This changes the F38-B configuration and engine fingerprints. Keep the
original G6 and G6.1 evidence with their original version. Their original
preflight correctly rejects a changed engine. Compare historical results
by restoring the original G6 checkpoint with its original plan checksum
and comparing sessions, permissions, positions, ratchets and exit legs.
Do not change historical checksums to force a new version to match.

Run the local GUI and composition regression tests from AppleMango.

```powershell
python -B -m unittest myQuant.tests.test_gate_g1 myQuant.tests.test_gui_serial_responsiveness myQuant.tests.test_runtime_smoke
```
