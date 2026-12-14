# PhantomCue

Stealth AI Interview Copilot for Windows (Zoom, Microsoft Teams, Google Meet).

## Download & Install (Windows 10/11)

1. **Download the Installer:**  
   [Download PhantomCue Setup (.exe)](https://github.com/alfrid420/Phantomcue/releases/latest/download/PhantomCue-Setup-1.0.0.exe)
2. Run `PhantomCue-Setup-1.0.0.exe` and follow the installation wizard (creates a **PhantomCue** Desktop shortcut).
3. Launch **PhantomCue** from your Desktop.
4. Open the **Resume & Setup** tab:
   - Enter your own free **Groq API Key** (`gsk_...` from [console.groq.com](https://console.groq.com)).
   - Upload your **Resume** (PDF or TXT) and paste the **Job Description**.
   - Click **Save & Activate Copilot**.
5. Switch to **Live**, pick **System Audio (YouTube/Zoom)** or **Laptop Mic**, and start!

## Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `Alt + Shift + A` / `Win + Shift + A` | Answer current captured question immediately |
| `Alt + Shift + C` / `Ctrl + Shift + P` | Toggle Click-Through (`Pass` mode) ON/OFF |
| `Alt + Shift + H` | Hide / Show overlay |
| `Alt + Shift + X` | Panic Hide |
| `Alt + Shift + Up / Down` | Adjust overlay opacity |

## Run from Source (Developers)

```powershell
npm install
pip install -r backend/requirements.txt
npm start
```
