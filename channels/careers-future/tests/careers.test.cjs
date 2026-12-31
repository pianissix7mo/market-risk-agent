const test = require("node:test");
const assert = require("node:assert/strict");
const {validate,seek} = require("../templates/motion.js");
const {createCanvas,GlobalFonts} = require("@napi-rs/canvas");
if(process.env.CJK_FONT_DIR) GlobalFonts.loadFontsFromDir(process.env.CJK_FONT_DIR);
const row = {
  id:"TEST-000", subject:"测试岗位", official_title:"Example occupation",
  editorial_angle:"示例分析",hook:"有多少岗位？", soc:"00-0000",
  data:{country:"US",currency:"USD",wage_year:2025,projection_years:[2025,2035],
    employment_2025:2000,employment_2035:1500,net_change_pct:-25,net_change_jobs:-500,
    annual_average_openings:10,median_annual_wage_usd:55000,
    typical_entry_education:"Bachelor's degree",on_the_job_training:"None"}
};
test("reject mismatched scope and missing numbers",()=>{
  for(const patch of [{country:"CA"},{currency:"CAD"},{wage_year:2024},
    {projection_years:[2024,2034]},{median_annual_wage_usd:null}])
    assert.throws(()=>validate({...row,data:{...row.data,...patch}}));
});
test("four screens, signed growth and zero-based relative bar lengths",()=>{
  validate(row);
  const c=createCanvas(1080,1920).getContext("2d");
  const strings=[],bars=[];
  const tracked=new Proxy(c,{set(obj,k,v){ obj[k]=v; return true; },get(obj,k) {
    if(k==="fillText") return s=>strings.push(s);
    if(k==="fillRect") return (x,y,w,h)=>{if(h===72) bars.push(w);};
    const v=obj[k];return typeof v==="function"?v.bind(obj):v;
  }});
  for(const f of [0,119,120,239,359,360,479]) seek(tracked,row,f);
  assert.deepEqual(bars,[826,826,826,619.5]);
  for(const str of ["$55,000","-25.0%","十年预计净减约 500 个岗位","学士学位"])
    assert.ok(strings.includes(str));
});
