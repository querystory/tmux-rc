// Dive's end of the call (openbus/dive.py): a page with nothing on it, holding the WebRTC
// connection video needs. The microphone and the app's picture come in from the daemon; the
// answer's audio goes out over the daemon's own connection to the session, not from here.
globalThis.divePeer = (() => {
  const RATE = 16000, LAG = 0.06, MOST = 0.5; // seconds of mic audio kept in hand, and at most
  const audio = new AudioContext(), out = audio.createMediaStreamDestination(), quiet = audio.createConstantSource();
  quiet.offset.value = 0; quiet.connect(out); quiet.start(); // a track that never stalls between frames
  const canvas = Object.assign(document.createElement("canvas"), { width: WIDTH, height: HEIGHT }), pen = canvas.getContext("2d");
  pen.fillRect(0, 0, 1, 1);
  const [track] = canvas.captureStream(0).getVideoTracks(), call = new RTCPeerConnection();
  const bytes = (data) => Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
  track.contentHint = "text"; // sharp and slow beats smooth: left alone, it halves the picture
  let at = 0;
  setInterval(() => track.requestFrame(), 200); // a still screen is still being watched
  return {
    async offer() {
      call.addTrack(out.stream.getAudioTracks()[0]);
      const { sender } = call.addTransceiver(track, { direction: "sendonly" }), how = sender.getParameters();
      how.degradationPreference = "maintain-resolution";
      for (const e of how.encodings) Object.assign(e, { maxBitrate: 4e6, scaleResolutionDownBy: 1 });
      await sender.setParameters(how);
      call.createDataChannel("oai-events");
      await call.setLocalDescription(await call.createOffer());
      await new Promise((done) => { call.onicegatheringstatechange = () => call.iceGatheringState === "complete" && done(); setTimeout(done, 1000); });
      return call.localDescription.sdp;
    },
    // Once sound and picture really flow: a network can pass the offer and still block them.
    async answer(sdp) {
      await call.setRemoteDescription({ type: "answer", sdp });
      await new Promise((done, failed) => {
        const look = () => { if (call.connectionState === "connected") done(); else if (call.connectionState === "failed") failed(Error("this machine's network blocks the call's sound and picture (WebRTC)")); };
        call.onconnectionstatechange = look; look();
        setTimeout(() => failed(Error("the call's sound and picture did not connect (WebRTC)")), 10000);
      });
    },
    hear(data) {
      const pcm = new Int16Array(bytes(data).buffer), now = audio.currentTime;
      if (at - now > MOST) return; // a flushed backlog: late speech is stale speech
      const buffer = audio.createBuffer(1, pcm.length, RATE), to = buffer.getChannelData(0);
      for (let i = 0; i < pcm.length; i++) to[i] = pcm[i] / 0x8000;
      const source = audio.createBufferSource(); source.buffer = buffer; source.connect(out);
      if (at < now) at = now + LAG;
      source.start(at); at += buffer.duration;
    },
    async see(data) { const image = await createImageBitmap(new Blob([bytes(data)])); pen.drawImage(image, 0, 0, canvas.width, canvas.height); image.close(); track.requestFrame(); return call.connectionState; },
    async sent() { const all = []; (await call.getStats()).forEach((s) => s.type === "outbound-rtp" && all.push([s.kind, s.bytesSent, s.framesSent, s.frameWidth, s.qualityLimitationReason])); return all; },
  };
})();
