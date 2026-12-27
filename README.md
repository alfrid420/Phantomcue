# PhantomCue

PhantomCue is a stealth AI Interview Copilot for Windows (Zoom, Microsoft Teams, Google Meet).  
It listens to the interviewer's audio, shows the question live on your screen, and generates natural, first-person answers based on your resume and job description.

---

## Step 1: Download & Install (Windows 10/11)

1. **[Download PhantomCue Setup (.exe)](https://github.com/alfrid420/Phantomcue/releases/latest/download/PhantomCue-Setup.exe)**
2. Open the downloaded `PhantomCue-Setup.exe` file and follow the Next → Install steps.
3. It will create a **PhantomCue** shortcut icon on your Desktop. Double-click it to open the app.
4. **Auto-Updates:** Whenever a new version is published on GitHub, PhantomCue shows a green **Update Now** banner at the top — click it to download and install the update automatically.

---

## Step 2: How to Create Your Own Free API Key (Groq & Whisper)

PhantomCue uses **Groq** for **both** listening to voice (**Groq Whisper**) and generating answers (**Groq AI**). You only need **one free Groq account** to get started!

### Create a Groq API Key (Takes 1 Minute, Free)
1. Go to **[https://console.groq.com](https://console.groq.com)** in your browser.
2. Click **Sign Up / Log In** (you can sign in quickly with Google or GitHub).
3. In the left menu, click **API Keys**.
4. Click **Create API Key**, give it any name (e.g., `PhantomCue`), and click **Submit**.
5. **Copy the key** (it starts with `gsk_...`) and save it somewhere safe.

> **Tip (Avoid Rate Limits):**  
> Free Groq keys have a per-minute limit for Whisper voice transcription and LLM answers. You can create **2 free Groq accounts** (or keys from separate accounts) and paste them into **Groq Whisper Key #1 & #2** and **Groq LLM Key #1 & #2** in PhantomCue. If Key #1 hits its limit, PhantomCue automatically rotates to Key #2 with zero interruption! (Note: keys from the *same* Groq account share one limit, so use separate accounts for extra quota.)

### (Optional) Deepgram API Key
If you prefer Deepgram for speech-to-text instead of Groq Whisper:
1. Sign up at **[https://console.deepgram.com](https://console.deepgram.com)** and verify your email.
2. Create an API key in your Deepgram dashboard.
3. In PhantomCue's **Resume & Setup** tab, select **Deepgram Nova-2** and paste your key.

---

## Step 3: Set Up PhantomCue

1. Open **PhantomCue** and click the **Resume & Setup** tab.
2. Paste your **`gsk_...`** keys into **Groq Whisper Key #1 / #2** (for voice listening) and **Groq LLM Key #1 / #2** (for answer generation). If you only have one key, paste it into both #1 boxes.
3. Click **Browse Resume** to upload your Resume (`.pdf` or `.txt`).
4. Paste the **Job Description** for the role you are interviewing for.
5. Click **Save & Activate Copilot**.

---

## Step 4: How to Use During an Interview

1. On the **Live** tab, select your audio source:
   - **System Audio (YouTube/Zoom):** Captures the interviewer's voice from Zoom, Teams, Meet, or YouTube.
   - **Laptop Mic:** Captures your own microphone (great for testing).
   - **Both:** Captures both your mic and system audio.
2. Click **🎙️ Start** (it listens automatically and prints words as the person speaks).
3. Once the full question appears in **Question / Live Input**, press **`Enter`** (or click **⚡ Answer**) to stream your tailored answer at the top of the screen.

---

## Keyboard Shortcuts

| Shortcut | What It Does |
| :--- | :--- |
| `Enter` / `Alt + Shift + A` | Send the captured question & generate answer |
| `Alt + Shift + C` or `Ctrl + Shift + P` | Turn **Pass** (Click-Through mode) ON or OFF |
| `Alt + Shift + H` | Hide / Show the PhantomCue window |
| `Alt + Shift + X` | Emergency Panic Hide |
| `Alt + Shift + ↑ / ↓` | Increase / Decrease window transparency |

---

## Run From Source (For Developers)

```powershell
npm install
pip install -r backend/requirements.txt
npm start
```
