import { useEffect, useRef } from "react";

interface Pt {
  x: number;
  y: number;
  z: number;
}

/** Points spread evenly over a sphere (Fibonacci lattice). */
function lattice(n: number): Pt[] {
  const golden = Math.PI * (3 - Math.sqrt(5));
  const out: Pt[] = [];
  for (let i = 0; i < n; i++) {
    const y = 1 - (i / (n - 1)) * 2;
    const r = Math.sqrt(1 - y * y);
    out.push({ x: Math.cos(golden * i) * r, y, z: Math.sin(golden * i) * r });
  }
  return out;
}

function rotate(p: Pt, ay: number, ax: number): Pt {
  const x1 = p.x * Math.cos(ay) + p.z * Math.sin(ay);
  const z1 = -p.x * Math.sin(ay) + p.z * Math.cos(ay);
  return { x: x1, y: p.y * Math.cos(ax) - z1 * Math.sin(ax), z: p.y * Math.sin(ax) + z1 * Math.cos(ax) };
}

function tilt(p: Pt, a: number, b: number): Pt {
  const y1 = p.y * Math.cos(a) - p.z * Math.sin(a);
  const z1 = p.y * Math.sin(a) + p.z * Math.cos(a);
  return { x: p.x * Math.cos(b) - y1 * Math.sin(b), y: p.x * Math.sin(b) + y1 * Math.cos(b), z: z1 };
}

function channel(name: string, fallback: [number, number, number]): [number, number, number] {
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const parts = raw.split(",").map((s) => Number(s));
  return parts.length === 3 && parts.every(Number.isFinite) ? (parts as [number, number, number]) : fallback;
}

const RINGS = [
  { a: 1.15, b: 0.2, speed: 0.55 },
  { a: 0.35, b: -0.9, speed: -0.38 },
  { a: 1.7, b: 0.75, speed: 0.27 },
];

/**
 * A decorative 3D globe drawn on a canvas: a lattice of points and three orbit rings with a satellite each, slowly spinning and
 * leaning toward the cursor. Colours come from the theme (--orb-a-rgb, --orb-b-rgb). It pauses when off screen or in a background tab,
 * draws one still frame for people who prefer reduced motion, and carries no information (aria-hidden).
 */
export function Orb({ className = "" }: { className?: string }) {
  const ref = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = ref.current;
    if (!canvas || typeof ResizeObserver === "undefined") return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const still = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
    const points = lattice(540);
    let w = 0;
    let h = 0;
    let dpr = 1;
    let raf = 0;
    let onScreen = true;
    let tx = 0;
    let ty = 0;
    let px = 0;
    let py = 0;
    const start = performance.now();

    const draw = (now: number) => {
      px += (tx - px) * 0.06;
      py += (ty - py) * 0.06;
      const t = (now - start) / 1000;
      const ay = (still ? 0.8 : t * 0.22) + px * 0.9;
      const ax = -0.32 + py * 0.55;
      const light = document.documentElement.dataset.theme === "light";
      const a = channel("--orb-a-rgb", [242, 193, 78]);
      const b = channel("--orb-b-rgb", [98, 210, 255]);
      const mix = (k: number) => a.map((v, i) => Math.round(v + (b[i] - v) * k)).join(",");
      const R = (Math.min(w, h) / 2) * 0.62;
      const cx = w / 2;
      const cy = h / 2;
      const f = 3.2;

      ctx.clearRect(0, 0, w, h);
      ctx.globalCompositeOperation = light ? "source-over" : "lighter";
      const glow = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 1.35);
      glow.addColorStop(0, `rgba(${a.join(",")},${light ? 0.16 : 0.22})`);
      glow.addColorStop(0.55, `rgba(${b.join(",")},${light ? 0.06 : 0.08})`);
      glow.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = glow;
      ctx.beginPath();
      ctx.arc(cx, cy, R * 1.35, 0, Math.PI * 2);
      ctx.fill();

      for (const p of points) {
        const q = rotate(p, ay, ax);
        const s = f / (f - q.z);
        const depth = (q.z + 1) / 2;
        ctx.fillStyle = `rgba(${mix((q.y + 1) / 2)},${(0.12 + 0.88 * depth ** 1.7) * (light ? 0.85 : 1)})`;
        ctx.beginPath();
        ctx.arc(cx + q.x * R * s, cy + q.y * R * s, (0.55 + 1.35 * s * depth) * dpr, 0, Math.PI * 2);
        ctx.fill();
      }

      RINGS.forEach((ring, i) => {
        ctx.strokeStyle = `rgba(${mix(i / 2)},${light ? 0.35 : 0.28})`;
        ctx.lineWidth = 1.1 * dpr;
        ctx.beginPath();
        for (let k = 0; k <= 120; k++) {
          const ang = (k / 120) * Math.PI * 2;
          const q = rotate(tilt({ x: Math.cos(ang) * 1.22, y: 0, z: Math.sin(ang) * 1.22 }, ring.a, ring.b), ay, ax);
          const s = f / (f - q.z);
          const X = cx + q.x * R * s;
          const Y = cy + q.y * R * s;
          if (k === 0) ctx.moveTo(X, Y);
          else ctx.lineTo(X, Y);
        }
        ctx.stroke();
        const ang = still ? 1 + i * 2 : t * ring.speed + i * 2.1;
        const q = rotate(tilt({ x: Math.cos(ang) * 1.22, y: 0, z: Math.sin(ang) * 1.22 }, ring.a, ring.b), ay, ax);
        const s = f / (f - q.z);
        const X = cx + q.x * R * s;
        const Y = cy + q.y * R * s;
        const r = (5 + 5 * s) * dpr;
        const halo = ctx.createRadialGradient(X, Y, 0, X, Y, r * 2.6);
        halo.addColorStop(0, `rgba(${mix(i / 2)},0.95)`);
        halo.addColorStop(1, `rgba(${mix(i / 2)},0)`);
        ctx.fillStyle = halo;
        ctx.beginPath();
        ctx.arc(X, Y, r * 2.6, 0, Math.PI * 2);
        ctx.fill();
      });
    };

    const frame = (now: number) => {
      draw(now);
      raf = onScreen && !document.hidden ? requestAnimationFrame(frame) : 0;
    };
    const kick = () => {
      if (still) draw(performance.now());
      else if (!raf && onScreen && !document.hidden) raf = requestAnimationFrame(frame);
    };

    const resize = new ResizeObserver(([entry]) => {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      w = Math.max(1, Math.round(entry.contentRect.width * dpr));
      h = Math.max(1, Math.round(entry.contentRect.height * dpr));
      canvas.width = w;
      canvas.height = h;
      kick();
    });
    resize.observe(canvas);
    const io = typeof IntersectionObserver === "undefined" ? null : new IntersectionObserver(([e]) => { onScreen = e.isIntersecting; kick(); });
    io?.observe(canvas);
    const onMove = (e: PointerEvent) => {
      tx = (e.clientX / window.innerWidth) * 2 - 1;
      ty = (e.clientY / window.innerHeight) * 2 - 1;
    };
    if (!still) window.addEventListener("pointermove", onMove, { passive: true });
    document.addEventListener("visibilitychange", kick);
    return () => {
      if (raf) cancelAnimationFrame(raf);
      resize.disconnect();
      io?.disconnect();
      window.removeEventListener("pointermove", onMove);
      document.removeEventListener("visibilitychange", kick);
    };
  }, []);

  return <canvas ref={ref} className={`orb ${className}`} aria-hidden="true" />;
}
