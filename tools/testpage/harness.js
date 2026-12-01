// Drives Recorder with a synthetic beep stream, so no tab capture is needed.
import { Recorder } from '/dev/ext/recorder-core.js';
import { uploadFile } from '/dev/ext/file-upload.js';

const serverInput = document.getElementById('server');
serverInput.value = location.origin;

const recorder = new Recorder({ server: serverInput.value });
window.recorder = recorder;   // handy for an automated browser

let ctx = null, osc = null, gain = null, beepTimer = null, stream = null, beeps = 0, count = 0;

function beep() {
  const t = ctx.currentTime;
  osc.frequency.setValueAtTime(beeps % 4 === 3 ? 880 : 440, t);
  gain.gain.cancelScheduledValues(t);
  gain.gain.setValueAtTime(0.0001, t);
  gain.gain.exponentialRampToValueAtTime(0.4, t + 0.02);
  gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.25);
  beeps += 1;
}

function buildStream() {
  ctx = new AudioContext();
  gain = ctx.createGain();
  gain.gain.value = 0.0001;
  osc = ctx.createOscillator();
  osc.connect(gain);
  const dest = ctx.createMediaStreamDestination();
  gain.connect(dest);
  osc.start();
  beep();
  beepTimer = setInterval(beep, 1000);
  return dest.stream;
}

function teardown() {
  clearInterval(beepTimer);
  beepTimer = null;
  if (stream) stream.getTracks().forEach((t) => t.stop());
  if (ctx) ctx.close();
  ctx = osc = gain = stream = null;
}

document.getElementById('start').addEventListener('click', async () => {
  if (recorder.state().recording) return;
  recorder.setServer(serverInput.value.replace(/\/+$/, ''));
  await ctx?.close?.();
  stream = buildStream();
  count += 1;
  await recorder.start(stream, {
    course: 'Harness course',
    lesson: `Harness lesson ${count}`,
    url: location.href,
    speed: 1,
  });
});

document.getElementById('stop').addEventListener('click', async () => {
  await recorder.stop('stopped');
  teardown();
});

document.getElementById('resume').addEventListener('click', () => {
  recorder.setServer(serverInput.value.replace(/\/+$/, ''));
  recorder.resumePending();
});

const out = document.getElementById('state');
setInterval(() => { out.textContent = JSON.stringify(recorder.state()); }, 500);
out.textContent = JSON.stringify(recorder.state());

// ---- saved files: the real uploadFile against the real dev server ----
const upload = document.getElementById('upload');

window.sendFile = async (file, meta = {}) => {
  const lines = [`sending ${file.name} (${file.size} bytes)`];
  const show = () => { upload.textContent = lines.join('\n'); };
  show();
  try {
    const result = await uploadFile({
      server: serverInput.value.replace(/\/+$/, ''),
      file,
      meta: { course: 'Harness course', section: '', lesson: file.name, teacher: '', speed: 1, ...meta },
      clientId: 'file-' + crypto.randomUUID(),
      onProgress: (fraction, stage) => { lines[1] = `${stage || 'uploading'} ${Math.round(fraction * 100)}%`; show(); },
    });
    lines.push('done ' + JSON.stringify(result));
    show();
    return result;
  } catch (e) {
    lines.push(`failed: ${e.code || 'error'} ${e.message}`);
    show();
    throw e;
  }
};

// A 3 second 16 kHz mono tone as a 16-bit WAV, built here so the page needs no sample file.
function toneWav() {
  const rate = 16000, seconds = 3, samples = rate * seconds;
  const buf = new ArrayBuffer(44 + samples * 2);
  const v = new DataView(buf);
  const text = (at, s) => { for (let i = 0; i < s.length; i++) v.setUint8(at + i, s.charCodeAt(i)); };
  text(0, 'RIFF'); v.setUint32(4, 36 + samples * 2, true); text(8, 'WAVE'); text(12, 'fmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, rate, true);
  v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  text(36, 'data'); v.setUint32(40, samples * 2, true);
  for (let i = 0; i < samples; i++) v.setInt16(44 + i * 2, Math.round(Math.sin(2 * Math.PI * 440 * i / rate) * 12000), true);
  return new File([buf], 'tone.wav', { type: 'audio/wav' });
}

document.getElementById('send-file').addEventListener('click', () => {
  const file = document.getElementById('file').files[0];
  if (file) window.sendFile(file).catch(() => {});
  else upload.textContent = 'choose a file first';
});
document.getElementById('send-tone').addEventListener('click', () => { window.sendFile(toneWav()).catch(() => {}); });
