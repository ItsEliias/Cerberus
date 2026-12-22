// Runs on the audio thread: hands the page 80 ms of mono microphone audio at a time.
class CerberusWakeTap extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this._size = options.processorOptions.size;
    this._buffer = new Float32Array(this._size);
    this._filled = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const sample of channel) {
      this._buffer[this._filled++] = sample;
      if (this._filled === this._size) {
        this.port.postMessage(this._buffer, [this._buffer.buffer]);
        this._buffer = new Float32Array(this._size);
        this._filled = 0;
      }
    }
    return true;
  }
}

registerProcessor('cerberus-wake-tap', CerberusWakeTap);
