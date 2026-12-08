# تبيان — محاضرة صوت/فيديو ← مذكرة دراسية وأسئلة

Engine for تبيان. Works for any subject (medicine, engineering, school, humanities): Arabic output, foreign/scientific terms left in English.

## What it does

1. `ffmpeg` pulls the audio track and re-encodes it to 16 kHz mono mp3, cut into 10-minute chunks (Groq caps uploads at 25 MB on the free tier).
2. `whisper-large-v3` transcribes each chunk in Arabic with timestamps.
3. `qwen/qwen3.8-27b` runs a map over transcript chunks, then one reduce that produces the final study note:
   summary in five lines, ordered explanation, English/Arabic glossary table, professor's emphasis points, expected questions, and a list of things the transcript could not settle.
4. Every number in the notes is checked against the transcript. Anything that is not there gets flagged at the top of the file instead of being trusted.

## Run

```bash
export GROQ_API_KEY=...            # from the vault, never typed into a chat
python3 lecture2notes.py lecture.mp3 --title "Pathology - Inflammation" --out out/
# testing on a slice:
python3 lecture2notes.py lecture.mp3 --limit-seconds 900 --out out/
```

Outputs `out/notes.md`, `out/transcript.md`, `out/meta.json`.

## Free-tier budget (verified on console.groq.com/docs/rate-limits, 8 Dec 2026)

| Model | RPM | RPD | TPM | TPD | Audio s/hour | Audio s/day |
|---|---|---|---|---|---|---|
| whisper-large-v3 | 20 | 2,000 | — | — | 7,200 | 28,800 |
| qwen/qwen3.8-27b | 30 | 1,000 | 8,000 | 200,000 | — | — |

- 28,800 audio-seconds a day is 8 hours of lecture audio. That is the hard ceiling on how much audio can be transcribed per day.
- 200,000 tokens a day on the text model is roughly 7 one-hour lectures end to end (map + reduce).
- 8,000 tokens a minute means one long transcript cannot go in a single request. Hence map/reduce with pacing; the script sleeps and retries on 429 using `retry-after`.
