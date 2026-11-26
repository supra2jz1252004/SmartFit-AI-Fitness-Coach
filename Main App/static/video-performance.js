export default function({parentElement}) {
  // Browser-only diagnostics: never request a camera, record images, or rerun Python.
  if (parentElement.smartfitVideoProbe) return;
  const output = document.createElement('pre');
  output.style.whiteSpace = 'pre-wrap';
  output.textContent = 'Looking for the active video element…';
  parentElement.append(output);
  const watched = new Map();
  let disposed = false;
  const percentile = values => values.length ? [...values].sort((a,b)=>a-b)[Math.floor((values.length-1)*.95)] : null;
  function attach(video) {
    if (watched.has(video) || !video.requestVideoFrameCallback) return;
    const sample = {points:[], late:[], decode:[], handle:null}; watched.set(video,sample);
    const frame = (now, meta) => {
      if (disposed || !video.isConnected) return;
      sample.points.push([now, meta.presentedFrames]);
      sample.late.push(Math.max(0, now - meta.expectedDisplayTime));
      if (Number.isFinite(meta.processingDuration)) sample.decode.push(meta.processingDuration*1000);
      for (const key of ['points','late','decode']) if (sample[key].length > 180) sample[key].shift();
      sample.handle = video.requestVideoFrameCallback(frame);
    };
    sample.handle = video.requestVideoFrameCallback(frame);
  }
  function scan(doc, depth=0) {
    doc.querySelectorAll('video').forEach(attach);
    if (depth > 2) return;
    doc.querySelectorAll('iframe').forEach(frame => {
      try { if (frame.contentDocument) scan(frame.contentDocument, depth+1); } catch {}
    });
  }
  function update() {
    scan(document);
    const rows=[];
    for (const [video,sample] of watched) {
      if (!video.isConnected) { watched.delete(video); continue; }
      const first=sample.points[0], last=sample.points.at(-1);
      const fps=first && last && last[0]>first[0] ? (last[1]-first[1])*1000/(last[0]-first[0]) : null;
      const quality=video.getVideoPlaybackQuality?.();
      rows.push({video:rows.length+1, paused:video.paused,
        presented_fps:fps===null?null:Number(fps.toFixed(2)),
        callback_lateness_p95_ms:percentile(sample.late),
        decode_p95_ms:percentile(sample.decode),
        decoder_dropped_frames:quality?.droppedVideoFrames ?? null,
        physical_camera_to_display_ms:null});
    }
    output.textContent=rows.length ? JSON.stringify(rows,null,2) :
      'Video diagnostics unavailable: start the camera. The browser must support requestVideoFrameCallback and permit same-origin iframe access.';
  }
  const timer=setInterval(update,2000); update();
  parentElement.smartfitVideoProbe=true;
  return () => {
    disposed=true; clearInterval(timer);
    for (const [video,sample] of watched) video.cancelVideoFrameCallback?.(sample.handle);
    delete parentElement.smartfitVideoProbe;
  };
}
