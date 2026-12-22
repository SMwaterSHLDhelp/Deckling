/** Overlay, stop chord, and physical-controller override for AI game control. */

import { toaster } from "@decky/api";
import { stopInput } from "./api";
import { physicalOverride } from "./inputLogic";
import type { InputSettings } from "./types";

export { inputBanner, physicalOverride, wantsPlay } from "./inputLogic";

export const INPUT_EVENT = "deckling-input";
const OVERLAY_ID = "deckling-ai-control";

type SteamRecord = Record<string, unknown>;

export function mountControlOverlay(label: string, onStop: () => void): () => void {
  if (typeof document === "undefined") {
    return () => undefined;
  }
  let node = document.getElementById(OVERLAY_ID);
  if (!label) {
    node?.remove();
    return () => undefined;
  }
  if (!node) {
    node = document.createElement("div");
    node.id = OVERLAY_ID;
    document.body.appendChild(node);
  }
  node.setAttribute("role", "status");
  node.style.cssText = [
    "position:fixed",
    "top:12px",
    "left:50%",
    "transform:translateX(-50%)",
    "z-index:2147483646",
    "background:#9b1c1c",
    "color:#fff",
    "padding:10px 16px",
    "border-radius:8px",
    "font:600 16px/1.3 sans-serif",
    "box-shadow:0 4px 16px rgba(0,0,0,0.45)",
    "pointer-events:auto",
    "max-width:90vw",
    "text-align:center",
  ].join(";");
  node.replaceChildren();
  const text = document.createElement("div");
  text.textContent = label;
  const stop = document.createElement("button");
  stop.type = "button";
  stop.textContent = "Stop AI Control";
  stop.style.cssText =
    "margin-top:8px;padding:8px 12px;border:0;border-radius:6px;background:#fff;color:#9b1c1c;font:inherit;cursor:pointer";
  stop.onclick = () => onStop();
  node.append(text, stop);
  return () => {
    node?.remove();
  };
}

export function bindStopChord(onFire: () => void): () => void {
  const steam = (window as unknown as { SteamClient?: { Input?: SteamRecord; Controller?: SteamRecord } }).SteamClient;
  const owners = [steam?.Input, steam?.Controller];
  for (const owner of owners) {
    if (!owner) {
      continue;
    }
    const register = owner.RegisterForControllerAction || owner.RegisterForControllerChord;
    if (typeof register !== "function") {
      continue;
    }
    try {
      const token = (register as (this: SteamRecord, spec: unknown, cb: () => void) => unknown).call(
        owner,
        { buttons: ["guide", "face_b"], description: "Stop AI Control" },
        onFire,
      );
      return () => {
        const unregister = owner.UnregisterForControllerAction || owner.UnregisterForControllerChord;
        if (typeof unregister === "function") {
          try {
            (unregister as (this: SteamRecord, value: unknown) => void).call(owner, token);
          } catch {
            // The chord registration is already gone.
          }
        }
      };
    } catch {
      // This Steam build does not expose controller chords.
    }
  }
  return () => undefined;
}

export async function emergencyStop(reason = "Stopped."): Promise<InputSettings | undefined> {
  try {
    const result = await stopInput();
    toaster.toast({ title: "Deckling", body: reason, duration: 3000 });
    window.dispatchEvent(new CustomEvent(INPUT_EVENT, { detail: result.input }));
    return result.input;
  } catch {
    toaster.toast({ title: "Deckling", body: "Could not stop AI control. Try again.", duration: 5000 });
    return undefined;
  }
}

export function watchManualOverride(active: () => boolean, onOverride: () => void): () => void {
  let armed = false;
  const timer = window.setInterval(() => {
    if (!active()) {
      armed = false;
      return;
    }
    const pads = typeof navigator !== "undefined" && navigator.getGamepads ? Array.from(navigator.getGamepads()) : [];
    if (!armed) {
      armed = true;
      return;
    }
    if (physicalOverride(pads)) {
      onOverride();
    }
  }, 200);
  return () => window.clearInterval(timer);
}
