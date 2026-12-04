# SiteSentinel QA — 5–7 Minute Demo Script

## Preparation (Before Evaluators Arrive)
1. Ensure `.env` contains your `GEMINI_API_KEY` and `GEMINI_MODEL=gemini-4-hydrogen` (or let the app demonstrate its rule-based fallback if no key is set).
2. Start everything with one command:
   - Windows: `run.bat`
   - macOS/Linux: `./run.sh`
   This starts **SiteSentinel QA** at `http://127.0.0.1:8000` and the **Vanguard Digital** demo agency site at `http://127.0.0.1:8001`.
3. Open `http://127.0.0.1:8000` in your browser.

---

## Minute 0:00 – 1:00 | Problem & Architecture Pitch
- **Goal**: "A web agency wants to cut manual pre-launch QA. SiteSentinel QA takes any URL, crawls same-origin pages in a real Chromium browser, runs deterministic functional/layout checks, triages findings and screenshots with Gemini multimodal AI, and outputs standalone HTML, PDF, and JSON reports."
- **Key integrity guarantee**: Highlight that pass/fail/skipped counts come strictly from deterministic code checks (`passed + failed + skipped == total`), never hallucinated by AI.
- Show the **Start Screen**: URL input, Max Pages, Form Submission safety toggle (`Auto (localhost only)`), AI on/off, Slow-Motion browser toggle, and Dark Mode toggle.

## Minute 1:00 – 2:30 | Run the Demo Agency Site (Live Progress)
- Click **"Test demo site"** (automatically targets `http://127.0.0.1:8001` with form submission enabled for localhost).
- Optionally toggle **"Show Browser in Slow Motion"** beforehand if demonstrating live browser interaction.
- Point out the **Live Progress** panel:
  - Current pipeline stage (`Crawling`, `Running Testing Engine`, `Merging & Analyzing Issues`, `Scoring & Generating Reports`)
  - Current page URL
  - Pages crawled and check counter
  - Live latest captured screenshot preview

## Minute 2:30 – 4:30 | Inspect Results, Evidence & Screen Comparison
- Walk through the **Health Score** card and read the explicit formula right on the UI (`0.55 × CheckPassRate + 0.45 × max(0, 100 - SeverityPenalty)`).
- Point out the **Check Totals** (`Total`, `Passed`, `Failed`, `Skipped`) and **Severity Chart** (`Critical`, `High`, `Medium`, `Low`).
- Filter the **Detected Issues** list and inspect at least 3 meaningful bugs:
  1. **Critical — Contact form HTTP 500** (`/contact`): Form submitted valid dummy data and caught the real `HTTP 500` server error + red-outlined form evidence.
  2. **High — Dead button & Broken image / 404 link** (`/` and `/services`): Button clicked from a fresh page state with zero DOM/URL/network/dialog reaction; missing image (`naturalWidth == 0`); `404` link checked via HEAD -> GET fallback.
  3. **Medium/High — Mobile horizontal overflow & overlapping elements** (`375x812`): Show the red-outlined culprit in the evidence modal (**Click to zoom evidence** -> **Toggle Zoom (100%)**).
  4. Mention **AI visual review** findings carrying the `"AI-detected, needs review"` badge, separated from deterministic checks.
- Open **Screen Size Comparison** (`1440×900`, `768×1024`, `375×812`) and switch to `/about` to show that the clean control page renders properly across all viewports with zero false-positive failures.

## Minute 4:30 – 5:45 | Real External Website & Safety Guardrails
- Enter `https://the-internet.herokuapp.com`, set **Max Pages** to `4`, set **Form Submission** to **Disabled (read-only)**, and click **Run QA Audit**.
- Explain safety guardrails while it runs:
  - Same-origin boundary
  - Never clicks `delete`, `pay`, `buy`, `logout`, `unsubscribe`
  - Links returning HTTP `401`, `403`, or `429` are marked `skipped` (`unverified`), never falsely marked broken
  - Untrusted page text is HTML-escaped in dashboard and reports (XSS-safe)

## Minute 5:45 – 6:30 | Standalone HTML, PDF & JSON Reports
- Click **Download HTML**, **Download PDF**, and **Download JSON**.
- Open the standalone HTML report to show embedded base64 screenshots (zero external asset dependencies) and verify `passed + failed + skipped == total` matches across dashboard, HTML, PDF, and JSON.
- Close with `pytest` summary and clean file-based storage under `runs/<run_id>/`.
