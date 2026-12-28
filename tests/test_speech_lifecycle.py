import shutil
import subprocess
from pathlib import Path

import pytest


def test_speech_recognition_callback_lifecycle():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the browser callback harness")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const listeners = {};
class Input {
  constructor() { this._value = ''; this.isConnected = true; this.listeners = new Set(); }
  get value() { return this._value; }
  set value(value) { this._value = value; }
  addEventListener(name, fn) { this.listeners.add(fn); }
  removeEventListener(name, fn) { this.listeners.delete(fn); }
  dispatchEvent() { for (const fn of this.listeners) fn(); }
}
global.HTMLTextAreaElement = Input;
global.Event = class { constructor(type) { this.type = type; } };
global.MutationObserver = class { constructor(fn) { this.fn = fn; } observe() {} disconnect() {} };
const input = new Input();
global.document = {querySelector: () => input, documentElement: {}};
const recognizers = [];
class Recognition {
  constructor() { recognizers.push(this); }
  start() {}
  stop() {}
  abort() { this.aborted = true; }
  result(text) { this.onresult({results: [[{transcript: text}]]}); }
}
global.window = {
  SpeechRecognition: Recognition,
  isSecureContext: true,
  addEventListener: (name, fn) => { listeners[name] = fn; },
};
Object.defineProperty(global, 'navigator', {
  configurable: true, value: {permissions: {query: async () => ({state: 'granted'})}},
});
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
(async () => {
  const first = window.orbixSpeech.start(1, 'en-IN');
  assert.equal((await window.orbixSpeech.start(1, 'en-IN')).error, 'already_active');
  assert.equal(recognizers.length, 1);
  window.orbixSpeech.stop(1);
  assert.equal((await first).error, 'stopped');
  assert.equal(recognizers[0].aborted, true);
  const second = window.orbixSpeech.start(1, 'en-IN');
  recognizers[1].onstart();
  recognizers[1].result('  newer exact text  ');
  assert.equal((await second).transcript, '  newer exact text  ');
  recognizers[1].onend();
  const info = await window.orbixSpeech.diagnostics(1);
  assert.equal(info.supported, true);
  assert.equal(info.secure_context, true);
  assert.equal(info.permission, 'granted');
  assert.equal(info.language, 'en-IN');
  assert.equal(info.started, true);
  assert.equal(info.ended, true);
  assert.equal(info.transcript_received, true);
  assert.equal(JSON.stringify(info).includes('newer exact text'), false);
  recognizers[0].result('stale result');
  assert.equal(input.value, '  newer exact text  ');
  const third = window.orbixSpeech.start(1, 'en-IN');
  recognizers[1].onend();
  assert.equal((await window.orbixSpeech.diagnostics(1)).ended, false);
  input.value = 'manual edit';
  input.dispatchEvent(new Event('input'));
  recognizers[2].result('late result');
  assert.equal((await third).error, 'edited');
  assert.equal(input.value, 'manual edit');
  const fourth = window.orbixSpeech.start(1, 'en-IN');
  listeners.pagehide();
  assert.equal((await fourth).error, 'stopped');
  recognizers[3].result('after navigation');
  assert.equal(input.value, 'manual edit');
  const denied = window.orbixSpeech.start(1, 'en-IN');
  recognizers[4].onerror({error: 'not-allowed'});
  assert.equal((await denied).error, 'not-allowed');
  assert.equal((await window.orbixSpeech.diagnostics(1)).native_error, 'not-allowed');
  navigator.permissions.query = async () => ({state: 'denied'});
  assert.equal((await window.orbixSpeech.diagnostics(1)).permission, 'denied');
  const silent = window.orbixSpeech.start(1, 'en-IN');
  recognizers[5].onend();
  assert.equal((await silent).error, 'no_speech');
  const empty = window.orbixSpeech.start(1, 'en-IN');
  recognizers[6].result('  ');
  assert.equal((await empty).error, 'no_speech');
  window.orbixSpeech.prepare(1);
  input.value = 'edited before start';
  input.dispatchEvent(new Event('input'));
  const delayed = window.orbixSpeech.start(1, 'en-IN');
  recognizers[7].result('late after click');
  assert.equal((await delayed).error, 'edited');
  assert.equal(input.value, 'edited before start');
  const cancelledToken = window.orbixSpeech.prepare(1);
  window.orbixSpeech.stop(1);
  const currentToken = window.orbixSpeech.prepare(1);
  assert.notEqual(cancelledToken, currentToken);
  assert.equal((await window.orbixSpeech.start(1, 'en-IN', cancelledToken)).error, 'stopped');
  const prepared = window.orbixSpeech.start(1, 'en-IN', currentToken);
  recognizers[8].result('current conversation');
  assert.equal((await prepared).transcript, 'current conversation');
  const finishToken = window.orbixSpeech.prepare(1);
  const finishing = window.orbixSpeech.start(1, 'en-IN', finishToken);
  window.orbixSpeech.finish(1);
  assert.notEqual(recognizers[9].aborted, true);
  recognizers[9].result('final after stop');
  assert.equal((await finishing).transcript, 'final after stop');
  window.orbixSpeech.prepare(1);
  window.orbixSpeech.stopAll();
  assert.equal((await window.orbixSpeech.start(1, 'en-IN', currentToken)).error, 'stopped');
  delete window.SpeechRecognition;
  window.isSecureContext = false;
  navigator.permissions.query = async () => { throw new Error('private data'); };
  assert.equal((await window.orbixSpeech.start(1, 'en-IN')).supported, false);
  const unsupported = await window.orbixSpeech.diagnostics(1);
  assert.equal(unsupported.supported, false);
  assert.equal(unsupported.secure_context, false);
  assert.equal(unsupported.permission, 'unavailable');
  window.SpeechRecognition = Recognition;
  const invalid = window.orbixSpeech.start(1, 'private language');
  recognizers[10].onerror({error: 'private error text'});
  assert.equal((await invalid).error, 'other');
  const sanitized = await window.orbixSpeech.diagnostics(1);
  assert.equal(sanitized.native_error, 'other');
  assert.equal(sanitized.language, 'other');
  assert.equal(JSON.stringify(sanitized).includes('private'), false);
  window.SpeechRecognition = class { constructor() { throw new Error('private'); } };
  assert.equal((await window.orbixSpeech.start(1, 'en-IN')).error, 'start_failed');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", script, str(Path(__file__).resolve().parents[1] / "orbix" / "speech_recognition.js")],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_speech_diagnostics_display_does_not_echo_untrusted_values():
    from orbix.scoped_voice_ui import _speech_diagnostics_text

    text = _speech_diagnostics_text({
        "permission": "private transcript",
        "language": "private transcript",
        "native_error": "private transcript",
        "started": "private transcript",
    })
    assert "private transcript" not in text
    assert "Start observed: unknown" in text
    assert "Microphone permission: unavailable" in text
