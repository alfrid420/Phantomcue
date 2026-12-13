/**
 * PhantomCue - AudioWorklet Processor
 * Converts native browser audio (44.1kHz / 48kHz Float32)
 * to 16,000Hz 16-bit signed Linear PCM mono chunks for Deepgram
 */

class DownsamplerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetSampleRate = 16000;
    this.buffer = [];
    this.ratio = sampleRate / this.targetSampleRate;
  }

  process(inputs, outputs, parameters) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) {
      return true;
    }

    // Mixdown to mono if stereo/multichannel
    const channel0 = input[0];
    const channel1 = input.length > 1 ? input[1] : null;
    const inputLength = channel0.length;

    // Resample down to 16kHz using linear interpolation
    let outputLength = Math.floor(inputLength / this.ratio);
    let pcm16 = new Int16Array(outputLength);

    for (let i = 0; i < outputLength; i++) {
      let srcIndex = i * this.ratio;
      let i0 = Math.floor(srcIndex);
      let i1 = Math.min(i0 + 1, inputLength - 1);
      let frac = srcIndex - i0;

      // Sample channel 0
      let s0 = channel0[i0] + frac * (channel0[i1] - channel0[i0]);
      
      // If stereo, average channels
      if (channel1) {
        let s1 = channel1[i0] + frac * (channel1[i1] - channel1[i0]);
        s0 = (s0 + s1) * 0.5;
      }

      // Clamp between -1.0 and 1.0
      let sample = Math.max(-1.0, Math.min(1.0, s0));

      // Convert to 16-bit signed integer
      pcm16[i] = sample < 0 ? sample * 0x8000 : sample * 0x7FFF;
    }

    // Send the Int16 buffer back to renderer thread
    this.port.postMessage(pcm16.buffer, [pcm16.buffer]);

    return true;
  }
}

registerProcessor('downsampler-processor', DownsamplerProcessor);
