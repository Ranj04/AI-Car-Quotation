# Second Opinion 🔧

An AI repair-quote analyzer. Paste, photograph, or upload a PDF of a car repair shop's
quote and get a **line-by-line analysis** graded against a fixed reference price table,
plus a script of questions to ask the shop.

The AI never invents prices — it reasons *only* against a hardcoded reference table that
is injected into every prompt. Anything it can't price or that needs a physical inspection,
it says so honestly.

## What it does

Each line item is sorted into one of three buckets:

| Badge | Bucket | Meaning |
|-------|--------|---------|
| ✅ | **verified** | Priced within or near the table's fair range. |
| 🚩 | **flagged** | A known upsell, unnecessary bundle, or priced well above fair range — push back. |
| ⚠️ | **inspection** | A claim a quote alone can't confirm (e.g. "bent control arm"). Get a physical second opinion. |

You also get a verdict banner (quoted total vs. fair range) and a list of questions to ask
the shop.

## Stack

- **Backend:** FastAPI + Google Gemini (`gemini-2.5-flash`) via the `google-genai` SDK.
- **Frontend:** Vite + React (plain JS), plain CSS.
- **Input:** pasted text, a photo (image OCR), or a **PDF** — all handled by one `/api/analyze` endpoint.

## Project structure

```
second-opinion/
  package.json         # root launcher — runs backend + frontend together
  requirements.txt     # Python deps Vercel installs (kept identical to backend/requirements.txt)
  vercel.json          # Vercel build + /api/* rewrite to the Python function
  api/
    index.py           # Vercel serverless entrypoint; re-exports the FastAPI app
  backend/
    main.py            # FastAPI app, reference table, prompt, /api/analyze endpoint
    requirements.txt
    requirements-dev.txt  # + pytest, httpx
    tests/             # pytest suite (Gemini is mocked)
    .env.example       # GEMINI_API_KEY=
  frontend/
    src/App.jsx        # the entire UI
    src/App.css
```

## Setup (first time)

```bash
cd second-opinion
npm install                              # installs the launcher (concurrently)
npm run setup                            # creates .venv, installs backend + frontend deps
cp backend/.env.example backend/.env     # then paste your GEMINI_API_KEY into it
```

`npm run setup` and `npm run dev` need Python 3 and Node 22.12+. The backend deps go into
`second-opinion/.venv`, which `npm run dev` and `npm test` use.

Get a free Gemini API key at https://aistudio.google.com → "Get API key".

## Run (one terminal)

```bash
npm run dev
```

- Frontend → http://localhost:5173
- Backend  → http://localhost:8000

Ctrl+C stops both. Open the frontend, click a sample quote (or upload a photo/PDF), and
hit **Analyze**.

## Tests

```bash
npm test     # runs the backend pytest suite in second-opinion/backend (Gemini is mocked)
```

CI runs the same tests plus the frontend build on every push to `main`.

## API

`POST /api/analyze` accepts JSON with any one of:

```jsonc
{ "text": "<quote text>" }
{ "file_base64": "<base64>", "media_type": "image/jpeg" }      // photo
{ "file_base64": "<base64>", "media_type": "application/pdf" } // PDF
```

Returns:

```jsonc
{
  "quoted_total": 1420,
  "fair_total_range": "$520–$660 (excluding items needing inspection)",
  "line_items": [
    {
      "description": "Front brake pads + rotors",
      "quoted_price": 480,
      "bucket": "verified",
      "fair_range": "$350–$450",
      "reason": "Within fair range for pads + rotors with labor."
    }
  ],
  "questions_for_shop": ["..."],
  "summary": "One or two sentences the user can act on."
}
```

### Limits and errors

The endpoint is public, so it enforces caps before calling Gemini:

| Status | When |
|--------|------|
| 400 | No input, invalid base64, empty file, or a `media_type` outside `image/jpeg`, `image/png`, `image/webp`, `image/heic`, `image/heif`, `application/pdf` |
| 413 | Text over 20,000 characters, or a file over 3 MB |
| 429 | More than `RATE_LIMIT_PER_MINUTE` (default 10) or `RATE_LIMIT_PER_DAY` (default 100) requests from one IP; includes `Retry-After` |
| 503 | `GEMINI_API_KEY` is not set, or Gemini is rate-limiting the key |
| 502 | Gemini failed or returned invalid JSON |

Errors return `{"detail": "<short message>"}`. The rate limit is kept in memory per
server instance, so on Vercel it is a best-effort limit, not a hard quota. Set a spend or
quota limit on the Gemini key as well. Files are capped at 3 MB (checked in the browser
too), since base64 adds about a third and Vercel caps request bodies at 4.5 MB.

## Deploy (Vercel)

The `second-opinion/` folder is a Vercel project: `vercel.json` builds the frontend into
`frontend/dist` and rewrites `/api/*` to the FastAPI app in `api/index.py`.

1. Import the repo in Vercel with **Root Directory** set to `second-opinion`.
2. Add the `GEMINI_API_KEY` environment variable (optionally `RATE_LIMIT_PER_MINUTE` and
   `RATE_LIMIT_PER_DAY`).
3. Deploy.

## Notes

- The reference table and labor-rate assumption ($100–$180/hr) live in `backend/main.py`.
  Edit the table there to tune the analysis.
- `backend/.env` is gitignored — your API key never gets committed.
