# AI Video Assistant

Upload a video or paste a link. Get a transcript, a structured summary, a flow diagram, answers to your questions about the video (with quotes as proof), and a **one-page PDF or PowerPoint** report.

Built with free resources only. English only. No accounts or login.

| Layer | Technology |
| --- | --- |
| Front end | Streamlit (Community Cloud) |
| API + worker | FastAPI, one Docker service on Render |
| Queue and storage | Postgres + pgvector (Supabase) |
| Speech to text | Whisper on Groq, then local `faster-whisper` |
| Language models | Groq (gpt-oss-120b, gpt-oss-20b, qwen), Gemini Flash, OpenRouter (free); Ollama for local / private mode only |
| Embeddings | `bge-small-en-v1.5` via `fastembed` (local) |
| Audio / download | ffmpeg, yt-dlp |
| Reports | Graphviz, WeasyPrint, python-pptx |

---

## 1. Problem statement

Videos such as meetings, lectures, tutorials and talks are slow to review. Finding the decisions, the steps taken, or one specific answer means watching the whole thing again. Doing this with AI is hard in practice:

- **Audio is messy.** Silent or music-only files, channels that cancel each other out, surround sound, several audio tracks, noisy or low-quality sound, truncated files.
- **Speech models invent text.** Whisper can make up words on silence and loop on repeated sounds.
- **Long videos don't fit in one prompt.** A one-hour transcript is too big to summarise in a single call.
- **Free AI services have limits.** Rate limits, daily caps and outages are normal, and different services behave differently.
- **A public tool with no login can be abused.** Without accounts, quotas and safety need other guards.

## 2. Objective

Build a production-minded showcase of AI capability that, for any English-language video:

1. Produces a **full transcript with timestamps**.
2. Extracts the **title, aim, flow of topics, summary, key points, decisions, actions, open questions, key facts and keywords**.
3. Answers **follow-up questions** about that video, with timestamped quotes as proof. If the video does not cover the question, it says so.
4. Exports a **one-page PDF or PPTX report** (aim, flow diagram, key points, decisions, key facts), with no transcript or timestamps.
5. Keeps working when parts fail: provider fallbacks, retries, resumable jobs, typed errors with a clear next step.
6. Runs entirely on free tiers.

Out of scope for v1: login, speaker identification, non-English, live streams, any front end other than Streamlit, webhooks and email.

---

## 3. Architecture

### 3.1 System overview

```mermaid
flowchart LR
    U([User]) --> UI["Streamlit UI<br/>(Community Cloud)"]
    UI -- "HTTP: upload / link / ask / download" --> API

    subgraph R["Render: one Docker service"]
        API["FastAPI API<br/>returns a job id at once"]
        W["Background worker thread<br/>runs the pipeline"]
        API -. "same process" .- W
    end

    API <--> DB[("Postgres + pgvector<br/>Supabase<br/>jobs, stage results,<br/>passages, reports")]
    W <--> DB

    W --> STT["Speech to text<br/>Groq Whisper, then local faster-whisper"]
    W --> LLM["Language models<br/>Groq, Gemini, OpenRouter, local Ollama"]
    W --> YT["yt-dlp<br/>(links)"]
```

- The UI never does heavy work. It only calls the API and polls the job.
- **There is no Redis.** The job queue is a Postgres table. A worker claims a job with `FOR UPDATE SKIP LOCKED` and holds a lease on it.
- Heavy model work goes to free hosted APIs. The Render box only runs ffmpeg, yt-dlp, embeddings and report building.

### 3.2 Processing pipeline

Each stage saves its result to Postgres **before** the next one starts. After a restart the job resumes from the last saved stage, and a failed chunk is retried on its own.

```mermaid
flowchart TD
    A["1. Intake<br/>size, length, URL safety, cache by content hash"] --> B["2. Fetch<br/>yt-dlp or the uploaded file"]
    B --> C["3. Probe<br/>ffprobe, pick audio track, analyse channels"]
    C --> D["4. Normalize<br/>WAV, 16 kHz, mono, 16-bit"]
    D --> E["5. Chunk<br/>speech detection, ~10 min chunks cut at silence, 3 s overlap"]
    E --> F["6. Transcribe<br/>chunks in parallel via provider router"]
    F --> G["7. Merge<br/>shift timestamps, drop overlap duplicates and hallucinations"]
    G --> H["8. Map<br/>~2,500-token pieces: summary + actions, decisions,<br/>questions, key facts, keywords with verbatim quotes"]
    H --> I["9. Reduce<br/>merge, dedupe, write the final brief"]
    I --> J["10. Index<br/>local embeddings + full-text keywords"]
    J --> K["11. Verify<br/>one call checks every key point, then the result is shown"]
    K --> L["12. Report<br/>flow diagram, one-page PDF and PPTX"]
```

