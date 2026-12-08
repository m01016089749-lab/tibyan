# lecture tool — product shape, v0 notes

## Interface (decided 8 Dec, 15:42)
Telegram bot first, not a web page: a student sends the recording in the chat and gets the note back. No install, no sign-up. A web page can reuse the same engine later.

## The problem it solves
A student records a lecture (phone, Zoom, Teams, YouTube) and never re-listens. The tool takes that recording and gives back a note he can revise from: summary, ordered explanation, English/Arabic glossary, what the professor stressed, and likely exam questions.

## Pipeline
audio/video -> ffmpeg (16 kHz mono, 10-min chunks) -> whisper-large-v3 (Arabic, timestamps) -> qwen3.8-27b map over chunks -> qwen3.8-27b reduce into one note -> number check -> markdown (+ PDF later).

## Why this shape
- Transcription and summarising are separate models on purpose. Whisper handles the dialect; the text model handles structure and Arabic explanation. Swapping either later does not touch the other.
- Map/reduce instead of one long prompt because 8k tokens/min is the binding limit, not the 1,000 requests.
- The number check exists because the model invents plausible numbers in Arabic. Nothing numeric reaches the student without being flagged.

## Free-tier budget (Groq, 8 Dec 2026)
- audio: 28,800 s/day = 8 lecture-hours/day; 25 MB per file (chunked)
- text: 200,000 tokens/day ~ 7 one-hour lectures end to end; 8,000 tokens/min
- Cost today: 0.

## What breaks first
1. Audio seconds (8 h/day) before text tokens, if people upload long lectures.
2. Concurrency: one free account = one queue. Two people at once and the second waits.
3. Free hosting sleeps and has upload limits; long jobs need a worker, not a request handler.

## Hosting options, all free, no card
- Hugging Face Spaces (Gradio, CPU): easiest, ffmpeg available, secret env var for the key, sleeps only on inactivity for the free CPU tier.
- Render free web service: sleeps after 15 min idle, cold start ~50 s, request timeout risk on long jobs.
- Cloudflare Workers: no ffmpeg, needs a separate audio service. Not first.
Recommendation: HF Space for the demo link, with a 30-minute audio cap and a queue.

## Legal / terms points that matter (Groq Services Agreement, checked 8 Dec 2026)
- Groq does not train on our inputs or outputs. Outputs are ours. Good.
- We must not "sell, resell, sublicense, transfer, or distribute" the Cloud Services. Using Groq as the engine inside our own product is fine; charging people for access to Groq itself would not be.
- Free-of-charge services carry no indemnity and a $5,000 liability cap.
- "Should not be used for medical, legal, financial, or other professional advice." Study notes for students is education, but the app needs a plain disclaimer: notes can be wrong, always check the slides.
- If we let school-age students (ابتدائي/إعدادي/ثانوي) use it, we are responsible for minors' data. That is a real requirement in Egypt (law 151/2020). Simplest safe start: university students, no accounts, files deleted after processing.

## Naming
تبيان, chosen by him 15:37. The tool stands on its own: its own bot, its own voice, not a Groq wrapper.
