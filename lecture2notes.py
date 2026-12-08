#!/usr/bin/env python3
"""lecture2notes — Arabic lecture recording (audio or video) -> study notes + Q&A.

Pipeline
  1. ffmpeg: audio -> 16 kHz mono mp3, cut into 10-minute chunks (Groq caps uploads at 25 MB on the free tier)
  2. whisper-large-v3: Arabic transcription per chunk, with timestamps
  3. qwen/qwen3.8-27b map: each transcript chunk -> one note section + its own glossary rows + its own Q&A
  4. qwen/qwen3.8-27b rolling summary -> "الخلاصة في خمس سطور" and "أهم النقاط"
  5. the document is assembled in code; glossary rows and questions are merged and de-duplicated
  6. number check: any number in the notes that is not in the transcript is flagged, never silently kept

Free-tier constraints this is built around (verified on the account, 8 Dec 2026):
  whisper-large-v3 : 20 RPM, 2,000 RPD, 7,200 audio-s/hour, 28,800 audio-s/day
  qwen/qwen3.8-27b : 30 RPM, 1,000 RPD, 8,000 TPM, 200,000 TPD, and an OUTPUT cap of 1,000 tokens/minute
The output cap is why every call asks for at most 900 tokens and why the long note is assembled
from per-chunk sections instead of generated in one long response.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from collections import deque

import requests

API = "https://api.groq.com/openai/v1"
STT_MODEL = os.environ.get("L2N_STT_MODEL", "whisper-large-v3")
LLM_MODEL = os.environ.get("L2N_LLM_MODEL", "qwen/qwen3.8-27b")
TPM = int(os.environ.get("L2N_TPM", "7800"))
RPM = int(os.environ.get("L2N_RPM", "28"))
MAX_OUT = int(os.environ.get("L2N_MAX_OUT", "900"))   # account OTPM is 1,000/min
KEY = os.environ.get("GROQ_API_KEY", "").strip()


class Pacer:
    """Keeps us inside tokens-per-minute and requests-per-minute."""

    def __init__(self, tpm=TPM, rpm=RPM):
        self.tpm, self.rpm, self.win = tpm, rpm, deque()
        self.out = deque()   # output tokens, the account also caps these at 1,000/min

    def wait_out(self, n, label=""):
        announced = False
        while True:
            now = time.time()
            while self.out and now - self.out[0][0] > 61:
                self.out.popleft()
            used = sum(v for _, v in self.out)
            if used + n <= 980:
                return
            if not announced:
                print(f"    pacing: output {used}/1000 tpm {label}", flush=True)
                announced = True
            time.sleep(3)

    def add_out(self, n):
        self.out.append((time.time(), n))

    def wait(self, est_tokens=0, est_requests=1, label=""):
        announced = False
        while True:
            now = time.time()
            while self.win and now - self.win[0][0] > 61:
                self.win.popleft()
            toks = sum(t for _, t, _ in self.win)
            reqs = sum(r for _, _, r in self.win)
            if toks + est_tokens <= self.tpm and reqs + est_requests <= self.rpm:
                return
            if not announced:
                print(f"    pacing: {toks}/{self.tpm} tpm {label}", flush=True)
                announced = True
            time.sleep(4)

    def add(self, tokens, requests_=1):
        self.win.append((time.time(), tokens, requests_))


def _post(path, json_body=None, data=None, files=None, timeout=900, tries=6):
    url = API + path
    headers = {"Authorization": f"Bearer {KEY}"}
    for attempt in range(tries):
        try:
            r = requests.post(url, headers=headers, json=json_body, data=data, files=files, timeout=timeout)
        except requests.RequestException as exc:
            if attempt == tries - 1:
                raise
            print(f"    network error ({exc.__class__.__name__}), retry", flush=True)
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 200:
            return r.json()
        body = r.text[:600]
        if r.status_code == 429:
            if "expected output tokens exceed" in body:
                raise RuntimeError(f"request exceeds the account's per-minute cap: {body}")
            hint = re.search(r"try again in ([\d.]+)s", body)
            wait = float(hint.group(1)) + 1 if hint else float(r.headers.get("retry-after") or min(60, 2 ** (attempt + 1)))
            print(f"    429 rate limited, waiting {wait:.0f}s", flush=True)
            time.sleep(wait)
            continue
        if r.status_code in (500, 502, 503, 504) and attempt < tries - 1:
            time.sleep(min(30, 2 ** (attempt + 1)))
            continue
        raise RuntimeError(f"{r.status_code} on {path}: {body}")
    raise RuntimeError(f"gave up on {path}")


MED_VOCAB = (
    "محاضرة طب بالعربي المصري، والمصطلحات العلمية بالإنجليزي. "
    "respiratory tract, bronchial, lung, alveoli, tonsillitis, pharyngitis, rhinitis, sinusitis, "
    "catarrhal, suppurative, non-suppurative, acute inflammation, chronic inflammation, "
    "granuloma, granulomatosis, necrotizing, hypersensitivity, edema, congestion, "
    "Aspergillus, aspergillosis, diphtheria, Staphylococcus, Streptococcus, Haemophilus influenzae, "
    "Mycoplasma pneumoniae, Chlamydia pneumoniae, Legionella, congenital, neoplastic, epithelium."
)


def transcribe_chunk(path, language="ar", offset=0.0, vocab=""):
    with open(path, "rb") as fh:
        blob = fh.read()
    data = {"model": STT_MODEL, "language": language, "response_format": "verbose_json", "temperature": "0"}
    if vocab:
        data["prompt"] = vocab[:700]   # the API caps this at 224 tokens
    out = _post("/audio/transcriptions", data=data, files={"file": (os.path.basename(path), blob, "audio/mpeg")})
    segs = [{"start": float(s.get("start", 0)) + offset, "end": float(s.get("end", 0)) + offset,
             "text": (s.get("text") or "").strip()} for s in out.get("segments") or []]
    if not segs and out.get("text"):
        segs = [{"start": offset, "end": offset, "text": out["text"].strip()}]
    return segs, out.get("duration")


def chat(system, user, pacer, max_tokens=MAX_OUT, temperature=0.3, label=""):
    max_tokens = min(max_tokens, MAX_OUT)
    est = len(user) // 2 + len(system) // 2 + max_tokens
    pacer.wait(est, 1, label)
    pacer.wait_out(max_tokens, label)
    body = {"model": LLM_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens, "temperature": temperature}
    out = _post("/chat/completions", json_body=body)
    usage = out.get("usage") or {}
    pacer.add(int(usage.get("total_tokens") or est))
    pacer.add_out(int(usage.get("completion_tokens") or 0))
    text = (out["choices"][0]["message"].get("content") or "").strip()
    if not text:
        raise RuntimeError("empty completion")
    return text, usage


def hhmmss(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def extract_audio(src, workdir, chunk_seconds):
    audio = os.path.join(workdir, "audio.mp3")
    subprocess.run(["ffmpeg", "-y", "-nostdin", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
                    "-c:a", "libmp3lame", "-b:a", "48k", audio], check=True, capture_output=True)
    subprocess.run(["ffmpeg", "-y", "-nostdin", "-i", audio, "-f", "segment", "-segment_time",
                    str(chunk_seconds), "-c", "copy", os.path.join(workdir, "chunk_%03d.mp3")],
                   check=True, capture_output=True)
    return sorted(glob.glob(os.path.join(workdir, "chunk_*.mp3")))


def group_segments(segs, char_budget):
    groups, cur, n = [], [], 0
    for s in segs:
        cur.append(s)
        n += len(s["text"]) + 1
        if n >= char_budget:
            groups.append(cur)
            cur, n = [], 0
    if cur:
        groups.append(cur)
    return groups


SYSTEM = (
    "انت مساعد دراسي للطلبة في مصر، في أي مادة: طب وهندسة وثانوي وأدبي وأي حاجة تانية. بتفهم المحاضرات والدروس "
    "بالعربي المصري وبتلخصها وبتشرحها بالعربي الواضح. "
    "المصطلحات العلمية والأجنبية بتتكتب بالإنجليزي زي ما هي في المحاضرة، والشرح حوالين المصطلح بالعربي. "
    "قاعدة صارمة: متخترعش معلومة مش في التفريغ. لو مصطلح أو كلمة مش واضحة في التفريغ اكتب [غير واضح في التسجيل] "
    "ومتحاولش تخمن المصطلح ولا تفسره. متكتبش أي جملة عن جودة التفريغ نفسها. "
    "الأرقام والأسماء انقلها زي ما هي بالحرف، ومتصلحش رقم لمجرد إنه شكله غريب."
)

MAP_PROMPT = """ده جزء من تفريغ محاضرة، فيه وقت كل سطر.