Key behaviours:

- **Quotes are checked.** In the Map stage, any extracted item whose quote is not in the source text is dropped.
- **Verification** marks important claims as supported, partial or unsupported. Weak ones get one re-query and then a low-confidence flag. The verdicts are stored but not shown in the UI.
- **Basic mode.** If every language model is down, the job still delivers the transcript, keywords and an extractive summary.
- **Partial jobs.** If the flow diagram fails, that section is skipped and the job finishes as `done_partial`.

### 3.3 Job lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: worker claims job (lease)
    running --> running: stage saved, next stage
    running --> queued: crash or restart (lease expires, resume)
    running --> done
    running --> done_partial: some section skipped or degraded
    running --> failed: typed error
    queued --> failed: cancelled
    running --> failed: cancelled
    done --> [*]
    done_partial --> [*]
    failed --> [*]
```

### 3.4 Provider fallback router

Every model call goes through one router with per-provider rate limits, retry with backoff on HTTP 429, and a circuit breaker after repeated failures. Every model output is checked against a schema. On failure there is one repair attempt, then the next provider.

```mermaid
flowchart LR
    subgraph S["Speech to text"]
        direction LR
        S1["Groq<br/>whisper-large-v3-turbo"] --> S2["Groq<br/>whisper-large-v3"] --> S3["Local<br/>faster-whisper"]
    end
    subgraph L["Language model"]
        direction LR
        L1["Groq<br/>one bucket per model"] --> L2["Gemini<br/>Flash"] --> L3["OpenRouter<br/>free model"] --> L4["Wait for the limit,<br/>then basic mode"]
    end
```

Providers without an API key are skipped. Model names and limits live in `app/config.py`, not in the logic, because free tiers change.

### 3.5 Question answering

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Streamlit
    participant API as FastAPI
    participant DB as Postgres + pgvector
    participant LLM as Language model

    U->>UI: Ask a question
    UI->>API: POST /jobs/{id}/ask
    API->>DB: Vector search + full-text search over passages
    DB-->>API: Best transcript passages
    API->>LLM: Question + passages (as quoted data)
    LLM-->>API: Answer with timestamped quotes
    API-->>UI: Answer, or "the video does not cover this"
```

### 3.6 Database

```mermaid
erDiagram
    jobs ||--o{ stage_results : "has"
    jobs ||--o{ passages : "indexes"
    jobs ||--o{ reports : "produces"
    jobs {
        text id PK
        text state
        text stage
        jsonb params
        text content_hash
        text error_code
        timestamptz expires_at
    }
    stage_results {
        text job_id FK
        text stage
        text key
        jsonb payload
    }
    passages {
        text job_id FK
        int idx
        text text
        vector embedding "384 dims"
        tsvector tsv
    }
    reports {
        text job_id FK
        text kind "pdf or pptx"
        bytea data
    }
```

Migrations are plain SQL files in `migrations/`. They are applied in order, once each, when the API starts.

---

## 4. Reliability and safety

**Audio edge cases.** The pipeline compares each channel with the mix and uses the louder channel if they cancel. For 5.1 surround it uses the centre channel. With several audio tracks it prefers English, then the default, then the one with the most speech, and it tells the user which was used. File types are judged by `ffprobe`, not by file name. Silent, music-only or no-audio files stop early with a clear error and make no model calls. Whisper gets only speech, temperature 0 and no previous text. Repeated and very low-confidence segments are dropped.

**Typed errors.** Failures carry a code, a plain-language message and a next step: `no_audio`, `no_speech`, `not_english`, `link_blocked`, `too_long`, `too_large`, `unsupported_media`, `rate_limited`, `all_providers_down`, `cancelled`, `internal_error`.

**Abuse guards (there is no login):**

- URLs to private, loopback and cloud-metadata addresses are blocked, and re-checked after redirects. Shell strings are never built.
- Per-client hourly limits, a concurrent-job cap, a queue cap and a daily job budget. Clients are identified by a salted hash of the IP, never the address itself.
- Maximum video length and upload size, random job ids, and automatic deletion after a retention period.
- Transcript text is untrusted: it is always passed to models as quoted data, never as instructions.

**Privacy.** Free hosted providers may keep submitted data under their own terms, and the UI tells users before upload. The API also has a **private mode** (`private=true` on job creation) that uses only local models. It is not exposed in the UI yet.

**Observability.** Structured logs carry the job id and per-stage timing. `GET /stats` shows queue depth and per-provider counters (calls, 429s, fallbacks, circuit trips). `GET /health` checks the database.

---

