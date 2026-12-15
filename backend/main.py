from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI, RateLimitError, BadRequestError
import edge_tts
import uuid
import os
import json
import re
import time
import traceback

app = FastAPI()

# ------------------------------------------------------------
# CORS: localhost for development + your deployed frontend.
# On Render set  FRONTEND_URL=https://yourapp.vercel.app
# (several URLs can be separated with commas)
# ------------------------------------------------------------
allowed_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]

for url in os.environ.get("FRONTEND_URL", "").split(","):
    url = url.strip().rstrip("/")
    if url and url not in allowed_origins:
        allowed_origins.append(url)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

VOICE = "en-IN-NeerjaNeural"

# ------------------------------------------------------------
# GROQ SETTINGS (speech-to-text + answer evaluation)
#
# GROQ_API_KEY  : secret key. Set it in the terminal or in the Render
#                 environment variables. NEVER write it in this file.
# LLM_MODEL     : model used for evaluation (must exist in your Groq account)
# WHISPER_MODEL : model used for speech-to-text
# ------------------------------------------------------------
LLM_MODEL = os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3-turbo")
REASONING_EFFORT = os.environ.get("REASONING_EFFORT", "low")

_client = None


def get_client():
    global _client

    if _client is None:
        api_key = os.environ.get("GROQ_API_KEY")

        if not api_key:
            raise RuntimeError("GROQ_API_KEY is not set.")

        _client = OpenAI(
            base_url="https://api.groq.com/openai/v1",
            api_key=api_key,
            max_retries=0,   # retries are handled below (429 handling)
            timeout=60,
        )

    return _client


def _retry_after(error, default):
    """Seconds to wait after a 429 error (uses the retry-after header if present)."""

    try:
        value = error.response.headers.get("retry-after")
        if value:
            return min(float(value), 20.0)
    except Exception:
        pass

    return default


def ask_json(prompt, max_tokens=2048):
    """Sends a prompt to the Groq LLM and returns the answer as a Python dict.
    If the free-tier limit (429) is hit, it waits and tries again."""

    use_effort = LLM_MODEL.startswith("openai/gpt-oss") and bool(REASONING_EFFORT)
    delays = [3, 8, 15]

    for attempt in range(len(delays) + 1):
        kwargs = {}

        if use_effort:
            kwargs["extra_body"] = {"reasoning_effort": REASONING_EFFORT}

        try:
            response = get_client().chat.completions.create(
                model=LLM_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
                max_completion_tokens=max_tokens,
                response_format={"type": "json_object"},
                **kwargs
            )

            return json.loads(response.choices[0].message.content)

        except RateLimitError as error:
            if attempt >= len(delays):
                raise

            wait = _retry_after(error, delays[attempt])
            print(f"Groq rate limit, waiting {wait}s (try {attempt + 1})")
            time.sleep(wait)

        except BadRequestError:
            # some models do not accept reasoning_effort: try once without it
            if use_effort:
                use_effort = False
                continue

            raise


# ------------------------------------------------------------
# SPEECH-TO-TEXT - used by Video Interview
# ------------------------------------------------------------

# A SHORT hint only. A long prompt makes Whisper repeat its words by mistake.
BASE_PROMPT = (
    "Software engineering interview answer. "
    "Vocabulary: React, Node.js, MongoDB, SQL, REST API, JavaScript, Python, Java, C++"
)

QUESTION_STOP_WORDS = {
    "what", "which", "when", "where", "why", "how", "does", "did", "the", "and",
    "are", "was", "were", "can", "could", "would", "should", "will", "you",
    "your", "explain", "describe", "define", "difference", "between", "use",
    "used", "using", "work", "works", "working", "with", "for", "from", "about",
    "that", "this", "there", "their", "them", "tell", "give", "example",
    "examples", "mean", "means", "have", "has", "had", "any", "some", "into",
    "than", "then", "also", "each", "every", "over", "most", "more", "much",
}


