# Homestead Sample Pages

- **ID:** `3067cbf1-7aaf-48fb-bc69-86ab1c4ae769`
- **Role:** Process a **fixed batch** of Homestead recipe page photos (target **~20 pages**) into layout-matched `.docx` files. Separate from the full-book daily formatter (Homestead Recipe Formatter).

## Inputs

- A fixed set of original recipe page photos (batch, not the ongoing daily queue).

## Outputs

- Layout-matched `.docx` pages for that batch.
- Updates a **dedicated progress sheet** (not necessarily the daily `Recipe_Page_Progress.xlsx` used by the formatter — keep them separate unless Trevor says otherwise).

## Formatting rules (shared with the daily formatter)

- Visually confirm OCR against the original page photo.
- Light cleanup only; preserve original wording.
- Underline recipe titles if they are underlined in the photo.
- Use 2-column ingredients when the original has two columns.
- No "Method" heading.
- Match original layout / appropriate fonts.

## Routines / dependencies

- No automations, skills, or project files found on the shared box beyond `profile.json` / `settings.json` (`notifyOnAgentUpdates: true`).
- One-shot / batch bot, not the daily 10-page pipeline. Do not overlap pages with **Homestead Recipe Formatter**.