{chunk}

اكتب من الجزء ده قسم واحد من مذكرة الطالب، بالشكل ده بالظبط:

## عنوان قصير للجزء
- نقطة علمية، بالعربي، والمصطلح الأجنبي بالإنجليزي بين قوسين
- نقطة تانية
(من 5 لـ 12 نقطة، مرتبة زي ما الدكتور قالها، وكل نقطة جملة قصيرة)

### مصطلحات
English term | العربي | تعريف قصير زي ما جه في المحاضرة
(من 3 لـ 8 مصطلحات ظهرت في الجزء ده بس)

### أسئلة
س: سؤال عن اللي اتقال في الجزء ده
ج: الإجابة المختصرة من المحاضرة
(من 2 لـ 4 أسئلة)

ماتكتبش مقدمة ولا خاتمة ولا أي كلام بره الشكل ده."""

ROLL_PROMPT = """دي ملخصات متجمعة لمحاضرة بالترتيب.

{prev}

وده الجزء الجديد:

{new}

حدّث الملخص: ادمج الجديد مع القديم في ملخص واحد من 6 لـ 8 سطور، بالعربي، والمصطلحات الطبية بالإنجليزي،
وحافظ على الترتيب وأهم الأفكار. ماتضيفش حاجة مش موجودة. اكتب الملخص بس من غير أي مقدمة."""

HEAD_PROMPT = """ده ملخص محاضرة كاملة.

