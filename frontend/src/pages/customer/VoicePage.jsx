import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import clsx from "clsx";
import {
  AlertCircle, ArrowLeft, CheckCircle2, Keyboard, Loader2, Mic, MicOff, RotateCcw, Send, Square, Trash2, Wand2,
} from "lucide-react";
import { api, newClientId } from "../../api.js";
import { ErrorNote, PageHeader, Skeleton, Tile } from "../../components/ui.jsx";

// Steps: idle → recording → recorded → transcribing → review → submitting → done   (plus "typing" fallback)
const DRAFT_KEY = "voice-complaint-draft";
const BAND = { urgent: ["Urgent", "bg-senior-soft text-senior-text"], high: ["High", "bg-tier2-soft text-tier2-text"],
  normal: ["Normal", "bg-sunken text-ink-2"], low: ["Low", "bg-sunken text-ink-2"] };
const TONE = { upset: "Upset: we've prioritised it", concerned: "Concerned", calm: "Calm" };
const STATUS = { queued: "Waiting for an agent", in_progress: "An agent is on it", kb_handled: "Answered automatically", resolved: "Resolved" };

function readDraft() {
  try { return JSON.parse(localStorage.getItem(DRAFT_KEY) || "null"); } catch { return null; }
}
function writeDraft(d) {
  try { d ? localStorage.setItem(DRAFT_KEY, JSON.stringify(d)) : localStorage.removeItem(DRAFT_KEY); } catch { /* storage off */ }
}

/** The best recording format this browser supports (Chrome/Edge/Firefox: WebM/Ogg Opus; Safari: MP4). */
function pickMime() {
  if (typeof MediaRecorder === "undefined") return null;
  return ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"].find((m) => MediaRecorder.isTypeSupported(m)) ?? "";
}
const fmt = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

