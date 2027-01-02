---
name: finance-read-spreadsheets
description: Read an Excel (.xlsx) or CSV file accurately before answering anything about it - sheets, headers, formulas, stored results, totals.
triggers:
  - spreadsheet
  - xlsx
  - csv
  - excel
---

# Read a spreadsheet before you talk about it

Use Python. Install what is missing first: `python3 -m pip install --quiet openpyxl`.

## Excel files (.xlsx)

1. Open the file twice. One view has the formulas, the other has the results the file stores:

   ```python
   from openpyxl import load_workbook

   formulas = load_workbook(path)                 # cell.value is "=SUM(B2:B9)"
   results = load_workbook(path, data_only=True)  # cell.value is 48600, or None
   ```

   Only read from the `data_only=True` view. Never save it: saving it deletes every formula.
2. For each sheet, note its name, `ws.dimensions`, whether it is hidden (`ws.sheet_state`), the header row, and where the data ends. Do not assume the first row is the header or that the table starts in A1.
3. A formula whose stored result is `None` has not been calculated. Recalculate the file first (skill: finance-edit-spreadsheets) instead of working the value out yourself.
4. Note what can mislead: merged cells, hidden rows or columns, numbers stored as text, dates stored as text, blank rows inside a table, more than one table on a sheet, and error values such as `#REF!` or `#DIV/0!`.
5. For a large file, open it with `read_only=True` and read row by row. Do not print whole sheets.

## CSV files

- Find the delimiter and the encoding before reading (`csv.Sniffer`, then try `utf-8-sig`, `utf-8`, `cp1252`).
- Read every column as text first. Convert to numbers only where the column is a number, so that codes and account numbers keep their leading zeros.
- Check how dates and decimals are written (`1,234.50` or `1.234,50`; day first or month first). If two readings are possible, ask.

## What to tell the person

Start with what the file is: how many sheets, what each one holds, how many rows. Then answer the question. Quote numbers exactly as the file shows them, and name the cells they come from.
