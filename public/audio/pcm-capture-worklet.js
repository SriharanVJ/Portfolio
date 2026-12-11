// PCM capture AudioWorklet processor.
//
// Replaces the deprecated ScriptProcessorNode in Chatbot.tsx. Runs on the
// audio render thread: taps the (mono) mic stream, resamples it to the target
// rate (16 kHz) with linear interpolation — stream-position-accurate across
// render blocks, so no drift accumulates — and emits fixed-size signed PCM16
// chunks over the node port. The binary WebSocket contract (16 kHz PCM16 mono)
// is unchanged; the main thread just forwards each chunk to the socket.
//
// Output frame size defaults to 640 samples = 40 ms at 16 kHz (Murf
// recommends 20-100 ms frames; 40 ms roughly halves partial latency vs the
// old 256 ms ScriptProcessor frames without multiplying WS overhead).

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const o = (options && options.processorOptions) || {};
    this.targetRate = o.targetRate || 16000;
    this.frameSamples = o.frameSamples || 640;
    // `sampleRate` is a global: the AudioContext's rate. Ratio > 1 when the
    // context runs at 48 kHz (downsample), < 1 when it honored the 16 kHz
    // request (upsample from a device-native rate).
    this.ratio = sampleRate / this.targetRate;
    // Absolute stream bookkeeping (continuity across render blocks)
    this.srcPos = 0;   // absolute source position of the next output sample
    this.srcTotal = 0; // total source samples received so far
    this.prev = 0;     // last source sample of the previous block
    this.out = new Int16Array(this.frameSamples);
    this.fill = 0;
    // Scratch buffer [prev, ...block]; render blocks are 128 frames, grow if a
    // host ever delivers larger blocks
    this.work = new Float32Array(129);
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0 || !input[0]) return true;
    const ch = input[0];
    if (ch.length === 0) return true;

    // Scratch = [prev, ...ch]; prev sits at absolute index (srcTotal - 1)
    if (this.work.length < ch.length + 1) {
      this.work = new Float32Array(ch.length + 1);
    }
    this.work[0] = this.prev;
    this.work.set(ch, 1);
    // Last usable scratch index for interpolation (need s1 = work[i0 + 1])
    const lastIdx = ch.length;

    for (;;) {
      const pos = this.srcPos - (this.srcTotal - 1);
      const i0 = Math.floor(pos);
      if (i0 < 0 || i0 + 1 > lastIdx) break; // need more source samples
      const frac = pos - i0;
      const s0 = this.work[i0];
      const s1 = this.work[i0 + 1];
      let s = s0 + frac * (s1 - s0);
      // Float32 -> signed PCM16 (same scaling as the old ScriptProcessor path)
      if (s > 1) s = 1;
      else if (s < -1) s = -1;
      this.out[this.fill++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.fill === this.frameSamples) {
        // postMessage copies `slice`'s fresh buffer; transfer it (zero-copy)
        const frame = this.out.slice();
        this.port.postMessage(frame, [frame.buffer]);
        this.fill = 0;
      }
      this.srcPos += this.ratio;
    }

    this.prev = ch[ch.length - 1];
    this.srcTotal += ch.length;
    return true;
  }
}

registerProcessor('pcm-capture', PcmCaptureProcessor);
