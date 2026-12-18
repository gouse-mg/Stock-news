# Market News Analyzer (FastAPI + Groq, no database)

News (Google News RSS, no key) -> click a card -> industries affected -> click an industry -> 10 top + 10 new players with 1-100 scores, direction arrows and timing.

## Deploy on Render
1. Push this folder to a GitHub repo.
2. Render -> New -> Blueprint (uses `render.yaml`) or New Web Service:
   - Build: `pip install -r requirements.txt`
   - Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`
3. Add env var `GROQ_API_KEY` = your `gsk_...` key.

## Run locally
    pip install -r requirements.txt
    export GROQ_API_KEY=gsk_xxx
    uvicorn main:app --reload