def _question_terms(question):
    """Picks the technical words of the question (as a word list, not a sentence)."""

    terms = []

    for word in re.findall(r"[A-Za-z][A-Za-z0-9+#.\-]{2,}", question or ""):
        word = word.rstrip(".-")
        lowered = word.lower()

        if len(word) < 3:
            continue

        if lowered in QUESTION_STOP_WORDS or lowered in (t.lower() for t in terms):
            continue

        terms.append(word)

    return terms[:8]


@app.get("/")
def home():
    return {"message": "Interview AI backend is running"}
# Login, signup and history live in Supabase (see frontend/src/supabaseClient.js).


@app.get("/speak")
async def speak(text: str):
    filename = f"{uuid.uuid4()}.mp3"
    filepath = os.path.join("audio", filename)

    os.makedirs("audio", exist_ok=True)

    try:
        communicate = edge_tts.Communicate(text, VOICE)
        await communicate.save(filepath)
    except Exception as error:
        # Microsoft's voice service refused the request (for example error 403).
        # The website then uses the browser voice instead.
        print(f"Voice service error ({type(error).__name__}): {str(error)[:150]}")
        print("Tip: run  pip install -U edge-tts  and restart the backend.")

        if os.path.exists(filepath):
            os.remove(filepath)

        return JSONResponse(
            {"success": False, "message": "Voice service is not available."},
            status_code=503
        )

    # the sound file is deleted after it has been sent, so the audio folder stays empty
    return FileResponse(
        filepath,
        media_type="audio/mpeg",
        background=BackgroundTask(os.remove, filepath)
    )


@app.get("/warmup")
async def warmup():
    """Kept so the frontend does not break. Groq needs no model loading,
    so this only checks that the API key is available."""

    if not os.environ.get("GROQ_API_KEY"):
        return {"success": False, "message": "GROQ_API_KEY is not set on the server."}

    return {"success": True}


def _transcribe_bytes(audio_bytes, filename, mime, question):
    prompt = BASE_PROMPT
    terms = _question_terms(question)

    if terms:
        prompt = f"{BASE_PROMPT}, {', '.join(terms)}."

    delays = [3, 8]

    for attempt in range(len(delays) + 1):
        try:
            result = get_client().audio.transcriptions.create(
                model=WHISPER_MODEL,
                file=(filename, audio_bytes, mime),
                language="en",
                prompt=prompt[:400],
                temperature=0,
                response_format="json",
            )

            return (result.text or "").strip()

        except RateLimitError as error:
            if attempt >= len(delays):
                raise

            time.sleep(_retry_after(error, delays[attempt]))


@app.post("/transcribe")
async def transcribe(request: Request, question: str = ""):
    """Receives a short audio clip (raw bytes) and returns the spoken text."""

    audio_bytes = await request.body()

    if len(audio_bytes) < 2000:
        return {"success": True, "text": ""}

    content_type = request.headers.get("content-type", "").lower()

    if "wav" in content_type:
        filename, mime = "answer.wav", "audio/wav"
    elif "mp4" in content_type or "aac" in content_type:
        filename, mime = "answer.m4a", "audio/mp4"
    elif "ogg" in content_type:
        filename, mime = "answer.ogg", "audio/ogg"
    else:
        filename, mime = "answer.webm", "audio/webm"

    try:
        text = await run_in_threadpool(
            _transcribe_bytes,
            audio_bytes,
            filename,
            mime,
            question
        )

        return {"success": True, "text": text}

    except RateLimitError:
        return {
            "success": False,
            "message": "Speech service is busy. Please wait a minute and try again."
        }

    except Exception as error:
        traceback.print_exc()
        return {
            "success": False,
            "message": f"Could not transcribe the audio ({type(error).__name__})."
        }


# ------------------------------------------------------------
# ANSWER EVALUATION (strict) - used by /evaluate
#
# The AI only decides WHICH key points the answer really covers.
# The score is then calculated HERE in Python:
#     score = (covered key points / all key points) x 10
# so a wrong or irrelevant answer can never get "random partial marks".
# ------------------------------------------------------------

