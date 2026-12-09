# Saved reports: keep the customer's edits when a report is refreshed

A customer who gets a report every week, month or quarter will change it: rename a heading, move a section, write their own takeaway. Next period they should get the same report with new numbers, not a fresh draft. The rule is simple: **the last approved edition is the template.**

Where the saved report lives depends on the app you are working in:

- **This app keeps files between conversations**, in a connected local folder or a project: save the report in a folder, as set out below.
- **This app cannot keep files**, as in an ordinary web chat: the report file carries its own definition inside it, so the customer keeps one file and brings that one file back. See [one file that carries its own definition](#one-file-that-carries-its-own-definition). Do not hand them a folder or a zip to look after.

Everything else on this page applies to both.

## What to save

When the customer is happy with a report they want again, or asks you to save it when they first request it, save it under a folder named for the report in their private workspace. A first edition saved straight away becomes theirs as soon as they edit it:

```text
reports/quarterly-leadership-brief/
  definition.json
  editions/
    2026-Q2/report.html     the report exactly as approved
    2026-Q2/figures.json    every number shown, and the survey IDs of the comments quoted
    2026-Q3/...
```

`definition.json` holds what stays the same from one edition to the next:

```json
{
  "report": "leadership-brief",
  "title": "Quarterly customer review",
  "period": {"unit": "quarter", "compare": "previous", "week_start": "monday"},
  "measure": {"name": "Net Promoter Score (NPS)", "unit": "points", "source": "customer's choice", "question": "Likely To Recommend, 0-10"},
  "population": {"responses": "completed", "imported": "included", "locations": "all", "timezone": "America/New_York"},
  "grouping": {"field": "Job Type", "minimum_count": 15},
  "sections": [
    {"id": "headline", "heading": "Where we stand"},
    {"id": "breakdown", "heading": "By job type"},
    {"id": "takeaways", "heading": "What I want us to do"}
  ],
  "customer_text": [
    {"section": "takeaways", "written_for": "2026-Q2",
     "text": "Billing is our steadiest line. Keep the same crew leads on it.",
     "rests_on": ["Billing has the highest score among job types", "Billing's score did not fall"]}
  ],
  "customer_choices": ["Show job types as a table, not a chart", "No response rate"],
  "editions": ["2026-Q2"]
}
```

- `sections` lists the sections in the customer's order. A heading that states a finding is written fresh from each period's numbers; mark it that way. A heading the customer wrote or changed is theirs and stays word for word.
- `customer_text` holds every sentence the customer wrote or rewrote, word for word, with the period it was written for and the facts it rests on, stated so they can be checked against numbers.
- `customer_choices` records anything they asked for about content or look.
- `period.week_start` is the customer's first day of the week, any day (`"friday"`), passed to `period-window --week-start` on every refresh. Fiscal periods keep their calendar: `"fiscal_pattern": "5-4-4"` and `"fiscal_year_start"`; when `period-window` assumed the start, also `"fiscal_start_assumed": true`, and each edition prints `fiscal_assumed_line` and asks `fiscal_question` again until the customer gives the date.
- When the grouping is a level of the company tree, `grouping` keeps it with the customer's words and any second grouping they marked, so a refresh passes the same words and the same list: `{"tree_level": 1, "cross_list": {"North Homes": [101, 102]}, "level_word": "market", "below_word": "location", "cross_word": "brand", "cross_marked_by": "list"}` (or `"cross_marked_by": "field"` and `"cross_field"` with the field's name).
- When the grouping is a job field, `grouping` keeps the field, the split rule and the words, so a refresh groups the same way: `{"field": "Market", "split": " - ", "part": 1, "level_word": "market", "rest_word": "product line"}`. Same-named companies keep their label columns: `"label_columns": ["template:the survey each one sends"]`.
- Anything the customer said to leave out is kept as `population.leave_out`, such as `{"field": "Market", "values": ["Warehouse Club Roofing"], "because": "the customer's quarterly report leaves it out"}`, and passed to `field-groups --leave-out` on every refresh. The service cannot read a saved report's filters, so this is the only record of them.
- In the report file, mark the customer's own words so they can be found again, for example with `data-author="customer"` on the element.

When the customer asks for a change in the conversation, change the report and the definition together. The customer may also edit the report file directly, so do not assume the definition is complete.

## One file that carries its own definition

When the app cannot keep files, put everything a refresh needs inside the report's own HTML file, in one block the reader never sees:

```html
<script type="application/json" id="saved-report">
{"definition": {...}, "figures": {...}, "themes": {...}, "theme_assignments": [["8401234", "late-arrival"], ...]}
</script>
```

