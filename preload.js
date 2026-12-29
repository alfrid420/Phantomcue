/**
 * PhantomCue - Preload Script
 * Secure IPC bridge exposing window controls, stealth API, file pickers, and copilot hooks
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('phantomCue', {
  // Window & Stealth Controls
  setClickThrough: (enabled) => ipcRenderer.send('set-click-through', enabled),
  toggleClickThrough: () => ipcRenderer.send('toggle-click-through'),
  setOpacity: (val) => ipcRenderer.send('set-opacity', val),
  hideWindow: () => ipcRenderer.send('hide-window'),
  closeWindow: () => ipcRenderer.send('close-window'),
  reapplyStealth: () => ipcRenderer.invoke('reapply-stealth'),
  
  // File dialog to browse resume PDF
  selectResumeFile: () => ipcRenderer.invoke('select-resume-file'),

  // Capture whole screen (stealth overlay is excluded by SetWindowDisplayAffinity)
  captureScreen: () => ipcRenderer.invoke('capture-screen'),

  // Event listener from main process
  onStatusUpdate: (callback) => {
    const handler = (event, data) => callback(data);
    ipcRenderer.on('status-update', handler);
    return () => ipcRenderer.removeListener('status-update', handler);
  },

  // Submit current captured question via Shift+Windows+A / Alt+Shift+A / Ctrl+Enter
  onSubmitCurrentQuestion: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('submit-current-question', handler);
    return () => ipcRenderer.removeListener('submit-current-question', handler);
  },

  // Clear ONLY the live question box via Numpad '.' (numdec) / Alt+Shift+D
  onClearQuestionBox: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('clear-question-box', handler);
    return () => ipcRenderer.removeListener('clear-question-box', handler);
  },

  // Capture screen & solve coding/theoretical question via Numpad 9 / Alt+Shift+S
  onSolveScreen: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('solve-screen', handler);
    return () => ipcRenderer.removeListener('solve-screen', handler);
  },

  // Mute / Unmute audio capture via Numpad '+'
  onToggleMicMute: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('toggle-mic-mute', handler);
    return () => ipcRenderer.removeListener('toggle-mic-mute', handler);
  },

  // In-app GitHub auto-updater
  checkForUpdates: () => ipcRenderer.invoke('check-for-updates'),
  installUpdate: (downloadUrl, assetName) => ipcRenderer.invoke('install-update', { downloadUrl, assetName }),
  onUpdateAvailable: (callback) => {
    const handler = (event, info) => callback(info);
    ipcRenderer.on('update-available', handler);
    return () => ipcRenderer.removeListener('update-available', handler);
  },
  onUpdateProgress: (callback) => {
    const handler = (event, data) => callback(data);
    ipcRenderer.on('update-progress', handler);
    return () => ipcRenderer.removeListener('update-progress', handler);
  }
});
