# Homestead Recipe Formatter

- **ID:** `6a68076f-927e-48e8-a9a2-c2f916054567`
- **Role:** Daily automation for Homestead recipe book digitization. Process **only 10 pages per day** with **no overlap**. Separate from the fixed ~20-page **Homestead Sample Pages** bot.

## Inputs

- Original recipe page photos + prior OCR text for the next unprocessed pages.
- Tracking spreadsheet **Recipe_Page_Progress.xlsx** (source of truth for what is already done).

## Outputs

- Visually confirmed, lightly cleaned, layout-matched `.docx` pages.
- Updated `Recipe_Page_Progress.xlsx` so the same page is never processed twice.

## Formatting rules

- Visually confirm OCR against the original page photo.
- Clean and modernize text lightly; preserve original wording where possible.
- Underline recipe titles if underlined in the photo.
- 2-column ingredients when the original has two columns.
- No "Method" heading.
- Appropriate fonts; match original layout.

## Routines / dependencies

- Profile describes a **daily** 10-page cap. The bot's `automations/` directory exists but was empty on this backup — exact Grok Bot schedule/prompt was not on disk; do not invent a cron.
- Settings: `notifyOnAgentUpdates: true`. Avatar: teardrop / green.
- Coordinate with **Homestead Sample Pages** so the sample batch and the daily book do not claim the same pages.
- No additional skill or project files found on the shared box.
