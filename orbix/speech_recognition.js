(() => {
  const active = new Map();
  const prepared = new Map();
  const observations = new Map();
  const nativeErrors = new Set([
    'no-speech', 'aborted', 'audio-capture', 'network', 'not-allowed',
    'service-not-allowed', 'bad-grammar', 'language-not-supported',
  ]);
  const languages = new Set(['en-IN', 'hi-IN', 'mr-IN']);
  let nextId = 0;

  function discardPrepared(inputId) {
    const state = prepared.get(inputId);
    if (!state) return;
    state.input.removeEventListener('input', state.onEdit);
    prepared.delete(inputId);
  }

  function finish(state, result) {
    if (active.get(state.inputId) !== state) return;
    active.delete(state.inputId);
    clearTimeout(state.timer);
    state.input.removeEventListener('input', state.onEdit);
    state.observer.disconnect();
    state.resolve(result);
  }

  function cancel(state, reason) {
    if (active.get(state.inputId) !== state) return;
    finish(state, {supported: true, error: reason});
    state.recognition.abort();
  }

  window.orbixSpeech = {
    prepare(inputId) {
      if (active.has(inputId) || prepared.has(inputId)) return;
      const input = document.querySelector(`textarea#c${inputId}`);
      if (!input) return;
      const state = {input, initial: input.value, edited: false, token: ++nextId};
      state.onEdit = () => { state.edited = true; };
      input.addEventListener('input', state.onEdit);
      prepared.set(inputId, state);
      return state.token;
    },
    start(inputId, language, token) {
      if (arguments.length >= 3 && (!prepared.has(inputId) || prepared.get(inputId).token !== token))
        return Promise.resolve({supported: true, error: 'stopped'});
      if (active.has(inputId)) return Promise.resolve({supported: true, error: 'already_active'});
      const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
      const observation = {
        supported: Boolean(Speech), secure_context: window.isSecureContext === true,
        language: languages.has(language) ? language : 'other',
        started: false, ended: false, native_error: null, transcript_received: false,
      };
      observations.set(inputId, observation);
      if (!Speech) {
        discardPrepared(inputId);
        return Promise.resolve({supported: false});
      }
      const input = document.querySelector(`textarea#c${inputId}`);
      if (!input) {
        discardPrepared(inputId);
        return Promise.resolve({supported: true, error: 'input_unavailable'});
      }
      const prior = prepared.get(inputId);
      discardPrepared(inputId);
      let recognition;
      try { recognition = new Speech(); }
      catch (_) { return Promise.resolve({supported: true, error: 'start_failed'}); }
      recognition.lang = language;
      recognition.interimResults = false;
      recognition.maxAlternatives = 1;
      return new Promise(resolve => {
        const state = {
          inputId, input, recognition, resolve, id: ++nextId,
          initial: prior ? prior.initial : input.value, edited: prior ? prior.edited : false,
          timer: null, observer: null, finishing: false,
        };
        state.onEdit = () => { state.edited = true; };
        input.addEventListener('input', state.onEdit);
        state.observer = new MutationObserver(() => {
          if (!input.isConnected) cancel(state, 'stopped');
        });
        state.observer.observe(document.documentElement, {childList: true, subtree: true});
        active.set(inputId, state);
        recognition.onstart = () => {
          if (observations.get(inputId) === observation) observation.started = true;
        };
        recognition.onresult = event => {
          if (active.get(inputId) !== state) return;
          const item = event.results && event.results[0] && event.results[0][0];
          const transcript = item ? item.transcript : '';
          observation.transcript_received = typeof transcript === 'string' && Boolean(transcript.trim());
          if (state.edited || input.value !== state.initial) {
            finish(state, {supported: true, error: 'edited'});
          } else if (typeof transcript === 'string' && transcript.trim()) {
            const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
            setter.call(input, transcript);
            input.dispatchEvent(new Event('input', {bubbles: true}));
            finish(state, {supported: true, transcript});
          } else {
            finish(state, {supported: true, error: 'no_speech'});
          }
          if (!state.finishing) recognition.stop();
        };
        recognition.onerror = event => {
          if (active.get(inputId) !== state) return;
          const error = nativeErrors.has(event.error) ? event.error : 'other';
          observation.native_error = error;
          finish(state, {supported: true, error});
        };
        recognition.onend = () => {
          if (observations.get(inputId) === observation) observation.ended = true;
          finish(state, {supported: true, error: 'no_speech'});
        };
        try {
          recognition.start();
          state.timer = setTimeout(() => cancel(state, 'timeout'), 15000);
        } catch (error) {
          finish(state, {supported: true, error: 'start_failed'});
        }
      });
    },
    async diagnostics(inputId) {
      const observation = observations.get(inputId);
      let permission = 'unavailable';
      try {
        if (navigator.permissions && navigator.permissions.query) {
          const result = await navigator.permissions.query({name: 'microphone'});
          if (['granted', 'denied', 'prompt'].includes(result.state)) permission = result.state;
        }
      } catch (_) {}
      return {
        ...(observation || {
          supported: Boolean(window.SpeechRecognition || window.webkitSpeechRecognition),
          secure_context: window.isSecureContext === true, language: 'other',
          started: false, ended: false, native_error: null, transcript_received: false,
        }),
        permission,
      };
    },
    stop(inputId) {
      discardPrepared(inputId);
      const state = active.get(inputId);
      if (state) cancel(state, 'stopped');
      observations.delete(inputId);
    },
    finish(inputId) {
      const state = active.get(inputId);
      if (state) {
        state.finishing = true;
        try { state.recognition.stop(); }
        catch (_) { cancel(state, 'start_failed'); }
      }
      else discardPrepared(inputId);
    },
    stopAll() {
      for (const inputId of prepared.keys()) discardPrepared(inputId);
      for (const state of active.values()) cancel(state, 'stopped');
      observations.clear();
    },
  };
  window.addEventListener('pagehide', () => {
    for (const state of active.values()) cancel(state, 'stopped');
    for (const inputId of prepared.keys()) discardPrepared(inputId);
    observations.clear();
  });
})();
