/** Pure helpers for AI game-control UI. Safe to unit test without Decky. */

import type { InputSettings } from "./types";

const VIRTUAL_MARK = "deckling virtual";

export function inputBanner(input: InputSettings | undefined): string {
  if (!input) {
    return "";
  }
  if (input.loop_running) {
    return "AI is playing — Stop AI Control";
  }
  if (input.active) {
    return "AI is controlling the game — Stop AI Control";
  }
  if (input.enabled && input.available === false && input.device_error) {
    return input.device_error;
  }
  if (input.enabled) {
    return "AI game control is on";
  }
  return "";
}

export function wantsPlay(text: string): boolean {
  const cleaned = text.toLowerCase().replace(/\s+/g, " ").trim();
  return [
    "play the game",
    "play this game",
    "play for me",
    "you play",
    "take control",
    "control the game",
    "beat this part",
    "get past this",
    "keep playing",
    "play until",
  ].some((phrase) => cleaned.includes(phrase));
}

export function physicalOverride(
  pads: Array<{
    id?: string;
    buttons?: ReadonlyArray<{ pressed?: boolean } | boolean>;
    axes?: ReadonlyArray<number>;
  } | null>,
): boolean {
  for (const pad of pads) {
    if (!pad) {
      continue;
    }
    const id = String(pad.id || "").toLowerCase();
    if (id.includes(VIRTUAL_MARK)) {
      continue;
    }
    const buttons = pad.buttons || [];
    if (buttons.some((button) => (typeof button === "boolean" ? button : Boolean(button?.pressed)))) {
      return true;
    }
    const axes = pad.axes || [];
    if (axes.some((axis) => Math.abs(axis) > 0.55)) {
      return true;
    }
  }
  return false;
}
