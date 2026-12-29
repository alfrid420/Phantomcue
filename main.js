/**
 * PhantomCue - 100% Stealth AI Interview Copilot for Windows
 * main.js - Core Process with Privileged Secure Media Scheme, Loopback Audio & Stealth
 */

const { app, BrowserWindow, protocol, session, desktopCapturer, globalShortcut, ipcMain, screen, dialog } = require('electron');
const path = require('path');
const { spawn, execSync } = require('child_process');
const fs = require('fs');
const https = require('https');
const os = require('os');
require('dotenv').config();

// Register file:// as a secure scheme so Chromium allows getUserMedia & AudioWorklet
protocol.registerSchemesAsPrivileged([
  {
    scheme: 'file',
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
      corsEnabled: true,
      bypassCSP: true
    }
  }
]);

// Ensure AudioContext can start/resume immediately without a user gesture, and audio service runs cleanly
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');
app.commandLine.appendSwitch('enable-features', 'AudioServiceOutOfProcess');
app.commandLine.appendSwitch('allow-file-access-from-files');

let mainWindow = null;
let pythonProcess = null;
let isClickThrough = false;
let currentOpacity = 0.95;

/**
 * Force kills any stale python process on port 8000 so fresh backend code always runs.
 */
function killStalePort8000() {
  try {
    if (process.platform === 'win32') {
      execSync(
        'powershell -Command "Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"',
        { stdio: 'ignore' }
      );
    }
  } catch (e) {
    // Ignore if nothing is listening on port 8000
  }
}

async function launchPythonBackend() {
  killStalePort8000();

  if (app.isPackaged) {
    const backendExe = path.join(process.resourcesPath, 'backend', 'phantomcue-backend.exe');
    console.log(`[PhantomCue] Spawning packaged backend: ${backendExe}`);
    pythonProcess = spawn(backendExe, [], {
      cwd: path.dirname(backendExe),
      env: { ...process.env, PHANTOMCUE_DATA_DIR: app.getPath('userData') },
      windowsHide: true,
      stdio: 'pipe',
      shell: false
    });
  } else {
    const backendScript = path.join(__dirname, 'backend', 'main.py');
    console.log(`[PhantomCue] Spawning fresh Python backend: python ${backendScript}`);
    pythonProcess = spawn('python', [backendScript], {
      cwd: path.join(__dirname, 'backend'),
      windowsHide: true,
      stdio: 'pipe',
      shell: false
    });
  }

  pythonProcess.stdout.on('data', (data) => {
    console.log(`[Backend] ${data.toString().trim()}`);
  });

  pythonProcess.stderr.on('data', (data) => {
    console.error(`[Backend ERR] ${data.toString().trim()}`);
  });

  pythonProcess.on('close', (code) => {
    console.log(`[PhantomCue] Backend process exited with code ${code}`);
    pythonProcess = null;
  });
}

/**
 * Windows Win32 API Display Affinity (WDA_EXCLUDEFROMCAPTURE = 17)
 */
function applyWindowsStealthAffinity(win) {
  if (process.platform !== 'win32') return false;

  try {
    const koffi = require('koffi');
    const user32 = koffi.load('user32.dll');
    const is64 = process.arch === 'x64';
    const SetWindowDisplayAffinity = user32.func('bool __stdcall SetWindowDisplayAffinity(uintptr_t hWnd, uint32 dwAffinity)');
    const GetWindowLong = is64
      ? user32.func('int64 __stdcall GetWindowLongPtrW(uintptr_t hWnd, int32 nIndex)')
      : user32.func('int32 __stdcall GetWindowLongW(uintptr_t hWnd, int32 nIndex)');
    const SetWindowLong = is64
      ? user32.func('int64 __stdcall SetWindowLongPtrW(uintptr_t hWnd, int32 nIndex, int64 dwNewLong)')
      : user32.func('int32 __stdcall SetWindowLongW(uintptr_t hWnd, int32 nIndex, int32 dwNewLong)');

    const handleBuffer = win.getNativeWindowHandle();
    const hwnd = is64 ? handleBuffer.readBigUInt64LE(0) : handleBuffer.readUInt32LE(0);

    // Hide from Alt+Tab task switcher & taskbar (WS_EX_TOOLWINDOW, remove WS_EX_APPWINDOW)
    const GWL_EXSTYLE = -20;
    const WS_EX_TOOLWINDOW = 0x00000080;
    const WS_EX_APPWINDOW = 0x00040000;
    const exStyle = Number(GetWindowLong(hwnd, GWL_EXSTYLE));
    const newStyle = (exStyle | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW;
    SetWindowLong(hwnd, GWL_EXSTYLE, is64 ? BigInt(newStyle) : newStyle);

    const WDA_EXCLUDEFROMCAPTURE = 0x00000011; // 17
    const success = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);

    if (success) {
      console.log(`[PhantomCue] ✅ Stealth API Success: SetWindowDisplayAffinity(hwnd=${hwnd}, 17) + WS_EX_TOOLWINDOW active.`);
      return true;
    }
    return false;
  } catch (err) {
    console.error('[PhantomCue] ❌ Error applying SetWindowDisplayAffinity via Koffi:', err);
    return false;
  }
}

