# Fortune City scraper

Capture the visible Fortune City transaction list on macOS and recognize text locally with Apple Vision. Each run saves numbered PNG crops, matching OCR JSON, and SQLite capture progress. The JSON includes the text, confidence score, and bounding box for each observation. Bounding boxes use fractions of the crop width and height, measured from the upper-left.

## Setup

Run these commands from this folder in Terminal.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

In **System Settings → Privacy & Security**, enable **Screen & System Audio Recording** and **Accessibility** for Terminal, then reopen Terminal. Use the app launching Python if you run the scraper from a different terminal app.

## Preview and capture

With iPhone Mirroring, open **Categories → Food → Date** and keep the list at its first day. Start a one-frame preview from Terminal.

```sh
.venv/bin/python scrape.py --mirror-list --max-frames 1
```

Switch to iPhone Mirroring after starting the command. The scraper waits up to 90 seconds for the window to come to the foreground and calculates the list bounds automatically. For a small live scroll test, change `--max-frames 1` to `--max-frames 5 --swipe --settle-seconds 0.28`. Leave iPhone Mirroring in front and check the saved PNGs for movement and overlap. A live test on Fortune City advanced the list with swipes. Wheel events left the list in place.

### Manual crop

1. Open the transaction list on your primary display and position the list where you want to begin.
2. Run `python scrape.py --max-frames 1`. Follow the prompts to point to the upper-left and lower-right corners of the scrolling list. Keep the static header, chart, and navigation bar outside the rectangle. Bring Fortune City to the foreground during the final countdown.
3. Inspect `00000.png` and `00000.json` in the printed run folder. Once the crop is correct, run `python scrape.py --region X1 Y1 X2 Y2` with the four coordinates printed during calibration, or run `python scrape.py` to recalibrate.

Use `--max-frames 5` to test scrolling on a short run. Check that consecutive images overlap. Adjust `--scroll-clicks` (default `3`) or `--settle-seconds` (default `1.2`) if needed. Move the pointer to the extreme upper-left corner or press **Ctrl+C** to stop. The tool also stops after four consecutive scroll attempts leave the crop unchanged, or after reaching the frame limit.

For OCR on an existing screenshot, run `python scrape.py --image screenshot.png`. This prints the recognition results as JSON and requires no screen or mouse permissions.

## Transaction extraction

Capture each category in Date order, starting at the top of its list. Leave at least 40% frame overlap for `extract.py` to match rows by position. Run `extract.py` with one `--capture TYPE CATEGORY FOLDER` per category and `--output FOLDER` for a new export directory. Use `income` or `expense` for the type.

The extractor checks each daily subtotal and preserves distinct rows with identical descriptions and amounts. It carries the OCR text of the original amount when a row displays a currency conversion. For converted rows, the displayed subtotal and the summed row amounts can differ by rounding. It writes `transactions.sqlite3`, `transactions.csv`, and `transactions.json`. Exports include a row ID, ISO date, category, type, description, and integer cents. CSV and JSON also include a two-decimal amount.

## Capture all categories

In Fortune City, open **Categories**, select **All Accounts**, and set the date range you want to export. Read the Income and Expense totals for that range. Pass each total in cents. In this example, the totals are $250.00 of income and $123.45 of expenses.

```sh
python capture_history.py --output captures/history \
  --expect-income-cents 25000 --expect-expense-cents 12345
```

Switch to iPhone Mirroring and leave it in front throughout the run. The script checks the category summary against the totals, captures each category, then verifies the captured counts and amounts before writing `captures/history/transactions/`. The automated workflow uses the English interface and dollar-formatted amounts.

Use `--food FOLDER` to reuse a complete Food capture from the same account and date range. Use `--export-only --output captures/history` to verify and export previously captured categories without controlling the screen. If an export already exists, keep it in a separate folder before regenerating it. Include `--food FOLDER` again if the original run reused a separate Food capture.

Keep generated files under `captures/` so Git ignores screenshots, OCR, and exports.
