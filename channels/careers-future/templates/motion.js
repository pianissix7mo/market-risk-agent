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

const THEMES = {
  "swiss-signal": {
    tag: "CAREER INDEX",
    bg: "#f3f3eb", fg: "#111418", muted: "#585c63",
    darkBg: "#111418", darkFg: "#f3f3eb", darkMuted: "#a4a8b0",
    accent: "#ff4925", accent2: "#111418", accentInk: "#111418",
    track: "#dadbd4", bleedLight: "#deded7", bleedDark: "#303236",
    cardBg: "#ffffff", cardLine: "#d4d4cb", darkCardBg: "#1c2026",
    backdrop: "hatch", mark: "bars", wageArt: "notes", entryLayout: "band"
  },
  "bauhaus-cobalt": {
    tag: "BAUHAUS DOSSIER",
    bg: "#f7f5ef", fg: "#0f1d38", muted: "#4d5d7a",
    darkBg: "#0d1a33", darkFg: "#f7f5ef", darkMuted: "#9db1d4",
    accent: "#1d4ed8", accent2: "#eab308", accentInk: "#ffffff",
    track: "#dde3ef", bleedLight: "#e3e7f0", bleedDark: "#1c2e54",
    cardBg: "#ffffff", cardLine: "#cbd5e8", darkCardBg: "#16284c",
    backdrop: "grid", mark: "bauhaus", wageArt: "prism", entryLayout: "split"
  },
  "obsidian-gold": {
    tag: "EXECUTIVE BRIEF",
    bg: "#0c0f14", fg: "#f5f1e6", muted: "#9aa1ad",
    darkBg: "#141923", darkFg: "#faf6ec", darkMuted: "#a8b0be",
    accent: "#e6b95c", accent2: "#38bdf8", accentInk: "#0c0f14",
    track: "#252c38", bleedLight: "#1b212c", bleedDark: "#242c3b",
    cardBg: "#151a22", cardLine: "#2d3544", darkCardBg: "#1c2330",
    backdrop: "radial-grid", mark: "diamond", wageArt: "bullion", entryLayout: "framed"
  },
  "emerald-ledger": {
    tag: "CAREER LEDGER",
    bg: "#f6efe4", fg: "#102a24", muted: "#4a665f",
    darkBg: "#0e2620", darkFg: "#f4ede2", darkMuted: "#98b8ae",
    accent: "#0d9468", accent2: "#d97706", accentInk: "#ffffff",
    track: "#dfd8cb", bleedLight: "#e6decb", bleedDark: "#1b3d34",
    cardBg: "#fdfaf4", cardLine: "#c9d4cc", darkCardBg: "#16352d",
    backdrop: "ledger", mark: "seal", wageArt: "rosette", entryLayout: "card"
  },
  "cyber-blueprint": {
    tag: "BLUEPRINT SPEC",
    bg: "#091b34", fg: "#eef6ff", muted: "#88afd6",
    darkBg: "#061326", darkFg: "#f0f7ff", darkMuted: "#7fa7d1",
    accent: "#38bdf8", accent2: "#fb7185", accentInk: "#061326",
    track: "#173357", bleedLight: "#132e54", bleedDark: "#102747",
    cardBg: "#0e2545", cardLine: "#244c7a", darkCardBg: "#0c1f3b",
    backdrop: "blueprint", mark: "reticle", wageArt: "cube", entryLayout: "blueprint"
  },
  "terracotta-editorial": {
    tag: "FIELD MONOGRAPH",
    bg: "#f5ede0", fg: "#1c1614", muted: "#6b5a52",
    darkBg: "#211916", darkFg: "#f6efe3", darkMuted: "#b9a69b",
    accent: "#c84b28", accent2: "#d99b26", accentInk: "#fffaf2",
    track: "#e1d5c5", bleedLight: "#e4d6c4", bleedDark: "#382b25",
    cardBg: "#fbf6ed", cardLine: "#d4c3af", darkCardBg: "#2e231e",
    backdrop: "editorial", mark: "monogram", wageArt: "medallion", entryLayout: "plaque"
  }
};
const STYLES = Object.keys(THEMES);
const tau = 2 * Math.PI;
const fmt = v => Math.round(v).toLocaleString("en-US");
const ease = t => 1 - Math.pow(1 - Math.min(1, Math.max(t, 0)), 4);

