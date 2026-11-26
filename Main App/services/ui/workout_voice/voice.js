/* Workout speech owns its queue; it does not require the floating chatbot. */
const send = (type, data = {}) => parent.postMessage({isStreamlitMessage:true,type,...data}, '*');
let args = {}, enabled = false, speaking = false, queue = [], seen = new Set(), last = null, account = '', active = null, activeId = null;
const status = document.getElementById('status');
const storage = (key, value) => { try { if (value === undefined) return sessionStorage.getItem(key); sessionStorage.setItem(key, value); } catch {} };
function acknowledge(id) {
  seen.add(id); storage('smartfit-workout-seen-' + account, JSON.stringify([...seen].slice(-500)));
  send('streamlit:setComponentValue', {value:{ids:[...seen].slice(-100)}, dataType:'json'});
}
function next() {
  if (!enabled || speaking || !queue.length) return;
  if (!window.speechSynthesis || !window.SpeechSynthesisUtterance) {
    status.textContent = 'Speech is unavailable in this browser. Read the captions or use Audio fallback.';
    return;
  }
  const event = queue.shift(); last = event;
  const utterance = new SpeechSynthesisUtterance(event.text); active = utterance; activeId = event.id; speaking = true;
  utterance.rate = .95;
  utterance.onstart = () => { acknowledge(event.id); status.textContent = 'Speaking: ' + event.text; };
  utterance.onend = () => { if (active !== utterance) return; speaking = false; active = null; status.textContent = 'Spoken coaching enabled.'; next(); };
  utterance.onerror = e => {
    if (active !== utterance) return;
    speaking = false; active = null;
    acknowledge(event.id); // Retry is explicit, never an endless automatic loop.
    status.textContent = 'Audio could not play (' + e.error + '). Press Replay last cue or use Audio fallback.';
  };
  // Chat may courteously stop its current speech; workout playback is independent.
  parent.postMessage({type:'smartfit:claim-voice'}, location.origin);
  setTimeout(() => {
    if (!enabled || active !== utterance) return;
    try { window.speechSynthesis.speak(utterance); }
    catch { utterance.onerror({error:'browser unavailable'}); }
    setTimeout(() => {
      if (active === utterance && !seen.has(event.id)) {
        status.textContent = 'Audio has not started. Press Replay last cue to allow playback, or use Audio fallback.';
      }
    }, 3000);
  }, 60);
}
document.getElementById('enable').onclick = () => {
  enabled = true; storage('smartfit-workout-enabled-' + account, 'yes');
  status.textContent = 'Spoken coaching enabled.';
  if (!queue.length) queue.push({id:'voice-test-' + Date.now(), text:'Spoken coaching is ready. Start your workout when you are ready.'});
  next();
};
document.getElementById('stop').onclick = () => {
  enabled = false; storage('smartfit-workout-enabled-' + account, 'no');
  if (activeId !== null) acknowledge(activeId);
  active = null; speaking = false; window.speechSynthesis?.cancel();
  queue.forEach(e => acknowledge(e.id)); queue = [];
  status.textContent = 'Voice muted. Captions remain available.';
};
document.getElementById('replay').onclick = () => {
  if (!last) return;
  active = null; speaking = false; window.speechSynthesis?.cancel();
  enabled = true; queue.unshift(last); next();
};
window.addEventListener('message', e => {
  if (e.source !== parent) return;
  if (e.origin === location.origin && e.data.type === 'smartfit:stop-voice') {
    if (activeId !== null) acknowledge(activeId);
    active = null; speaking = false; window.speechSynthesis?.cancel();
    queue.forEach(event => acknowledge(event.id)); queue = [];
    status.textContent = 'Workout speech stopped while other audio is in use. Replay is available.';
    return;
  }
  if (e.data.type !== 'streamlit:render') return;
  args = e.data.args;
  if (account !== args.account) {
    active = null; speaking = false; window.speechSynthesis?.cancel(); queue = []; last = null;
    account = args.account;
    enabled = storage('smartfit-workout-enabled-' + account) === 'yes';
    try { seen = new Set(JSON.parse(storage('smartfit-workout-seen-' + account) || '[]')); } catch { seen = new Set(); }
  }
  for (const event of args.events || []) {
    last = event;
    if (seen.has(event.id) || event.delivered_at || (speaking && activeId === event.id) || queue.some(e => e.id === event.id)) continue;
    // Past events aren't replayed after a prolonged disconnection or while muted.
    if (!enabled || Date.now() - Date.parse(event.created_at) > 30000) acknowledge(event.id);
    else queue.push(event);
  }
  document.getElementById('replay').disabled = !last;
  next(); send('streamlit:setFrameHeight', {height:100});
});
window.addEventListener('pagehide', () => { active = null; speaking = false; queue = []; window.speechSynthesis?.cancel(); });
send('streamlit:componentReady', {apiVersion:1}); send('streamlit:setFrameHeight', {height:100});