- `definition` is the same object as `definition.json` above; `figures` is the same as `figures.json`. `themes` and `theme_assignments` are there only when the report counts themes: the definitions as in `themes.json`, and one pair for every comment this edition read, in both periods it shows.
- Write the block with a JSON library, and write `<` inside it as `\u003c`, so a customer's comment can never end the block early. Keep it out of print and out of sight; it adds nothing to the word counts.
- Still mark the customer's own words on the page (`data-author="customer"`), and still give each section its own block with an `id`, so edits made in the file can be found.
- Name the file for the report and its period, such as `quarry-hill-briefing-2026-08.html`, and tell the customer in one line: keep this file, and next time give it back with the new feedback and ask for a refresh. A file beside the report, such as a follow-up list, is a separate download for this period only; the refresh does not need it.
- **To refresh**, read the block from the file the customer gives back, then follow [refreshing for a new period](#refreshing-for-a-new-period) with it in place of the folder. Compare the page they gave back with the `definition` inside it, exactly as in step 2: a heading, an order or a sentence on the page that differs from the definition is the customer's edit, and the page wins. Pass the saved `theme_assignments` to `theme-count` as `--saved-assignments` by writing them to a CSV first.
- The new edition is a new file with its own block, updated to match what the customer changed. The file they gave back is the earlier edition; leave it as it is.
- If the customer gives back a report with no block in it, build from the page itself: its headings, order and sentences are the template. Say that earlier theme counts may differ by a few responses.

## Themes are saved with the report

A report that counts comment themes would give different counts each time if the themes were invented afresh. So the themes are written down once and reused, and each edition records how every comment was read.

```text
reports/
  themes.json                          the customer's theme definitions, shared by every report that counts themes
  what-customers-are-saying/
    definition.json                    "themes": "../themes.json"
    editions/
      2026-07/theme-assignments.csv    survey_id, theme_id for every comment this edition read
      2026-08/theme-assignments.csv
```

`themes.json` holds one entry per theme: a short `id`, the `label` the report prints, its `side` (`praise` or `problem`), `counts_when` (what a comment must say to count), `not_when` (the nearest thing that does not count), three to five `examples` (each a survey ID with the exact words), and `added` (the period it was first used). Write the definitions so that someone who has never seen the comments would sort them the same way. There is one theme file for the customer, not one per report: a location briefing and a "What customers are saying" report use the same definitions. Save `themes.json` and `theme-assignments.csv` even for a report the customer has not asked to keep, beside its `figures.json`, so it can be saved later.

When any report counts themes:

1. **Look for saved themes first.** If `themes.json` exists, classify against it as written. Use the saved examples and earlier assignments as worked examples of where each line falls. A comment that fits no definition is `none`; do not stretch a theme to hold it.
2. **Do not read a comment twice.** Pass every saved `theme-assignments.csv` that covers the responses in front of you to `theme-count` with `--saved-assignments`: the earlier editions of this report, and any other saved report that classified the same responses. A saved classification wins. Classify only the responses that have none. This is what keeps last month's column equal to what last month's report said, and a location's counts equal in two reports.
3. **Do not rename, merge, split or redefine a theme on your own.** If the customer changes a definition, record the change and the period in `themes.json`, apply it from that period on, and say in the report that earlier counts used the old definition.
4. **Add a theme only when the comments demand it**: at least ten responses, or one in twenty of those with a comment, fit no saved theme and say the same specific thing. Add it with `added` set to this period, show it as new with no comparison this period, and tell the customer. It gets a comparison from the next edition.
5. **Save this edition's `theme-assignments.csv`** with every response it counted, reused or new, so the next refresh can reuse it.
6. **If the definitions survive but the editions do not**, build the report from its library entry with the saved definition and themes, read both periods again, and say that earlier counts may differ by a few responses from what an earlier edition showed.
7. **State the counts honestly.** They come from reading. A second careful reading of the same comments moves a theme by a few responses, which is why themes a few responses apart are not ranked and why saved classifications are reused instead of read again.

## Refreshing for a new period

1. **Start from the saved report, not the library.** Read `definition.json` and the latest edition's `report.html` and `figures.json`. The library entry still governs what makes the numbers right; the saved report governs everything the customer chose.
2. **Pick up edits made in the file.** Compare the latest edition's headings, section order and text with the definition. Treat any difference as the customer's edit: update the definition to match, and record new or changed sentences as `customer_text`. When you cannot tell whether a sentence is theirs, treat it as theirs.
3. **Resolve the next closed period** with `period-window` and the saved period rule. If that period has not closed, or already has an edition, say so and stop.
4. **Fetch and calculate the same way** (a response rate is marked afresh: a period still coming in last edition may have settled, and its rise is not a change): same measure, population, grouping and minimum count, using the same helpers. For counted themes, follow [themes are saved with the report](#themes-are-saved-with-the-report): same definitions, saved classifications reused, only new comments read.
5. **Rebuild from the last edition.** Keep its sections, their order, the customer's headings and the same kind of table or chart in each place. Replace every number, date, chart and quoted comment with the new period's. Do not add sections or redesign unless asked.
6. **Keep the customer's words exactly.** For each saved sentence, check what it rests on against the new figures.
   - Still true: keep it unchanged.
   - No longer true, or cannot be checked: keep the words, mark the sentence plainly in the report as needing their review, and say what the new numbers show. When a sentence mixes a claim with an instruction, check the claim and leave the instruction alone; note any "this month" or "by Friday" that was written for the earlier period. For example: "Check this: written for Q2. In Q3 Billing fell 9 points and is no longer the highest." Never rewrite, soften or drop it silently.
7. **Flag what no longer fits.** A group that disappeared, a new group, a question that changed, or a count too small to support last period's chart: keep the layout as close as possible and say what changed.
8. **Save a new edition.** Write the new `report.html` and `figures.json` in a new edition folder and add it to `editions`. Never write into an earlier edition's folder; earlier editions stay exactly as approved.
9. **If the refresh cannot be completed**, for example because retrieval was incomplete, leave the last approved edition as the current one and explain what is missing.

Then tell the customer, briefly: what moved since the last edition, which of their sentences need a look and why, anything that no longer fits, and where the new edition is saved.

## Check before you hand it over

- Every heading, section order and customer sentence from the last edition is present.
- Every number in the new edition comes from the new period's saved outputs.
- No comment or number from the old period remains, except where the report compares the two periods.
- Where themes are counted, the previous period's counts equal the ones the last edition showed for that period, and this edition's `theme-assignments.csv` is saved.
- Each flagged sentence states the new fact next to it.
- The earlier edition's files are unchanged.
