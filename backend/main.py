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
from groq import Groq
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


def get_live_groq_models(client: Groq) -> List[str]:
    """Queries Groq API live to get only currently active chat models on the user's account."""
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

        # Prefer 70B versatile for most natural human answers, with 8B instant as ultra-fast fallback
        priority = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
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

        return sorted_models if sorted_models else ["llama-3.1-8b-instant"]
    except Exception as e:
        logger.warning(f"Could not list models dynamically: {e}")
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
        self.groq_api_key: str = clean_api_key(os.getenv("GROQ_API_KEY", ""))
        self.deepgram_api_key: str = clean_api_key(os.getenv("DEEPGRAM_API_KEY", ""))
        self.stt_engine: str = "groq"
        self.groq_model: str = "auto"
        self.history: List[Dict[str, str]] = []
        self.running_transcript: str = ""
        self.last_answer_time: float = 0.0
        self.answer_cooldown_ms: int = 500
        self._load_state()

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
            if not self.groq_api_key and data.get("groq_api_key"):
                self.groq_api_key = clean_api_key(data.get("groq_api_key"))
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
                "groq_api_key": self.groq_api_key,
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
    groq_api_key: Optional[str] = None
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
        "has_groq_key": bool(context.groq_api_key),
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


@app.post("/api/upload-resume")
async def upload_resume(file: UploadFile = File(...)):
    try:
        content = await file.read()
        if len(content) == 0:
            raise HTTPException(status_code=400, detail="Empty file uploaded.")
        if len(content) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File too large (max 10MB).")

        extracted_text = ""
        if file.filename.lower().endswith(".pdf"):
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
def build_system_prompt(tone: str = "standard") -> str:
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
4. Ground every answer in MY ACTUAL RESUME below (real projects, tools, companies, metrics) and align it to the Target Role and Job Description. Don't invent fake employers or fake metrics that aren't in the resume. If the question asks about something not on my resume, be honest and pivot naturally to the closest real thing I've built.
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
        
        result = json.loads(completion.choices[0].delta.content or "{}")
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

    api_key = context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
    if not api_key:
        err_msg = "⚠️ Groq API key is missing! Open Resume & Setup, enter your Groq key, and click Save."
        if websocket:
            await websocket.send_json({"type": "error", "message": err_msg})
        return err_msg

    client = Groq(api_key=api_key)
    system_prompt = build_system_prompt(tone)

    messages = [{"role": "system", "content": system_prompt}]
    for turn in context.history[-4:]:
        messages.append({"role": "user", "content": f"Interviewer asked: {turn['question']}"})
        messages.append({"role": "assistant", "content": turn["answer"]})

    # Always end with a clear user turn containing the interviewer's exact question
    messages.append({
        "role": "user",
        "content": f"The interviewer just asked me:\n\"{q_clean}\"\n\nGive me the natural, human spoken response to say right now:"
    })

    if websocket:
        await websocket.send_json({"type": "answer_start", "question": q_clean})

    live_models = get_live_groq_models(client)
    candidate_order = []
    if context.groq_model and context.groq_model != "auto" and context.groq_model in live_models:
        candidate_order.append(context.groq_model)
    for m in live_models:
        if m not in candidate_order:
            candidate_order.append(m)

    full_answer = ""
    last_error = ""

    for model_name in candidate_order:
        full_answer = ""
        try:
            logger.info(f"Generating human answer with active Groq model: {model_name}")
            completion = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.7,
                max_tokens=700,
                stream=True,
            )

            for chunk in completion:
                delta = chunk.choices[0].delta.content or ""
                if delta:
                    full_answer += delta
                    if websocket:
                        await websocket.send_json({"type": "answer_chunk", "token": delta})

            context.groq_model = model_name
            context.history.append({"question": q_clean, "answer": full_answer})

            if websocket:
                await websocket.send_json({
                    "type": "answer_done",
                    "full_answer": full_answer,
                    "model_used": model_name,
                })

            context.last_answer_time = time.time()
            return full_answer

        except Exception as e:
            err_str = str(e)
            last_error = err_str
            logger.warning(f"Groq model {model_name} threw: {err_str}. Trying next active model...")
            continue

    if websocket:
        await websocket.send_json({"type": "error", "message": f"Groq Error: {last_error}"})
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
        self.hangover_frames = max(1, int(400 / self.frame_ms))    # 400ms pause ends utterance (faster response)
        self.max_segment_frames = max(1, int(12000 / self.frame_ms)) # 12s max chunk for full multi-clause questions
        self.min_segment_frames = max(1, int(250 / self.frame_ms))   # 250ms speech minimum
        self.base_threshold = 60.0
        self.frames_in_segment = 0
        self.speech_frames = 0
        self.noise_floor = 45.0
        self.last_rms = 0.0
        self.interim_frame_counter = 0  # counts frames since last interim emission
        self.interim_emit_frames = max(1, int(450 / self.frame_ms))  # emit interim every 450ms during speech

    def _rms(self, frame: bytes) -> float:
        n = len(frame) // 2
        if n == 0:
            return 0.0
        total = 0
        for i in range(0, len(frame), 2):
            val = int.from_bytes(frame[i:i + 2], "little", signed=True)
            total += val * val
        return (total / n) ** 0.5

    def push(self, pcm_data: bytes) -> List[tuple]:
        self.buffer.extend(pcm_data)
        segments = []

        while len(self.buffer) >= self.bytes_per_frame:
            frame = bytes(self.buffer[:self.bytes_per_frame])
            self.buffer = self.buffer[self.bytes_per_frame:]
            rms = self._rms(frame)
            self.last_rms = rms

            # Only adapt noise floor on genuinely quiet background frames so YouTube speech doesn't raise the gate
            if not self.speech_started and rms < 300.0:
                self.noise_floor = 0.92 * self.noise_floor + 0.08 * rms

            threshold = max(self.base_threshold, min(320.0, self.noise_floor * 1.8))

            if rms > threshold:
                if not self.speech_started:
                    self.speech_started = True
                    self.frames_in_segment = 0
                    self.speech_frames = 0
                    self.silence_frames = 0
                    self.interim_frame_counter = 0
                    # Prepend pre-roll so initial consonant isn't cut off
                    self.segment.extend(self.pre_roll)
                self.silence_frames = 0
                self.speech_frames += 1
                self.segment.extend(frame)
                self.frames_in_segment += 1

                # Emit interim segment periodically during speech for real-time display
                self.interim_frame_counter += 1
                if self.interim_frame_counter >= self.interim_emit_frames and len(self.segment) >= 8000:
                    segments.append(("interim", bytes(self.segment)))
                    self.interim_frame_counter = 0

            elif self.speech_started:
                self.silence_frames += 1
                self.segment.extend(frame)
                self.frames_in_segment += 1
                self.interim_frame_counter += 1

                # Emit interim segment periodically during speech
                if self.interim_frame_counter >= self.interim_emit_frames and len(self.segment) >= 8000:
                    segments.append(("interim", bytes(self.segment)))
                    self.interim_frame_counter = 0
            else:
                # Maintain rolling pre-roll buffer during silence
                self.pre_roll.extend(frame)
                if len(self.pre_roll) > self.pre_roll_max_bytes:
                    self.pre_roll = self.pre_roll[-self.pre_roll_max_bytes:]

            if self.speech_started:
                ended = (
                    self.silence_frames >= self.hangover_frames
                    or self.frames_in_segment >= self.max_segment_frames
                )
                if ended:
                    if self.speech_frames >= self.min_segment_frames and len(self.segment) >= 8000:
                        segments.append(("final", bytes(self.segment)))
                    self.segment = bytearray()
                    self.speech_started = False
                    self.silence_frames = 0
                    self.frames_in_segment = 0
                    self.speech_frames = 0
                    self.interim_frame_counter = 0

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

    async def connect(self):
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._transcription_worker())

        groq_key = self.context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
        if not groq_key:
            await self.websocket.send_json({
                "type": "status",
                "message": "⚠️ Groq API key missing! Open 'Resume & Setup' to enter your Groq key."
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
            await self.segment_queue.put((seg_type, segment))

        is_active = self.vad_segmenter.speech_started or self._is_transcribing or not self.segment_queue.empty()
        await self._notify_activity(is_active)

    async def _transcription_worker(self):
        try:
            while True:
                seg_type, pcm_data = await self.segment_queue.get()
                try:
                    if not self.paused:
                        self._is_transcribing = True
                        await self._notify_activity(True)
                        if seg_type == "interim":
                            await self._transcribe_interim_segment(pcm_data)
                        else:
                            await self._transcribe_segment(pcm_data)
                finally:
                    self._is_transcribing = False
                    self.segment_queue.task_done()
                    is_active = self.vad_segmenter.speech_started or not self.segment_queue.empty()
                    await self._notify_activity(is_active)
        except asyncio.CancelledError:
            pass

    async def _transcribe_interim_segment(self, pcm_data: bytes):
        """Transcribe a short interim segment for real-time display during speech."""
        groq_key = self.context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
        if not groq_key:
            return

        try:
            wav_bytes = pcm_to_wav(pcm_data, sample_rate=16000, channels=1)
            client = Groq(api_key=groq_key)

            loop = asyncio.get_event_loop()
            transcription = await loop.run_in_executor(
                None,
                lambda: client.audio.transcriptions.create(
                    file=("audio.wav", wav_bytes),
                    model="whisper-large-v3-turbo",
                    prompt="Technical job interview question or conversation in English.",
                    response_format="text",
                    temperature=0.0,
                    language="en",
                ),
            )

            text = str(transcription).strip()
            if text and len(text) > 1:
                hallucinations = ["[blank_audio]", "(inaudible)", "thank you.", "thank you", "thankyou", "thanks", "thanks.", "ok", "okay", "ok.", "okay.", "bye", "bye bye", "goodbye", "hello", "hi", "yeah", "yes", "yep", "nope", "no", "um", "uh", "hmm", "right", "so", "well", "alright", "all right", "sure", "definitely", "absolutely", "indeed", "certainly", "of course", "probably", "maybe", "perhaps", "wait", "hold on", "let me see", "oh", "ah", "uh-huh", "mm-hmm"]
                if text.lower() not in hallucinations:
                    await self.websocket.send_json({
                        "type": "transcript_interim",
                        "text": text,
                    })
        except Exception as e:
            logger.error(f"Groq Whisper interim transcription error: {e}")

    async def disconnect(self):
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
        await self.reset()

    async def reset(self):
        self.vad_segmenter.buffer.clear()
        self.vad_segmenter.segment = bytearray()
        self.vad_segmenter.pre_roll = bytearray()
        self.vad_segmenter.speech_started = False
        self.vad_segmenter.silence_frames = 0
        self.vad_segmenter.frames_in_segment = 0
        self.vad_segmenter.speech_frames = 0
        while not self.segment_queue.empty():
            try:
                self.segment_queue.get_nowait()
                self.segment_queue.task_done()
            except asyncio.QueueEmpty:
                break
        self.context.running_transcript = ""
        self._last_speech_active_sent = False

    async def _transcribe_segment(self, pcm_data: bytes):
        if self.paused or len(pcm_data) < 8000:
            return

        groq_key = self.context.groq_api_key or clean_api_key(os.getenv("GROQ_API_KEY", ""))
        if not groq_key:
            logger.warning("Skipping Whisper transcription because GROQ_API_KEY is empty.")
            await self.websocket.send_json({
                "type": "status",
                "message": "⚠️ Cannot transcribe: Groq API key not set in Resume & Setup."
            })
            return

        try:
            wav_bytes = pcm_to_wav(pcm_data, sample_rate=16000, channels=1)
            client = Groq(api_key=groq_key)

            loop = asyncio.get_event_loop()
            transcription = await loop.run_in_executor(
                None,
                lambda: client.audio.transcriptions.create(
                    file=("audio.wav", wav_bytes),
                    model="whisper-large-v3-turbo",
                    prompt="Technical job interview question or conversation in English.",
                    response_format="text",
                    temperature=0.0,
                    language="en",
                ),
            )

            if self.paused:
                return

            text = str(transcription).strip()
            if text and len(text) > 2:
                hallucinations = {
                    "[blank_audio]", "(inaudible)", "thank you.", "thank you", "thankyou",
                    "thanks", "thanks.", "bye", "bye bye", "goodbye", "you",
                    "thanks for watching", "thanks for watching.", "subtitles by", "mm-hmm", "uh-huh"
                }
                if text.lower() not in hallucinations:
                    if self.context.running_transcript:
                        self.context.running_transcript += " " + text
                    else:
                        self.context.running_transcript = text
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
                        context.running_transcript = ""
                        asyncio.create_task(stream_groq_answer(q_text, tone=tone, websocket=websocket))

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
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=False, log_level="info")
