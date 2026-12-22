# Private wake word

By default, Cerberus waits for "Hey Cerberus" with your browser's speech
service. In Chrome that sends microphone audio to Google the whole time it waits.

**Private Wake** in the status bar listens on your own computer instead. No
audio leaves it until the phrase is heard.

1. Click **Private Wake: OFF** and allow the microphone.
2. When it shows **SAY "HEY JARVIS"**, say it.

Good to know:

- The phrase is "Hey Jarvis", because that ready-made model needs no account.
- What you say *after* the phrase still goes through your browser's speech
  service, as before. Only the waiting is private.
- Browsers keep audio off until you use the page, so after a reload it may ask
  for a click first.
- If the microphone or the model fails, Cerberus stops listening and says so. It
  never switches back to the browser's speech service by itself.
- Words that rhyme can set it off: "Hey Travis" often does. The model's makers
  measured 0.5 to 2.5 false alarms an hour in constant conversation, at a looser
  setting than the one Cerberus uses.
- It needs HTTPS or `localhost`, like any page that uses the microphone.

## Optional: make it "Hey Cerberus"

You can train your own model with
[livekit-wakeword](https://github.com/livekit/livekit-wakeword). You need an
Apple silicon Mac or an NVIDIA GPU, and your own LiveKit Cloud account, which
generates the training speech. Check its usage limits and prices first. Their
guide reports about an hour on an M4 Pro.

```bash
uv tool install --python 3.13 "livekit-wakeword[tflite]"
livekit-wakeword setup --wakeword "hey cerberus" --eval
livekit-wakeword train --wakeword "hey cerberus" --type standard
livekit-wakeword eval --wakeword "hey cerberus"
```

Put the finished `hey_cerberus.onnx` in `data/wakeword/` and reload the page.
The file name is the phrase, and it replaces "Hey Jarvis". To go back, take the
file out.
