// Scene adapters are deliberately opt-in. Never substitute an unrelated sketch.
// Use the same canvas program from short.html and the offline encoder.
const scenes = {
  "Three doors, lock left, fade one loser":["doors","2/3",/three doors.*host always opens another empty door.*Switch/],
  "Overlay two concentric pizzas":["pizza","4 times",/pizza doubles in diameter.*area/],
  "Swap racers 2 and 3":["race","Second",/pass the runner in second.*Nobody else moves up/],
  "Color two diagonals on dice grid":["dice","7",/two fair independent dice.*7 or 8/],
  "Fan out eight coin rows":["coins","3/8",/three independent fair coins.*exactly two heads/]
};
function validate(row) {
  const adapter=scenes[row.visual.scene];
  if((!adapter && row.auditedCard !== true) || !row.question || !row.answer || !row.visual.scene ||
    (adapter && (adapter[1]!==row.answer || !adapter[2].test(row.question))) ||
    row.screens.map(x=>x.stage).join()!=="Question,Think,Answer,Why" ||
    row.screens.some(x=>x.seconds!==4 || !x.text.trim()) ||
    row.screens[2].text!==row.answer)
    throw Error("Needs a matching, reviewed visual adapter");
  return adapter?.[0] ?? "card";
}
const dark="#150e36", violet="#5730ed", purple="#331aa1", gold="#ffdf47",
      mint="#55ffce", pink="#ff7aaf", white="#fffcf5", tau=Math.PI*2;
