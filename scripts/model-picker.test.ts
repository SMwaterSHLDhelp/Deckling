import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const picker = readFileSync(new URL("../src/ModelPicker.tsx", import.meta.url), "utf8");
assert.equal(picker.includes("Custom model id"), false);
assert.equal(picker.includes("TextField"), false);
assert.equal(picker.includes("DeckDropdown"), true);
assert.equal(picker.includes("sees the screen"), true);

const qam = readFileSync(new URL("../src/chat/ChatPanel.tsx", import.meta.url), "utf8");
assert.equal(qam.includes("Stop AI Control"), true);
assert.equal(qam.includes("Taking photo"), true);
assert.equal(qam.includes("Look at my screen"), true);
assert.equal(qam.includes("DeckDropdown"), true);

const settings = readFileSync(new URL("../src/settings/SettingsPage.tsx", import.meta.url), "utf8");
assert.equal(settings.includes("Game control"), true);
assert.equal(settings.includes("AI game control: off"), true);

console.log("model picker and qam check passed");
