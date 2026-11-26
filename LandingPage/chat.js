/* Anonymous transport for the shared SmartFit chat UI. No account IDs or cookies. */
(() => {
  'use strict';
  const config = window.SMARTFIT_CONFIG || {};
  const safeUrl = value => { try { const url = new URL(value); return ['http:','https:'].includes(url.protocol) ? url.href : null; } catch { return null; } };
  const appUrl = safeUrl(config.appUrl) || 'http://localhost:8501/';
  document.getElementById('cta-button').href = appUrl;
  document.getElementById('sf-signin').href = appUrl;
  let session = null, messages = [], busy = false, status = '', ack = null;
  const render = () => widget.update({authenticated:false,messages,busy,status,send,ack});
  async function send(action) {
    if (action.type === 'clear') {
      session = null; messages = []; status = 'Conversation cleared from this page. Anonymous server memory expires after 30 minutes.';
      document.getElementById('sf-signin').href = appUrl; render(); return;
    }
    if (action.type !== 'message' || busy) return;
    busy = true; ack = action.id; messages.push({role:'user',content:action.message,event_id:action.id});
    status = 'SmartFit is thinking…'; render();
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 18000);
    try {
      const url = safeUrl(config.apiUrl);
      if (!url) throw Error('Assistant URL is not configured.');
      const response = await fetch(url.replace(/\/$/,'') + '/chat', {
        method:'POST',headers:{'Content-Type':'application/json'},credentials:'omit',signal:controller.signal,
        body:JSON.stringify({message:action.message,session})
      });
      const data = await response.json();
      if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Please shorten your message and try again.');
      session = data.session;
      messages.push({role:'assistant',content:data.reply,event_id:crypto.randomUUID()});
      messages = messages.slice(-30); status = data.mode;
      const next = new URL(appUrl);
      // Only these generic intents cross into the app. No anonymous message is imported.
      if (['schedule','progress','workout'].includes(data.intent)) next.searchParams.set('smartfit_action',data.intent);
      document.getElementById('sf-signin').href = next.href;
    } catch(error) {
      status = error.name === 'AbortError' ? 'The assistant timed out. Please try again.' : error.message === 'Failed to fetch' ? 'Assistant unavailable. You can still open SmartFit using Try it live.' : error.message;
    } finally { clearTimeout(timer); busy = false; render(); }
  }
  const widget = window.SmartFitChat(document,{authenticated:false,messages,busy,status,send,ack});
})();