const smooth=x=>.5-.5*Math.cos(Math.PI*Math.max(0,Math.min(1,x)));
function seek(c,row,frame) {
  const stage=Math.floor(frame/120), t=(frame%120)/30;
  const key=scenes[row.visual.scene]?.[0] ?? "card", reveal=stage>=2;
  const accents=[white,pink,gold,mint], accent=accents[stage];
  function box(x,y,w,h,r,fill,border=0,edge=dark) {
    c.beginPath(); c.roundRect(x,y,w,h,r); c.fillStyle=fill; c.fill();
    if(border){c.strokeStyle=edge;c.lineWidth=border;c.stroke();}
  }
  function dot(x,y,r,color,stroke=0) {
    c.beginPath();c.arc(x,y,r,0,tau);c.fillStyle=color;c.fill();
    if(stroke){c.lineWidth=stroke;c.strokeStyle=dark;c.stroke();}
  }
  function line(x,y,u,v,w,color) {
    c.lineCap="round";c.beginPath();c.moveTo(x,y);c.lineTo(u,v);
    c.strokeStyle=color;c.lineWidth=w;c.stroke();
  }
  function label(str,x,y,size,color=white,width=805,font="Inter",weight=900) {
    c.textAlign="center";c.textBaseline="middle";
    while(size>=26) {
      c.font=weight+' '+size+'px "'+font+'",sans-serif';
      if(c.measureText(str).width<=width) break;
      size--;
    }
    const half=c.measureText(str).width/2;
    if(size<26 || x-half<30 || x+half>(y+size*.6>880?900:1024) ||
      y-size*.6<90 || y+size*.6>1580) throw Error("Unsafe label "+str);
    c.fillStyle=color;c.fillText(str,x,y);
  }
  function paragraph(str) {
    for(let size=83;size>=37;size--) {
      c.font="900 "+size+"px Inter,sans-serif";
      const lines=[""];
      for(const w of str.split(" ")) {
        const result=(lines.at(-1)+" "+w).trim();
        if(c.measureText(result).width>820) lines.push(w);
        else lines[lines.length-1]=result;
      }
      if(lines.length<=5 && lines.length*size*1.13<287) {
        lines.forEach((l,i)=>label(l,480,426+(i-(lines.length-1)/2)*size*1.13,size,white,820));
        return;
      }
    }
    throw Error("Question too long");
  }
  function star(x,y,r,color) {
    c.beginPath();
    for(let i=0;i<10;i++){
      const a=i*tau/10-Math.PI/2, b=i%2?r*.49:r;
      c.lineTo(x+b*Math.cos(a),y+b*Math.sin(a));
    }
    c.closePath(); c.fillStyle=color;c.fill();c.lineWidth=7;c.strokeStyle=dark;c.stroke();
  }
  function doors() {
    if(stage===3) {
      label("PRIZE IN",246,713,37,mint);
      label("SWITCHING",647,713,37,mint);
      for(let i=0;i<3;i++) {
        const y=831+i*147, col=i?mint:pink;
        box(94,y-54,770,115,31,dark);
        star(165,y,39,gold);
        label("ABC"[i],305,y,59,white);
        line(407,y,508,y,8,white);
        line(488,y-20,508,y,8,white);line(488,y+20,508,y,8,white);
        label(i?"WIN":"LOSE",666,y,55,col);
      }
      return "Your first pick was A";
    }
    for(let i=0;i<3;i++){
      const x=221+i*258, chosen=!i, opened=stage>0&&i===2;
      const col=chosen?gold:i===1?mint:pink;
      box(x-112,719,226,399,19,dark);
      box(x-111,698,222,398,18,white,9);
      box(x-91,721,182,368,6,dark);
      if(opened) label("EMPTY",x,910,35,white,174);
      const w=176*(opened?(stage===2?0:1-smooth(t/.78)):1);
      if(w>1){
        c.save();c.translate(x+88,0);c.scale(w/176,1);c.translate(-x-88,0);
        box(x-88,728,176,353,4,col);
        box(x-68,749,136,155,5,col,5);
        box(x-68,974,136,82,5,col,5);
        label("ABC"[i],x,826,89,dark);
        dot(x-56,937,15,white,6);c.restore();
      }
      if(chosen) label(stage?"PICK":"YOU",x,1190+6*Math.sin(5*t),41,gold);
      if(i===1 && stage) label("SWITCH",x,1190,38,mint);
    }
    if(stage===2) {
      // An example opening does not imply a conditional host tie-breaking rule.
      line(240,654,469,654,10,mint);
      line(439,628,469,654,10,mint);line(439,680,469,654,10,mint);
    }
    return ["Choose door A","Stay or switch?","Overall switch win rate"][stage];
  }
  function pizza() {
    const x=479,y=922, r=stage?266:133*(1+smooth((t-.75)/1.65));
    dot(x,y+19,r+6,dark);dot(x,y,r,"#f7943d",10);
    dot(x,y,r*.873,"#d94729");dot(x,y,r*.824,gold);
    c.save();c.translate(x,y);c.rotate(.12*Math.sin(t*1.6));
    for(let i=0;i<8;i++) {
      c.rotate(tau/8);
      dot(r*.58,r*.26,r*.126,"#f04a3f",4);
      dot(r*.56,r*.23,r*.027,"#ffaea0");
      dot(r*.39,r*.08,r*.04,"#499b57");
      if(i%2) dot(r*.226,r*.095,r*.089,"#f04a3f",3);
      line(0,0,r*.86,0,4,"#b85a27");
    }
    c.restore();
    if(stage===3) {
      line(x,y,x+r,y,10,dark);
      dot(x,y,11,dark);
      for(let j=0;j<2;j++){
        const u=x+66+j*133;
        box(u-36,y-34,72,68,17,dark);label("r",u,y,45,white);
      }
      line(x+133,y-19,x+133,y+19,8,dark);
    } else if(stage===1 || stage===0) {
      c.setLineDash([14,10]);c.beginPath();c.arc(x,y,133,0,tau);
      c.strokeStyle=dark;c.lineWidth=7;c.stroke();c.setLineDash([]);
      line(x-r,y,x+r,y,9,dark);
      for(let k of [-1,1]) line(x+r*k,y-22,x+r*k,y+22,9,dark);
      box(x-90,y-41,180,82,22,dark);
      label(r===266?"2d":r===133?"d":"× 2",x,y,51,white);
    } else {
      for(let i=0;i<4;i++) {
        const a=tau*(i+.5)/4, u=x+151*Math.cos(a),v=y+151*Math.sin(a);
        dot(u,v,45,dark);label(String(i+1),u,v,53,gold);
      }
      line(x-r,y,x+r,y,11,dark);line(x,y-r,x,y+r,11,dark);
    }
    return ["Watch the diameter","Compare the areas","Each quarter = 1 original","π(2r)² = 4πr²"][stage];
  }
  function race() {
    const progress=stage===0?smooth((t-1.15)/2.05):1;
    for(let i=0;i<3;i++) {
      const y=744+177*i, x=[735,538-174*progress,364+174*progress][i];
      const col=[mint,pink,gold][i], gait=Math.sin(t*13+i);
      box(79,y-76,795,154,68,purple,4,"#987eff");
      for(let j=0;j<7;j++) {
        const u=108+(j*100+700-Math.floor(t*138)%700)%700;
        line(u,y,u+37,y,6,"#8061ef");
      }
      for(let k of [-1,1]) {
        line(x,y+18,x+k*gait*38,y+52,17,dark);
        line(x+k*gait*38,y+52,x+k*gait*38+18,y+52,15,white);
      }
      box(x-59,y-59,118,98,40,col,8);
      for(let k of [5,33]) {dot(x+k,y-20,12,white);dot(x+k+4,y-20,6,dark);}
      line(x+9,y+8,x+28,y+8,5,dark);
      for(let k of [0,1,2]) line(x-79,y-k*16,x-102-k*13,y-k*16,7,col);
      label(i===0?"1st":i===2?"YOU":reveal?"3rd":progress===0?"2nd":"",167,y,39,col,130);
    }
    return ["You pass pink","Who is still ahead?","Only mint is ahead","1st stays in front"][stage];
  }
  function die(x,y,n,size,color) {
    box(x-size/2,y-size/2,size,size,size*.18,color,size*.05);
    const dots=[[-1,-1],[1,1],[1,-1],[-1,1],[-1,0],[1,0]];
    if(n%2) dot(x,y,size*.09,dark);
    dots.slice(0,n-(n%2)).forEach(([u,v])=>dot(x+u*size*.26,y+v*size*.26,size*.09,dark));
  }
  function dice() {
    if(!reveal) {
      for(let i=0;i<2;i++) die(315+330*i,924+12*Math.sin(t*5+i),1+(Math.floor(t*4)+3*i)%6,259,i?pink:mint);
      return "7 vs 8";
    }
    for(let i=1;i<=6;i++){
      die(211+79*i,665,i,64,white);die(211,665+79*i,i,64,white);
      for(let j=1;j<=6;j++) {
        const sum=i+j;
        box(178+i*79,632+j*79,66,66,14,sum===7?gold:sum===8?pink:purple);
        if([7,8].includes(sum)) label(String(sum),211+i*79,665+j*79,39,dark);
      }
    }
    return "7 → 6 ways     8 → 5 ways";
  }
  function coins() {
    for(let i=0;i<(reveal?8:1);i++) {
      const bits=i.toString(2).padStart(3,"0"), win=bits.split("1").length===3;
      const y=reveal?735+130*(i%4):924;
      if(reveal && win) box(104+400*Math.floor(i/4),y-55,354,110,55,mint);
      for(let j=0;j<3;j++){
        const x=reveal?179+400*Math.floor(i/4)+j*102:230+250*j;
        const heads=reveal?bits[j]==="1":Math.sin(t*6+j)>0;
        dot(x,y,reveal?43:105,heads?gold:pink,7);
        label(heads?"H":"T",x,y,reveal?44:100,dark);
      }
    }
    return reveal?"3 of 8 equally likely":"H = heads    T = tails";
  }
  box(0,0,1080,1920,0,violet);
  // Halftone and sweeping rings extend into the player overlay.
  for(let j=0;j<43;j++) for(let i=0;i<25;i++) dot(16+45*i,22+45*j,3,"#7555ff");
  for(let i=0;i<12;i++) {
    c.beginPath();c.ellipse(600,2024,840+i*42,300+i*17,-.22,0,tau);
    c.strokeStyle="#765bff";c.lineWidth=4;c.stroke();
  }
  box(70,112,67,67,18,gold,6);label("?",103,145,49,dark);
  label("HARD MATH DECODED",407,146,44,white,502);
  const screen=row.screens[stage];
  label(screen.stage.toUpperCase(),480,234,39,accent,680,"DM Mono",500);
  if(stage===2) {
    const size=171+16*smooth(t/.42);
    label(row.answer,480,441,size,dark,824);
    label(row.answer,480,425,size,gold,824);
  } else paragraph(screen.text);
  // Unmapped audited scenes use neutral timing and typography, never a speculative diagram.
  function card() {
    const remaining = 1 - t/4;
    for(let i=0;i<32;i++) {
      const angle=tau*i/32-Math.PI/2;
      const x=Math.cos(angle), y=Math.sin(angle);
      line(480+x*247,920+y*247,480+x*274,920+y*274,15,
        i/32<remaining ? accent : purple);
    }
    dot(480,920,213,dark,8);
    label(["?",String(Math.ceil(4-t)),"=","∴"][stage],480,917,210,accent,340);
    return [row.type || "Puzzle","Time to think","The answer","The reasoning"][stage];
  }
  const hint=({doors,pizza,race,dice,coins,card})[key]();
  box(77,1304,808,126,63,dark);
  label(hint,481,1367,52,accent,752);
  for(let i=0;i<4;i++) {
    box(85+i*203,1512,182,15,7,purple);
    if(i<=stage) box(85+i*203,1512,i===stage?182*(frame%120+1)/120:182,15,7,accent);
  }
}
if(typeof module!=="undefined") module.exports={validate,seek};
