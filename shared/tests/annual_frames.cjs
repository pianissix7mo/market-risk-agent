// Synthetic fixtures only. Exercise the same safe-area checks as production.
const {createCanvas, Image} = require("@napi-rs/canvas");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const frames = [0,119,120,239,240,359,360,479];
function motion(channel,row) {
  const m = require("../../channels/"+channel+"/templates/motion.js");
  m.validate(row);
  const context = createCanvas(1080,1920).getContext("2d");
  const styles = Array.isArray(m.STYLES) && m.STYLES.length ? m.STYLES : [undefined];
  for (const style of styles) {
    const styled = style ? {...row, style} : row;
    for (const f of frames) m.seek(context,styled,f);
  }
}
async function html(channel,row,media) {
  const canvas = createCanvas(1080,1920);
  const src = fs.readFileSync("channels/"+channel+"/templates/short.html","utf8")
    .split("<script>")[1].split("</script>")[0];
  const {setup, draw, STYLES} = new Function("document","Image",src+";return {setup,draw,STYLES:typeof STYLES!=='undefined'?STYLES:[undefined]}")(
    {querySelector:()=>canvas, fonts:{ready:Promise.resolve()}}, Image);
  const styles = Array.isArray(STYLES) && STYLES.length ? STYLES : [undefined];
  for (const style of styles) {
    await setup([style ? {...row, style} : row, media]);
    for (const f of frames) draw(f);
    assert.equal(canvas.getContext("2d").getImageData(0,0,1,1).data[3],255);
  }
}

async function test() {
  motion("careers-future", {
    subject:"虚拟职业", official_title:"Synthetic testing occupation with an unusually long display name",
    soc:"00-0000", hook:"示例", editorial_angle:"测试", data:{
      country:"US",currency:"USD",wage_year:2025,projection_years:[2025,2035],
      typical_entry_education:"Bachelor's degree",on_the_job_training:"None",
      median_annual_wage_usd:10000,employment_2025:100,employment_2035:120,
      net_change_jobs:20,net_change_pct:20,annual_average_openings:10
    }
  });
  motion("hard-math-decoded", {
    auditedCard:true,visual:{scene:"synthetic"},question:"One plus one?",answer:"2",
    screens:["Question","Think","Answer","Why"].map((stage,i)=>({
      stage,seconds:4,text:["One plus one?","Count","2","One pair"][i]
    }))
  });
  const screens=Array.from({length:4},()=>({text:"测试",visual:{short_label:"标签"}}));
  await html("human-stars",{
    screens,name_zh:"示例",name_original:"Test",birth_year:1900,field:"样例",region_context:"测试",
    portrait:{artist:"synthetic ".repeat(20),license:"test"}
  },createCanvas(300,400).toBuffer("image/jpeg").toString("base64"));
  await html("civilization-history",{
    screens,era:"示例",category:"类别",region:"测试",visual:{
      labels:["测试"],credit:"Test",mode:"basemap_plus_original",
      map:{bbox_w_s_e_n:[0,0,10,10],points:[{lon:6,lat:5,label:"测试超长地图定位标签"}]}
    }
  },{features:[]});
}
test().catch(e=>{console.error(e);process.exitCode=1;});
