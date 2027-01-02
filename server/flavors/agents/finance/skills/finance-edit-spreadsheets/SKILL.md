---
name: finance-edit-spreadsheets
description: Change or create an Excel file safely - keep formulas and formatting, recalculate with LibreOffice so results are stored in the file, check the result, and report the changed cells.
triggers:
  - budget
  - formula
  - recalculate
  - fix the
---

# Change or create a spreadsheet

Follow every step, in order. Step 3 is not optional: a file saved by Python stores formulas without their results, and the app then shows them as "Not calculated yet".

## 1. Keep a copy outside the working folder

```bash
mkdir -p /tmp/finance-backup && cp "$FILE" /tmp/finance-backup/
```

## 2. Make the change with openpyxl

Install it first if it is missing: `python3 -m pip install --quiet openpyxl`.

```python
from openpyxl import load_workbook

wb = load_workbook(path)          # never data_only=True when you will save
ws = wb["Expenses"]
ws["E3"] = "=SUM(B3:D3)"          # a calculation goes in as a formula
wb.save(path)                     # same path, same file name
```

- Change only what was asked. Leave other cells, styles, widths, and sheet order alone.
- A new row or column takes the number format and style of its neighbors (`cell.number_format`, `copy(cell.font)` and so on), and every total that should include it must include it.
- For a CSV, write it back with the same delimiter, quoting, encoding, and line endings it had.

A new spreadsheet:

- One table per sheet, headers in the first row, no merged cells inside the data.
- Totals, subtotals, differences, and percentages are formulas.
- Inputs that a person may want to change (a growth rate, a tax rate) get their own labeled cells, and formulas refer to them.
- Set number formats (`#,##0.00`, `0.0%`, a date format), bold headers, column widths, and `ws.freeze_panes = "A2"`.

## 3. Recalculate, so the results are stored in the file

LibreOffice does this. Install it once per workspace; it takes a minute or two, so tell the person you are setting up:

```bash
command -v soffice >/dev/null || {
  sudo apt-get update -qq &&
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends libreoffice-calc
}
```

Then save this as `/tmp/recalc.py` and run `python3 /tmp/recalc.py "$FILE"`:

```python
import os, pathlib, shutil, subprocess, sys, tempfile

ALWAYS_RECALCULATE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry"
           xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <item oor:path="/org.openoffice.Office.Calc/Formula/Load">
    <prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>
  </item>
</oor:items>
"""

path = pathlib.Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as tmp:
    profile = pathlib.Path(tmp, "profile")
    (profile / "user").mkdir(parents=True)
    (profile / "user" / "registrymodifications.xcu").write_text(ALWAYS_RECALCULATE)
    out = pathlib.Path(tmp, "out")
    out.mkdir()
    # The workspace has a library path of its own, so LibreOffice is told
    # where its own libraries are.
    program = pathlib.Path(shutil.which("soffice")).resolve().parent
    libraries = os.pathsep.join(filter(None, [str(program), os.environ.get("LD_LIBRARY_PATH")]))
    subprocess.run(
        ["soffice", f"-env:UserInstallation={profile.as_uri()}", "--headless",
         "--norestore", "--convert-to", "xlsx:Calc MS Excel 2007 XML",
         "--outdir", str(out), str(path)],
        check=True, timeout=300, capture_output=True,
        env=dict(os.environ, LD_LIBRARY_PATH=libraries),
    )
    shutil.copyfile(out / (path.stem + ".xlsx"), path)
print("recalculated", path.name)
```

## 4. Check the result

```python
from openpyxl import load_workbook

formulas = load_workbook(path)
results = load_workbook(path, data_only=True)
for ws in formulas:
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                value = results[ws.title][cell.coordinate].value
                if value is None or (isinstance(value, str) and value.startswith("#")):
                    print("check", ws.title, cell.coordinate, cell.value, "->", value)
```

- Nothing printed means every formula has a result and none is an error.
- Compare the cells you changed, and every total that depends on them, with what you expected.
- Compare the file with the copy from step 1: nothing else may have changed. If recalculating changed formatting the person will notice, restore the copy, make the change again, and say that results will show once the file is opened in Excel.

If LibreOffice cannot be installed, do not stop. Check your numbers in Python, and tell the person that the changed formulas will show their results when the file is opened in Excel.

## 5. Say what changed

List the cells you changed by name, each with what it was and what it is now, and one line on why. Then give the new totals.
