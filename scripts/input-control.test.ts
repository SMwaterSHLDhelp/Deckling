import assert from "node:assert/strict";
import { inputBanner, physicalOverride, wantsPlay } from "../src/inputLogic.ts";
import { defaultInput } from "../src/types.ts";

assert.equal(wantsPlay("please play the game"), true);
assert.equal(wantsPlay("what should I do here?"), false);

assert.equal(inputBanner(defaultInput()), "");
assert.equal(inputBanner({ ...defaultInput(), enabled: true }), "AI game control is on");
assert.equal(
  inputBanner({ ...defaultInput(), enabled: true, loop_running: true, active: true }),
  "AI is playing — Stop AI Control",
);
assert.equal(
  inputBanner({ ...defaultInput(), enabled: true, available: false, device_error: "uinput missing" }),
  "uinput missing",
);

assert.equal(physicalOverride([{ id: "Deckling Virtual Gamepad", buttons: [{ pressed: true }] }]), false);
assert.equal(physicalOverride([{ id: "Microsoft X-Box 360 pad", buttons: [{ pressed: true }] }]), true);
assert.equal(physicalOverride([{ id: "Steam Deck", buttons: [{ pressed: false }], axes: [0.1, 0] }]), false);
assert.equal(physicalOverride([{ id: "Steam Deck", buttons: [], axes: [0.9, 0] }]), true);

console.log("input control check passed");
