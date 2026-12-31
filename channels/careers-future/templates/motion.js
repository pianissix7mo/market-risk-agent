// Fonts: Noto Sans CJK SC, Inter, DM Mono. CJK_FONT_DIR can point to standalone OTFs.
const education = {
  "Bachelor's degree":"学士学位", "Master's degree":"硕士学位",
  "Doctoral or professional degree":"博士或专业学位", "Associate's degree":"副学士学位",
  "High school diploma or equivalent":"高中或同等学历", "Some college, no degree":"大学肄业或修过部分课程",
  "Postsecondary nondegree award":"高中后非学位资格",
  "No formal educational credential":"无正式学历要求"
};
const training = {
  "None":"通常无在岗培训", "Long-term on-the-job training":"长期在岗培训",
  "Short-term on-the-job training":"短期在岗培训", "Moderate-term on-the-job training":"中期在岗培训",
  "Internship/residency":"实习或住院医师培训", "Apprenticeship":"学徒培训"
};
function validate(row) {
  const d = row.data;
  if (d.country !== "US" || d.currency !== "USD" || d.wage_year !== 2025 ||
      d.projection_years.join() !== "2025,2035" || !education[d.typical_entry_education] ||
      !training[d.on_the_job_training] || !row.subject || !row.editorial_angle ||
      ![d.employment_2025,d.employment_2035,d.net_change_jobs,d.net_change_pct,
        d.annual_average_openings,d.median_annual_wage_usd].every(Number.isFinite) ||
      d.employment_2025 <= 0 || d.employment_2035 < 0 || d.median_annual_wage_usd <= 0)
    throw Error("Unsupported BLS record");
}
const ink="#111418", paper="#f3f3eb", red="#ff4925", tau=2*Math.PI;
const fmt = v => Math.round(v).toLocaleString("en-US");
const ease = t => 1-Math.pow(1-Math.min(1,Math.max(t,0)),4);
function seek(c,row,frame) {
  const s=Math.floor(frame/120), t=(frame%120)/30, p=ease(t/1.05), d=row.data;
  const fg=s===1?paper:ink, bg=s===1?ink:paper;
  const boxes=[];
  function rect(x,y,w,h,color) { c.fillStyle=color; c.fillRect(x,y,w,h); }
  function line(x,y,u,v,w,color=ink) {
    c.beginPath(); c.moveTo(x,y); c.lineTo(u,v);
    c.lineWidth=w; c.strokeStyle=color; c.stroke();
  }
  function disc(x,y,r,color) {
    c.beginPath(); c.arc(x,y,r,0,tau); c.fillStyle=color; c.fill();
  }
  function type(str,x,y,size,w,color=fg,font="Noto Sans CJK SC",weight=700) {
    let width;
    do {
      c.font=weight+' '+size+'px "'+font+'",sans-serif';
      width=c.measureText(str).width;
      if(width<=w) break;
    } while(--size>=25);
    const l=x, r=x+width, a=y-size*.58, b=y+size*.58;
    if(size<25 || l<30 || r>(b>880?900:1030) || a<90 || b>1580 ||
       boxes.some(q=>l<q.r && r>q.l && a<q.b && b>q.a)) throw Error("Unsafe text "+str);
    boxes.push({l,r,a,b});
    c.fillStyle=color; c.textBaseline="middle"; c.fillText(str,x,y);
  }
  function mono(str,x,y,w=820,color=fg,size=32) {
    type(str,x,y,size,w,color,"DM Mono",500);
  }
  function art() {
    c.save(); c.translate(483,879);
    disc(0,0,303+10*p,red);
    for(let i=0;i<72;i++) {
      c.rotate(tau/72); rect(0,330,2,i%6?11:28,ink);
    }
    if(row.soc==="49-9081") {
      // Tapered tower and three swept blades.
      c.beginPath(); c.moveTo(-9,-10); c.lineTo(-32,359); c.lineTo(32,359);
      c.lineTo(9,-10); c.fillStyle=ink; c.fill();
      line(4,10,15,355,6,paper);
      c.translate(0,-15); c.rotate(.2+t*.38);
      for(let i=0;i<3;i++) {
        c.rotate(tau/3);
        c.beginPath(); c.moveTo(-9,0); c.lineTo(-33,-93);
        c.quadraticCurveTo(-18,-228,20,-368); c.lineTo(15,-90); c.lineTo(10,0);
        c.fillStyle=ink; c.fill();
        for(let j=0;j<3;j++) line(-23+j*9,-93,16,-332+j*44,3,paper);
      }
      disc(0,0,39,ink); disc(0,0,24,paper); disc(0,0,12,ink);
    } else if(row.soc==="49-3091") {
      c.rotate(t*.29);
      disc(0,0,305,ink); disc(0,0,273,paper); disc(0,0,264,ink); disc(0,0,253,red);
      for(let i=0;i<36;i++) {
        c.rotate(tau/36); line(i%2?44:-44,0,0,255,4);
        rect(-4,245,8,12,ink); rect(-8,284,16,4,paper);
      }
      for(let i=0;i<18;i++) {c.rotate(tau/18); rect(-9,72,18,24,ink);}
      disc(0,0,83,ink); disc(0,0,57,paper); disc(0,0,44,ink); disc(0,0,18,red);
    } else {
      // Sculptural wire mesh for analytical occupations. No quantitative axes.
      const point=(x,z)=>[17*(x-z),8*(x+z)-135*Math.cos(.22*x+t)*Math.sin(.27*z+t*.4)];
      for(let z=-10;z<=10;z++) for(let x=-10;x<=10;x++) {
        const a=point(x,z);
        if(x<10) line(...a,...point(x+1,z),4);
        if(z<10) line(...a,...point(x,z+1),4);
        if(!(x%3||z%3)) {disc(...a,10,ink);disc(...a,5,paper);}
      }
    }
    c.restore();
  }
  rect(0,0,1080,1920,bg);
  // Bleed ornament below the captions, never carries data.
  for(let i=0;i<54;i++) line(i*24-180,1940,i*24+90,1660,3,s===1?"#303236":"#deded7");
  rect(65,116,19,52,red); rect(91,116,9,52,red);
  type("专业与未来",122,140,42,292);
  mono("CAREER INDEX",654,141,244);
  rect(65,201,833,4,fg);
  rect(65,201,833*(frame+1)/480,6,red);
  if(s===0) {
    type(row.subject,60,326+14*(1-p),126,840);
    const title=row.official_title.toUpperCase();
    if(title.length<=52) mono(title,68,471,825,ink,37);
    else {
      c.font='500 25px "DM Mono",sans-serif';
      const scores=Array.from(title,(_,i)=>Math.max(c.measureText(title.slice(0,i)).width,
        c.measureText(title.slice(i+1)).width)+(title[i]===" "?0:10000));
      const split=scores.indexOf(Math.min(...scores));
      mono(title.slice(0,split),68,442,825,ink,28);
      mono(title.slice(split+1),68,481,825,ink,28);
    }
    art();
    type(row.hook,65,1350,59,830);
  } else {
    type(row.subject,65,289,58,590);
    mono(["","PAY","JOBS","ENTRY"][s],786,293,110);
    if(s===1) {
      type("美国年薪中位数",65,467,76,826);
      mono(d.wage_year+"    /    USD",69,566,820,red,41);
      type("$"+fmt(d.median_annual_wage_usd*p),57,750,192,840,paper,"Inter",900);
      c.save(); c.translate(476,1120); c.transform(1,-.21,.60,.52,0,0);
      for(let i=0;i<8;i++) {
        const y=-85-i*19*p+Math.sin(t*2+i*.3)*7;
        rect(-304,y,608,350,ink); rect(-300,y+5,600,339,i===7?red:paper);
        if(i!==7) continue;
        rect(-281,y+22,562,302,ink); rect(-275,y+28,550,290,red);
        for(let j=0;j<36;j++) {
          c.beginPath(); c.ellipse(0,y+173,239,78,j*.026-.45,0,tau);
          c.strokeStyle=ink;c.lineWidth=2;c.stroke();
        }
        disc(0,y+173,100,ink);
        c.fillStyle=paper;c.font="900 155px Inter";c.fillText("$",-50,y+170);
      }
      c.restore();
      type("单位为美元，非入职起薪",65,1410,42,830);
    } else if(s===2) {
      type("美国岗位总数",65,439,61,810);
      mono("2025 — 2035   /   BLS",69,532,830);
      type((d.net_change_pct>0?"+":"")+d.net_change_pct.toFixed(1)+"%",55,709,191,840,ink,"Inter",900);
      const jobs=[d.employment_2025,d.employment_2035];
      jobs.forEach((v,i)=>{
        const y=919+i*211;
        type(i?"2035 年预测":"2025 年",67,y,39,330);
        type(fmt(v)+" 个",435,y,48,458);
        rect(66,y+54,826,72,"#dadbd4");
        rect(66,y+54,826*v/Math.max(...jobs)*ease((t-i*.22)/1.2),72,i?red:ink);
      });
      const n=d.net_change_jobs;
      type("十年预计"+(n<0?"净减":"净增")+"约 "+fmt(Math.abs(n))+" 个岗位",65,1372,54,830);
    } else {
      rect(0,390,1080,330,red);
      type("典型入门学历",65,475,43,800);
      type(education[d.typical_entry_education],62,603+28*(1-p),100,831);
      type("入职培训",65,829,40,250);
      type(training[d.on_the_job_training],65,936,72,830);
      rect(65,1029,830,3,ink);
      type("2025–2035 年均职位空缺",65,1107,41,820);
      type("约 "+fmt(d.annual_average_openings)+" 个",65,1214,75,827);
      const note=row.editorial_angle;
      if(note.length<=30) type(note,65,1372,49,825);
      else {
        const split=note.includes("。 ")?note.indexOf("。 ")+1:Math.ceil(note.length/2);
        type(note.slice(0,split),65,1336,38,825);
        type(note.slice(split).trim(),65,1403,38,825);
      }
    }
  }
  rect(65,1483,833,3,fg);
  mono("U.S. BLS   /   TABLE 1.2",65,1535,488,fg,29);
  mono("SOC "+row.soc,653,1535,245,fg,29);
}
if(typeof module!=="undefined") module.exports={validate,seek};
