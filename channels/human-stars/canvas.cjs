// Offline Canvas fallback for hosts without Chromium. Reads only the bundled template.
const fs = require("node:fs");
const {createCanvas, Image, GlobalFonts} = require("@napi-rs/canvas");
const path = require("node:path");
const template = fs.readFileSync(path.join(__dirname,"templates","short.html"),"utf8");
if (process.env.CJK_FONT_DIR) GlobalFonts.loadFontsFromDir(process.env.CJK_FONT_DIR);
const surface = createCanvas(1080,1920);
const documentStub = {querySelector:()=>surface, fonts:{ready:Promise.resolve()}};
const script = template.split("<script>")[1].split("</script>")[0];
const {setup,draw} = new Function("document","Image",script+"\nreturn {setup,draw}")(documentStub, Image);

async function main() {
  await setup(JSON.parse(fs.readFileSync(0,"utf8")));
  for (const frame of [0,119,120,239,240,359,360,479]) draw(frame);
  for (let frame=0;frame<480;frame++) {
    draw(frame);
    const bytes = surface.toBuffer("image/jpeg",96);
    if (!process.stdout.write(bytes)) await new Promise(done=>process.stdout.once("drain",done));
  }
}
main().catch(error=>{console.error(error);process.exitCode=1});
