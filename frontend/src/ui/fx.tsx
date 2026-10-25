import { useEffect, useState } from "react";

const GLOW = ".card, .check-tile, .kpi, .nav a";
const TILT = "[data-tilt]";
const MAGNET = "button.primary, [data-magnet]";
const INTERACTIVE = "a, button, [role='button'], input, select, textarea, summary, label, tr.clickable";

const media = (q: string) => (typeof window !== "undefined" && window.matchMedia ? window.matchMedia(q).matches : false);

/**
 * Cursor-driven effects, all delegated from one pointer listener:
 *  - a soft spotlight that follows the cursor over the page background (--mx / --my on <html>)
 *  - a glow on cards and menu items at the cursor position (--px / --py)
 *  - a gentle 3D tilt on elements marked data-tilt (--rx / --ry), and a magnetic pull on primary buttons (--tx / --ty)
 *  - a trailing ring and dot (decorative; the real cursor is never hidden)
 * Touch screens get none of it; people who ask for reduced motion keep the spotlight and card glow but no tilt, pull or ring.
 */
export function CursorFx() {
  const [enabled] = useState(() => media("(pointer: fine)"));
  const [still] = useState(() => media("(prefers-reduced-motion: reduce)"));

  useEffect(() => {
    if (!enabled) return;
    const root = document.documentElement;
    const ring = document.querySelector<HTMLElement>(".cursor-ring");
    const dot = document.querySelector<HTMLElement>(".cursor-dot");
    let x = -100;
    let y = -100;
    let rx = -100;
    let ry = -100;
    let target: Element | null = null;
    let frame = 0;
    let looping = false;
    let tilted: HTMLElement | null = null;
    let pulled: HTMLElement | null = null;

    const release = (el: HTMLElement | null, props: string[]) => {
      if (el) for (const p of props) el.style.removeProperty(p);
    };

    const paint = () => {
      frame = 0;
      root.style.setProperty("--mx", `${x}px`);
      root.style.setProperty("--my", `${y}px`);
      const glow = target?.closest<HTMLElement>(GLOW);
      if (glow) {
        const b = glow.getBoundingClientRect();
        glow.style.setProperty("--px", `${x - b.left}px`);
        glow.style.setProperty("--py", `${y - b.top}px`);
      }
      if (still) return;
      const tilt = target?.closest<HTMLElement>(TILT) ?? null;
      if (tilted && tilted !== tilt) release(tilted, ["--rx", "--ry"]);
      tilted = tilt;
      if (tilt) {
        const b = tilt.getBoundingClientRect();
        const nx = (x - b.left) / b.width - 0.5;
        const ny = (y - b.top) / b.height - 0.5;
        tilt.style.setProperty("--ry", `${(nx * 9).toFixed(2)}deg`);
        tilt.style.setProperty("--rx", `${(-ny * 9).toFixed(2)}deg`);
      }
      const pull = target?.closest<HTMLElement>(MAGNET) ?? null;
      if (pulled && pulled !== pull) release(pulled, ["--tx", "--ty"]);
      pulled = pull;
      if (pull) {
        const b = pull.getBoundingClientRect();
        const dx = (x - (b.left + b.width / 2)) * 0.2;
        const dy = (y - (b.top + b.height / 2)) * 0.28;
        pull.style.setProperty("--tx", `${Math.max(-7, Math.min(7, dx)).toFixed(1)}px`);
        pull.style.setProperty("--ty", `${Math.max(-5, Math.min(5, dy)).toFixed(1)}px`);
      }
    };

    const follow = () => {
      rx += (x - rx) * 0.18;
      ry += (y - ry) * 0.18;
      if (ring) ring.style.transform = `translate3d(${rx}px, ${ry}px, 0) translate(-50%, -50%)`;
      if (Math.abs(x - rx) > 0.3 || Math.abs(y - ry) > 0.3) requestAnimationFrame(follow);
      else looping = false;
    };

    const onMove = (e: PointerEvent) => {
      x = e.clientX;
      y = e.clientY;
      target = e.target instanceof Element ? e.target : null;
      if (!frame) frame = requestAnimationFrame(paint);
      if (still) return;
      if (dot) dot.style.transform = `translate3d(${x}px, ${y}px, 0) translate(-50%, -50%)`;
      const hot = !!target?.closest(INTERACTIVE);
      ring?.classList.toggle("is-hot", hot);
      root.classList.add("fx-live");
      if (!looping) {
        looping = true;
        requestAnimationFrame(follow);
      }
    };
    const onLeave = () => {
      release(tilted, ["--rx", "--ry"]);
      release(pulled, ["--tx", "--ty"]);
      tilted = pulled = null;
      root.classList.remove("fx-live");
    };
    const onDown = () => ring?.classList.add("is-down");
    const onUp = () => ring?.classList.remove("is-down");

    document.addEventListener("pointermove", onMove, { passive: true });
    document.addEventListener("pointerdown", onDown, { passive: true });
    document.addEventListener("pointerup", onUp, { passive: true });
    root.addEventListener("pointerleave", onLeave);
    return () => {
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("pointerup", onUp);
      root.removeEventListener("pointerleave", onLeave);
      if (frame) cancelAnimationFrame(frame);
      root.classList.remove("fx-live");
    };
  }, [enabled, still]);

  if (!enabled || still) return null;
  return (
    <>
      <div className="cursor-ring" aria-hidden="true" />
      <div className="cursor-dot" aria-hidden="true" />
    </>
  );
}