WRONG_PENALTY = 1.0   # marks (out of 10) removed for every wrong statement
CORRECT_LIMIT = 0.8   # 80% or more of the key points covered = "Correct"

NO_ANSWER_PATTERNS = [
    r"^\s*(i\s*)?(do\s*not|don'?t)\s*know\s*\.?\s*$",
    r"^\s*(no\s*idea|not\s*sure|idk|skip|pass|nothing|n/?a)\s*\.?\s*$",
    r"^\s*(pata\s*nahi|pata\s*nhi|nahi\s*pata|nhi\s*pata|malum\s*nahi)\s*\.?\s*$",
]


# very common words: a real answer almost always contains at least one of them
COMMON_WORDS = {
    "the", "an", "is", "are", "was", "were", "be", "been", "to", "of", "in", "on",
    "at", "for", "with", "by", "from", "and", "or", "but", "not", "it", "its",
    "this", "that", "these", "those", "as", "can", "will", "used", "use", "uses",
    "using", "you", "we", "they", "he", "she", "my", "your", "our", "their",
    "which", "what", "when", "where", "why", "how", "who", "if", "then", "than",
    "so", "also", "do", "does", "did", "has", "have", "had", "into", "about",
    "more", "one", "all", "any", "some", "each", "like", "between", "there",
    "here", "them", "very", "just", "only", "other", "such", "may", "should",
    "would", "could", "means", "mean", "called", "known", "way", "type",
    # Hinglish
    "hai", "hain", "ka", "ke", "ki", "ko", "se", "me", "mein", "par", "aur",
    "ye", "yeh", "wo", "woh", "jab", "tha", "hota", "hoti", "hote", "kar",
    "karta", "karte", "liye", "nahi", "nhi", "bhi",
}


def _plain_words(text):
    words = re.findall(r"[A-Za-z][A-Za-z0-9+#.]*", text or "")
    return [w.lower().rstrip(".") for w in words]


def _is_junk_answer(answer, question=""):
    """True for answers that need no AI check:
    symbols, random letters, 'I don't know', or an answer that only repeats the question."""

    text = (answer or "").strip()

    if len(re.findall(r"[A-Za-z]", text)) < 3:
        return True

    for pattern in NO_ANSWER_PATTERNS:
        if re.match(pattern, text, flags=re.IGNORECASE):
            return True

    words = _plain_words(text)

    if not words:
        return True

    question_words = set(_plain_words(question))

    # random letters like "edhwgewg wehgdhb": no common word and nothing from the question
    has_common_word = any(w in COMMON_WORDS for w in words)
    uses_question_word = any(
        w in question_words and w not in COMMON_WORDS for w in words
    )

    if not has_common_word and not uses_question_word:
        return True

    # the answer only repeats words of the question
    content_words = [w for w in words if w not in COMMON_WORDS and len(w) >= 3]

    if content_words and all(w in question_words for w in content_words):
        return True

    tokens = [w.lower() for w in text.split()]

    if len(tokens) >= 4 and len(set(tokens)) == 1:
        return True

    return False


def _is_real_attempt(question, answer):
    """Short yes/no check by the AI: is this a real, on-topic attempt?
    If the AI cannot be reached, nothing is blocked here."""

    prompt = f"""You check interview answers.

QUESTION:
{question}

CANDIDATE ANSWER:
{answer}

Is the candidate answer a real attempt that talks about the topic of the question in meaningful words?

Set "relevant" to false if the answer is random letters, gibberish, about a different topic, a joke, or only repeats the question.
Set "relevant" to true only if it is a genuine attempt at answering this question (even if it is wrong or incomplete).

Return ONLY this JSON: {{"relevant": true}} or {{"relevant": false}}
"""

    try:
        return ask_json(prompt, max_tokens=512).get("relevant") is not False

    except Exception as error:
        print("Relevance check error:", error)
        return True


