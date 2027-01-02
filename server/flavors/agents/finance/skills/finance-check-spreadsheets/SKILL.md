---
name: finance-check-spreadsheets
description: Find mistakes in a spreadsheet, or compare two periods - totals that do not add up, formulas that skip rows, typed-over formulas, duplicates, unusual numbers, and what changed between months or quarters.
triggers:
  - mistake
  - wrong
  - compare
  - variance
---

# Check a spreadsheet, or compare two periods

Read the file first (skill: finance-read-spreadsheets). Work from the formulas and the stored results together.

## Looking for mistakes

Go through these, sheet by sheet:

1. **Totals.** Add up the parts yourself and compare with each total and subtotal. A total that is a typed number instead of a formula is a finding.
2. **Ranges.** A `SUM` or `AVERAGE` that stops short of the last row, starts after the first, or leaves out a row or column that was added later.
3. **Broken patterns.** In a row or column of formulas, the one that differs from its neighbors: another range, a typed number, a missing `$`.
4. **Typed-over formulas.** A number sitting where every neighbor is a formula.
5. **Duplicates.** The same line, invoice, or transaction entered twice; compare on the fields that identify it.
6. **Numbers that stand out.** A value ten times its neighbors, a wrong sign, a percentage over 100%, a date outside the period, numbers or dates stored as text.
7. **Errors and leftovers.** `#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A`, links to other files, and cells that refer to themselves.
8. **Totals across sheets.** A summary that should equal a detail sheet: check that it does.

Report the findings with the most important first. For each one give the cell, what is wrong in one sentence, what it should be, and what it does to the totals. Do not fix anything unless the person asked you to. When they did, follow the skill finance-edit-spreadsheets, then list the cells you changed.

If you find nothing, say what you checked. That is not proof that the file is right.

## Comparing two periods

1. Make sure the two periods are on the same basis: the same lines, the same units and currency, the same sign convention, whole periods.
2. For each line give both amounts, the change, and the change in percent. Leave the percentage out when the earlier amount is zero.
3. Say what drives the total change: the few lines that explain most of it, largest first. Separate one-off items from a trend when the data shows it.
4. Give causes only when the file or a connected system shows them. Otherwise say what would need to be checked.