/**
 * Explicitly auto-grant microphone, audio-capture, and silent WASAPI loopback system audio.
 */
function setupAudioAndMediaPermissions() {
  // Use types: ['screen'] ONLY so audio: 'loopback' always pairs with a valid screen source
  session.defaultSession.setDisplayMediaRequestHandler((request, callback) => {
    desktopCapturer.getSources({ types: ['screen'] }).then((sources) => {
      if (sources.length > 0) {
        console.log(`[PhantomCue] 🎙️ Auto-authorizing loopback audio for screen: "${sources[0].name}"`);
        callback({ video: sources[0], audio: 'loopback' });
      } else {
        console.warn('[PhantomCue] ⚠️ No screen sources found for loopback capture');
        callback({});
      }
    }).catch((err) => {
      console.error('[PhantomCue] Failed to query screen sources:', err);
      callback({});
    });
  }, { useSystemPicker: false });

  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback) => {
    console.log(`[PhantomCue] Auto-granting permission request: ${permission}`);
    callback(true);
  });

  session.defaultSession.setPermissionCheckHandler(() => true);
}

function createStealthWindow() {
  const primaryDisplay = screen.getPrimaryDisplay();
  const { width: screenWidth } = primaryDisplay.workAreaSize;

  const windowWidth = 680;
  const windowHeight = 520;

  mainWindow = new BrowserWindow({
    width: windowWidth,
    height: windowHeight,
    minWidth: 380,
    minHeight: 300,
    x: Math.round((screenWidth - windowWidth) / 2),
    y: 30,
    transparent: true,
    frame: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    hasShadow: false,
    resizable: true,
    focusable: true,
    show: false,
    opacity: currentOpacity,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      backgroundThrottling: false
    }
  });

  mainWindow.setContentProtection(true);
  mainWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  mainWindow.setAlwaysOnTop(true, 'screen-saver');

  mainWindow.loadFile('index.html');

  mainWindow.once('ready-to-show', () => {
    mainWindow.show();
    applyWindowsStealthAffinity(mainWindow);
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

function clearWin32TransparentStyle(win) {
  if (process.platform !== 'win32' || !win) return;
  try {
    const koffi = require('koffi');
    const user32 = koffi.load('user32.dll');
    const is64 = process.arch === 'x64';
    const GetWindowLong = is64
      ? user32.func('int64 __stdcall GetWindowLongPtrW(uintptr_t hWnd, int32 nIndex)')
      : user32.func('int32 __stdcall GetWindowLongW(uintptr_t hWnd, int32 nIndex)');
    const SetWindowLong = is64
      ? user32.func('int64 __stdcall SetWindowLongPtrW(uintptr_t hWnd, int32 nIndex, int64 dwNewLong)')
      : user32.func('int32 __stdcall SetWindowLongW(uintptr_t hWnd, int32 nIndex, int32 dwNewLong)');

    const buf = win.getNativeWindowHandle();
    const hwnd = is64 ? buf.readBigUInt64LE(0) : buf.readUInt32LE(0);
    const GWL_EXSTYLE = -20;
    const WS_EX_TRANSPARENT = 0x20;
    const currentStyle = Number(GetWindowLong(hwnd, GWL_EXSTYLE));
    if (currentStyle & WS_EX_TRANSPARENT) {
      SetWindowLong(hwnd, GWL_EXSTYLE, is64 ? BigInt(currentStyle & ~WS_EX_TRANSPARENT) : (currentStyle & ~WS_EX_TRANSPARENT));
    }
  } catch (err) {
    console.warn('[PhantomCue] Could not clear WS_EX_TRANSPARENT:', err.message);
  }
}

function applyClickThrough(enable) {
  isClickThrough = Boolean(enable);
  if (!mainWindow) return;
  if (isClickThrough) {
    mainWindow.setIgnoreMouseEvents(true);
  } else {
    mainWindow.setIgnoreMouseEvents(false);
    clearWin32TransparentStyle(mainWindow);
    if (mainWindow.isVisible()) {
      mainWindow.focus();
    }
  }
  mainWindow.webContents.send('status-update', { isClickThrough });
  console.log(`[PhantomCue] Click-through mode: ${isClickThrough ? 'ON' : 'OFF'}`);
}

function safeRegisterShortcut(accelerator, handler) {
  try {
    const ok = globalShortcut.register(accelerator, handler);
    if (!ok) {
      console.warn(`[PhantomCue] ⚠️ Global shortcut "${accelerator}" could not be registered (reserved by OS or another app).`);
    } else {
      console.log(`[PhantomCue] Hotkey registered: ${accelerator}`);
    }
    return ok;
  } catch (err) {
    console.warn(`[PhantomCue] Error registering "${accelerator}":`, err.message);
    return false;
  }
}

let numpadPollTimer = null;

function startWin32NumpadFallback(onNumpad3, onNumpadDot, onNumpad9, onNumpadPlus, onEnterWhenActive) {
  if (process.platform !== 'win32') return;
  if (numpadPollTimer) clearInterval(numpadPollTimer);
  try {
    const koffi = require('koffi');
    const user32 = koffi.load('user32.dll');
    const GetAsyncKeyState = user32.func('int16 __stdcall GetAsyncKeyState(int32 vKey)');
    const VK_RETURN = 0x0D;
    const VK_NUMPAD3 = 0x63;
    const VK_NUMPAD9 = 0x69;
    const VK_ADD = 0x6B;
    const VK_DECIMAL = 0x6E;
    let prev3 = false;
    let prevDot = false;
    let prev9 = false;
    let prevPlus = false;
    let prevEnter = false;

    numpadPollTimer = setInterval(() => {
      if (!mainWindow || mainWindow.isDestroyed()) return;
      const down3 = (GetAsyncKeyState(VK_NUMPAD3) & 0x8000) !== 0;
      const downDot = (GetAsyncKeyState(VK_DECIMAL) & 0x8000) !== 0;
      const down9 = (GetAsyncKeyState(VK_NUMPAD9) & 0x8000) !== 0;
      const downPlus = (GetAsyncKeyState(VK_ADD) & 0x8000) !== 0;
      const downEnter = (GetAsyncKeyState(VK_RETURN) & 0x8000) !== 0;
      if (down3 && !prev3) onNumpad3();
      if (downDot && !prevDot) onNumpadDot();
      if (down9 && !prev9 && onNumpad9) onNumpad9();
      if (downPlus && !prevPlus && onNumpadPlus) onNumpadPlus();
      if (downEnter && !prevEnter && onEnterWhenActive && !isClickThrough && mainWindow.isVisible()) {
        onEnterWhenActive();
      }
      prev3 = down3;
      prevDot = downDot;
      prev9 = down9;
      prevPlus = downPlus;
      prevEnter = downEnter;
    }, 45);
    console.log('[PhantomCue] Win32 Enter (Pass OFF) / Numpad 3 / . / 9 / + hook active.');
  } catch (err) {
    console.warn('[PhantomCue] Win32 Numpad fallback unavailable:', err.message);
  }
}

function registerGlobalHotkeys() {
  let lastPassToggleAt = 0;
  let lastClearQuestionAt = 0;
  let lastScreenSolveAt = 0;
  let lastMuteToggleAt = 0;
  let lastSubmitAt = 0;

  safeRegisterShortcut('Alt+Shift+H', () => {
    if (!mainWindow) return;
    if (mainWindow.isVisible()) mainWindow.hide();
    else mainWindow.show();
  });

  // Toggle Click-Through (Pass) mode ON/OFF (Numpad 3, Alt+Shift+3, Alt+Shift+C, Alt+Shift+P, Ctrl+Shift+P)
  const togglePass = () => {
    const now = Date.now();
    if (now - lastPassToggleAt < 280) return;
    lastPassToggleAt = now;
    applyClickThrough(!isClickThrough);
  };
  safeRegisterShortcut('num3', togglePass);
  safeRegisterShortcut('Alt+Shift+3', togglePass);
  safeRegisterShortcut('Alt+Shift+C', togglePass);
  safeRegisterShortcut('Alt+Shift+P', togglePass);
  safeRegisterShortcut('CommandOrControl+Shift+P', togglePass);

  safeRegisterShortcut('Alt+Shift+X', () => {
    if (mainWindow) mainWindow.hide();
  });

  safeRegisterShortcut('Alt+Shift+Up', () => {
    if (!mainWindow) return;
    currentOpacity = Math.min(1.0, currentOpacity + 0.05);
    mainWindow.setOpacity(currentOpacity);
    mainWindow.webContents.send('status-update', { opacity: currentOpacity });
  });

  safeRegisterShortcut('Alt+Shift+Down', () => {
    if (!mainWindow) return;
    currentOpacity = Math.max(0.15, currentOpacity - 0.05);
    mainWindow.setOpacity(currentOpacity);
    mainWindow.webContents.send('status-update', { opacity: currentOpacity });
  });

  // Alt+Shift+L: Resume listening if paused
  safeRegisterShortcut('Alt+Shift+L', () => {
    if (!mainWindow) return;
    mainWindow.webContents.send('status-update', { resumeListening: true });
  });

  // Force-submit current captured question to LLM:
  // Register Alt+Shift+A, Ctrl+Enter, Alt+Enter, AND Win+Shift+A
  const triggerSubmit = () => {
    if (!mainWindow) return;
    const now = Date.now();
    if (now - lastSubmitAt < 280) return;
    lastSubmitAt = now;
    mainWindow.webContents.send('submit-current-question');
  };
  safeRegisterShortcut('Alt+Shift+A', triggerSubmit);
  safeRegisterShortcut('CommandOrControl+Return', triggerSubmit);
  safeRegisterShortcut('Alt+Return', triggerSubmit);
  safeRegisterShortcut('Shift+Super+A', triggerSubmit);

  // Clear ONLY the live question bar (Numpad '.' / Delete key + Ctrl+Delete + Alt+Shift+D)
  const triggerClearQuestion = () => {
    if (!mainWindow) return;
    const now = Date.now();
    if (now - lastClearQuestionAt < 280) return;
    lastClearQuestionAt = now;
    mainWindow.webContents.send('clear-question-box');
  };
  safeRegisterShortcut('numdec', triggerClearQuestion);
  safeRegisterShortcut('CommandOrControl+Delete', triggerClearQuestion);
  safeRegisterShortcut('Alt+Shift+D', triggerClearQuestion);

  // Capture whole screen & solve coding/theoretical question (Numpad 9, Alt+Shift+S, Ctrl+Shift+S)
  const triggerScreenSolve = () => {
    if (!mainWindow) return;
    const now = Date.now();
    if (now - lastScreenSolveAt < 280) return;
    lastScreenSolveAt = now;
    mainWindow.webContents.send('solve-screen');
  };
  safeRegisterShortcut('num9', triggerScreenSolve);
  safeRegisterShortcut('Alt+Shift+S', triggerScreenSolve);
  safeRegisterShortcut('CommandOrControl+Shift+S', triggerScreenSolve);

  // Mute / Unmute Mic & Audio capture (Numpad '+')
  const triggerMuteToggle = () => {
    if (!mainWindow) return;
    const now = Date.now();
    if (now - lastMuteToggleAt < 280) return;
    lastMuteToggleAt = now;
    mainWindow.webContents.send('toggle-mic-mute');
  };
  safeRegisterShortcut('numadd', triggerMuteToggle);

  // Native Win32 fallback so Enter (when Pass is OFF) and Numpad 3, ., 9, + always work even if mouse/focus is outside
  startWin32NumpadFallback(togglePass, triggerClearQuestion, triggerScreenSolve, triggerMuteToggle, triggerSubmit);

  // Periodically ensure global shortcuts remain registered if Windows/another app drops them
  setInterval(() => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (!globalShortcut.isRegistered('num3')) safeRegisterShortcut('num3', togglePass);
    if (!globalShortcut.isRegistered('numdec')) safeRegisterShortcut('numdec', triggerClearQuestion);
    if (!globalShortcut.isRegistered('num9')) safeRegisterShortcut('num9', triggerScreenSolve);
    if (!globalShortcut.isRegistered('numadd')) safeRegisterShortcut('numadd', triggerMuteToggle);
  }, 15000);
}

function setupIPCHandlers() {
  ipcMain.on('set-click-through', (event, enable) => {
    applyClickThrough(enable);
  });

  ipcMain.on('toggle-click-through', () => {
    applyClickThrough(!isClickThrough);
  });

  ipcMain.on('set-opacity', (event, val) => {
    if (mainWindow && typeof val === 'number') {
      currentOpacity = Math.max(0.1, Math.min(1.0, val));
      mainWindow.setOpacity(currentOpacity);
    }
  });

  ipcMain.on('hide-window', () => { if (mainWindow) mainWindow.hide(); });
  ipcMain.on('close-window', () => { if (mainWindow) mainWindow.close(); });
  ipcMain.handle('reapply-stealth', () => {
    if (mainWindow) return applyWindowsStealthAffinity(mainWindow);
    return false;
  });

  ipcMain.handle('capture-screen', async () => {
    try {
      const primary = screen.getPrimaryDisplay();
      const scale = primary.scaleFactor || 1;
      const width = Math.min(1920, Math.round(primary.size.width * scale));
      const height = Math.min(1080, Math.round(primary.size.height * scale));
      const sources = await desktopCapturer.getSources({
        types: ['screen'],
        thumbnailSize: { width, height },
      });
      if (!sources || sources.length === 0) return null;
      const primarySource =
        sources.find((s) => String(s.display_id) === String(primary.id)) || sources[0];
      return primarySource.thumbnail.toJPEG(85).toString('base64');
    } catch (err) {
      console.error('[PhantomCue] Screen capture failed:', err);
      return null;
    }
  });

  ipcMain.handle('select-resume-file', async () => {
    const result = await dialog.showOpenDialog(mainWindow, {
      title: 'Select Resume (PDF or TXT)',
      filters: [{ name: 'Documents', extensions: ['pdf', 'txt'] }, { name: 'All Files', extensions: ['*'] }],
      properties: ['openFile']
    });

    if (!result.canceled && result.filePaths.length > 0) {
      const filePath = result.filePaths[0];
      const fileName = path.basename(filePath);
      const buffer = fs.readFileSync(filePath);
      return {
        path: filePath,
        name: fileName,
        data: buffer.toString('base64'),
        isPdf: fileName.toLowerCase().endsWith('.pdf')
      };
    }
    return null;
  });

  ipcMain.handle('check-for-updates', async () => {
    return await checkForGitHubUpdate();
  });

  ipcMain.handle('install-update', async (event, { downloadUrl, assetName }) => {
    if (!downloadUrl || !downloadUrl.startsWith('https://')) {
      return { ok: false, error: 'Invalid update URL' };
    }
    try {
      const safeName = path.basename(assetName || 'PhantomCue-Setup.exe').replace(/[^\w.\-]/g, '_');
      const destPath = path.join(os.tmpdir(), safeName);
      await downloadFileWithRedirects(downloadUrl, destPath, (percent) => {
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.webContents.send('update-progress', { percent, status: `Downloading update... ${percent}%` });
        }
      });
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('update-progress', { percent: 100, status: 'Launching installer...' });
      }
      const child = spawn(destPath, [], { detached: true, stdio: 'ignore' });
      child.unref();
      setTimeout(() => app.quit(), 800);
      return { ok: true };
    } catch (err) {
      console.error('[PhantomCue] Update install failed:', err);
      return { ok: false, error: err.message };
    }
  });
}