export function VoiceComplaintPage() {
  const [status, setStatus] = useState(null);           // server: is transcription available?
  const [cats, setCats] = useState(null);
  const [step, setStep] = useState("idle");
  const [error, setError] = useState("");
  const [seconds, setSeconds] = useState(0);
  const [level, setLevel] = useState(0);
  const [audioUrl, setAudioUrl] = useState(null);
  const [form, setForm] = useState({ text: "", category: "", subject: "", requestId: "", language: "en", meta: null });
  const [ticket, setTicket] = useState(null);
  const [restored, setRestored] = useState(null);

  const recorder = useRef(null);
  const stream = useRef(null);
  const chunks = useRef([]);
  const blob = useRef(null);
  const timer = useRef(null);
  const meter = useRef(null);
  const abort = useRef(null);
  const supported = typeof window !== "undefined" && !!navigator.mediaDevices?.getUserMedia && pickMime() !== null;
  const maxSeconds = status?.max_seconds ?? 120;

  useEffect(() => {
    api.voiceStatus().then(setStatus).catch(() => setStatus({ available: false }));
    api.categories().then((c) => setCats(c.categories)).catch(() => setCats([]));
    const d = readDraft();
    if (d?.text) setRestored(d);
    return () => cleanup(true);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Keep the reviewed text safe across refreshes and expired sign-ins until the ticket exists.
  useEffect(() => {
    if (step === "review" || step === "typing") writeDraft({ text: form.text, category: form.category, subject: form.subject, requestId: form.requestId });
  }, [form, step]);

  function cleanup(all = false) {
    clearInterval(timer.current);
    cancelAnimationFrame(meter.current?.raf);
    meter.current?.ctx?.close?.().catch(() => {});
    stream.current?.getTracks().forEach((t) => t.stop());
    stream.current = null;
    if (all && audioUrl) URL.revokeObjectURL(audioUrl);
  }

  const start = async () => {
    setError("");
    try {
      stream.current = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (err) {
      setError(err?.name === "NotAllowedError" || err?.name === "SecurityError"
        ? "Microphone access was blocked. Allow the microphone for this site in your browser (the icon left of the address), or type your complaint instead."
        : err?.name === "NotFoundError" ? "No microphone was found. Connect one, or type your complaint instead."
          : "The microphone couldn't be started. You can type your complaint instead.");
      return;
    }
    const mime = pickMime();
    chunks.current = [];
    const rec = new MediaRecorder(stream.current, mime ? { mimeType: mime } : undefined);
    rec.ondataavailable = (e) => e.data.size && chunks.current.push(e.data);
    rec.onstop = () => {
      blob.current = new Blob(chunks.current, { type: rec.mimeType || mime || "audio/webm" });
      if (audioUrl) URL.revokeObjectURL(audioUrl);
      setAudioUrl(URL.createObjectURL(blob.current));
      cleanup();
      setStep("recorded");
    };
    recorder.current = rec;
    rec.start(250);
    setSeconds(0);
    setStep("recording");
    const began = Date.now();
    timer.current = setInterval(() => {
      const s = (Date.now() - began) / 1000;
      setSeconds(s);
      if (s >= maxSeconds) stop();
    }, 200);
    // A small level meter so people can see the microphone is hearing them.
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const src = ctx.createMediaStreamSource(stream.current);
      const an = ctx.createAnalyser();
      an.fftSize = 512;
      src.connect(an);
      const data = new Uint8Array(an.fftSize);
      const tick = () => {
        an.getByteTimeDomainData(data);
        let peak = 0;
        for (const v of data) peak = Math.max(peak, Math.abs(v - 128));
        setLevel(Math.min(1, peak / 64));
        meter.current.raf = requestAnimationFrame(tick);
      };
      meter.current = { ctx, raf: requestAnimationFrame(tick) };
    } catch { /* meter is optional */ }
  };

  const stop = () => {
    clearInterval(timer.current);
    if (recorder.current?.state === "recording") recorder.current.stop();
  };

  const discard = () => {
    if (recorder.current?.state === "recording") { recorder.current.onstop = null; recorder.current.stop(); }
    cleanup();
    if (audioUrl) URL.revokeObjectURL(audioUrl);
    setAudioUrl(null);
    blob.current = null;
    setSeconds(0);
    setError("");
    setStep("idle");
  };

  const transcribe = async () => {
    if (!blob.current) return;
    setError("");
    setStep("transcribing");
    abort.current = new AbortController();
    try {
      const r = await api.transcribe(blob.current, abort.current.signal);
      setForm((f) => ({ ...f, text: r.transcript, language: r.language, requestId: f.requestId || newClientId(),
        meta: { seconds: r.duration_seconds, ms: r.processing_ms, model: r.model } }));
      setStep("review");
    } catch (err) {
      if (err.name === "AbortError") { setStep("recorded"); return; }
      setError(err.message);
      setStep("recorded");          // keep the recording: retry or type instead
    }
  };

  const typeInstead = (text = "") => {
    cleanup();
    setForm((f) => ({ ...f, text: f.text || text, requestId: f.requestId || newClientId() }));
    setError("");
    setStep("typing");
  };

  const submit = async (e) => {
    e.preventDefault();
    if (!form.category) return setError("Please choose what it's about.");
    if (!form.text.trim()) return setError("The complaint text is empty.");
    setError("");
    const back = step;
    setStep("submitting");
    try {
      // The same ticket API as typed tickets. The request id makes a retried submit return the
      // ticket already created instead of a second one.
      const t = await api.submitTicket({ category: form.category, subject: form.subject.trim(), body: form.text.trim(),
        channel: back === "typing" ? "web" : "voice", client_request_id: form.requestId });
      writeDraft(null);
      setTicket(t);
      setStep("done");
    } catch (err) {
      setError(`${err.message}. Your text is kept; press submit again when ready.`);
      setStep(back);
    }
  };

  const recordAnother = () => {
    discard();
    setForm({ text: "", category: "", subject: "", requestId: "", language: "en", meta: null });
    setTicket(null);
  };

  const unavailable = status && !status.available;
  const reviewing = step === "review" || step === "typing" || step === "submitting";

  return (
    <div className="grid gap-4 lg:grid-cols-12 pt-2">
      <PageHeader title="Voice complaint" subtitle="Say what went wrong. We'll turn it into text for you to check, then route it to the right team."
                  back={<Link to="/support" className="text-sm text-ink-3 hover:text-ink inline-flex items-center gap-1"><ArrowLeft className="w-4 h-4" />My tickets</Link>} />

      <div className="lg:col-span-8 grid gap-4 content-start">
        {restored && step === "idle" && (
          <div className="rounded-2xl bg-glacier-soft/60 border border-glacier/30 p-3 text-sm flex flex-wrap items-center gap-2">
            <span className="flex-1">You have an unsent complaint from earlier.</span>
            <button className="btn-ghost !py-1 !text-xs bg-card" onClick={() => {
              setForm((f) => ({ ...f, ...restored, requestId: restored.requestId || newClientId() })); setRestored(null); setStep("typing");
            }}>Continue it</button>
            <button className="btn-ghost !py-1 !text-xs bg-card" onClick={() => { writeDraft(null); setRestored(null); }}>Discard</button>
          </div>
        )}

        {step === "done" && ticket ? (
          <Tile eyebrow="Complaint received" title={`Ticket #${ticket.id}`} icon={CheckCircle2}>
            <dl className="grid sm:grid-cols-2 gap-3 text-sm">
              <div className="rounded-2xl bg-sunken p-3"><dt className="text-xs text-ink-3">Sent to</dt><dd className="font-semibold">{ticket.level_name}</dd></div>
              <div className="rounded-2xl bg-sunken p-3"><dt className="text-xs text-ink-3">Status</dt><dd className="font-semibold">{STATUS[ticket.status] ?? ticket.status}</dd></div>
              <div className="rounded-2xl bg-sunken p-3"><dt className="text-xs text-ink-3">Priority</dt>
                <dd><span className={clsx("chip", BAND[ticket.priority_band]?.[1])}>{BAND[ticket.priority_band]?.[0] ?? ticket.priority_band}</span></dd></div>
              <div className="rounded-2xl bg-sunken p-3"><dt className="text-xs text-ink-3">How we read your message</dt><dd className="font-semibold">{TONE[ticket.tone] ?? ticket.tone}</dd></div>
            </dl>
            <p className="mt-3 text-xs text-ink-3 uppercase tracking-wider font-semibold">What we received</p>
            <p className="mt-1 text-sm whitespace-pre-wrap rounded-2xl border border-line p-3">{ticket.body}</p>
            {ticket.auto_reply && <p className="mt-3 text-sm rounded-2xl bg-auto-soft p-3">{ticket.auto_reply}</p>}
            <div className="mt-4 flex flex-wrap gap-2">
              <Link to={`/support/tickets/${ticket.id}`} className="btn-primary">Open the ticket</Link>
              <button className="btn-ghost" onClick={recordAnother}><Mic className="w-4 h-4" /> Record another</button>
            </div>
          </Tile>
        ) : reviewing ? (
          <form onSubmit={submit}>
            <Tile eyebrow={step === "typing" ? "Type your complaint" : "Check what we heard"} title={step === "typing" ? "Your complaint" : "Edit anything we got wrong"} icon={step === "typing" ? Keyboard : Wand2}>
              <div className="grid gap-3">
                {form.meta && step !== "typing" && (
                  <p className="text-xs text-ink-3">{form.meta.seconds}s of audio · transcribed on our server in {(form.meta.ms / 1000).toFixed(1)}s · your recording was not stored.
                    {form.language !== "en" && " It looks like Hindi or Hinglish: please check the text carefully."}</p>
                )}
                <label className="text-sm font-semibold" htmlFor="voice-text">Complaint</label>
                <textarea id="voice-text" className="field min-h-[160px]" value={form.text} maxLength={5000} required
                          onChange={(e) => setForm({ ...form, text: e.target.value })} />
                <div className="grid sm:grid-cols-2 gap-3">
                  <label className="text-sm font-semibold">What is it about?
                    {!cats ? <Skeleton className="h-10 mt-1.5" /> : (
                      <select className="field mt-1.5" value={form.category} required onChange={(e) => setForm({ ...form, category: e.target.value })}>
                        <option value="">Choose…</option>
                        <optgroup label="General Support">{cats.filter((c) => c.level === "level1").map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}</optgroup>
                        <optgroup label="Technical Support">{cats.filter((c) => c.level === "level2").map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}</optgroup>
                      </select>
                    )}
                  </label>
                  <label className="text-sm font-semibold">Subject <span className="font-normal text-ink-3">(optional)</span>
                    <input className="field mt-1.5" value={form.subject} maxLength={200} onChange={(e) => setForm({ ...form, subject: e.target.value })} />
                  </label>
                </div>
                <div className="flex flex-wrap gap-2 justify-between items-center pt-1">
                  <button type="button" className="btn-ghost" onClick={() => { setStep(audioUrl ? "recorded" : "idle"); }} disabled={step === "submitting"}>
                    <ArrowLeft className="w-4 h-4" /> {audioUrl ? "Back to the recording" : "Record instead"}
                  </button>
                  <button className="btn-primary" disabled={step === "submitting" || !form.text.trim()}>
                    {step === "submitting" ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />} Submit complaint
                  </button>
                </div>
                {error && <ErrorNote>{error}</ErrorNote>}
              </div>
            </Tile>
          </form>
        ) : (
          <Tile eyebrow="Record" title={step === "recording" ? "Listening…" : step === "transcribing" ? "Turning your words into text…" : "Tell us what happened"} icon={Mic}>
            {!status ? <Skeleton className="h-40" /> : !supported || unavailable ? (
              <div className="rounded-2xl bg-sunken p-4 text-sm flex gap-3">
                <MicOff className="w-5 h-5 text-ink-3 shrink-0" aria-hidden />
                <div>
                  <p className="font-semibold">{!supported ? "This browser can't record audio." : "Voice transcription isn't available right now."}</p>
                  <p className="text-ink-2 mt-1">You can type your complaint instead. It's routed exactly the same way.</p>
                  <button className="btn-primary mt-3" onClick={() => typeInstead()}><Keyboard className="w-4 h-4" /> Type it instead</button>
                </div>
              </div>
            ) : (
              <div className="grid gap-4 place-items-center text-center py-2">
                {step === "idle" && (
                  <>
                    <button onClick={start} className="w-24 h-24 rounded-full bg-fjord text-white dark:bg-glacier dark:text-fjord grid place-items-center shadow-lg hover:scale-105 transition focus:outline-none focus:ring-4 focus:ring-glacier/30"
                            aria-label="Start recording">
                      <Mic className="w-10 h-10" aria-hidden />
                    </button>
                    <p className="text-sm text-ink-2 max-w-md">Press to start. Your browser will ask for the microphone. Speak normally for up to {Math.round(maxSeconds / 60)} minutes: what happened, since when, and how it affects you.</p>
                  </>
                )}
                {step === "recording" && (
                  <>
                    <div className="flex items-center gap-3" role="status" aria-live="polite">
                      <span className="w-3 h-3 rounded-full bg-senior animate-pulse" aria-hidden />
                      <span className="text-3xl font-extrabold num">{fmt(seconds)}</span>
                      <span className="text-xs text-ink-3">/ {fmt(maxSeconds)}</span>
                    </div>
                    <div className="w-56 h-2 rounded-full bg-sunken overflow-hidden" aria-hidden>
                      <div className="h-full bg-tier1 transition-[width] duration-75" style={{ width: `${Math.round(level * 100)}%` }} />
                    </div>
                    <div className="flex gap-2">
                      <button className="btn-primary" onClick={stop}><Square className="w-4 h-4" /> Stop</button>
                      <button className="btn-ghost" onClick={discard}><Trash2 className="w-4 h-4" /> Cancel</button>
                    </div>
                  </>
                )}
                {(step === "recorded" || step === "transcribing") && (
                  <>
                    {audioUrl && <audio controls src={audioUrl} className="w-full max-w-md" aria-label="Your recording" />}
                    <p className="text-xs text-ink-3">{fmt(seconds)} recorded · play it back before sending if you like.</p>
                    {step === "transcribing" ? (
                      <div className="flex items-center gap-2 text-sm text-ink-2" role="status">
                        <Loader2 className="w-4 h-4 animate-spin" aria-hidden /> Transcribing on our server, usually 5–20 seconds…
                        <button className="btn-ghost !py-1 !text-xs" onClick={() => abort.current?.abort()}>Cancel</button>
                      </div>
                    ) : (
                      <div className="flex flex-wrap gap-2 justify-center">
                        <button className="btn-primary" onClick={transcribe}><Wand2 className="w-4 h-4" /> {error ? "Try transcribing again" : "Turn into text"}</button>
                        <button className="btn-ghost" onClick={() => { discard(); start(); }}><RotateCcw className="w-4 h-4" /> Record again</button>
                        <button className="btn-ghost" onClick={discard}><Trash2 className="w-4 h-4" /> Discard</button>
                      </div>
                    )}
                  </>
                )}
                {error && (
                  <div role="alert" className="w-full max-w-lg rounded-2xl bg-senior-soft/50 border border-senior/30 p-3 text-sm text-left flex gap-2">
                    <AlertCircle className="w-4 h-4 mt-0.5 text-senior-text shrink-0" aria-hidden />
                    <div className="flex-1">{error}
                      <button className="block mt-2 font-semibold text-glacier-text hover:underline" onClick={() => typeInstead()}>Type it instead</button>
                    </div>
                  </div>
                )}
                {step === "idle" && !error && (
                  <button className="text-sm font-semibold text-glacier-text hover:underline" onClick={() => typeInstead()}>Prefer typing? Write it instead</button>
                )}
              </div>
            )}
          </Tile>
        )}
      </div>

      <div className="lg:col-span-4 grid gap-4 content-start">
        <Tile eyebrow="How it works" icon={Mic}>
          <ol className="text-sm text-ink-2 space-y-2 list-decimal pl-5">
            <li>Record your complaint in the browser.</li>
            <li>Our own server turns it into text. Nothing is sent to outside services, and the recording isn't kept.</li>
            <li>You check and edit the text, then submit.</li>
            <li>It's read for urgency and tone and sent to the right team, just like a typed ticket. Emergencies go straight to an expert.</li>
          </ol>
        </Tile>
      </div>
    </div>
  );
}