{summary}

اكتب بالشكل ده بالظبط:

## الخلاصة في خمس سطور
(خمس سطور بالظبط، كل سطر فكرة)

## أهم النقاط اللي اتشدد عليها
- نقطة
(من 4 لـ 7 نقاط)

ماتكتبش أي حاجة تانية."""

REVIEW_PROMPT = """دي مذكرة اتعملت من تفريغ صوتي لمحاضرة، وده جزء من التفريغ الأصلي.

المذكرة:
{notes}

التفريغ:
{transcript}

دور على الغلط اللي يضر الطالب: مصطلح إنجليزي شكله غلط سمع، أو رقم/اسم مش زي اللي في التفريغ، أو معلومة في المذكرة مش موجودة في التفريغ.

اكتب كل غلطة في سطر واحد بالشكل ده بالظبط:
- المكتوب في المذكرة ← الصح المقترح ← سبب قصير

قواعد: أقصى 8 سطور. لو مش متأكد من الصح اكتب "راجعها" بدل الصح. متشرحش زيادة. لو مفيش غلط اكتب: تمام.
مهم: لو المكتوب والصح واحد، أو الفرق بينهم مش فرق حقيقي في المعنى، متكتبش السطر خالص. اكتب بس اللي لازم الطالب يغيره."""

NUM_RE = re.compile(r"\d[\d,\.]*")
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_section(text):
    """Split one map output into (body, glossary rows, qa pairs)."""
    glossary, qa = [], []
    body_parts = []
    for block in re.split(r"^###\s*", text, flags=re.M):
        head, _, rest = block.partition("\n")
        head = head.strip()
        if head.startswith("مصطلحات"):
            for line in rest.splitlines():
                line = line.strip()
                if not line or line.startswith("|") or line.startswith("-"):
                    line = line.lstrip("-| ").strip()
                if "|" in line:
                    cells = [c.strip() for c in line.strip("|").split("|")]
                    if len(cells) >= 2 and cells[0] and not re.fullmatch(r"[-:\s]+", cells[0]):
                        glossary.append((cells[0], cells[1], cells[2] if len(cells) > 2 else ""))
        elif head.startswith("أسئلة") or head.startswith("اسئلة"):
            q = None
            for line in rest.splitlines():
                line = line.strip()
                if line.startswith("س:"):
                    if q:
                        qa.append((q, ""))
                    q = line[2:].strip()
                elif line.startswith("ج:") and q:
                    qa.append((q, line[2:].strip()))
                    q = None
                elif line.startswith("**س") or line.startswith("**ج"):
                    clean = line.replace("**", "").strip()
                    if clean.startswith("س"):
                        if q:
                            qa.append((q, ""))
                        q = clean.lstrip("س:").strip()
                    elif clean.startswith("ج") and q:
                        qa.append((q, clean.lstrip("ج:").strip()))
                        q = None
            if q:
                qa.append((q, ""))
        else:
            body_parts.append(block)
    body = "\n".join(p.strip() for p in body_parts if p.strip())
    return body, glossary, qa


def number_check(notes, transcript):
    def norm(text):
        out = set()
        for m in NUM_RE.findall(text.translate(AR_DIGITS)):
            v = m.replace(",", "").rstrip(".")
            if len(v) > 1:
                out.add(v)
        return out
    have = norm(transcript)
    return sorted(v for v in norm(notes) if v not in have)


def main():
    ap = argparse.ArgumentParser(description="Arabic lecture -> study notes + Q&A")
    ap.add_argument("source")
    ap.add_argument("--out", default="out")
    ap.add_argument("--title", default="")
    ap.add_argument("--lang", default="ar")
    ap.add_argument("--chunk-seconds", type=int, default=600)
    ap.add_argument("--char-budget", type=int, default=4500)
    ap.add_argument("--limit-seconds", type=int, default=0)
    ap.add_argument("--vocab", default="", help="hint for spelling unfamiliar terms (max ~224 tokens)")
    ap.add_argument("--no-review", dest="review", action="store_false", help="skip the term/claim review pass")
    ap.add_argument("--keep-audio", action="store_true")
    args = ap.parse_args()
    if not KEY:
        sys.exit("GROQ_API_KEY is not set")

    os.makedirs(args.out, exist_ok=True)
    workdir = os.path.join(args.out, "work")
    pdir = os.path.join(args.out, "partials")
    os.makedirs(workdir, exist_ok=True)
    os.makedirs(pdir, exist_ok=True)

    src = args.source
    if args.limit_seconds:
        clipped = os.path.join(workdir, "clip.mp3")
        subprocess.run(["ffmpeg", "-y", "-nostdin", "-i", src, "-t", str(args.limit_seconds), "-vn",
                        "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "48k", clipped],
                       check=True, capture_output=True)
        src = clipped

    pacer = Pacer()
    cache = os.path.join(args.out, "transcript.json")
    if os.path.exists(cache):
        saved = json.load(open(cache, encoding="utf-8"))
        segments, audio_seconds = saved["segments"], saved["audio_seconds"]
        print(f"[2/5] transcription: cached ({len(segments)} segments)", flush=True)
    else:
        chunks = extract_audio(src, workdir, args.chunk_seconds)
        print(f"[1/5] audio: {len(chunks)} chunk(s)", flush=True)
        print(f"[2/5] transcription: {STT_MODEL}", flush=True)
        segments, audio_seconds = [], 0.0
        for i, path in enumerate(chunks):
            pacer.wait(0, 1, "stt")
            segs, dur = transcribe_chunk(path, args.lang, offset=i * args.chunk_seconds, vocab=args.vocab)
            pacer.add(0, 1)
            audio_seconds += float(dur or 0)
            segments.extend(segs)
            print(f"      chunk {i + 1}/{len(chunks)}: {len(segs)} segments", flush=True)
        json.dump({"segments": segments, "audio_seconds": audio_seconds}, open(cache, "w", encoding="utf-8"),
                  ensure_ascii=False)

    transcript = "\n".join(f"[{hhmmss(s['start'])}] {s['text']}" for s in segments if s["text"])
    if not transcript.strip():
        sys.exit("transcription came back empty")
    open(os.path.join(args.out, "transcript.md"), "w", encoding="utf-8").write(transcript + "\n")
    print(f"      transcript: {len(transcript)} chars", flush=True)

    print(f"[3/5] sections: {LLM_MODEL}", flush=True)
    groups = group_segments(segments, args.char_budget)
    bodies, glossary, qa = [], [], []
    for i, grp in enumerate(groups):
        pf = os.path.join(pdir, f"map_{i:02d}.md")
        if os.path.exists(pf):
            text = open(pf, encoding="utf-8").read()
            print(f"      section {i + 1}/{len(groups)}: cached", flush=True)
        else:
            chunk_text = "\n".join(f"[{hhmmss(s['start'])}] {s['text']}" for s in grp if s["text"])
            text, usage = chat(SYSTEM, MAP_PROMPT.format(chunk=chunk_text), pacer, label=f"map {i + 1}/{len(groups)}")
            open(pf, "w", encoding="utf-8").write(text)
            print(f"      section {i + 1}/{len(groups)}: {usage.get('total_tokens')} tokens", flush=True)
        b, g, q = parse_section(text)
        bodies.append(b or text)
        glossary.extend(g)
        qa.extend(q)

    print("[4/5] summary", flush=True)
    hfile = os.path.join(pdir, "head.md")
    if os.path.exists(hfile):
        head = open(hfile, encoding="utf-8").read()
        print("      head: cached", flush=True)
    else:
        excerpt = "\n".join(b[:700] for b in bodies)[:7000]
        head, usage = chat(SYSTEM, HEAD_PROMPT.format(summary=excerpt), pacer, label="head")
        open(hfile, "w", encoding="utf-8").write(head)
        print(f"      head: {usage.get('total_tokens')} tokens", flush=True)

    seen, rows = set(), []
    for en, ar, df in glossary:
        k = en.strip().lower()
        if k and k not in seen:
            seen.add(k)
            rows.append((en.strip(), ar.strip(), df.strip()))
    seenq, qrows = set(), []
    for q, a in qa:
        k = re.sub(r"\s+", " ", q).strip().lower()[:80]
        if k and k not in seenq:
            seenq.add(k)
            qrows.append((q.strip(), a.strip()))

    doc = [f"# {args.title.strip() or 'مذكرة المحاضرة'}\n",
           f"> مدة الصوت {hhmmss(audio_seconds)} · {LLM_MODEL} + {STT_MODEL} · {len(groups)} أجزاء\n",
           head.strip(), "", "---", "", "## شرح المحاضرة مرتب", ""]
    doc.extend(b.strip() + "\n" for b in bodies)
    doc.append("---\n")
    doc.append("## مصطلحات لازم تعرفها\n")
    if rows:
        doc.append("| English | العربي | التعريف زي ما جه في المحاضرة |")
        doc.append("|---|---|---|")
        doc.extend(f"| {en} | {ar} | {df} |" for en, ar, df in rows[:40])
    else:
        doc.append("[مفيش مصطلحات اتسجلت]")
    doc.append("\n## أسئلة وأجوبة\n")
    if qrows:
        for q, a in qrows[:30]:
            doc.append(f"**س:** {q}")
            doc.append(f"**ج:** {a}\n")
    else:
        doc.append("[مفيش أسئلة اتسجلت]")

    body_text = "\n".join(doc)
    flagged = number_check("\n".join(doc[3:]), transcript)

    review_notes = ""
    if args.review:
        rvfile = os.path.join(pdir, "review.md")
        if os.path.exists(rvfile):
            review_notes = open(rvfile, encoding="utf-8").read()
        else:
            try:
                review_notes, usage = chat(SYSTEM, REVIEW_PROMPT.format(notes=body_text[:5000],
                                                                        transcript=transcript[:6000]),
                                           pacer, max_tokens=600, temperature=0.1, label="review")
                open(rvfile, "w", encoding="utf-8").write(review_notes)
                print(f"      review: {usage.get('total_tokens')} tokens", flush=True)
            except Exception as exc:
                print(f"      review skipped: {exc}", flush=True)
                review_notes = ""
    review = ["\n---\n", "## حاجات لازم تراجعها في السلايدات\n",
              "- الملخص ده اتعمل من الصوت بس، أي رسم أو جدول أو سلايد مش موجود هنا.",
              "- المصطلحات الإنجليزية اتكتبت زي ما نطقها المحاضر، راجعها مع السلايد أو الكتاب."]
    if flagged:
        review.append(f"- الأرقام دي مالقيناهاش في التفريغ، راجعها قبل ما تحفظها: {'، '.join(flagged[:20])}")
    if review_notes and review_notes.strip()[:6] != "تمام":
        review.append("\n### مصطلحات وأرقام راجعها\n")
        for line in review_notes.splitlines():
            line = line.strip()
            if not line.startswith("-") or "\u2190" not in line:
                continue
            cells = [c.strip() for c in line.lstrip("- ").split("\u2190")]
            if len(cells) >= 2 and cells[0].lower() == cells[1].lower().replace(" (راجعها)", ""):
                continue
            review.append(line)
    final = body_text + "\n".join(review) + "\n"
    open(os.path.join(args.out, "notes.md"), "w", encoding="utf-8").write(final)
    json.dump({"source": args.source, "audio_seconds": audio_seconds, "sections": len(groups),
               "transcript_chars": len(transcript), "glossary": len(rows), "qa": len(qrows),
               "flagged_numbers": flagged, "stt_model": STT_MODEL, "llm_model": LLM_MODEL},
              open(os.path.join(args.out, "meta.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    if not args.keep_audio:
        for p in glob.glob(os.path.join(workdir, "*.mp3")):
            os.remove(p)

    print(f"[5/5] done -> {args.out}/notes.md  ({len(rows)} terms, {len(qrows)} Q&A, {len(flagged)} flagged numbers)",
          flush=True)


if __name__ == "__main__":
    main()
