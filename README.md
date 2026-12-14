# AI Video Assistant

A React workspace for learning from recordings. Upload audio, video or timed captions, or import an authorized source. Pick Teach, Interview, Report or Chat. Clocked evidence stays attached to its source.

## Run locally

1. Copy `.env.example` to `.env`. Use a Clerk development instance and set `CLERK_ISSUER` to the issuer origin. Set `CLERK_AUTHORIZED_PARTIES` and `CORS_ORIGINS` to `["http://localhost:5173"]`. Run `docker compose up --build` from the repository root. It starts FastAPI at port 8000 and PostgreSQL with pgvector at port 5433.
2. In `web/`, copy `.env.example` to `.env.local`. Set `VITE_CLERK_PUBLISHABLE_KEY` to the publishable key from the same Clerk instance and `VITE_API_URL=http://localhost:8000`. Run `npm ci`, then `npm run dev`. Open `http://localhost:5173`.
3. Sign in, create a conversation and start with an English SRT or VTT file. To test audio/video, upload a short recording with clear speech. The Docker image includes FFmpeg and local speech and embedding models. For optional local generation from the container, configure `OLLAMA_URL` to an Ollama service the container can reach.

For a host-native backend, start just the database with `docker compose up -d db`. Install FFmpeg, run `uv sync --frozen`, and use `uv run uvicorn app.main:app --env-file .env --port 8000`. Set `RUN_WORKER=true` and `WORKSPACE_LOCAL_UPLOADS=true` in the local backend environment for media ingestion.

## What each mode does

| Mode | Output |
| --- | --- |
| Teach | Saved goal, source-backed steps, reflections and recall practice. |
| Interview | Up to ten questions by default, a 30-minute deadline, a three-minute reminder per question and optional local answer review. |
| Report | Summary, key points, decisions, flow, topic tree and PDF, DOCX or PPTX on demand. |
| Chat | Answers scoped to explicitly selected sources with their timestamped supporting passages. |

The browser can use a coverage-labeled opening excerpt while processing continues. Conversation history defaults to six months, with an in-app notice from month five and Keep/Delete controls. External imports support authorized YouTube captions, permitted Twitch clips and configured HTTPS media origins.

## Deploy and verify

Connect Vercel and Render to the same release branch and deploy the backend first. Set Vercel's root directory to `web` and set `VITE_API_URL` to the Render HTTPS origin. Use the production Clerk publishable key in Vercel and the matching issuer in Render. Set `CLERK_AUTHORIZED_PARTIES` and `CORS_ORIGINS` on Render to JSON arrays containing the exact frontend origin. Store the PostgreSQL connection string and any bucket or connector credentials in Render's environment settings. Hosted media needs a private multipart bucket. Use local uploads for development.

Run frontend checks with `npm test` and `npm run build` from `web/`. For isolated authenticated backend tests, set `VIDEO_TEST_DATABASE_URL` to a disposable PostgreSQL instance and run `uv run pytest --noconftest tests/test_conversations.py`. Before sharing the deployment, verify `/health`, browser sign-in, conversation history, and a sample media upload if enabled. Commit the example environment files and store real values locally or in the hosting dashboard.
