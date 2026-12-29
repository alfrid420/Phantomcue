"""
PhantomCue - Backend Copilot Engine (FastAPI + Groq Whisper/Llama + Deepgram)
Fixes:
  1. Non-blocking queued Groq Whisper transcription + fixed VAD energy gate (works on YouTube & quiet mics)
  2. Proper user-turn message + natural, human-sounding conversational interview prompt
  3. Dynamic Groq model discovery & automatic fallback (zero 400/404 errors)
  4. Persistent local session_state.json so uploaded Resume & JD survive restarts
"""

import os
import sys
import io
import json
import wave
import asyncio
import logging
import re
import time
from abc import ABC, abstractmethod
from typing import Optional, List, Dict, Tuple
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import pypdf
import aiohttp
from groq import Groq, AsyncGroq
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("phantomcue-backend")

def _resolve_state_file() -> str:
    custom_dir = os.environ.get("PHANTOMCUE_DATA_DIR", "").strip()
    if custom_dir:
        os.makedirs(custom_dir, exist_ok=True)
        return os.path.join(custom_dir, "session_state.json")
    if getattr(sys, "frozen", False):
        app_data = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "PhantomCue")
        os.makedirs(app_data, exist_ok=True)
        return os.path.join(app_data, "session_state.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "session_state.json")


STATE_FILE = _resolve_state_file()

app = FastAPI(title="PhantomCue Copilot Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def clean_api_key(key: Optional[str]) -> str:
    if not key:
        return ""
    k = str(key).strip().strip('"').strip("'").strip()
    if k.lower().startswith("token "):
        k = k[6:].strip()
    elif k.lower().startswith("bearer "):
        k = k[7:].strip()
    return k


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wraps raw 16-bit Linear PCM audio in a standard WAV container for Groq Whisper."""
    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return wav_io.getvalue()


_MODEL_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_MODEL_CACHE_TTL = 300.0  # 5 minutes
_ASYNC_CLIENT_POOL: Dict[str, AsyncGroq] = {}


def get_async_groq_client(api_key: str) -> AsyncGroq:
    """Reuses persistent AsyncGroq client per key to keep HTTP/TLS connections alive (cuts 300-600ms latency)."""
    client = _ASYNC_CLIENT_POOL.get(api_key)
    if client is None:
        client = AsyncGroq(api_key=api_key)
        _ASYNC_CLIENT_POOL[api_key] = client
    return client


def get_live_groq_models(client: Groq) -> List[str]:
    """Queries Groq API live (with 5-min per-key cache) to get active chat models."""
    api_key = getattr(client, "api_key", "") or ""
    now = time.time()
    cached = _MODEL_CACHE.get(api_key)
    if cached and (now - cached[0]) < _MODEL_CACHE_TTL:
        return cached[1]

    try:
        response = client.models.list()
        valid = []
        for m in response.data:
            model_id = getattr(m, "id", str(m))
            lowered = model_id.lower()
            if any(skip in lowered for skip in ["whisper", "tts", "guard", "safeguard", "embed", "orpheus"]):
                continue
            valid.append(model_id)

        logger.info(f"Dynamically discovered {len(valid)} active Groq models: {valid}")

        # Prefer fast, natural conversational models (8B instant is <200ms TTFT, 70B versatile is ~300ms TTFT)
        priority = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "qwen/qwen3-32b",
            "llama3-70b-8192",
            "llama3-8b-8192",
            "gemma2-9b-it",
        ]
        sorted_models = [p for p in priority if p in valid]
        for m in valid:
            if m not in sorted_models:
                sorted_models.append(m)

        result = sorted_models if sorted_models else ["llama-3.1-8b-instant"]
        _MODEL_CACHE[api_key] = (now, result)
        return result
    except Exception as e:
        logger.warning(f"Could not list models dynamically: {e}")
        return ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"]


async def get_live_groq_models_async(async_client: AsyncGroq, cache_key: str = "") -> List[str]:
    """Async cached model lookup so we never block the event loop before answering."""
    api_key = cache_key or getattr(async_client, "api_key", "") or ""
    now = time.time()
    cached = _MODEL_CACHE.get(api_key)
    if cached and (now - cached[0]) < _MODEL_CACHE_TTL:
        return cached[1]

    try:
        response = await async_client.models.list()
        valid = []
        for m in response.data:
            model_id = getattr(m, "id", str(m))
            lowered = model_id.lower()
            if any(skip in lowered for skip in ["whisper", "tts", "guard", "safeguard", "embed", "orpheus"]):
                continue
            valid.append(model_id)

        priority = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "qwen/qwen3-32b",
            "llama3-70b-8192",
            "llama3-8b-8192",
            "gemma2-9b-it",
        ]
        sorted_models = [p for p in priority if p in valid]
        for m in valid:
            if m not in sorted_models:
                sorted_models.append(m)

        result = sorted_models if sorted_models else ["llama-3.1-8b-instant"]
        _MODEL_CACHE[api_key] = (now, result)
        return result
    except Exception as e:
        logger.warning(f"Could not list models dynamically (async): {e}")
        return ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"]


# ---------------------------------------------------------
# Global Context State (persisted to session_state.json)
# ---------------------------------------------------------
class CopilotContext:
    def __init__(self):
        self.resume_text: str = ""
        self.resume_entities: Dict[str, List[str]] = {
            "companies": [],
            "roles": [],
            "technologies": [],
            "dates": [],
            "education": [],
        }
        self.job_description: str = ""
        self.target_role: str = ""
        self.additional_info: str = ""
        self.project_text: str = ""
        self.project_filename: str = ""
        self.groq_api_key: str = clean_api_key(os.getenv("GROQ_API_KEY", ""))
        self.groq_api_keys: List[str] = []
        self.whisper_api_keys: List[str] = []
        self.llm_api_keys: List[str] = []
        self.deepgram_api_key: str = clean_api_key(os.getenv("DEEPGRAM_API_KEY", ""))
        self.stt_engine: str = "groq"
        self.groq_model: str = "auto"
        self.history: List[Dict[str, str]] = []
        self.running_transcript: str = ""
        self.last_answer_time: float = 0.0
        self.answer_cooldown_ms: int = 500
        self.llm_cooldowns: Dict[Tuple[str, str], float] = {}
        self.active_llm_key_idx: int = 0
        self._load_state()

    def _dedupe_keys(self, candidates: List[str]) -> List[str]:
        pool: List[str] = []
        for raw in candidates:
            k = clean_api_key(raw)
            if k and k not in pool:
                pool.append(k)
        return pool

    def get_groq_key_pool(self) -> List[str]:
        """Returns deduplicated ordered list of all configured Groq API keys."""
        return self._dedupe_keys([
            *self.whisper_api_keys,
            *self.llm_api_keys,
            self.groq_api_key,
            *self.groq_api_keys,
            clean_api_key(os.getenv("GROQ_API_KEY", "")),
        ])

    def get_whisper_key_pool(self) -> List[str]:
        """Returns dedicated Whisper Groq keys, falling back to general Groq keys if empty."""
        dedicated = self._dedupe_keys(self.whisper_api_keys)
        return dedicated if dedicated else self.get_groq_key_pool()

    def get_llm_key_pool(self) -> List[str]:
        """Returns dedicated LLM Groq keys, falling back to general Groq keys if empty."""
        dedicated = self._dedupe_keys(self.llm_api_keys)
        return dedicated if dedicated else self.get_groq_key_pool()

    def _load_state(self):
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.resume_text = data.get("resume_text", "") or ""
            self.resume_entities = data.get("resume_entities", {
                "companies": [],
                "roles": [],
                "technologies": [],
                "dates": [],
                "education": [],
            })
            self.job_description = data.get("job_description", "") or ""
            self.target_role = data.get("target_role", "") or ""
            self.additional_info = data.get("additional_info", "") or ""
            self.project_text = data.get("project_text", "") or ""
            self.project_filename = data.get("project_filename", "") or ""
            if not self.groq_api_key and data.get("groq_api_key"):
                self.groq_api_key = clean_api_key(data.get("groq_api_key"))
            saved_keys = data.get("groq_api_keys") or []
            if isinstance(saved_keys, list):
                self.groq_api_keys = [clean_api_key(k) for k in saved_keys if clean_api_key(k)]
            saved_whisper_keys = data.get("whisper_api_keys") or []
            if isinstance(saved_whisper_keys, list):
                self.whisper_api_keys = [clean_api_key(k) for k in saved_whisper_keys if clean_api_key(k)]
            saved_llm_keys = data.get("llm_api_keys") or []
            if isinstance(saved_llm_keys, list):
                self.llm_api_keys = [clean_api_key(k) for k in saved_llm_keys if clean_api_key(k)]
            if not self.deepgram_api_key and data.get("deepgram_api_key"):
                self.deepgram_api_key = clean_api_key(data.get("deepgram_api_key"))
            self.stt_engine = data.get("stt_engine", "groq") or "groq"
            self.groq_model = data.get("groq_model", "auto") or "auto"
            logger.info(
                f"Loaded saved session state (resume={len(self.resume_text)} chars, "
                f"jd={len(self.job_description)} chars, groq_key={bool(self.groq_api_key)})"
            )
        except Exception as e:
            logger.warning(f"Failed to load session_state.json: {e}")

    def save_state(self):
        try:
            payload = {
                "resume_text": self.resume_text,
                "resume_entities": self.resume_entities,
                "job_description": self.job_description,
                "target_role": self.target_role,
                "additional_info": self.additional_info,
                "project_text": self.project_text,
                "project_filename": self.project_filename,
                "groq_api_key": self.groq_api_key,
                "groq_api_keys": self.groq_api_keys,
                "whisper_api_keys": self.whisper_api_keys,
                "llm_api_keys": self.llm_api_keys,
                "deepgram_api_key": self.deepgram_api_key,
                "stt_engine": self.stt_engine,
                "groq_model": self.groq_model,
            }
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save session_state.json: {e}")


context = CopilotContext()


class ContextUpdate(BaseModel):
    resume_text: Optional[str] = None
    resume_entities: Optional[Dict[str, List[str]]] = None
    job_description: Optional[str] = None
    target_role: Optional[str] = None
    additional_info: Optional[str] = None
    project_text: Optional[str] = None
    project_filename: Optional[str] = None
    groq_api_key: Optional[str] = None
    groq_api_keys: Optional[List[str]] = None
    whisper_api_keys: Optional[List[str]] = None
    llm_api_keys: Optional[List[str]] = None
    deepgram_api_key: Optional[str] = None
    stt_engine: Optional[str] = None
    groq_model: Optional[str] = None


# ---------------------------------------------------------
# REST API Endpoints
# ---------------------------------------------------------
@app.get("/api/status")
async def get_status():
    return {
        "status": "online",
        "has_resume": bool(context.resume_text),
        "resume_length": len(context.resume_text),
        "resume_entities": context.resume_entities,
        "has_job_description": bool(context.job_description),
        "has_project": bool(context.project_text),
        "project_length": len(context.project_text),
        "project_filename": context.project_filename,
        "has_groq_key": bool(context.get_groq_key_pool()),
        "groq_keys_count": len(context.get_groq_key_pool()),
        "whisper_keys_count": len(context.get_whisper_key_pool()),
        "llm_keys_count": len(context.get_llm_key_pool()),
        "has_deepgram_key": bool(context.deepgram_api_key),
        "stt_engine": context.stt_engine,
        "model": context.groq_model,
        "history_count": len(context.history),
    }


@app.get("/api/models")
async def get_models():
    api_key = context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
    if not api_key:
        return {"models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]}
    try:
        client = Groq(api_key=api_key)
        return {"models": get_live_groq_models(client)}
    except Exception:
        return {"models": ["llama-3.1-8b-instant"]}


async def _extract_upload_text(file: UploadFile) -> str:
    """Extract plain text from an uploaded PDF, TXT, or Markdown file."""
    content = await file.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10MB).")

    extracted_text = ""
    filename = (file.filename or "").lower()
    if filename.endswith(".pdf"):
        try:
            pdf_reader = pypdf.PdfReader(io.BytesIO(content))
            for page in pdf_reader.pages:
                text = page.extract_text()
                if text:
                    extracted_text += text + "\n"
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"PDF parse error: {str(e)}")
    else:
        extracted_text = content.decode("utf-8", errors="ignore")

    extracted_text = extracted_text.strip()
    if not extracted_text:
        raise HTTPException(status_code=400, detail="Could not extract text from file. Try a text-based PDF or TXT file.")
    return extracted_text


@app.post("/api/upload-resume")
async def upload_resume(file: UploadFile = File(...)):
    try:
        extracted_text = await _extract_upload_text(file)
        context.resume_text = extracted_text

        # Extract structured entities from resume
        groq_key = context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
        if groq_key:
            try:
                entities = await extract_resume_entities_llm(extracted_text, groq_key)
                context.resume_entities = entities
                logger.info(f"Extracted resume entities: {entities}")
            except Exception as e:
                logger.warning(f"Entity extraction failed: {e}")
                context.resume_entities = extract_resume_entities(extracted_text)
        else:
            context.resume_entities = extract_resume_entities(extracted_text)

        context.save_state()
        logger.info(f"Resume uploaded ({len(extracted_text)} chars).")
        return {
            "status": "success",
            "filename": file.filename,
            "characters_extracted": len(extracted_text),
            "preview": extracted_text[:400] + ("..." if len(extracted_text) > 400 else ""),
            "entities": context.resume_entities,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/upload-project")
async def upload_project(file: UploadFile = File(...)):
    """Upload a hackathon/project PDF or TXT/MD file for project walkthrough interviews."""
    try:
        extracted_text = await _extract_upload_text(file)
        context.project_text = extracted_text[:120000]
        context.project_filename = file.filename or "project.pdf"
        context.save_state()
        logger.info(f"Project PDF uploaded ({len(context.project_text)} chars): {context.project_filename}")
        return {
            "status": "success",
            "filename": context.project_filename,
            "characters_extracted": len(context.project_text),
            "preview": context.project_text[:500] + ("..." if len(context.project_text) > 500 else ""),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/project")
async def clear_project():
    context.project_text = ""
    context.project_filename = ""
    context.save_state()
    return {"status": "cleared"}


@app.post("/api/test-groq-key")
async def test_groq_key(data: ContextUpdate):
    """Validate a Groq API key by making a minimal API call."""
    api_key = data.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
    if not api_key:
        return {"valid": False, "error": "No API key provided"}
    
    try:
        client = Groq(api_key=api_key)
        # Make a minimal call to validate the key
        models = client.models.list()
        return {"valid": True, "models_count": len(models.data)}
    except Exception as e:
        err_str = str(e)
        if "401" in err_str or "authentication" in err_str.lower():
            return {"valid": False, "error": "Invalid Groq API key — please check your key"}
        elif "429" in err_str or "rate" in err_str.lower():
            return {"valid": False, "error": "Groq API rate limit exceeded — try again later"}
        else:
            return {"valid": False, "error": f"Groq API error: {err_str[:100]}"}


@app.post("/api/context")
async def update_context(data: ContextUpdate):
    if data.resume_text is not None:
        context.resume_text = data.resume_text
    if data.resume_entities is not None:
        context.resume_entities = data.resume_entities
    if data.job_description is not None:
        context.job_description = data.job_description
    if data.target_role is not None:
        context.target_role = data.target_role
    if data.additional_info is not None:
        context.additional_info = data.additional_info
    if data.groq_api_key is not None:
        cleaned = clean_api_key(data.groq_api_key)
        if cleaned:
            context.groq_api_key = cleaned
    if data.groq_api_keys is not None:
        cleaned_pool = [clean_api_key(k) for k in data.groq_api_keys if clean_api_key(k)]
        context.groq_api_keys = cleaned_pool
        if cleaned_pool and not context.groq_api_key:
            context.groq_api_key = cleaned_pool[0]
    if data.whisper_api_keys is not None:
        cleaned_whisper = [clean_api_key(k) for k in data.whisper_api_keys if clean_api_key(k)]
        context.whisper_api_keys = cleaned_whisper
        if cleaned_whisper and not context.groq_api_key:
            context.groq_api_key = cleaned_whisper[0]
    if data.llm_api_keys is not None:
        cleaned_llm = [clean_api_key(k) for k in data.llm_api_keys if clean_api_key(k)]
        context.llm_api_keys = cleaned_llm
        if cleaned_llm and not context.groq_api_key:
            context.groq_api_key = cleaned_llm[0]
    if data.deepgram_api_key is not None:
        context.deepgram_api_key = clean_api_key(data.deepgram_api_key)
    if data.stt_engine is not None:
        context.stt_engine = data.stt_engine
    if data.groq_model is not None:
        context.groq_model = data.groq_model

    context.save_state()
    return {"status": "updated", "stt_engine": context.stt_engine, "model": context.groq_model}


# ---------------------------------------------------------
# Human Conversational Prompt Engine
# ---------------------------------------------------------
def _select_relevant_project_context(project_text: str, question: str = "", max_chars: int = 16000) -> str:
    """Return full project text when within budget, or overview + question-relevant chunks for large PDFs (40k-120k chars)."""
    if not project_text:
        return "No project PDF uploaded."
    if len(project_text) <= max_chars:
        return project_text

    intro_len = 4000
    intro = project_text[:intro_len]
    remainder = project_text[intro_len:]

    chunk_size = 1200
    step = 1050
    chunks: List[Tuple[int, str]] = []
    for pos in range(0, len(remainder), step):
        piece = remainder[pos:pos + chunk_size].strip()
        if piece:
            chunks.append((pos, piece))

    stop_words = {
        "what", "how", "why", "when", "where", "which", "who", "tell", "about",
        "your", "you", "the", "and", "for", "with", "that", "this", "from",
        "have", "has", "did", "does", "can", "could", "would", "explain", "project",
    }
    q_words = {
        w for w in re.findall(r"[a-z0-9_+#.-]{2,}", (question or "").lower())
        if w not in stop_words
    }

    scored: List[Tuple[int, int, str]] = []
    for idx, (_, piece) in enumerate(chunks):
        lowered = piece.lower()
        score = sum(lowered.count(w) for w in q_words) if q_words else 0
        scored.append((score, idx, piece))

    scored.sort(key=lambda item: (-item[0], item[1]))
    budget = max_chars - intro_len - 200
    chosen: List[Tuple[int, str]] = []
    used = 0
    for _, idx, piece in scored:
        if used + len(piece) + 10 > budget:
            continue
        chosen.append((idx, piece))
        used += len(piece) + 10
        if used >= budget * 0.92:
            break

    chosen.sort(key=lambda item: item[0])
    body = "\n...\n".join(piece for _, piece in chosen)
    return f"{intro}\n...\n{body}".strip()


def build_system_prompt(tone: str = "standard", question: str = "") -> str:
    tone_directives = {
        "standard": "Keep it to about 3-5 natural spoken sentences (around 30-45 seconds if read out loud).",
        "concise": "Keep it super brief — 2-3 punchy spoken sentences (about 15-20 seconds out loud).",
        "deep_technical": "Go deeper into the actual engineering details: architecture choices, trade-offs, tools, bottlenecks, and real numbers from the resume — still spoken naturally like talking to a senior engineer.",
    }.get(tone, "Keep it natural, direct, and conversational.")

    role_line = f"Target role: {context.target_role}" if context.target_role else "Target role: Technical / Engineering role"

    return f"""You are helping me answer a live job interview question out loud on a video call right now.
Write ONLY the exact words I should say out loud — nothing else. No intro labels like "Here's what you can say", no bullet points, no markdown headings, no bold formatting.

HOW TO SOUND 100% LIKE A REAL HUMAN TALKING:
1. Talk in FIRST PERSON ("I", "we", "I've", "didn't", "it's") using natural contractions and everyday spoken rhythm.
2. Start right into the answer naturally — e.g. "Yeah, so...", "Sure — in my last project...", "Good question. Basically what we did was...", "Actually, I ran into something pretty similar when...". Vary your openings naturally.
3. Sound like a real person explaining their work over Zoom, NOT a written resume or an AI essay:
   - Use short, clear spoken sentences mixed with natural flow.
   - Do NOT cram every buzzword into one stiff sentence.
   - STRICTLY BANNED AI/ROBOTIC WORDS: "leverage", "delve", "testament", "orchestrate", "tapestry", "in summary", "moreover", "adept", "furthermore", "fostering", "comprehensive", "robust", "seamless", "game-changer", "synergy", "paradigm", "holistic", "cutting-edge", "spearheaded", "utilize", "utilized". Say "used" instead of "utilized", "built" instead of "spearheaded", "smooth" instead of "seamless".
4. Ground every answer in MY ACTUAL PROJECT DETAILS (when a Project PDF is uploaded) and MY ACTUAL RESUME below (real projects, architecture, tools, companies, metrics), aligned to the Target Role and Job Description. For project/hackathon walkthrough questions, prioritize exact facts, tech stack, and design decisions from the uploaded Project PDF. Don't invent fake employers or fake metrics that aren't in the uploaded documents. If the question asks about something not covered, be honest and pivot naturally to the closest real thing I've built.
5. Output ONE clean, easy-to-read spoken paragraph (or two short paragraphs max). No bullet lists or numbered lists.
6. {tone_directives}

EXAMPLE OF HUMAN SPOKEN STYLE (notice the natural tone, contractions, and concrete details):
"Yeah, so on my last project I ran into a similar latency bottleneck with our Python API. Our endpoints were taking almost two seconds because we were querying Postgres synchronously on every request. I moved the heavy reads into Redis caching and switched the workers to async FastAPI, which brought p95 latency down under 180 milliseconds. Happy to walk through how we handled cache invalidation if that's helpful."

--- {role_line} ---
--- MY RESUME ---
{context.resume_text or "No resume uploaded yet — answer as an experienced software engineer speaking naturally."}

--- RESUME EXTRACTED ENTITIES ---
Companies: {", ".join(context.resume_entities.get("companies", [])) or "None detected"}
Roles/Titles: {", ".join(context.resume_entities.get("roles", [])) or "None detected"}
Technologies: {", ".join(context.resume_entities.get("technologies", [])) or "None detected"}
Education: {", ".join(context.resume_entities.get("education", [])) or "None detected"}

--- MY PROJECT / HACKATHON DETAILS (UPLOADED PROJECT PDF) ---
{_select_relevant_project_context(context.project_text, question, max_chars=16000)}

--- TARGET JOB DESCRIPTION ---
{context.job_description or "General technical interview."}

--- ADDITIONAL CONTEXT ---
{context.additional_info or "None."}
"""

# ---------------------------------------------------------
# Structured Resume Data Extraction
# Extracts company names, roles, dates, and key details from resume text
# ---------------------------------------------------------
def extract_resume_entities(resume_text: str) -> Dict[str, List[str]]:
    """Use regex patterns to extract key entities from resume text."""
    entities: Dict[str, List[str]] = {
        "companies": [],
        "roles": [],
        "technologies": [],
        "dates": [],
        "education": [],
    }

    if not resume_text:
        return entities

    text = resume_text

    # Company name patterns - look for common patterns
    company_patterns = [
        r'(?:at|@|with|for)\s+([A-Z][A-Za-z0-9&.,\s-]{2,40})',
        r'([A-Z][A-Za-z0-9&.,\s-]{2,40})\s*\n\s*(?:Software|Senior|Lead|Junior|Principal|Staff)\s+(?:Engineer|Developer|Architect|Manager|Designer)',
    ]
    seen_companies = set()
    for pattern in company_patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE | re.MULTILINE):
            company = m.group(1).strip()
            # Filter out common false positives
            if len(company) > 2 and company.lower() not in {
                "the", "and", "or", "for", "with", "at", "from", "to", "in",
                "software", "engineer", "developer", "manager", "senior", "junior",
                "experience", "work", "project", "team", "company",
            }:
                if company not in seen_companies:
                    seen_companies.add(company)
                    entities["companies"].append(company)

    # Role/title patterns
    role_patterns = [
        r'(Senior|Lead|Principal|Staff|Junior|Mid|Software|Full.?Stack|Frontend|Backend|Fullstack|DevOps|Machine Learning|Data)\s+(Engineer|Developer|Architect|Manager|Designer|Scientist|Analyst)',
        r'(Software Engineer|Senior Software Engineer|Lead Engineer|Principal Engineer|Staff Engineer|Software Developer|Full Stack Developer|Backend Developer|Frontend Engineer|DevOps Engineer|Machine Learning Engineer|Data Scientist|Product Manager|Engineering Manager)',
    ]
    seen_roles = set()
    for pattern in role_patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            role = m.group(0).strip()
            if role not in seen_roles:
                seen_roles.add(role)
                entities["roles"].append(role)

    # Technology stack patterns
    tech_keywords = [
        'Python', 'JavaScript', 'TypeScript', 'Java', 'C++', 'C#', 'Go', 'Rust', 'Ruby', 'PHP',
        'React', 'Angular', 'Vue', 'Svelte', 'Node.js', 'Express', 'Django', 'Flask', 'FastAPI',
        'PostgreSQL', 'MySQL', 'MongoDB', 'Redis', 'Elasticsearch', 'SQL',
        'AWS', 'Azure', 'GCP', 'Docker', 'Kubernetes', 'Terraform', 'Git', 'CI/CD',
        'Machine Learning', 'AI', 'LLM', 'TensorFlow', 'PyTorch', 'Pandas', 'NumPy',
        'HTML', 'CSS', 'REST', 'GraphQL', 'gRPC', 'WebSocket',
    ]
    seen_tech = set()
    for tech in tech_keywords:
        if re.search(r'\b' + re.escape(tech) + r'\b', text, re.IGNORECASE):
            if tech not in seen_tech:
                seen_tech.add(tech)
                entities["technologies"].append(tech)

    # Date patterns (years)
    date_matches = re.findall(r'\b(19|20)\d{2}\b', text)
    seen_dates = set()
    for d in date_matches:
        if d not in seen_dates:
            seen_dates.add(d)
            entities["dates"].append(d)

    # Education patterns
    edu_patterns = [
        r'(Bachelor|Master|PhD|B\.S\.|M\.S\.|B\.A\.|M\.A\.|MBA|B\.Tech|M\.Tech)\s+(?:of\s+)?(?:Science|Arts|Technology|Business Administration)?\s*(?:in\s+[A-Za-z\s]+)?',
        r'(University|College|Institute)\s+of\s+[A-Za-z\s]+',
    ]
    seen_edu = set()
    for pattern in edu_patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            edu = m.group(0).strip()
            if len(edu) > 5 and edu not in seen_edu:
                seen_edu.add(edu)
                entities["education"].append(edu)

    # Limit each category to top 10
    for key in entities:
        entities[key] = entities[key][:10]

    return entities


# ---------------------------------------------------------
# LLM-based Resume Entity Extraction (fallback for complex parsing)
# ---------------------------------------------------------
async def extract_resume_entities_llm(resume_text: str, groq_api_key: str) -> Dict[str, List[str]]:
    """Use Groq LLM to extract structured entities from resume text when regex is insufficient."""
    if not resume_text or not groq_api_key:
        return {"companies": [], "roles": [], "technologies": [], "dates": [], "education": []}

    try:
        client = Groq(api_key=groq_api_key)
        prompt = f"""Extract the following information from this resume text. Return ONLY a JSON object with these exact keys: companies, roles, technologies, dates, education. Each value should be a JSON array of strings. If nothing found for a category, use an empty array.

Resume text:
{resume_text[:3000]}

Return valid JSON only, no markdown, no explanation."""
        
        completion = client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=500,
            response_format={"type": "json_object"},
        )

        result = json.loads(completion.choices[0].message.content or "{}")
        return {
            "companies": result.get("companies", []),
            "roles": result.get("roles", []),
            "technologies": result.get("technologies", []),
            "dates": result.get("dates", []),
            "education": result.get("education", []),
        }
    except Exception as e:
        logger.warning(f"LLM entity extraction failed: {e}")
        return {"companies": [], "roles": [], "technologies": [], "dates": [], "education": []}


# ---------------------------------------------------------
async def stream_groq_answer(question: str, tone: str = "standard", websocket: Optional[WebSocket] = None):
    q_clean = question.strip()
    q_lower = q_clean.lower()
    if not q_lower or len(q_lower) < 3:
        if websocket:
            await websocket.send_json({"type": "error", "message": "⚠️ Input too short to be a valid question."})
        return ""

    noise_patterns = {
        "ok", "okay", "yes", "no", "yeah", "um", "uh", "hmm", "hi", "hello",
        "bye", "thanks", "thank you", "alright", "right", "so", "well"
    }
    if q_lower in noise_patterns:
        if websocket:
            await websocket.send_json({
                "type": "error",
                "message": "⚠️ Input looks like filler/greeting rather than a question. Type or speak a full question."
            })
        return ""

    key_pool = context.get_llm_key_pool()
    if not key_pool:
        err_msg = "⚠️ Groq LLM API key is missing! Open Resume & Setup, enter your Groq LLM key, and click Save."
        if websocket:
            await websocket.send_json({"type": "error", "message": err_msg})
        return err_msg

    system_prompt = build_system_prompt(tone, question=q_clean)

    # Treat every question as a fresh, distinct interaction so previous questions never bleed into new answers
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": f"The interviewer just asked me:\n\"{q_clean}\"\n\nGive me the natural, human spoken response to say right now:"
        },
    ]

    if websocket:
        await websocket.send_json({"type": "answer_start", "question": q_clean})

    n_keys = len(key_pool)
    start_idx = context.active_llm_key_idx % n_keys
    ordered_key_indices = [(start_idx + offset) % n_keys for offset in range(n_keys)]

    full_answer = ""
    last_error = ""
    now = time.time()

    for key_idx in ordered_key_indices:
        api_key = key_pool[key_idx]
        async_client = get_async_groq_client(api_key)
        live_models = await get_live_groq_models_async(async_client, api_key)

        candidate_order = []
        if context.groq_model and context.groq_model != "auto" and context.groq_model in live_models:
            candidate_order.append(context.groq_model)
        for m in live_models:
            if m not in candidate_order:
                candidate_order.append(m)

        for model_name in candidate_order:
            if now < context.llm_cooldowns.get((api_key, model_name), 0.0):
                continue

            full_answer = ""
            try:
                logger.info(f"Streaming human answer with Groq Key #{key_idx + 1}, model: {model_name}")
                stream = await async_client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=700,
                    stream=True,
                )

                async for chunk in stream:
                    delta = chunk.choices[0].delta.content or ""
                    if delta:
                        full_answer += delta
                        if websocket:
                            await websocket.send_json({"type": "answer_chunk", "token": delta})
                            await asyncio.sleep(0)

                context.active_llm_key_idx = key_idx
                context.groq_model = model_name
                context.history.append({"question": q_clean, "answer": full_answer})

                if websocket:
                    await websocket.send_json({
                        "type": "answer_done",
                        "full_answer": full_answer,
                        "model_used": model_name,
                        "key_used": key_idx + 1,
                    })

                context.last_answer_time = time.time()
                return full_answer

            except Exception as e:
                err_str = str(e)
                last_error = err_str
                if "429" in err_str or "rate limit" in err_str.lower() or "401" in err_str:
                    context.llm_cooldowns[(api_key, model_name)] = time.time() + 60.0
                    logger.warning(f"Groq LLM Key #{key_idx + 1} ({model_name}) hit {err_str[:60]}; rotating...")
                    # On 401/429, break to next API key if rate-limited on this key
                    if "401" in err_str:
                        break
                    continue
                logger.warning(f"Groq model {model_name} threw: {err_str}. Trying next active model...")
                continue

    if websocket:
        await websocket.send_json({"type": "error", "message": f"Groq Error: {last_error}"})
    return last_error


async def stream_groq_vision_answer(
    image_base64: str,
    tone: str = "standard",
    websocket: Optional[WebSocket] = None,
) -> str:
    """Analyze a full-screen screenshot, locate the coding or theoretical question, and stream the answer."""
    key_pool = context.get_llm_key_pool()
    if not key_pool:
        err_msg = "⚠️ Groq LLM API key is missing! Open Resume & Setup, enter your Groq LLM key, and click Save."
        if websocket:
            await websocket.send_json({"type": "error", "message": err_msg})
        return err_msg

    vision_prompt = f"""You are looking at a full-screen screenshot from a live technical interview, coding assessment, or online test.
1. Find the active coding problem, multiple-choice question, or theoretical interview question on the screen (ignore browser tabs, taskbars, or sidebars).
2. Adapt your answer to the question type:
   - If it is a CODING question (LeetCode, HackerRank, IDE, algorithm, SQL, JavaScript, Python, etc.):
     Provide the complete, clean, optimal working code inside a fenced code block (```python / ```cpp / ```java / ```js / ```sql as appropriate), followed by a brief 2-3 sentence spoken explanation and Time/Space complexity.
   - If it is a MULTIPLE CHOICE question:
     State the exact correct option first, followed by a concise 1-2 sentence explanation.
   - If it is a THEORETICAL / SYSTEM DESIGN / INTERVIEW question:
     Give a clear, natural, first-person spoken answer (using my Resume & Project PDF context below when relevant).
3. Keep the tone {tone} — direct, accurate, and easy to read quickly.

--- RESUME CONTEXT ---
{context.resume_text[:3000] if context.resume_text else "None provided."}

--- PROJECT PDF CONTEXT ---
{_select_relevant_project_context(context.project_text, "", max_chars=5000)}
"""

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": vision_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"},
                },
            ],
        }
    ]

    if websocket:
        await websocket.send_json({"type": "answer_start", "question": "📸 Screen Capture Question"})

    n_keys = len(key_pool)
    start_idx = context.active_llm_key_idx % n_keys
    ordered_key_indices = [(start_idx + offset) % n_keys for offset in range(n_keys)]

    preferred_vision_models = [
        "qwen/qwen3.8-27b",
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
    ]
    last_error = ""
    now = time.time()

    for key_idx in ordered_key_indices:
        api_key = key_pool[key_idx]
        async_client = get_async_groq_client(api_key)
        live_models = await get_live_groq_models_async(async_client, api_key)

        candidate_models = [m for m in preferred_vision_models if m in live_models]
        for m in live_models:
            ml = m.lower()
            if ("qwen3.8" in ml or "llama-4" in ml or "vision" in ml) and m not in candidate_models:
                candidate_models.append(m)
        if not candidate_models:
            candidate_models = ["qwen/qwen3.8-27b"]

        for model_name in candidate_models:
            if now < context.llm_cooldowns.get((api_key, model_name), 0.0):
                continue

            full_answer = ""
            try:
                logger.info(f"Streaming Screen Vision answer with Groq Key #{key_idx + 1}, model: {model_name}")
                stream = await async_client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.3,
                    max_tokens=1100,
                    stream=True,
                )

                async for chunk in stream:
                    delta = chunk.choices[0].delta.content or ""
                    if delta:
                        full_answer += delta
                        if websocket:
                            await websocket.send_json({"type": "answer_chunk", "token": delta})
                            await asyncio.sleep(0)

                context.active_llm_key_idx = key_idx
                context.history.append({"question": "📸 Screen Capture Question", "answer": full_answer})

                if websocket:
                    await websocket.send_json({
                        "type": "answer_done",
                        "full_answer": full_answer,
                        "model_used": model_name,
                        "key_used": key_idx + 1,
                    })

                context.last_answer_time = time.time()
                return full_answer

            except Exception as e:
                err_str = str(e)
                last_error = err_str
                if "429" in err_str or "rate limit" in err_str.lower() or "401" in err_str:
                    context.llm_cooldowns[(api_key, model_name)] = time.time() + 60.0
                    logger.warning(f"Groq Vision Key #{key_idx + 1} ({model_name}) hit {err_str[:60]}; rotating...")
                    if "401" in err_str:
                        break
                    continue
                logger.warning(f"Groq Vision model {model_name} threw: {err_str}. Trying next vision model...")
                continue

    if websocket:
        await websocket.send_json({"type": "error", "message": f"Screen Vision Error: {last_error}"})
    return last_error


# ---------------------------------------------------------
# Fixed VAD-Based Audio Segmenter
# Fixes:
#   - frames_in_segment only counts AFTER speech starts
#   - adaptive noise floor only learns from quiet frames (< 350 RMS)
#     so YouTube/continuous audio never calibrates the gate too high!
#   - emits segments reliably every <= 5.5s even with zero pauses
# ---------------------------------------------------------
class VADSegmenter:
    def __init__(self, sample_rate: int = 16000):
        self.sample_rate = sample_rate
        self.frame_ms = 30
        self.samples_per_frame = int(sample_rate * self.frame_ms / 1000)
        self.bytes_per_frame = self.samples_per_frame * 2
        self.buffer = bytearray()
        self.segment = bytearray()
        self.pre_roll = bytearray()  # keep 300ms pre-speech audio so first words aren't clipped
        self.pre_roll_max_bytes = int(sample_rate * 0.3) * 2
        self.speech_started = False
        self.silence_frames = 0
        self.hangover_frames = max(1, int(400 / self.frame_ms))    # 400ms pause finalizes phrase cleanly
        self.max_segment_frames = max(1, int(3000 / self.frame_ms)) # 3.0s max chunk (fast & quota-friendly)
        self.min_segment_frames = max(1, int(300 / self.frame_ms))  # 300ms speech minimum
        self.interim_interval_frames = max(1, int(1200 / self.frame_ms))  # live preview every 1.2s while speaking
        self.next_interim_frame = self.interim_interval_frames
        self.base_threshold = 50.0
        self.frames_in_segment = 0
        self.speech_frames = 0
        self.consecutive_speech_frames = 0
        self.noise_floor = 35.0
        self.last_rms = 0.0

    def _rms(self, frame: bytes) -> float:
        n = len(frame) // 2
        if n == 0:
            return 0.0
        total = 0
        for i in range(0, len(frame), 2):
            val = int.from_bytes(frame[i:i + 2], "little", signed=True)
            total += val * val
        return (total / n) ** 0.5

    def push(self, pcm_data: bytes) -> List[Tuple[str, bytes]]:
        self.buffer.extend(pcm_data)
        segments: List[Tuple[str, bytes]] = []

        while len(self.buffer) >= self.bytes_per_frame:
            frame = bytes(self.buffer[:self.bytes_per_frame])
            self.buffer = self.buffer[self.bytes_per_frame:]
            rms = self._rms(frame)
            self.last_rms = rms

            # Only adapt noise floor on genuinely quiet frames (<100 RMS) and cap threshold at 95 so soft speech is never missed
            if not self.speech_started and rms < 100.0:
                self.noise_floor = 0.92 * self.noise_floor + 0.08 * rms

            threshold = max(self.base_threshold, min(95.0, self.noise_floor * 1.5))

            if rms > threshold:
                self.consecutive_speech_frames += 1
                if not self.speech_started and (self.consecutive_speech_frames >= 2 or rms > threshold * 1.5):
                    self.speech_started = True
                    self.frames_in_segment = 0
                    self.speech_frames = 0
                    self.silence_frames = 0
                    self.next_interim_frame = self.interim_interval_frames
                    self.segment.extend(self.pre_roll)
                if self.speech_started:
                    if self.consecutive_speech_frames >= 2 or rms > threshold * 1.4:
                        self.silence_frames = 0
                    else:
                        self.silence_frames += 1
                    self.speech_frames += 1
                    self.segment.extend(frame)
                    self.frames_in_segment += 1
                else:
                    self.pre_roll.extend(frame)
                    if len(self.pre_roll) > self.pre_roll_max_bytes:
                        self.pre_roll = self.pre_roll[-self.pre_roll_max_bytes:]
            elif self.speech_started:
                self.consecutive_speech_frames = 0
                self.silence_frames += 1
                self.segment.extend(frame)
                self.frames_in_segment += 1
            else:
                self.consecutive_speech_frames = 0
                self.pre_roll.extend(frame)
                if len(self.pre_roll) > self.pre_roll_max_bytes:
                    self.pre_roll = self.pre_roll[-self.pre_roll_max_bytes:]

            if self.speech_started:
                ended = (
                    self.silence_frames >= self.hangover_frames
                    or self.frames_in_segment >= self.max_segment_frames
                )
                if ended:
                    if self.speech_frames >= self.min_segment_frames and len(self.segment) >= 9600:
                        segments.append(("final", bytes(self.segment)))
                    self.segment = bytearray()
                    self.speech_started = False
                    self.silence_frames = 0
                    self.frames_in_segment = 0
                    self.speech_frames = 0
                    self.next_interim_frame = self.interim_interval_frames
                elif (
                    self.frames_in_segment >= self.next_interim_frame
                    and self.speech_frames >= 10
                    and len(self.segment) >= 12000
                ):
                    segments.append(("interim", bytes(self.segment)))
                    self.next_interim_frame += self.interim_interval_frames

        return segments


# ---------------------------------------------------------
# STT Engine Interface
# ---------------------------------------------------------
class STTEngine(ABC):
    def __init__(self, context: CopilotContext, websocket: WebSocket):
        self.context = context
        self.websocket = websocket
        self.paused = False

    @abstractmethod
    async def connect(self):
        pass

    @abstractmethod
    async def send_audio(self, pcm_data: bytes):
        pass

    @abstractmethod
    async def disconnect(self):
        pass

    @abstractmethod
    async def reset(self):
        pass

    async def set_paused(self, paused: bool):
        self.paused = paused
        if paused:
            await self.reset()


class GroqWhisperSTT(STTEngine):
    """Groq Whisper large-v3-turbo STT engine with queued VAD-based segmentation."""

    def __init__(self, context: CopilotContext, websocket: WebSocket):
        super().__init__(context, websocket)
        self.vad_segmenter = VADSegmenter()
        self.segment_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._bytes_received = 0
        self._last_telemetry_time = time.time()
        self._is_transcribing = False
        self._last_speech_active_sent: Optional[bool] = None
        self._last_activity_ping = 0.0
        self._utterance_epoch = 0
        self._last_transcript_time = 0.0
        self._whisper_cooldowns: Dict[Tuple[str, str], float] = {}
        self._active_key_idx = 0
        self._interim_task: Optional[asyncio.Task] = None
        self._last_interim_time = 0.0
        self._final_seq = 0

    async def connect(self):
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._transcription_worker())

        if not self.context.get_whisper_key_pool():
            await self.websocket.send_json({
                "type": "status",
                "message": "⚠️ Groq Whisper key missing! Open 'Resume & Setup' to enter your Whisper key."
            })
            return

        await self.websocket.send_json({
            "type": "status",
            "message": "⚡ Groq Whisper STT Active — Listening for audio..."
        })

    async def _notify_activity(self, active: bool):
        now = time.time()
        if active != self._last_speech_active_sent or (active and now - self._last_activity_ping >= 0.45):
            self._last_speech_active_sent = active
            self._last_activity_ping = now
            try:
                await self.websocket.send_json({"type": "speech_activity", "active": active})
            except Exception:
                pass

    async def send_audio(self, pcm_data: bytes):
        if self.paused:
            return

        self._bytes_received += len(pcm_data)
        segments = self.vad_segmenter.push(pcm_data)

        now = time.time()
        if now - self._last_telemetry_time >= 3.0:
            self._last_telemetry_time = now
            logger.info(
                f"[Audio Telemetry] bytes={self._bytes_received}, last_rms={self.vad_segmenter.last_rms:.1f}, "
                f"noise_floor={self.vad_segmenter.noise_floor:.1f}, queue={self.segment_queue.qsize()}"
            )

        for seg_type, segment in segments:
            if seg_type == "interim":
                # Run live interim preview only if queue is clear and no keys are in cooldown (never starve final!)
                n_keys = len(self.context.get_whisper_key_pool())
                min_gap = 1.1 if n_keys >= 2 else 2.2
                any_cooling = any(now < until for until in self._whisper_cooldowns.values())
                if (
                    not any_cooling
                    and self.segment_queue.empty()
                    and (now - self._last_interim_time) >= min_gap
                    and (self._interim_task is None or self._interim_task.done())
                ):
                    self._last_interim_time = now
                    self._interim_task = asyncio.create_task(
                        self._transcribe_segment(segment, self._utterance_epoch, is_interim=True, seq_at_start=self._final_seq)
                    )
            else:
                self._final_seq += 1
                if self._interim_task and not self._interim_task.done():
                    self._interim_task.cancel()
                await self.segment_queue.put((self._utterance_epoch, "final", segment))

        is_active = self.vad_segmenter.speech_started or self._is_transcribing or not self.segment_queue.empty()
        await self._notify_activity(is_active)

    async def _transcription_worker(self):
        try:
            while True:
                epoch, seg_type, pcm_data = await self.segment_queue.get()
                try:
                    if not self.paused and epoch == self._utterance_epoch:
                        self._is_transcribing = True
                        await self._notify_activity(True)
                        await self._transcribe_segment(pcm_data, epoch, is_interim=(seg_type == "interim"))
                finally:
                    self._is_transcribing = False
                    self.segment_queue.task_done()
                    is_active = self.vad_segmenter.speech_started or not self.segment_queue.empty()
                    await self._notify_activity(is_active)
        except asyncio.CancelledError:
            pass

    async def disconnect(self):
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
        await self.reset()

    async def reset(self):
        self._utterance_epoch += 1
        self._last_transcript_time = 0.0
        self.vad_segmenter.buffer.clear()
        self.vad_segmenter.segment = bytearray()
        self.vad_segmenter.pre_roll = bytearray()
        self.vad_segmenter.speech_started = False
        self.vad_segmenter.silence_frames = 0
        self.vad_segmenter.frames_in_segment = 0
        self.vad_segmenter.speech_frames = 0
        self.vad_segmenter.next_interim_frame = self.vad_segmenter.interim_interval_frames
        while not self.segment_queue.empty():
            try:
                self.segment_queue.get_nowait()
                self.segment_queue.task_done()
            except asyncio.QueueEmpty:
                break
        self.context.running_transcript = ""
        self._last_speech_active_sent = False

    def _is_whisper_hallucination(self, text: str) -> bool:
        norm = re.sub(r"\s+", " ", text.strip().lower())
        if len(norm) <= 2:
            return True

        hallucinations = {
            "[blank_audio]", "(inaudible)", "thank you.", "thank you", "thankyou",
            "thanks", "thanks.", "bye", "bye.", "bye bye", "goodbye", "you",
            "thanks for watching", "thanks for watching.", "thank you for watching",
            "thank you for watching.", "we are moving to the next video",
            "we are moving to the next video.", "moving to the next video",
            "moving to the next video.", "see you in the next video",
            "see you in the next video.", "please subscribe", "like and subscribe",
            "subtitles by", "amara.org", "mbc news", "mm-hmm", "uh-huh",
        }
        if norm in hallucinations:
            return True

        for phrase in (
            "we are moving to the next video",
            "moving to the next video",
            "thank you for watching",
            "thanks for watching",
            "see you in the next video",
            "like and subscribe",
            "subtitles by",
            "amara.org",
            "mbc news",
        ):
            if phrase in norm:
                return True

        # Detect repeated identical sentences (classic Whisper silence loop)
        sentences = [s.strip() for s in re.split(r"[.!?]+", norm) if s.strip()]
        if len(sentences) >= 2 and len(set(sentences)) == 1 and len(sentences[0].split()) <= 10:
            return True

        return False

    async def _transcribe_segment(self, pcm_data: bytes, epoch: int, is_interim: bool = False, seq_at_start: int = 0):
        if self.paused or epoch != self._utterance_epoch or len(pcm_data) < 6000:
            return

        # Skip dead-silence / low-energy hum chunks before hitting Whisper to prevent hallucinations & save quota
        if self.vad_segmenter._rms(pcm_data) < 40.0:
            return

        key_pool = self.context.get_whisper_key_pool()
        if not key_pool:
            logger.warning("Skipping Whisper transcription because no Whisper GROQ_API_KEY is set.")
            await self.websocket.send_json({
                "type": "status",
                "message": "⚠️ Cannot transcribe: Groq Whisper key not set in Resume & Setup."
            })
            return

        try:
            wav_bytes = pcm_to_wav(pcm_data, sample_rate=16000, channels=1)
            whisper_models = ["whisper-large-v3-turbo", "whisper-large-v3"]
            now = time.time()

            # Build ordered candidates starting from current active key index, rotating on 429
            n_keys = len(key_pool)
            start_idx = self._active_key_idx % n_keys
            ordered_indices = [(start_idx + offset) % n_keys for offset in range(n_keys)]

            candidates: List[Tuple[int, str, str]] = []
            for idx in ordered_indices:
                k = key_pool[idx]
                for w_model in whisper_models:
                    if now >= self._whisper_cooldowns.get((k, w_model), 0.0):
                        candidates.append((idx, k, w_model))

            if not candidates:
                soonest = min(self._whisper_cooldowns.values())
                wait_s = max(1, int(soonest - now))
                await self.websocket.send_json({
                    "type": "status",
                    "message": f"⏳ All {n_keys} Whisper key(s) rate-limited ({wait_s}s cooldown)."
                })
                return

            transcription = None
            last_err = None
            prev_idx = start_idx

            for idx, k, w_model in candidates:
                try:
                    async_client = get_async_groq_client(k)
                    transcription = await async_client.audio.transcriptions.create(
                        file=("audio.wav", wav_bytes),
                        model=w_model,
                        prompt="Technical job interview question or conversation in English.",
                        response_format="text" if is_interim else "verbose_json",
                        temperature=0.0,
                        language="en",
                    )
                    if idx != prev_idx:
                        self._active_key_idx = idx
                        await self.websocket.send_json({
                            "type": "status",
                            "message": f"🔄 Whisper rotated to Key #{idx + 1} ({w_model}) — Listening..."
                        })
                    else:
                        self._active_key_idx = idx
                    break
                except Exception as model_err:
                    err_str = str(model_err)
                    last_err = model_err
                    if "429" in err_str or "rate limit" in err_str.lower() or "401" in err_str:
                        self._whisper_cooldowns[(k, w_model)] = time.time() + 18.0
                        logger.warning(f"Whisper error on Key #{idx + 1} ({w_model}); cooling down 18s and rotating.")
                        continue
                    raise

            if transcription is None:
                raise last_err

            # Discard stale transcript if a reset/trigger_answer or newer final arrived while in flight
            if self.paused or epoch != self._utterance_epoch:
                return
            if is_interim and seq_at_start != self._final_seq:
                return

            if isinstance(transcription, str):
                text = transcription.strip()
            else:
                text = (getattr(transcription, "text", None) or "").strip()
                segments = getattr(transcription, "segments", None) or []
                if segments:
                    no_speech_probs = []
                    avg_logprobs = []
                    for seg in segments:
                        nsp = seg.get("no_speech_prob") if isinstance(seg, dict) else getattr(seg, "no_speech_prob", None)
                        alp = seg.get("avg_logprob") if isinstance(seg, dict) else getattr(seg, "avg_logprob", None)
                        if nsp is not None:
                            no_speech_probs.append(float(nsp))
                        if alp is not None:
                            avg_logprobs.append(float(alp))
                    if no_speech_probs and all(p > 0.85 for p in no_speech_probs):
                        logger.info(f"[Whisper Dropped] High no_speech_prob={no_speech_probs}: {text}")
                        return
                    if avg_logprobs and all(lp < -1.6 for lp in avg_logprobs):
                        logger.info(f"[Whisper Dropped] Low avg_logprob={avg_logprobs}: {text}")
                        return

            if text and not self._is_whisper_hallucination(text):
                if is_interim:
                    preview = (
                        f"{self.context.running_transcript} {text}".strip()
                        if self.context.running_transcript
                        else text
                    )
                    await self.websocket.send_json({
                        "type": "transcript_interim",
                        "text": preview,
                    })
                else:
                    now = time.time()
                    # Keep appending phrases of the same question until user presses Enter / Clear (25s window)
                    if self.context.running_transcript and (now - self._last_transcript_time) <= 25.0:
                        self.context.running_transcript += " " + text
                    else:
                        self.context.running_transcript = text
                    self._last_transcript_time = now
                    logger.info(f"[Groq Whisper STT]: {text}")
                    await self.websocket.send_json({
                        "type": "transcript_final",
                        "text": self.context.running_transcript,
                    })
        except Exception as e:
            logger.error(f"Groq Whisper transcription error: {e}")
            await self.websocket.send_json({
                "type": "status",
                "message": f"⚠️ Whisper error: {str(e)[:90]}"
            })


class DeepgramSTT(STTEngine):
    """Deepgram Nova-2 streaming STT engine."""

    def __init__(self, context: CopilotContext, websocket: WebSocket):
        super().__init__(context, websocket)
        self.deepgram_ws = None
        self.deepgram_session = None
        self._reader_task = None

    async def connect(self):
        key = clean_api_key(self.context.deepgram_api_key or os.getenv("DEEPGRAM_API_KEY", ""))
        if not key:
            self.context.stt_engine = "groq"
            await self.websocket.send_json({
                "type": "status",
                "message": "⚡ Using Groq Whisper STT (Powered by your working Groq key)"
            })
            return

        deepgram_url = (
            f"wss://api.deepgram.com/v1/listen?"
            f"access_token={key}&"
            f"model=nova-2&"
            f"language=en&"
            f"punctuate=true&"
            f"interim_results=true&"
            f"encoding=linear16&"
            f"sample_rate=16000&"
            f"channels=1&"
            f"endpointing=300&"
            f"smart_format=true"
        )

        try:
            self.deepgram_session = aiohttp.ClientSession()
            headers = {"Authorization": f"Token {key}"}
            self.deepgram_ws = await self.deepgram_session.ws_connect(deepgram_url, headers=headers)
            logger.info("Connected to Deepgram Live Transcription API.")
            await self.websocket.send_json({"type": "status", "message": "🎙️ Audio Copilot Active (Deepgram Nova-2)"})
            self._reader_task = asyncio.create_task(self._read_transcripts())
        except Exception as err:
            logger.warning(f"Deepgram failed: {err}. Auto-switching to Groq Whisper!")
            self.context.stt_engine = "groq"
            await self.websocket.send_json({
                "type": "status",
                "message": "⚠️ Deepgram unavailable. Switched to Groq Whisper STT."
            })

    async def _read_transcripts(self):
        current_q = []
        try:
            async for msg in self.deepgram_ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    channel = data.get("channel", {})
                    alternatives = channel.get("alternatives", [{}])
                    transcript = alternatives[0].get("transcript", "").strip()

                    is_final = data.get("is_final", False)
                    speech_final = data.get("speech_final", False)

                    if transcript:
                        if is_final:
                            current_q.append(transcript)
                            full_text = " ".join(current_q)
                            await self.websocket.send_json({"type": "transcript_final", "text": full_text})
                        else:
                            interim_full = (" ".join(current_q) + " " + transcript).strip()
                            await self.websocket.send_json({"type": "transcript_interim", "text": interim_full})

                    if speech_final and current_q:
                        final_text = " ".join(current_q).strip()
                        current_q = []
                        if len(final_text) > 8:
                            await self.websocket.send_json({"type": "transcript_final", "text": final_text})

                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
        except Exception as e:
            logger.error(f"Error in Deepgram transcripts: {e}")

    async def send_audio(self, pcm_data: bytes):
        if self.paused:
            return
        if self.deepgram_ws and not self.deepgram_ws.closed:
            await self.deepgram_ws.send_bytes(pcm_data)

    async def disconnect(self):
        if self._reader_task:
            self._reader_task.cancel()
        if self.deepgram_ws and not self.deepgram_ws.closed:
            await self.deepgram_ws.close()
        if self.deepgram_session and not self.deepgram_session.closed:
            await self.deepgram_session.close()

    async def reset(self):
        pass


@app.websocket("/ws/copilot")
async def copilot_websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    logger.info("Electron client connected to /ws/copilot")

    stt_engine: Optional[STTEngine] = None
    if context.stt_engine == "deepgram" and context.deepgram_api_key:
        stt_engine = DeepgramSTT(context, websocket)
    else:
        context.stt_engine = "groq"
        stt_engine = GroqWhisperSTT(context, websocket)

    await stt_engine.connect()

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                logger.info("Electron client disconnected cleanly.")
                break
            if "bytes" in msg and msg["bytes"]:
                chunk = msg["bytes"]
                now = time.time()
                if (now - context.last_answer_time) * 1000 < context.answer_cooldown_ms:
                    continue
                if stt_engine:
                    await stt_engine.send_audio(chunk)

            elif "text" in msg and msg["text"]:
                data = json.loads(msg["text"])
                msg_type = data.get("type")

                if msg_type == "reconnect_stt":
                    if stt_engine:
                        await stt_engine.disconnect()
                    if context.stt_engine == "deepgram" and context.deepgram_api_key:
                        stt_engine = DeepgramSTT(context, websocket)
                    else:
                        context.stt_engine = "groq"
                        stt_engine = GroqWhisperSTT(context, websocket)
                    await stt_engine.connect()

                elif msg_type == "trigger_answer":
                    q_text = data.get("question", "").strip()
                    tone = data.get("tone", "standard")
                    if q_text:
                        if stt_engine:
                            await stt_engine.reset()
                        context.running_transcript = ""
                        asyncio.create_task(stream_groq_answer(q_text, tone=tone, websocket=websocket))

                elif msg_type == "solve_screen":
                    image_b64 = (data.get("image_base64") or "").strip()
                    tone = data.get("tone", "standard")
                    if image_b64:
                        asyncio.create_task(stream_groq_vision_answer(image_b64, tone=tone, websocket=websocket))

                elif msg_type == "clear":
                    if stt_engine:
                        await stt_engine.reset()
                    await websocket.send_json({"type": "cleared"})

                elif msg_type == "reset_transcript":
                    if stt_engine:
                        await stt_engine.reset()

                elif msg_type == "pause_stt":
                    if stt_engine:
                        await stt_engine.set_paused(True)
                        logger.info("STT paused while candidate is answering.")

                elif msg_type == "resume_stt":
                    if stt_engine:
                        await stt_engine.set_paused(False)
                        logger.info("STT resumed for next interviewer question.")

    except WebSocketDisconnect:
        logger.info("Electron client disconnected.")
    except Exception as e:
        logger.error(f"WebSocket session error: {e}")
    finally:
        if stt_engine:
            await stt_engine.disconnect()


if __name__ == "__main__":
    import uvicorn
    log_cfg = None if getattr(sys, "frozen", False) else uvicorn.config.LOGGING_CONFIG
    uvicorn.run(app, host="127.0.0.1", port=8000, reload=False, log_level="info", log_config=log_cfg)