function hashStr(str) {
  let h = 2166136261 >>> 0;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h;
}

function resolveStyle(row) {
  const envOverride = (typeof process !== "undefined" && process.env && process.env.STYLE_OVERRIDE) ||
    (typeof globalThis !== "undefined" && globalThis.STYLE_OVERRIDE) || "";
  const raw = String(row?.style || envOverride || "").trim().toLowerCase();
  if (raw) {
    if (THEMES[raw]) return raw;
    if (/^\d+$/.test(raw)) {
      const idx = Number(raw) - 1;
      if (idx >= 0 && idx < STYLES.length) return STYLES[idx];
    }
  }
  // Original annual IDs are sequential; direct previews use that stable cycle.
  const episode = /^PF\d{4}-(\d{3})$/.exec(String(row?.id || ""));
  if (episode && Number(episode[1]) > 0) return STYLES[(Number(episode[1]) - 1) % STYLES.length];
  const key = String(row?.id || row?.soc || row?.subject || "0");
  return STYLES[hashStr(key) % STYLES.length];
}

function seek(c, row, frame) {
  const styleKey = resolveStyle(row);
  const th = THEMES[styleKey];
  const s = Math.floor(frame / 120), t = (frame % 120) / 30, p = ease(t / 1.05), d = row.data;
  const isDarkScene = s === 1;
  const fg = isDarkScene ? th.darkFg : th.fg;
  const bg = isDarkScene ? th.darkBg : th.bg;
  const muted = isDarkScene ? th.darkMuted : th.muted;
  const boxes = [];

  function rect(x, y, w, h, color) { c.fillStyle = color; c.fillRect(x, y, w, h); }
  function strokeRect(x, y, w, h, lw, color) {
    c.strokeStyle = color; c.lineWidth = lw; c.strokeRect(x, y, w, h);
  }
  function rrect(x, y, w, h, r, fill, stroke, lw = 2) {
    c.beginPath(); c.roundRect(x, y, w, h, r);
    if (fill) { c.fillStyle = fill; c.fill(); }
    if (stroke) { c.strokeStyle = stroke; c.lineWidth = lw; c.stroke(); }
  }
  function line(x, y, u, v, w, color = fg) {
    c.beginPath(); c.moveTo(x, y); c.lineTo(u, v);
    c.lineWidth = w; c.strokeStyle = color; c.stroke();
  }
  function disc(x, y, r, color) {
    c.beginPath(); c.arc(x, y, r, 0, tau); c.fillStyle = color; c.fill();
  }
  function ring(x, y, r, w, color) {
    c.beginPath(); c.arc(x, y, r, 0, tau); c.strokeStyle = color; c.lineWidth = w; c.stroke();
  }
  function type(str, x, y, size, w, color = fg, font = "Noto Sans CJK SC", weight = 700) {
    let width;
    do {
      c.font = weight + ' ' + size + 'px "' + font + '",sans-serif';
      width = c.measureText(str).width;
      if (width <= w) break;
    } while (--size >= 25);
    const l = x, r = x + width, a = y - size * .58, b = y + size * .58;
    if (size < 25 || l < 30 || r > (b > 880 ? 900 : 1030) || a < 90 || b > 1580 ||
       boxes.some(q => l < q.r && r > q.l && a < q.b && b > q.a)) throw Error("Unsafe text " + str);
    boxes.push({l, r, a, b});
    c.fillStyle = color; c.textAlign = "left"; c.textBaseline = "middle"; c.fillText(str, x, y);
  }
  function mono(str, x, y, w = 820, color = fg, size = 32) {
    type(str, x, y, size, w, color, "DM Mono", 500);
  }

  function drawBackdrop() {
    rect(0, 0, 1080, 1920, bg);
    const bleed = isDarkScene ? th.bleedDark : th.bleedLight;
    if (th.backdrop === "hatch") {
      for (let i = 0; i < 54; i++) line(i * 24 - 180, 1940, i * 24 + 90, 1660, 3, bleed);
    } else if (th.backdrop === "grid") {
      for (let x = 60; x < 1080; x += 120) line(x, 0, x, 1920, 1.5, bleed);
      for (let y = 120; y < 1920; y += 120) line(0, y, 1080, y, 1.5, bleed);
      rect(0, 0, 18, 1920, th.accent);
      rect(18, 0, 8, 1920, th.accent2);
      for (let i = 0; i < 6; i++) {
        rect(65 + i * 140, 1650, 96, 14, i % 2 ? th.accent2 : th.accent);
      }
    } else if (th.backdrop === "radial-grid") {
      const grad = c.createRadialGradient(840, 240, 40, 840, 240, 760);
      grad.addColorStop(0, "rgba(230,185,92,0.16)");
      grad.addColorStop(1, "rgba(230,185,92,0)");
      c.fillStyle = grad; c.fillRect(0, 0, 1080, 1920);
      const grad2 = c.createRadialGradient(180, 1420, 30, 180, 1420, 620);
      grad2.addColorStop(0, "rgba(56,189,248,0.10)");
      grad2.addColorStop(1, "rgba(56,189,248,0)");
      c.fillStyle = grad2; c.fillRect(0, 0, 1080, 1920);
      for (let x = 65; x <= 965; x += 150) line(x, 80, x, 1620, 1, bleed);
      for (let y = 200; y <= 1620; y += 180) line(40, y, 1040, y, 1, bleed);
      rect(0, 0, 1080, 10, th.accent);
    } else if (th.backdrop === "ledger") {
      for (let y = 220; y < 1920; y += 64) line(40, y, 1040, y, 1, bleed);
      strokeRect(36, 72, 1008, 1526, 2, isDarkScene ? "rgba(13,148,104,0.35)" : "rgba(16,42,36,0.14)");
      strokeRect(46, 82, 988, 1506, 1, isDarkScene ? "rgba(217,119,6,0.28)" : "rgba(16,42,36,0.08)");
      for (let i = 0; i < 36; i++) line(40 + i * 28, 1660, 40 + i * 28, 1920, 2, bleed);
    } else if (th.backdrop === "blueprint") {
      for (let x = 0; x <= 1080; x += 45) line(x, 0, x, 1920, x % 180 === 0 ? 1.5 : 0.7, bleed);
      for (let y = 0; y <= 1920; y += 45) line(0, y, 1080, y, y % 180 === 0 ? 1.5 : 0.7, bleed);
      strokeRect(34, 74, 1012, 1522, 2.5, "rgba(56,189,248,0.38)");
      for (const [cx, cy] of [[48, 88], [1032, 88], [48, 1582], [1032, 1582]]) {
        line(cx - 10, cy, cx + 10, cy, 2, th.accent);
        line(cx, cy - 10, cx, cy + 10, 2, th.accent);
      }
    } else if (th.backdrop === "editorial") {
      rect(0, 0, 1080, 14, th.accent);
      rect(0, 14, 1080, 5, th.accent2);
      for (let i = 0; i < 42; i++) line(i * 28 - 40, 1640, i * 28 + 120, 1920, 2, bleed);
      line(46, 92, 46, 1574, 2, isDarkScene ? "rgba(217,155,38,0.35)" : "rgba(28,22,20,0.16)");
    }
  }

  function drawBrandMark() {
    if (th.mark === "bars") {
      rect(65, 116, 19, 52, th.accent); rect(91, 116, 9, 52, th.accent);
    } else if (th.mark === "bauhaus") {
      disc(84, 142, 23, th.accent);
      rect(84, 119, 22, 46, th.accent2);
    } else if (th.mark === "diamond") {
      c.save(); c.translate(86, 142); c.rotate(Math.PI / 4);
      rect(-17, -17, 34, 34, th.accent);
      rect(-9, -9, 18, 18, bg);
      c.restore();
    } else if (th.mark === "seal") {
      rrect(64, 117, 46, 48, 10, th.accent, th.accent2, 2.5);
      disc(87, 141, 10, th.accentInk);
    } else if (th.mark === "reticle") {
      ring(86, 141, 21, 3, th.accent);
      disc(86, 141, 7, th.accent2);
      line(60, 141, 112, 141, 2, th.accent);
      line(86, 115, 86, 167, 2, th.accent);
    } else {
      rect(65, 118, 42, 48, th.accent);
      rect(73, 126, 26, 32, bg);
      rect(80, 133, 12, 18, th.accent2);
    }
  }

  function art() {
    const major = String(row.soc || "").slice(0, 2);
    const prim = th.fg, sec = th.bg, hi = th.accent, hi2 = th.accent2;
    c.save(); c.translate(483, 886);
    // Outer dial backdrop
    if (th.backdrop === "blueprint") {
      ring(0, 0, 312 + 8 * p, 2, hi);
      ring(0, 0, 286, 1.5, "rgba(56,189,248,0.45)");
      disc(0, 0, 274, "rgba(56,189,248,0.12)");
    } else if (th.backdrop === "radial-grid") {
      const rg = c.createRadialGradient(0, 0, 40, 0, 0, 325);
      rg.addColorStop(0, "rgba(230,185,92,0.34)");
      rg.addColorStop(0.75, "rgba(230,185,92,0.10)");
      rg.addColorStop(1, "rgba(230,185,92,0)");
      c.fillStyle = rg; c.beginPath(); c.arc(0, 0, 325, 0, tau); c.fill();
      ring(0, 0, 294 + 8 * p, 3, hi);
    } else {
      disc(0, 0, 298 + 10 * p, hi);
    }
    for (let i = 0; i < 72; i++) {
      c.rotate(tau / 72); rect(0, 324, 2, i % 6 ? 11 : 26, prim);
    }

    if (row.soc === "49-9081") {
      c.beginPath(); c.moveTo(-9, -10); c.lineTo(-32, 345); c.lineTo(32, 345);
      c.lineTo(9, -10); c.fillStyle = prim; c.fill();
      line(4, 10, 15, 341, 6, sec);
      c.translate(0, -15); c.rotate(.2 + t * .38);
      for (let i = 0; i < 3; i++) {
        c.rotate(tau / 3);
        c.beginPath(); c.moveTo(-9, 0); c.lineTo(-33, -93);
        c.quadraticCurveTo(-18, -222, 20, -352); c.lineTo(15, -90); c.lineTo(10, 0);
        c.fillStyle = prim; c.fill();
        for (let j = 0; j < 3; j++) line(-23 + j * 9, -93, 16, -320 + j * 44, 3, sec);
      }
      disc(0, 0, 39, prim); disc(0, 0, 24, sec); disc(0, 0, 12, prim);
    } else if (row.soc === "49-3091") {
      c.rotate(t * .29);
      disc(0, 0, 298, prim); disc(0, 0, 267, sec); disc(0, 0, 258, prim); disc(0, 0, 247, hi);
      for (let i = 0; i < 36; i++) {
        c.rotate(tau / 36); line(i % 2 ? 44 : -44, 0, 0, 248, 4, prim);
        rect(-4, 238, 8, 12, prim); rect(-8, 276, 16, 4, sec);
      }
      for (let i = 0; i < 18; i++) { c.rotate(tau / 18); rect(-9, 72, 18, 24, prim); }
      disc(0, 0, 82, prim); disc(0, 0, 56, sec); disc(0, 0, 44, prim); disc(0, 0, 18, hi);
    } else if (major === "15") {
      // Computing & Math: illuminated circuit lattice & pulsing nodes
      for (let r = -3; r <= 3; r++) {
        line(-210, r * 62, 210, r * 62, 3, prim);
        line(r * 62, -210, r * 62, 210, 3, prim);
      }
      for (let i = 0; i < 8; i++) {
        const a = tau * i / 8 + t * .25;
        const px = Math.cos(a) * 185, py = Math.sin(a) * 185;
        line(0, 0, px, py, 4, sec);
        disc(px, py, 18, prim); disc(px, py, 9, hi2);
      }
      rrect(-84, -84, 168, 168, 26, prim, sec, 5);
      rrect(-46, -46, 92, 92, 14, sec, hi2, 4);
      disc(0, 0, 18 + 4 * Math.sin(t * 4), hi);
    } else if (major === "29" || major === "31") {
      // Healthcare: radiant geometric prism cross & calm orbital pulse
      for (let i = 0; i < 4; i++) {
        ring(0, 0, 120 + i * 44 + 8 * Math.sin(t * 2.2 - i), 3, i % 2 ? sec : prim);
      }
      rrect(-170, -56, 340, 112, 22, prim, sec, 5);
      rrect(-56, -170, 112, 340, 22, prim, sec, 5);
      rrect(-140, -30, 280, 60, 12, sec);
      rrect(-30, -140, 60, 280, 12, sec);
      disc(0, 0, 26, hi2);
    } else if (major === "17" || major === "47" || major === "49" || major === "51") {
      // Engineering & Trades: interlocking precision gears & compass arc
      c.save(); c.rotate(t * .35);
      for (let i = 0; i < 16; i++) {
        c.rotate(tau / 16);
        rrect(-16, -210, 32, 48, 6, prim);
      }
      disc(0, 0, 178, prim); disc(0, 0, 126, sec);
      for (let i = 0; i < 6; i++) { c.rotate(tau / 6); line(0, 42, 0, 126, 12, prim); }
      disc(0, 0, 52, prim); disc(0, 0, 22, hi2);
      c.restore();
      ring(0, 0, 244, 4, sec);
    } else if (major === "19") {
      // Sciences: orbital atom & harmonic waves
      for (let i = 0; i < 3; i++) {
        c.save(); c.rotate(i * Math.PI / 3 + t * .22);
        c.beginPath(); c.ellipse(0, 0, 238, 86, 0, 0, tau);
        c.strokeStyle = prim; c.lineWidth = 7; c.stroke();
        const ex = Math.cos(t * 2.1 + i * 2) * 238, ey = Math.sin(t * 2.1 + i * 2) * 86;
        disc(ex, ey, 18, sec); disc(ex, ey, 10, hi2);
        c.restore();
      }
      disc(0, 0, 46, prim); disc(0, 0, 24, sec); disc(0, 0, 11, hi);
    } else if (major === "11" || major === "13") {
      // Management & Finance: isometric architectural monoliths
      for (let i = 0; i < 5; i++) {
        const bx = -168 + i * 84;
        const bh = 120 + ((i * 53 + 40) % 180) + 18 * Math.sin(t * 2 + i);
        rrect(bx - 26, 130 - bh, 52, bh, 8, i % 2 ? prim : sec, prim, 4);
      }
      ring(0, -30, 196, 4, prim);
      line(-220, 134, 220, 134, 6, prim);
    } else if (major === "27") {
      // Arts & Design: Bauhaus kinetic sculpture
      c.save(); c.rotate(t * .18);
      c.beginPath(); c.moveTo(0, -210); c.lineTo(196, 150); c.lineTo(-196, 150); c.closePath();
      c.fillStyle = prim; c.fill();
      disc(46, -24, 104, sec);
      disc(46, -24, 64, hi2);
      rect(-168, 20, 220, 28, prim);
      c.restore();
    } else if (major === "21" || major === "23" || major === "25") {
      // Law, Community & Education: layered classical arches
      for (let i = 0; i < 4; i++) {
        const r = 215 - i * 42;
        c.beginPath(); c.arc(0, 50, r, Math.PI, 0);
        c.lineTo(r, 165); c.lineTo(-r, 165); c.closePath();
        c.strokeStyle = i % 2 ? sec : prim; c.lineWidth = 8; c.stroke();
      }
      line(-220, 165, 220, 165, 8, prim);
      disc(0, -40 + 10 * Math.sin(t * 2), 34, hi2);
    } else {
      // Sculptural wire mesh for analytical / general occupations. No quantitative axes.
      const point = (x, z) => [16 * (x - z), 7.6 * (x + z) - 128 * Math.cos(.22 * x + t) * Math.sin(.27 * z + t * .4)];
      for (let z = -10; z <= 10; z++) for (let x = -10; x <= 10; x++) {
        const a = point(x, z);
        if (x < 10) line(...a, ...point(x + 1, z), 3.6, prim);
        if (z < 10) line(...a, ...point(x, z + 1), 3.6, prim);
        if (!(x % 3 || z % 3)) { disc(...a, 9.5, prim); disc(...a, 4.8, sec); }
      }
    }
    c.restore();
  }

  function drawWageArt() {
    c.save();
    if (th.wageArt === "notes") {
      c.translate(476, 1120); c.transform(1, -.21, .60, .52, 0, 0);
      for (let i = 0; i < 8; i++) {
        const y = -85 - i * 19 * p + Math.sin(t * 2 + i * .3) * 7;
        rect(-304, y, 608, 350, th.darkBg); rect(-300, y + 5, 600, 339, i === 7 ? th.accent : th.darkFg);
        if (i !== 7) continue;
        rect(-281, y + 22, 562, 302, th.darkBg); rect(-275, y + 28, 550, 290, th.accent);
        for (let j = 0; j < 36; j++) {
          c.beginPath(); c.ellipse(0, y + 173, 239, 78, j * .026 - .45, 0, tau);
          c.strokeStyle = th.darkBg; c.lineWidth = 2; c.stroke();
        }
        disc(0, y + 173, 100, th.darkBg);
        c.fillStyle = th.darkFg; c.textAlign = "center"; c.textBaseline = "middle";
        c.font = "900 150px Inter,sans-serif"; c.fillText("$", 0, y + 176);
      }
    } else if (th.wageArt === "prism") {
      c.translate(476, 1110);
      for (let i = 0; i < 5; i++) {
        const rad = 220 - i * 32;
        const rot = t * .28 * (i % 2 ? 1 : -1);
        c.save(); c.rotate(rot);
        rrect(-rad, -rad * .58, rad * 2, rad * 1.16, 18, i === 4 ? th.accent : "transparent",
          i % 2 ? th.accent2 : th.darkFg, 4);
        c.restore();
      }
      disc(0, 0, 88, th.accent2);
      disc(0, 0, 68, th.darkBg);
      c.fillStyle = th.accent2; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = "900 96px Inter,sans-serif"; c.fillText("$", 0, 4);
    } else if (th.wageArt === "bullion") {
      c.translate(476, 1115);
      for (let i = 0; i < 6; i++) {
        const y = 90 - i * 36 * p + Math.sin(t * 2 + i * .5) * 6;
        const w = 520 - i * 42;
        rrect(-w / 2, y - 42, w, 66, 10, i === 5 ? th.accent : th.darkCardBg, th.accent, i === 5 ? 3 : 2);
      }
      ring(0, -10, 210, 2, "rgba(230,185,92,0.38)");
      disc(0, -10, 74, th.accent);
      c.fillStyle = th.darkBg; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = "900 92px Inter,sans-serif"; c.fillText("$", 0, -6);
    } else if (th.wageArt === "rosette") {
      c.translate(476, 1105);
      for (let i = 0; i < 24; i++) {
        c.save(); c.rotate(tau * i / 24 + t * .15);
        c.beginPath(); c.ellipse(0, 0, 240, 84, 0, 0, tau);
        c.strokeStyle = i % 2 ? th.accent : th.accent2; c.lineWidth = 2.5; c.stroke();
        c.restore();
      }
      disc(0, 0, 96, th.accent);
      ring(0, 0, 112, 3, th.accent2);
      c.fillStyle = th.accentInk; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = "900 118px Inter,sans-serif"; c.fillText("$", 0, 4);
    } else if (th.wageArt === "cube") {
      c.translate(476, 1108);
      for (let k = 0; k < 4; k++) {
        const sc = (0.45 + k * 0.22) * (0.85 + 0.15 * p);
        c.save(); c.rotate(t * .25 + k * .2); c.scale(sc, sc);
        c.beginPath();
        for (let i = 0; i < 6; i++) {
          const a = tau * i / 6 - Math.PI / 6;
          const x = Math.cos(a) * 210, y = Math.sin(a) * 210;
          if (i === 0) c.moveTo(x, y); else c.lineTo(x, y);
        }
        c.closePath();
        c.strokeStyle = k % 2 ? th.accent : th.accent2; c.lineWidth = 3.5; c.stroke();
        c.restore();
      }
      disc(0, 0, 74, th.darkCardBg);
      ring(0, 0, 74, 4, th.accent);
      c.fillStyle = th.accent; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = "900 94px Inter,sans-serif"; c.fillText("$", 0, 4);
    } else {
      c.translate(476, 1110);
      disc(0, 0, 198, th.darkCardBg);
      ring(0, 0, 212, 4, th.accent);
      ring(0, 0, 178, 2, th.accent2);
      for (let i = 0; i < 36; i++) {
        c.save(); c.rotate(tau * i / 36 + t * .2);
        line(0, -184, 0, -206, 3, i % 3 === 0 ? th.accent2 : th.darkMuted);
        c.restore();
      }
      disc(0, 0, 92, th.accent);
      c.fillStyle = th.accentInk; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = "900 116px Inter,sans-serif"; c.fillText("$", 0, 4);
    }
    c.restore();
  }

  drawBackdrop();
  drawBrandMark();
  type("专业与未来", 122, 140, 42, 292);
  mono(th.tag, 600, 141, 298, muted, 30);
  rect(65, 201, 833, 4, fg);
  rect(65, 201, 833 * (frame + 1) / 480, 6, th.accent);

  if (s === 0) {
    type(row.subject, 60, 326 + 14 * (1 - p), 126, 840);
    const title = row.official_title.toUpperCase();
    if (title.length <= 52) mono(title, 68, 471, 825, muted, 37);
    else {
      c.font = '500 25px "DM Mono",sans-serif';
      const scores = Array.from(title, (_, i) => Math.max(c.measureText(title.slice(0, i)).width,
        c.measureText(title.slice(i + 1)).width) + (title[i] === " " ? 0 : 10000));
      const split = scores.indexOf(Math.min(...scores));
      mono(title.slice(0, split), 68, 442, 825, muted, 28);
      mono(title.slice(split + 1), 68, 481, 825, muted, 28);
    }
    art();
    if (th.backdrop === "blueprint" || th.backdrop === "radial-grid" || th.backdrop === "editorial") {
      rrect(52, 1298, 848, 108, 14, th.cardBg, th.cardLine, 2);
      rect(52, 1298, 10, 108, th.accent);
    }
    type(row.hook, 78, 1352, 56, 804);
  } else {
    type(row.subject, 65, 289, 58, 590);
    mono(["", "PAY", "JOBS", "ENTRY"][s], 786, 293, 110, th.accent, 32);
    if (s === 1) {
      type("美国年薪中位数", 65, 467, 76, 826);
      mono(d.wage_year + "    /    USD", 69, 566, 820, th.accent, 41);
      type("$" + fmt(d.median_annual_wage_usd * p), 57, 750, 192, 840, fg, "Inter", 900);
      drawWageArt();
      type("单位为美元，非入职起薪", 65, 1410, 42, 830, muted);
    } else if (s === 2) {
      type("美国岗位总数", 65, 439, 61, 810);
      mono("2025 — 2035   /   BLS", 69, 532, 830, muted);
      type((d.net_change_pct > 0 ? "+" : "") + d.net_change_pct.toFixed(1) + "%", 55, 709, 191, 840, th.accent, "Inter", 900);
      const jobs = [d.employment_2025, d.employment_2035];
      jobs.forEach((v, i) => {
        const y = 919 + i * 211;
        type(i ? "2035 年预测" : "2025 年", 67, y, 39, 330);
        type(fmt(v) + " 个", 435, y, 48, 458);
        // Zero-based relative bar lengths (h=72, maxW=826)
        rect(66, y + 54, 826, 72, th.track);
        rect(66, y + 54, 826 * v / Math.max(...jobs) * ease((t - i * .22) / 1.2), 72, i ? th.accent : fg);
      });
      const n = d.net_change_jobs;
      type("十年预计" + (n < 0 ? "净减" : "净增") + "约 " + fmt(Math.abs(n)) + " 个岗位", 65, 1372, 54, 830);
    } else {
      const eduTextCol = (th.entryLayout === "band" || th.entryLayout === "split") ? th.accentInk : fg;
      if (th.entryLayout === "band") {
        rect(0, 390, 1080, 330, th.accent);
      } else if (th.entryLayout === "split") {
        rrect(52, 396, 848, 316, 20, th.accent);
        rect(52, 396, 848, 12, th.accent2);
      } else if (th.entryLayout === "framed") {
        rrect(52, 396, 848, 316, 18, th.cardBg, th.accent, 3);
        rect(52, 396, 14, 316, th.accent);
      } else if (th.entryLayout === "card") {
        rrect(52, 396, 848, 316, 22, th.cardBg, th.cardLine, 2.5);
        rect(74, 418, 10, 272, th.accent);
      } else if (th.entryLayout === "blueprint") {
        rrect(52, 396, 848, 316, 10, th.cardBg, th.accent, 2.5);
        strokeRect(64, 408, 824, 292, 1, "rgba(56,189,248,0.4)");
      } else {
        rect(0, 396, 1080, 316, th.cardBg);
        rect(0, 396, 1080, 8, th.accent);
        rect(0, 704, 1080, 8, th.accent2);
      }
      type("典型入门学历", 82, 475, 43, 780, th.entryLayout === "band" || th.entryLayout === "split" ? eduTextCol : th.accent);
      type(education[d.typical_entry_education], 80, 603 + 28 * (1 - p), 96, 800, eduTextCol);
      type("入职培训", 65, 829, 40, 250, muted);
      type(training[d.on_the_job_training], 65, 936, 72, 830);
      rect(65, 1029, 830, 3, th.cardLine);
      type("2025–2035 年均职位空缺", 65, 1107, 41, 820, muted);
      type("约 " + fmt(d.annual_average_openings) + " 个", 65, 1214, 75, 827, th.accent);
      const note = row.editorial_angle;
      if (note.length <= 30) type(note, 65, 1372, 49, 825);
      else {
        const split = note.includes("。 ") ? note.indexOf("。 ") + 1 : Math.ceil(note.length / 2);
        type(note.slice(0, split), 65, 1336, 38, 825);
        type(note.slice(split).trim(), 65, 1403, 38, 825);
      }
    }
  }
  rect(65, 1483, 833, 3, fg);
  mono("U.S. BLS   /   TABLE 1.2", 65, 1535, 488, muted, 29);
  mono("SOC " + row.soc, 653, 1535, 245, fg, 29);
}
if (typeof module !== "undefined") module.exports = {validate, seek, STYLES, resolveStyle};