function compareSemver(a, b) {
  const pa = String(a || '0.0.0').replace(/^v/i, '').split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b || '0.0.0').replace(/^v/i, '').split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < 3; i++) {
    const diff = (pa[i] || 0) - (pb[i] || 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

function fetchGitHubJson(url) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, {
      headers: { 'User-Agent': 'PhantomCue-Updater', Accept: 'application/vnd.github+json' },
      timeout: 8000,
    }, (res) => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
        return resolve(fetchGitHubJson(res.headers.location));
      }
      if (res.statusCode !== 200) {
        return reject(new Error(`GitHub API HTTP ${res.statusCode}`));
      }
      let raw = '';
      res.on('data', (c) => { raw += c; });
      res.on('end', () => {
        try { resolve(JSON.parse(raw)); } catch (e) { reject(e); }
      });
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(new Error('Request timeout')); });
  });
}

function downloadFileWithRedirects(url, destPath, onProgress, hops = 0) {
  if (hops > 6) return Promise.reject(new Error('Too many redirects'));
  return new Promise((resolve, reject) => {
    https.get(url, { headers: { 'User-Agent': 'PhantomCue-Updater' } }, (res) => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
        return resolve(downloadFileWithRedirects(res.headers.location, destPath, onProgress, hops + 1));
      }
      if (res.statusCode !== 200) {
        return reject(new Error(`Download failed HTTP ${res.statusCode}`));
      }
      const total = parseInt(res.headers['content-length'] || '0', 10);
      let downloaded = 0;
      const file = fs.createWriteStream(destPath);
      res.on('data', (chunk) => {
        downloaded += chunk.length;
        if (total > 0 && onProgress) {
          onProgress(Math.min(99, Math.round((downloaded / total) * 100)));
        }
      });
      res.pipe(file);
      file.on('finish', () => file.close(() => resolve(destPath)));
      file.on('error', (err) => {
        try { fs.unlinkSync(destPath); } catch (_) {}
        reject(err);
      });
    }).on('error', reject);
  });
}

