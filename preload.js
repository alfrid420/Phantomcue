/**
 * PhantomCue - Preload Script
 * Secure IPC bridge exposing window controls, stealth API, file pickers, and copilot hooks
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('phantomCue', {
  // Window & Stealth Controls
  setClickThrough: (enabled) => ipcRenderer.send('set-click-through', enabled),
  setOpacity: (val) => ipcRenderer.send('set-opacity', val),
  hideWindow: () => ipcRenderer.send('hide-window'),
  closeWindow: () => ipcRenderer.send('close-window'),
  reapplyStealth: () => ipcRenderer.invoke('reapply-stealth'),
  
  // File dialog to browse resume PDF
  selectResumeFile: () => ipcRenderer.invoke('select-resume-file'),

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
  }
});
