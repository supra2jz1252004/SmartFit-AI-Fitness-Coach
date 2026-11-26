/* One UI controller for the landing page and Streamlit's authenticated component.
   Text is always rendered through textContent; transport never supplies identity. */
(() => {
  'use strict';
  window.SmartFitChat = function(root, options) {
    if (root._smartfit) { root._smartfit.update(options); return root._smartfit; }
    const $ = id => root.querySelector('#' + id), panel = $('sf-chat'), input = $('sf-input');
    const status = $('sf-status'), toggle = $('sf-chat-toggle');
    let config = options, recognition, lastReply = '', lastSeen = null, busy = false, expanded = false;
    let signature = '', draftSignature = '', handoffChecked = false, pendingEvent = null;
    let pollTimer = null, closeTimer = null, destroyed = false, isOpen = false;
    const diagnostics = {mounts:1, updates:0, polls:0, logRebuilds:0};
    const uiKey = options.uiKey ? 'smartfit-chat-ui:' + options.uiKey : null;
    let savedUI;
    try { savedUI = uiKey && JSON.parse(sessionStorage.getItem(uiKey)); } catch {}
    function saveUI() {
      if (!uiKey) return;
      try { sessionStorage.setItem(uiKey, JSON.stringify({open:isOpen, expanded, speak:$('sf-speak').checked})); } catch {}
    }
    function schedulePoll(force=false) {
      // No idle interval. Only an outstanding action/reply, or opening the panel,
      // requests a server refresh. A response stops the timer once work is done.
      if (!config.poll || destroyed || pollTimer !== null || (!busy && !force)) return;
      pollTimer = setTimeout(() => {
        pollTimer = null;
        if (destroyed) return;
        diagnostics.polls++;
        config.poll();
        schedulePoll();
      }, 750);
    }
    function sendAction(action) {
      if (busy && action.type !== 'message') return;
      if (config.poll) { pendingEvent = action.id; busy = true; schedulePoll(); }
      config.send(action);
    }
    const notices = text => { status.textContent = text; };
    const uuid = () => crypto.randomUUID();
    const stop = () => { recognition?.abort(); window.speechSynthesis?.cancel(); };
    function claimVoice() {
      stop();
      // v1 workout voice frames receive the same stop signal. No data leaves this page.
      document.querySelectorAll('iframe').forEach(frame => frame.contentWindow?.postMessage({type:'smartfit:stop-voice'}, location.origin));
      document.querySelectorAll('audio').forEach(audio => audio.pause());
    }
    const onVoiceClaim = event => {
      if (event.origin === location.origin && event.data?.type === 'smartfit:claim-voice') {
        stop();
        document.querySelectorAll('audio').forEach(audio => audio.pause());
        document.querySelectorAll('iframe').forEach(frame => {
          if (frame.contentWindow !== event.source) frame.contentWindow?.postMessage({type:'smartfit:stop-voice'}, location.origin);
        });
        event.source?.postMessage({type:'smartfit:voice-granted'}, location.origin);
      }
    };
    // Audio playback must stop synthesized speech, but must not pause itself.
    const mediaPlay = event => {
      if (event.target.tagName !== 'AUDIO') return;
      stop();
      document.querySelectorAll('iframe').forEach(frame => frame.contentWindow?.postMessage({type:'smartfit:stop-voice'}, location.origin));
      document.querySelectorAll('audio').forEach(audio => { if (audio !== event.target) audio.pause(); });
    };
    window.addEventListener('message', onVoiceClaim);
    document.addEventListener('play', mediaPlay, true);
    function speak() {
      if (!window.speechSynthesis || !window.SpeechSynthesisUtterance) { notices('Speech playback is unavailable; read the visible response.'); return; }
      claimVoice();
      if (!lastReply) return;
      const speech = new SpeechSynthesisUtterance(lastReply);
      speech.rate = .95;
      speech.onerror = () => notices('Voice playback could not start. Read the response or try Replay.');
      speechSynthesis.speak(speech);
    }
    function open(value, focus=true) {
      isOpen = Boolean(value);
      if (closeTimer !== null) { clearTimeout(closeTimer); closeTimer = null; }
      if (isOpen) {
        panel.hidden = false;
        panel.classList.toggle('sf-visible', true);
      } else {
        stop();
        panel.classList.toggle('sf-visible', false);
        const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
        if (reduced || !focus) panel.hidden = true;
        else closeTimer = setTimeout(() => { if (!isOpen) panel.hidden = true; closeTimer = null; }, 220);
      }
      panel.inert = !isOpen;
      panel.setAttribute('aria-hidden', String(!isOpen));
      toggle.setAttribute('aria-expanded', String(isOpen));
      saveUI();
      if (isOpen) schedulePoll(true);
      if (focus) (isOpen ? input : toggle).focus();
    }
    function resize(value) {
      expanded = value;
      panel.classList.toggle('sf-expanded', value);
      $('sf-expand').textContent = value ? 'Restore' : 'Expand';
      $('sf-expand').setAttribute('aria-pressed', String(value));
      saveUI();
    }
    toggle.onclick = () => open(!isOpen);
    $('sf-close').onclick = () => open(false);
    $('sf-expand').onclick = () => resize(!expanded);
    panel.addEventListener('keydown', e => { if (e.key === 'Escape') open(false); });
    $('sf-replay').onclick = speak;
    $('sf-stop').onclick = () => { claimVoice(); notices('Voice stopped.'); };
    $('sf-clear').onclick = () => { if (busy) return; claimVoice(); lastReply = ''; sendAction({type:'clear',id:uuid()}); };
    $('sf-speak').onchange = saveUI;
    $('sf-mic').onclick = () => {
      claimVoice();
      const R = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!R) { notices('Voice input is unavailable in this browser. Please type instead.'); input.focus(); return; }
      recognition = new R(); recognition.lang = 'en-US'; recognition.interimResults = false;
      recognition.onstart = () => notices('Listening…');
      recognition.onresult = e => { input.value = e.results[0][0].transcript.slice(0, input.maxLength); notices('Review the transcript, then Send.'); input.focus(); };
      recognition.onerror = e => { notices('Microphone unavailable (' + e.error + '). Typing still works.'); input.focus(); };
      recognition.onend = () => { if (status.textContent === 'Listening…') notices('Listening stopped. You can type instead.'); };
      try { recognition.start(); } catch { notices('Could not start the microphone. Please type instead.'); }
    };
    $('sf-form').onsubmit = event => {
      event.preventDefault();
      const message = input.value.trim();
      if (!message || busy) return;
      input.value = ''; busy = true; $('sf-send').disabled = true;
      notices('SmartFit is thinking…'); $('sf-loading').hidden = false;
      pendingEvent = uuid();
      sendAction({type:'message',id:pendingEvent,message});
    };
    function quick(text) {
      const button = document.createElement('button'); button.type = 'button'; button.textContent = text;
      button.onclick = () => { input.value = text; input.focus(); };
      return button;
    }
    ['Plan my workout','Analyze my progress','Correct my form'].forEach(text => $('sf-quick').append(quick(text)));
    function inline(parent, text) {
      const pattern = /(\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\(([^\s)]+)\))/g;
      let start = 0, match;
      const plain = value => { const span = document.createElement('span'); span.textContent = value; parent.append(span); };
      while ((match = pattern.exec(text))) {
        plain(text.slice(start, match.index));
        let node;
        if (match[2]) { node = document.createElement('strong'); node.textContent = match[2]; }
        else if (match[3]) { node = document.createElement('code'); node.textContent = match[3]; }
        else {
          let safe = false;
          try { const url = new URL(match[5]); safe = ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password; } catch {}
          node = document.createElement(safe ? 'a' : 'span'); node.textContent = match[4];
          if (safe) { node.setAttribute('href', match[5]); node.setAttribute('target', '_blank'); node.setAttribute('rel', 'noopener noreferrer'); }
        }
        parent.append(node); start = pattern.lastIndex;
      }
      plain(text.slice(start));
    }
    function renderMarkdown(parent, text) {
      let list = null, listKind = '';
      for (const line of text.split('\n')) {
        const heading = /^(#{1,6})\s+(.+)$/.exec(line);
        const bullet = /^\s*(?:([-*])|\d+\.)\s+(.+)$/.exec(line);
        if (bullet) {
          const kind = bullet[1] ? 'ul' : 'ol';
          if (!list || listKind !== kind) { list = document.createElement(kind); parent.append(list); listKind = kind; }
          const li = document.createElement('li'); inline(li, bullet[2]); list.append(li);
        } else {
          list = null; listKind = '';
          if (!line.trim()) continue;
          const node = document.createElement(heading ? 'h' + Math.min(6, heading[1].length + 2) : 'p');
          inline(node, heading ? heading[2] : line); parent.append(node);
        }
      }
    }
    function update(next) {
      diagnostics.updates++;
      config = next;
      const messages = config.messages || [];
      if (config.authenticated && !messages.length) { $('sf-chat-log').setAttribute('aria-label', "Hi! I'm your SmartFit AI Coach. Ask about workouts, progress, technique, schedules, and goals."); }
      if (pendingEvent && config.ack === pendingEvent) pendingEvent = null;
      busy = Boolean(config.busy || pendingEvent);
      $('sf-send').disabled = busy; $('sf-clear').disabled = busy; $('sf-loading').hidden = !busy;
      $('sf-mode').hidden = !config.authenticated;
      $('sf-mode').textContent = (config.mode || 'Personal coach') + ' · your saved evidence · schedules need confirmation';
      $('sf-guest').hidden = Boolean(config.authenticated);
      input.maxLength = config.authenticated ? 2000 : 1000;
      input.placeholder = config.authenticated ? 'Ask your coach…' : 'Ask about SmartFit…';
      panel.classList.toggle('sf-personal', Boolean(config.authenticated));
      toggle.classList.toggle('sf-personal', Boolean(config.authenticated));
      panel.setAttribute('aria-label', 'SmartFit ' + (config.authenticated ? 'personal' : 'public') + ' assistant');
      saveUI();
      const current = JSON.stringify(messages);
      if (current !== signature) {
        const log = $('sf-chat-log'), atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
        signature = current; log.replaceChildren();
        diagnostics.logRebuilds++;
        if (!messages.length && config.authenticated) {
          const welcome = document.createElement('p'); welcome.className = 'sf-welcome';
          welcome.textContent = "Hi! I'm your SmartFit AI Coach. I can help with your workouts, progress, exercise technique, schedules, and fitness goals.";
          log.append(welcome);
        }
        messages.slice(-100).forEach(row => {
          const node = document.createElement('div');
          node.className = row.role === 'user' ? 'sf-user' : 'sf-assistant';
          const label = document.createElement('strong'); label.textContent = row.role === 'user' ? 'You' : 'SmartFit';
          node.append(label); renderMarkdown(node, String(row.content));
          log.append(node);
        });
        if (atBottom) log.scrollTop = log.scrollHeight;
      }
      const last = [...messages].reverse().find(row => row.role === 'assistant');
      lastReply = last?.content || '';
      $('sf-replay').disabled = !lastReply;
      const eventId = last?.event_id || '';
      // Existing restored history is never auto-spoken. Each new event is consumed once.
      if (lastSeen !== null && eventId && eventId !== lastSeen && $('sf-speak').checked && isOpen) speak();
      lastSeen = eventId;
      const drafts = config.drafts || [], draftKey = JSON.stringify(drafts);
      if (draftKey !== draftSignature) {
        draftSignature = draftKey; $('sf-drafts').replaceChildren();
        drafts.forEach(draft => {
          const card = document.createElement('section'); card.className = 'sf-draft';
          const title = document.createElement('strong'); title.textContent = (draft.edit ? 'Proposed change: ' : 'Draft: ') + draft.title;
          const details = document.createElement('p'); details.textContent = draft.summary;
          const confirm = document.createElement('button'); confirm.type = 'button'; confirm.textContent = draft.kind === 'workout' ? 'Approve workout' : draft.review_schedule ? 'Review in Schedule' : 'Confirm schedule';
          confirm.onclick = () => { confirm.disabled = true; sendAction({type:'confirm',id:uuid(),proposal_id:draft.id,revision:draft.revision}); };
          const reject = document.createElement('button'); reject.type = 'button'; reject.textContent = 'Discard';
          reject.onclick = () => { reject.disabled = true; sendAction({type:'reject',id:uuid(),proposal_id:draft.id}); };
          card.append(title,details,confirm,reject);
          if (draft.kind === 'workout') {
            const edit = document.createElement('button'); edit.type = 'button'; edit.textContent = 'Edit in Workout';
            edit.onclick = () => sendAction({type:'edit',id:uuid(),proposal_id:draft.id,revision:draft.revision});
            card.append(edit);
          }
          $('sf-drafts').append(card);
        });
      }
      if (!handoffChecked && config.authenticated) {
        handoffChecked = true;
        let handoff = config.intent || '';
        try {
          const saved = JSON.parse(sessionStorage.getItem('smartfit-guest-action') || 'null');
          if (!handoff && saved && Date.now() - saved.at < 1800000 && Date.now() >= saved.at) handoff = config.handoffs?.[saved.action] || '';
          sessionStorage.removeItem('smartfit-guest-action');
        } catch {}
        if (handoff && input.value === '') { input.value = handoff; notices('Review this general request before sending. Guest conversation history was not imported.'); }
      }
      if (config.status) notices(config.status);
      else if (busy) notices('SmartFit is using your coaching tools…');
      if (busy) schedulePoll();
      else if (pollTimer !== null) { clearTimeout(pollTimer); pollTimer = null; }
    }
    function destroy() {
      saveUI(); destroyed = true;
      if (pollTimer !== null) clearTimeout(pollTimer);
      if (closeTimer !== null) clearTimeout(closeTimer);
      stop(); window.removeEventListener('message', onVoiceClaim); document.removeEventListener('play',mediaPlay,true);
      delete root._smartfit;
    }
    if (savedUI) {
      $('sf-speak').checked = Boolean(savedUI.speak);
      open(Boolean(savedUI.open), false); resize(Boolean(savedUI.expanded));
    }
    else open(false, false);
    root._smartfit = {update,destroy,open,diagnostics}; update(options); return root._smartfit;
  };
})();