async function checkForGitHubUpdate() {
  const currentVersion = app.getVersion();
  try {
    const release = await fetchGitHubJson('https://api.github.com/repos/alfrid420/Phantomcue/releases/latest');
    const latestVersion = String(release.tag_name || '').replace(/^v/i, '');
    const exeAsset = (release.assets || []).find((a) => a.name && a.name.toLowerCase().endsWith('.exe'));
    const hasUpdate = Boolean(latestVersion && exeAsset && compareSemver(latestVersion, currentVersion) > 0);
    const info = {
      hasUpdate,
      currentVersion,
      latestVersion: latestVersion || currentVersion,
      downloadUrl: exeAsset ? exeAsset.browser_download_url : '',
      assetName: exeAsset ? exeAsset.name : 'PhantomCue-Setup.exe',
      releaseUrl: release.html_url || 'https://github.com/alfrid420/Phantomcue/releases/latest',
    };
    if (hasUpdate && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('update-available', info);
    }
    return info;
  } catch (err) {
    console.log('[PhantomCue] GitHub update check skipped:', err.message);
    return { hasUpdate: false, currentVersion, error: err.message };
  }
}

app.whenReady().then(async () => {
  setupAudioAndMediaPermissions();
  setupIPCHandlers();
  await launchPythonBackend();
  createStealthWindow();
  setTimeout(() => { checkForGitHubUpdate(); }, 3500);
  registerGlobalHotkeys();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createStealthWindow();
  });
});

app.on('will-quit', () => {
  if (numpadPollTimer) {
    clearInterval(numpadPollTimer);
    numpadPollTimer = null;
  }
  globalShortcut.unregisterAll();
  if (pythonProcess) {
    try {
      if (process.platform === 'win32' && pythonProcess.pid) {
        execSync(`taskkill /pid ${pythonProcess.pid} /T /F`, { stdio: 'ignore' });
      } else {
        pythonProcess.kill();
      }
    } catch (e) {
      // Ignore if already exited
    }
    pythonProcess = null;
  }
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