def _word_set(text):
    return set(re.findall(r"[a-z0-9+#]{3,}", (text or "").lower()))


def _evidence_ok(evidence, answer):
    """The AI must copy the part of the answer that proves a key point.
    If those words are not really in the answer, the point does not count."""

    evidence_words = _word_set(str(evidence or ""))

    if not evidence_words:
        return False

    found = len(evidence_words & _word_set(answer))

    return found / len(evidence_words) >= 0.6


def _build_eval_prompt(role, level, question, answer):
    return f"""You are a STRICT technical interview evaluator.

ROLE: {role}
LEVEL: {level}

QUESTION:
{question}

CANDIDATE ANSWER:
{answer}

Do these steps:

1. Write 3 to 5 KEY POINTS that a correct answer to this question must contain.
   Each key point must be ONE short, specific technical fact (one idea only,
   never a long sentence that joins several ideas).
   Key points must be CORE CONCEPTS that a good candidate at this level is expected
   to explain. Never use trivia as a key point: no company or author names,
   release years, history, version numbers or licences.
   Use no more than 4 key points. If the question has a short, simple answer,
   3 key points are enough.

2. For each key point decide if the candidate answer states it correctly.
   - covered = true if the answer correctly states the core idea of that key point,
     even in few words or without extra detail. Do not mark a key point as not
     covered only because the answer is short.
     Copy the exact words from the candidate answer that prove it into "evidence".
   - covered = false if the answer is vague, off-topic, wrong, or only repeats
     words from the question. Then "evidence" must be "".
   - Different wording is fine, but the idea must be correct.
   - A short answer can still cover every key point.

3. In "wrong_statements" list every statement in the answer that is technically WRONG.

4. In "feedback" write 1 or 2 simple sentences: what is right and what is wrong or missing.
   If nothing is correct, say clearly that the answer is incorrect.

Return ONLY valid JSON in exactly this format:

{{
  "key_points": [
    {{"point": "short key point", "covered": true, "evidence": "words copied from the answer"}},
    {{"point": "short key point", "covered": false, "evidence": ""}}
  ],
  "wrong_statements": [],
  "feedback": ""
}}
"""