## 5. API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/jobs` | Create a job from a link (`{"url": "..."}`). Returns `202` and a job id. |
| `POST` | `/jobs/upload` | Create a job from an uploaded file (`?private=true` for local-only models). |
| `GET` | `/jobs/{id}` | Job state, current stage, error code and message. |
| `GET` | `/jobs/{id}/result` | Transcript, brief and findings of a finished job. |
| `POST` | `/jobs/{id}/ask` | Ask a question about the video. |
| `GET` | `/jobs/{id}/report/{pdf\|pptx}` | Download the one-page report. |
| `POST` | `/jobs/{id}/cancel` | Stop a running job. |
| `GET` | `/health`, `/stats` | Health check and counters. |

When the API runs, interactive docs are at `/docs`.

---

## 6. Repository layout

```
app/
  api/         HTTP routes, rate limits, health
  audio/       probe, normalize, chunk (ffmpeg / ffprobe)
  transcribe/  speech providers, merge and hallucination filter
  llm/         provider router, providers, private mode
  summarize/   map and reduce stages, basic mode
  qa/          embeddings, index, question answering
  report/      verification, flow diagram, PDF and PPTX
  ingest/      link download (yt-dlp), URL safety
  db/          connection pool, migrations, job queue
  worker/      job runner, worker loop, janitor, parallel helpers
  obs/         logging and metrics
  config.py    every setting and limit
  errors.py    typed error codes and messages
migrations/    ordered SQL files
ui/            Streamlit app
tests/         pytest suite (one file per build step)
Dockerfile     backend image (API + worker)
render.yaml    Render Blueprint
docker-compose.yml   whole app on one machine
```

---

## 7. Run it locally

**Everything in Docker** (needs Docker only):

```bash
cp .env.example .env        # every key is optional; add GROQ_API_KEY for fast speech-to-text
docker compose up --build
```

Open <http://localhost:8501>. The API is at <http://localhost:8000/docs>.

With no API keys the app runs on local models only: slower, and the language model needs [Ollama](https://ollama.com) running on your machine (or `docker compose --profile ollama up`).

**Tests** (the suite needs a Postgres with pgvector; use the compose `db` service or point `DATABASE_URL` at one):

```bash
uv sync
uv run pytest
docker build --target test .    # runs in Linux, where WeasyPrint and Graphviz are easier
```

### Configuration

All settings are environment variables (names match `app/config.py`, upper-case). See [`.env.example`](.env.example).

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres with pgvector |
| `GROQ_API_KEY` | Speech-to-text and summaries ([console.groq.com](https://console.groq.com), no card) |
| `GEMINI_API_KEY`, `OPENROUTER_API_KEY` | Optional summary fallbacks |
| `MAX_UPLOAD_MB`, `MAX_DURATION_MINUTES` | Size and length limits |
| `JOB_RETENTION_HOURS` | When finished jobs are deleted |
| `CLIENT_SALT` | Random string that scrambles stored IP hashes |
| `TRUST_PROXY` | Read the client IP from `X-Forwarded-For` (set on Render) |

---

## 8. Deploy

```mermaid
flowchart LR
    GH["GitHub repo"] -- "Blueprint (render.yaml)" --> RN["Render<br/>Docker web service"]
    GH -- "ui/app.py" --> SC["Streamlit Community Cloud"]
    RN <--> SB[("Supabase Postgres<br/>Session pooler, port 5432")]
    SC -- "API_URL" --> RN
```

1. **Database.** Create a Supabase project. In **Connect**, copy the **Session pooler** connection string (username `postgres.<project-ref>`, port `5432`). Do not use the direct connection (IPv6 only, unreachable from Render) or port `6543` (transaction mode breaks the advisory lock used by migrations). Turn off the Data API in project settings, since the app does not use it.
2. **Backend.** On Render choose **New → Blueprint** and select this repo. It reads `render.yaml` and asks for `DATABASE_URL`, `GROQ_API_KEY` and the optional keys. `CLIENT_SALT` is generated for you.
3. **Front end.** On Streamlit Community Cloud, create an app from this repo with main file `ui/app.py`. In the app's **Secrets**, add `API_URL = "https://<your-service>.onrender.com"`.

**Things to know:**

- The Render free instance has 512 MB of RAM and sleeps after 15 minutes idle (about a minute to wake). Memory fit has not been measured; if the service is killed for memory, the `starter` plan ($7) is the next step.
- Disk is wiped on restart, so reports and results live in Postgres and each job works in a temporary folder that is deleted afterwards.
- Supabase free projects pause after about a week of low activity.
- Link downloads from Render are often blocked by YouTube. **File upload is the reliable path.** When a link is blocked, the app says so and asks the user to upload the file.
- The "one hour of video in 10 to 15 minutes" figure is an estimate, not a measurement.

---

## 9. Status

Built step by step, each with its own tests: job runner and queue, audio handling, transcription, summaries with the router, indexing and question answering, verification and reports, link ingest, hardening, deployment files.

**Not yet done:** a real-world run on Render (memory and timing), and a quality measurement of the summaries against hand-written key points.
