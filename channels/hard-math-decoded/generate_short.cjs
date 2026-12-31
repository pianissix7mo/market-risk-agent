// Local only. Node 20+, @napi-rs/canvas, ffmpeg with libx264.
// node generate_short.cjs catalog.jsonl ID /outside/repo/sample.mp4
const fs = require("node:fs");
const {spawn} = require("node:child_process");
const {once} = require("node:events");
const {createCanvas, GlobalFonts} = require("@napi-rs/canvas");
const {seek, validate} = require("./templates/motion.js");

async function render(input, id, output) {
  if (!output?.endsWith(".mp4")) throw Error("Expected JSONL, ID and output.mp4");
  const rows = fs.readFileSync(input, "utf8").trim().split(/\r?\n/)
    .filter(s => s.trim()).map(s => JSON.parse(s)).filter(r => r.id === id);
  if (rows.length !== 1) throw Error("Expected one matching record");
  const row = rows[0];
  validate(row);
  if (process.env.CJK_FONT_DIR) GlobalFonts.loadFontsFromDir(process.env.CJK_FONT_DIR);
  const canvas = createCanvas(1080, 1920);
  const ctx = canvas.getContext("2d");
  for (const frame of [0, 119, 239, 359, 479]) seek(ctx, row, frame);
  const encoder = spawn("ffmpeg", [
    "-v","error","-n","-f","rawvideo","-pix_fmt","rgba","-s","1080x1920",
    "-r","30","-i","pipe:0","-an","-vf","scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1",
    "-colorspace","bt709","-color_primaries","bt709","-color_trc","bt709",
    "-c:v","libx264","-preset","veryfast","-crf","16","-threads","3","-movflags","+faststart",output
  ], {stdio:["pipe","ignore","inherit"]});
  const finished = once(encoder, "close");
  encoder.stdin.on("error", err => console.error(err.message));
  try {
    for (let f=0; f<480; f++) {
      seek(ctx, row, f);
      if (!encoder.stdin.write(Buffer.from(canvas.data()))) await once(encoder.stdin, "drain");
    }
  } finally {
    encoder.stdin.end();
  }
  if ((await finished)[0] !== 0) throw Error("Encoding failed");
}
if (require.main === module) render(...process.argv.slice(2)).catch(e => {
  console.error(e);
  process.exitCode = 1;
});
