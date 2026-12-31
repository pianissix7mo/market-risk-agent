const test = require("node:test");
const assert = require("node:assert/strict");
const {validate,seek} = require("../templates/motion.js");
const {createCanvas} = require("@napi-rs/canvas");
const faces=[1,2,3,4,5,6];
const totals=faces.flatMap(a=>faces.map(b=>a+b));
const wins=[0,1,2].filter(prize=>prize!==0).length;
const heads=Array.from({length:8},(_,i)=>i.toString(2)).filter(s=>s.split("1").length===3).length;
const cases=[
  ["Three doors, lock left, fade one loser","three doors. The host always opens another empty door. Switch?",wins+"/3"],
  ["Overlay two concentric pizzas","A pizza doubles in diameter. New area?",(2**2)+" times"],
  ["Swap racers 2 and 3","You pass the runner in second. Nobody else moves up.","Second"],
  ["Color two diagonals on dice grid","Add two fair independent dice. 7 or 8?",
    String([7,8].sort((a,b)=>totals.filter(t=>t===b).length-totals.filter(t=>t===a).length)[0])],
  ["Fan out eight coin rows","Toss three independent fair coins. Get exactly two heads?",heads+"/8"]
];
for(const [scene,question,answer] of cases) test(scene,()=>{
  const explanation="Test reasoning";
  const row={id:"TEST-000",visual:{scene},question,answer,explanation,
    screens:["Question","Think","Answer","Why"].map((stage,i)=>({
      stage,seconds:4,text:[question,"Think",answer,explanation][i]
    }))};
  validate(row);
  assert.throws(()=>validate({...row,visual:{scene:"unknown"}}));
  assert.throws(()=>validate({...row,answer:"wrong"}));
  const cv=createCanvas(1080,1920), c=cv.getContext("2d");
  for(const f of [0,119,120,139,239,240,359,360,479]) seek(c,row,f);
  const end=Buffer.from(cv.data());
  seek(c,row,0);
  assert.notDeepEqual(cv.data(),end);
  seek(c,row,479);
  assert.deepEqual(cv.data(),end);
});