@app.post("/evaluate")
async def evaluate(data: dict):

    answers = data.get("answers", [])
    role = data.get("role", "Technical Developer")
    level = data.get("level", "Intermediate")

    results = []
    total_score = 0

    # answers are checked one by one (not in parallel) so the free-tier
    # rate limit of Groq is not crossed
    for item in answers:

        question = item.get("question", "")
        answer = item.get("answer", "").strip()

        if not answer:
            results.append({
                "question": question,
                "answer": "",
                "score": 0,
                "status": "Incorrect",
                "feedback": "No answer was provided.",
                "missing_points": ["An answer is required."]
            })
            continue

        # symbols / random letters / "I don't know" / repeating the question -> 0, no AI needed
        # then a quick AI yes/no check that the answer is really about the question
        if _is_junk_answer(answer, question) or not await run_in_threadpool(
            _is_real_attempt, question, answer
        ):
            results.append({
                "question": question,
                "answer": answer,
                "score": 0,
                "status": "Incorrect",
                "feedback": "This is not a valid or relevant answer to the question.",
                "missing_points": ["A relevant technical answer is required."]
            })
            continue

        prompt = _build_eval_prompt(role, level, question, answer)

        try:

            evaluation = await run_in_threadpool(ask_json, prompt, 2048)

            points = evaluation.get("key_points") or []

            if not isinstance(points, list):
                points = []

            covered = []
            missing = []

            for point in points:
                if not isinstance(point, dict):
                    continue

                text = str(point.get("point", "")).strip()

                if not text:
                    continue

                if point.get("covered") is True and _evidence_ok(point.get("evidence"), answer):
                    covered.append(text)
                else:
                    missing.append(text)

            wrong = evaluation.get("wrong_statements") or []

            if not isinstance(wrong, list):
                wrong = []

            wrong = [str(w).strip() for w in wrong if str(w).strip()]

            total_points = len(covered) + len(missing)

            # ---- the score is calculated here, not by the AI ----
            if total_points == 0 or not covered:
                score = 0.0
            else:
                score = 10 * len(covered) / total_points
                score -= WRONG_PENALTY * len(wrong)
                score = max(0.0, min(10.0, round(score, 1)))

            if score <= 0:
                status = "Incorrect"
            elif len(covered) / total_points >= CORRECT_LIMIT and not wrong:
                status = "Correct"
            else:
                status = "Partially Correct"

            feedback = str(evaluation.get("feedback") or "").strip()

            if score <= 0:
                if wrong:
                    feedback = (
                        "Incorrect answer. It does not correctly answer what the question asks."
                        f" Wrong: {wrong[0]}"
                    )
                elif not feedback:
                    feedback = "The answer is too incomplete. None of the key points is clearly covered."
            elif not feedback:
                feedback = "Some key points are correct, but important points are missing."

            results.append({
                "question": question,
                "answer": answer,
                "score": score,
                "status": status,
                "feedback": feedback,
                "missing_points": missing[:3]
            })

            total_score += score

        except Exception as error:

            print("Evaluation error:", error)

            if isinstance(error, RateLimitError):
                message = "AI service is busy (rate limit). Please try again in a minute."
            else:
                message = "AI evaluation failed."

            results.append({
                "question": question,
                "answer": answer,
                "score": 0,
                "status": "Evaluation Error",
                "feedback": message,
                "missing_points": []
            })

    average_score = round(
        total_score / len(answers),
        1
    ) if answers else 0

    # -----------------------------
    # PERFORMANCE SUMMARY
    # -----------------------------

    correct_count = sum(
        1 for item in results
        if item["status"] == "Correct"
    )

    partial_count = sum(
        1 for item in results
        if item["status"] == "Partially Correct"
    )

    incorrect_count = sum(
        1 for item in results
        if item["status"] == "Incorrect"
    )

    strengths = []

    if correct_count > 0:
        strengths.append(
            f"{correct_count} answer(s) demonstrated "
            "strong technical understanding."
        )

    if average_score >= 8:
        strengths.append(
            "Strong understanding of the core concepts."
        )
    elif average_score >= 6:
        strengths.append(
            "Good understanding of the fundamentals."
        )

    weaknesses = []

    if partial_count > 0:
        weaknesses.append(
            f"{partial_count} answer(s) need more complete explanations."
        )

    if incorrect_count > 0:
        weaknesses.append(
            f"{incorrect_count} answer(s) need concept-level improvement."
        )

    improvement_areas = []

    placeholder_points = {
        "A relevant technical answer is required.",
        "An answer is required.",
    }

    for item in results:
        for point in item.get("missing_points", []):
            if (
                point
                and point not in placeholder_points
                and point not in improvement_areas
            ):
                improvement_areas.append(point)

    improvement_areas = improvement_areas[:6]

    if not strengths:
        strengths.append(
            "Continue practicing the core technical fundamentals."
        )

    if not weaknesses:
        weaknesses.append(
            "Focus on giving structured and complete explanations."
        )

    if not improvement_areas:
        improvement_areas.append(
            "Practice explaining technical concepts with examples."
        )

    if average_score >= 8:
        performance = "Strong"
    elif average_score >= 6:
        performance = "Good"
    elif average_score >= 4:
        performance = "Needs Improvement"
    else:
        performance = "Beginner"

    return {
        "overall_score": average_score,
        "performance": performance,
        "total_questions": len(answers),
        "correct_count": correct_count,
        "partial_count": partial_count,
        "incorrect_count": incorrect_count,
        "strengths": strengths,
        "weaknesses": weaknesses,
        "improvement_areas": improvement_areas,
        "results": results
    }